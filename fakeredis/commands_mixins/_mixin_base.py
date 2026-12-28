from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Callable

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Float, Int, extract_args
from fakeredis._core import CommandItem, Database, FakeServer
from fakeredis._helpers import SimpleError, SimpleString, casematch, compile_pattern
from fakeredis._typing import ServerType, VersionType
from fakeredis.model import BaseModel, ClientInfo

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fakeredis._commands import Signature


def bin_reverse(x: int, bits_count: int) -> int:
    result = 0
    for i in range(bits_count):
        if (x >> i) & 1:
            result |= 1 << (bits_count - 1 - i)
    return result


class CommandsMixinBase:
    """Base class for command mixins: the contract between a mixin and the socket it is mixed into.

    `FakeSocket` combines `BaseFakeSocket` with every mixin, so a mixin can use state and helpers that live on the socket
    or on a sibling mixin. Everything a mixin relies on that way is declared here, once, along with the helpers several
    mixins share.
    """

    _server: FakeServer
    _client_info: ClientInfo
    _db: Database
    _script_resp: int | None = None
    _in_transaction: bool = False
    # HIMPORT fieldsets, name -> fields in the order HIMPORT PREPARE listed them. They belong to the connection.
    _fieldsets: dict[bytes, tuple[bytes, ...]]

    if TYPE_CHECKING:
        # Stubs for type checkers only. They do not exist at runtime, so they can never shadow the implementations that
        # come later in FakeSocket's MRO.

        # Implemented by BaseFakeSocket.
        def put_push(self, msg: list[Any]) -> None: ...

        def add_subkey_event(self, event: bytes, key: bytes, subkeys: Sequence[bytes]) -> None: ...

        def _name_to_func(self, cmd_name: str) -> tuple[Callable[[Any], Any] | None, Signature]: ...

        def _run_command(
            self, func: Callable[[Any], Any] | None, sig: Signature, args: list[Any], from_script: bool
        ) -> Any: ...

        # Implemented by GenericCommandsMixin.
        def _expireat(self, key: CommandItem, timestamp: float, *args: bytes) -> int: ...

        # Implemented by TransactionsCommandsMixin.
        def _clear_watches(self) -> None: ...

    @property
    def version(self) -> VersionType:
        raise NotImplementedError

    @property
    def server_type(self) -> ServerType:
        raise NotImplementedError

    @property
    def _resp_version(self) -> int:
        """RESP version the reply being built should be shaped for.

        That is the client's negotiated protocol, except inside a script, where replies to
        `redis.call` follow the script's own RESP mode instead.
        """
        return self._script_resp if self._script_resp is not None else self._client_info.protocol_version

    def _blocking(
        self, timeout: float | None, func: Callable[[bool], Any], shape: Callable[[Any], Any] | None = None
    ) -> Any:
        """Implemented by the socket, sync and async alike; see `FakeSocket._blocking`."""
        raise NotImplementedError

    def _empty_blocking_reply(self, result: Any) -> Any:
        """Shape a timed-out array-returning blocking pop (BLPOP/BRPOP/BZPOPMIN/BZPOPMAX).

        Redis sends a null array, which RESP3 renders as nil. Dragonfly sends an empty array instead, so under RESP3 the
        client sees `[]` rather than `None`. Under RESP2 both encode to `*-1` and the client sees `None` either way.
        """
        if result is None and self.server_type == "dragonfly" and self._resp_version == 3:
            return []
        return result

    def _scan(self, keys: Collection[Any], cursor: int, *args: bytes, scanned_key: bytes | None = None) -> list[Any]:
        """This is the basis of most of the ``scan`` methods.

        `keys` is the collection being scanned: the database for SCAN, or the set, hash or sorted set stored at
        `scanned_key` for SSCAN, HSCAN and ZSCAN. Iterating over it gives the elements MATCH and TYPE are tested on.

        The SCAN command, and the other commands in the SCAN family, are able to provide to the user a set of guarantees
        associated with full iterations.

        - A full iteration always retrieves all the elements that were present in the collection from the start to the
          end of a full iteration. This means that if a given element is inside the collection when an iteration is
          started and is still there when an iteration terminates, then at some point the SCAN command returned it to
          the user.

        - A full iteration never returns any element that was NOT present in the collection from the start to the end
          of a full iteration. So if an element was removed before the start of an iteration and is never added back
          to the collection for all the time an iteration lasts, the SCAN command ensures that this element will never
          be returned.

        However, because the SCAN command has very little state associated (just the cursor), it has the following
        drawbacks:

        - A given element may be returned multiple times. It is up to the application to handle the case of duplicated
          elements, for example, only using the returned elements to perform operations that are safe when re-applied
          multiple times.
        - Elements that were not constantly present in the collection during a full iteration may be returned or not:
          it is undefined.

        Here an iteration sorts the collection once, when it starts, and every cursor it hands out is remembered along
        with that sorted snapshot and a position in it. Later calls read on from the snapshot and leave out what has
        been removed since, so elements removed mid-scan cannot shift the ones still to come, and a call costs what it
        returns rather than the size of the collection. Elements added mid-scan are not returned by that iteration.
        """
        cursor = int(cursor)
        (pattern, _type, count), _ = extract_args(args, ("*match", "*type", "+count"))
        if count is not None and count <= 0:
            # Dragonfly reads COUNT as unsigned: a negative one never decodes, while a zero is accepted and simply falls
            # back to the default batch size.
            if self._server.server_type != "dragonfly":
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
            if count < 0:
                raise SimpleError(msgs.INVALID_INT_MSG)
            count = None
        count = 10 if count is None else count
        scan_state = (self._db, scanned_key)
        remembered = self._server.scan_cursors.get((scan_state, cursor)) if cursor else None
        if remembered is None:
            # A new iteration, or a cursor that is no longer remembered, which is read as a position in the collection
            # as it is now.
            snapshot = sorted(keys)
            position = bin_reverse(cursor, (len(snapshot) - 1).bit_length())
            batch = snapshot[position : position + count]
        else:
            snapshot, position = remembered
            batch = [val for val in snapshot[position : position + count] if val in keys]
        bits_len = (len(snapshot) - 1).bit_length()

        if pattern is not None or _type is not None:
            regex = compile_pattern(pattern) if pattern is not None else None

            def matches(key: bytes | str) -> bool:
                if isinstance(key, str):
                    key = key.encode("utf-8")
                if regex is not None and not regex.match(key):
                    return False
                return _type is None or casematch(self._key_value_type(self._db[key]).value, _type)

            batch = [val for val in batch if matches(val)]

        position += count
        if position >= len(snapshot):
            self._server.forget_scan_snapshot(snapshot)
            return [b"0", batch]
        encoded_cursor = bin_reverse(position, bits_len)
        self._server.remember_scan_cursor((scan_state, encoded_cursor), (snapshot, position))
        return [str(encoded_cursor).encode(), batch]

    def _ttl(self, key: CommandItem, scale: float) -> int:
        if not key:
            return -2
        elif key.expireat is None:
            return -1
        else:
            return int(round((key.expireat - self._db.time) * scale))  # noqa: RUF046  # int() satisfies mypy no-any-return

    def _encodefloat(self, value: float, humanfriendly: bool) -> bytes:
        if self.version >= (7,):
            value = 0 + value
        return Float.encode(value, humanfriendly)

    def _encodeint(self, value: int) -> bytes:
        if self.version >= (7,):
            value = 0 + value
        return Int.encode(value)

    @staticmethod
    def _key_value_type(key: CommandItem) -> SimpleString:
        if key.value is None:
            return SimpleString(b"none")
        elif isinstance(key.value, bytes):
            return SimpleString(b"string")
        elif isinstance(key.value, list):
            return SimpleString(b"list")
        elif isinstance(key.value, BaseModel):
            return SimpleString(key.value.model_type())
        else:
            assert False  # pragma: nocover

    def _cleanup(self, server: Any) -> None:
        """Remove all the references to `self` from `server`.

        This is called with the server lock held, but it may be some time after self.close.
        """
        for subs in server.subscribers.values():
            subs.discard(self)
        for subs in server.psubscribers.values():
            subs.discard(self)
