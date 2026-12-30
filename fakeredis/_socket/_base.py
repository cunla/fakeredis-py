from __future__ import annotations

import functools
import itertools
import queue
import threading
import time
import weakref
from collections.abc import Generator
from typing import Any, AnyStr, Callable, ClassVar

import redis

from fakeredis import _msgs as msgs
from fakeredis._commands import SUPPORTED_COMMANDS, Signature
from fakeredis._core import CommandItem, FakeServer
from fakeredis._helpers import QUEUED, NoResponse, PushMessage, SimpleError, SimpleString, decode_command_bytes
from fakeredis._socket._dragonfly import (
    DRAGONFLY_NO_SCRIPT_COMMANDS,
    DRAGONFLY_NO_TRANSACTION_COMMANDS,
    dirty_watched_keys,
)
from fakeredis._socket._notifications import NotificationsMixin
from fakeredis._socket._resp import convert_to_resp2, extract_command, valid_response_type
from fakeredis._typing import ResponseErrorType, ServerType
from fakeredis.model import ClientInfo

_file_no_counter = itertools.count(8)


# Exact types (not subclasses) of reply elements that `_decode_result` has nothing to do for.
_PLAIN_RESULT_TYPES = frozenset((bytes, int, float, type(None)))

_UNKNOWN_SUBCOMMAND_MSG = "ERR unknown subcommand '{}'. Try {} HELP."
# Redis 6 and Dragonfly do not tell an unknown subcommand from a wrong number of arguments.
_UNKNOWN_SUBCOMMAND_MSG6 = "ERR Unknown subcommand or wrong number of arguments for '{}'. Try {} HELP."
# The container commands that name an unknown subcommand in their error. Those left out answer in some other way.
_REDIS_CONTAINERS = frozenset(("acl", "client", "command", "config", "pubsub", "script", "xgroup", "xinfo"))
_CONTAINERS_NAMING_SUBCOMMAND: dict[ServerType, frozenset[str]] = {
    "redis": _REDIS_CONTAINERS,
    "valkey": _REDIS_CONTAINERS,
    "dragonfly": frozenset(("client", "config", "function", "pubsub", "script", "xinfo")),
    "kividb": frozenset(("acl", "client", "command", "config")),
}


@functools.lru_cache(maxsize=None)
def _error_parser(is_valkey: bool) -> Any:
    """The parser of the client library, which knows the exception class of each error."""
    if is_valkey:
        from valkey.connection import DefaultParser
    else:
        from redis.connection import DefaultParser  # type: ignore[assignment]
    return DefaultParser(socket_read_size=65536)


def _get_next_file_no() -> int:
    return next(_file_no_counter)


class BaseFakeSocket(NotificationsMixin):
    abort_transaction: Callable[[], None]
    _forget_transaction: Callable[[], None]
    _clear_watches: Callable[[], None]
    _queueing: bool
    ACCEPTED_COMMANDS_WHILE_PUBSUB: ClassVar[set[str]] = {
        "ping",
        "subscribe",
        "unsubscribe",
        "psubscribe",
        "punsubscribe",
        "ssubscribe",
        "sunsubscribe",
        "reset",
    }
    _connection_error_class = redis.ConnectionError

    def __init__(
        self,
        server: FakeServer,
        db: int,
        client_class: type,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        # Copied: the connection passes in its own ClientInfo, which must not pick up this socket's id.
        info = dict(kwargs.pop("client_info", None) or {})
        super().__init__(*args, **kwargs)
        self._server: FakeServer = server
        self.features = server.features
        self._fileno = _get_next_file_no()
        self._db_num = db
        self._db = server.dbs[self._db_num]
        self._client_class = client_class
        self.responses: queue.Queue[bytes] | None = queue.Queue()
        # Set whenever a response is queued or the socket closes, so FakeSelector can wait for one instead of polling.
        self.response_ready = threading.Event()
        # Prevents parser from processing commands. Not used in this module, but set by aioredis module to prevent new
        # commands being processed while handling a blocking command.
        self._paused = False
        # Set by CLIENT KILL. The owning client only notices when it next writes, matching a real server closing the
        # connection underneath it.
        self._killed = False
        # CLIENT REPLY state, mirroring redis' CLIENT_REPLY_OFF/SKIP/SKIP_NEXT flags.
        self._reply_off = False
        self._reply_skip = False
        self._reply_skip_next = False
        # CLIENT NO-EVICT / CLIENT NO-TOUCH, reported in the CLIENT INFO flags field.
        self._no_evict = False
        self._no_touch = False
        # Set while parked in _blocking, so CLIENT UNBLOCK can tell whether this client is blocked and, if so, how it
        # should be woken.
        self._blocked = False
        self._unblock_reason: bytes | None = None
        self._subkey_events = []
        self._key_events = []
        self._fieldsets = {}
        self._parser = self._parse_commands()
        self._parser.send(None)
        # Assigned elsewhere
        self._transaction: list[Any] | None
        self._in_transaction: bool
        self._pubsub: int
        self._transaction_failed: bool
        self._transaction_paused: bool
        info["id"] = self._server.get_next_client_id()
        self._client_info = ClientInfo(**info)
        self._server.sockets.append(self)

    @property
    def current_user(self) -> bytes:
        return self._client_info.user

    @property
    def server_type(self) -> ServerType:
        return self._server.server_type

    def put_response(self, msg: Any) -> None:
        """Put a response message into the queue of responses.

        :param msg: The response message.
        """
        # redis.Connection.__del__ might call self.close at any time, which will set self.responses to None. We assume
        # this will happen atomically, and the code below then protects us against this.
        responses = self.responses
        if responses:
            responses.put(msg)
            self.response_ready.set()

    def put_push(self, msg: list[Any]) -> None:
        """Queue a pub/sub message. RESP2 has no push type, so there it is a response like any other."""
        self.put_response(PushMessage(msg) if self._client_info.protocol_version == 3 else msg)

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        self._parser.send(b"")

    def shutdown(self, _: Any) -> None:
        self._parser.close()

    def fileno(self) -> int:
        return self._fileno

    def kill(self) -> None:
        """Disconnect this socket on behalf of CLIENT KILL, from any connection.

        The socket is dropped from the server immediately, so it stops showing up in CLIENT LIST and stops receiving
        published messages, but the queued responses are left intact: a client that killed itself still has to read the
        reply to the CLIENT KILL itself. Called with the server lock held.
        """
        self._killed = True
        try:
            self._server.sockets.remove(self)
        except ValueError:  # already closed by its owner
            pass
        self._cleanup(self._server)

    def close(self) -> None:
        # Mark ourselves for cleanup. This might be called from redis.Connection.__del__, which the garbage collection
        # could call at any time, and hence we can't safely take the server lock. We rely on list.append being atomic.
        try:
            self._server.sockets.remove(self)
        except ValueError:  # already removed by CLIENT KILL
            pass
        self._server.closed_sockets.append(weakref.ref(self))
        self._server = None  # type: ignore
        self._db = None  # type: ignore
        self.responses = None
        # Wake a FakeSelector waiting for a response that will now never come.
        self.response_ready.set()

    def _unknown_command(self, command: str, args: str | None = None) -> SimpleError:
        """Build the server's "unknown command" error.

        Dragonfly uses its own wording and never echoes the arguments back, and KiviDB names nothing at all, so
        `args` is only appended for the Redis/Valkey format.
        """
        if self._server.server_type == "dragonfly":
            return SimpleError(msgs.DRAGONFLY_UNKNOWN_COMMAND_MSG.format(command.upper()))
        if self._server.server_type == "kividb":
            return SimpleError(msgs.KIVIDB_UNKNOWN_COMMAND_MSG)
        msg = msgs.UNKNOWN_COMMAND_MSG.format(command)
        if args is not None:
            msg += f"'{args}' "
        return SimpleError(msg)

    def _unknown_subcommand(self, fields: list[bytes]) -> SimpleError | None:
        """The error for a subcommand that its container command does not have, or None if `fields` is not that."""
        if len(fields) < 2:
            return None
        container = decode_command_bytes(fields[0])
        is_function = container == "function" and SUPPORTED_COMMANDS[container].exists_in(self.features)
        if container not in _CONTAINERS_NAMING_SUBCOMMAND[self.server_type] and not is_function:
            return None
        # redis remaps \r or \n in an error to ' ' to make it legal protocol
        subcommand = fields[1].decode(errors="replace").replace("\r", " ").replace("\n", " ")
        if self.server_type == "dragonfly":
            subcommand = subcommand.upper()
        short_error = self.features.has_short_unknown_subcommand_error
        msg = _UNKNOWN_SUBCOMMAND_MSG if short_error else _UNKNOWN_SUBCOMMAND_MSG6
        return SimpleError(msg.format(subcommand[:128], container.upper()))

    def _read_length(self, buf: bytes, pos: int, marker: bytes) -> tuple[int, int]:
        """Read the line at `pos`, a number after `marker`. Returns the number, and the position of the next line."""
        end = buf.index(b"\n", pos) + 1
        line = buf[pos:end]
        if not line.endswith(b"\r\n"):
            command, _, args = line.decode().strip().partition(" ")
            raise self._unknown_command(command, args)
        if line[:1] != marker:
            raise self._unknown_command(buf[end:].decode().strip())
        return int(line[1:-2]), end

    def _parse_commands(self) -> Generator[None, Any, None]:
        """Generator that parses commands.

        It is fed pieces of redis protocol data (via `send`) and calls
        `_process_command` whenever it has a complete one.
        """
        # What is before `pos` has been parsed. It is only cut off when more data comes in, not after every field.
        buf, pos = b"", 0
        while True:
            while self._paused or buf.find(b"\n", pos) < 0:
                buf, pos = buf[pos:], 0
                buf += yield
            n_fields, pos = self._read_length(buf, pos, b"*")
            fields = []
            for _ in range(n_fields):
                while buf.find(b"\n", pos) < 0:
                    buf, pos = buf[pos:], 0
                    buf += yield
                length, pos = self._read_length(buf, pos, b"$")
                while len(buf) < pos + length + 2:  # +2 for the CRLF
                    buf, pos = buf[pos:], 0
                    buf += yield
                fields.append(buf[pos : pos + length])
                pos += length + 2
            self._process_command(fields)

    def _process_command(self, fields: list[bytes]) -> None:
        if not fields:
            return
        result: Any
        cmd, args = extract_command(fields)
        try:
            func, sig = self._name_to_func(cmd)
        except SimpleError as exc:
            result = self._refuse_command(cmd, self._unknown_subcommand(fields) or exc, is_unknown=True)
        else:
            try:
                self._server.acl.validate_command(self._client_info.user, self._client_info, sig, args)
                with self._server.lock:
                    self._catch_up()
                    sig.check_arity(args)
                    if self._queueing and msgs.FLAG_TRANSACTION not in sig.flags:
                        result = self._queue_command(func, sig, args)
                    else:
                        result = self._run_command(func, sig, args, False)
            except SimpleError as exc:  # `_run_command` returns the errors of the command itself
                result = self._refuse_command(cmd, exc)
        self._reply(self._decode_result(result))

    def _catch_up(self) -> None:
        """Do what is due before a command runs: forget the sockets that were closed, and move the clocks forward."""
        server = self._server
        while server.closed_sockets:
            sock = server.closed_sockets.pop()()
            if sock:
                sock._cleanup(server)
        if server.subscribers or server.psubscribers:
            server.remove_expired_keys()  # so that their events come before those of this command
        else:
            now = time.time()
            for db in server.dbs.values():
                db.time = now

    def _queue_command(self, func: Callable[[Any], Any] | None, sig: Signature, args: list[bytes]) -> SimpleString:
        """Add a command to the transaction, for EXEC to run."""
        if self.server_type == "dragonfly" and sig.name in DRAGONFLY_NO_TRANSACTION_COMMANDS:
            raise SimpleError(msgs.DRAGONFLY_NOT_IN_TRANSACTION_MSG.format(sig.name.upper()))
        assert self._transaction is not None
        self._transaction.append((func, sig, args))
        return QUEUED

    def _refuse_command(self, cmd: str, error: SimpleError, is_unknown: bool = False) -> SimpleError:
        """Settle what becomes of the transaction when a command is refused before it runs. Returns the error."""
        if self._queueing:
            if self.server_type != "dragonfly":
                self._transaction_failed = True
            elif not is_unknown:
                # Dragonfly stops queueing as soon as a command fails to queue, rather than queueing on and refusing the
                # EXEC. An unknown command is the one exception: there the transaction carries on unharmed.
                self.abort_transaction()
        if cmd == "exec" and error.value.startswith("ERR "):
            error.value = "EXECABORT Transaction discarded because of: " + error.value[4:]
            self._forget_transaction()
            self._clear_watches()
        return error

    def _reply(self, result: Any) -> None:
        """Send the reply to a command, unless CLIENT REPLY turned it off."""
        suppressed = self._reply_off or self._reply_skip
        # Mirror redis' resetClient(): the SKIP armed by CLIENT REPLY SKIP takes effect on the command *after* it, then
        # clears itself.
        self._reply_skip, self._reply_skip_next = self._reply_skip_next, False
        if not suppressed and not isinstance(result, NoResponse):
            self.put_response(result)

    def _run_command(
        self, func: Callable[[Any], Any] | None, sig: Signature, args: list[Any], from_script: bool
    ) -> Any:
        command_items: list[CommandItem] = []
        self._subkey_events = []
        self._key_events = []
        is_dragonfly = self.server_type == "dragonfly"
        try:
            ret = sig.apply(args, self._db)
            if from_script and (
                msgs.FLAG_NO_SCRIPT in sig.flags or (is_dragonfly and sig.name in DRAGONFLY_NO_SCRIPT_COMMANDS)
            ):
                raise SimpleError(msgs.DRAGONFLY_COMMAND_IN_SCRIPT_MSG if is_dragonfly else msgs.COMMAND_IN_SCRIPT_MSG)
            if self._pubsub and sig.name not in BaseFakeSocket.ACCEPTED_COMMANDS_WHILE_PUBSUB:
                raise SimpleError(msgs.BAD_COMMAND_IN_PUBSUB_MSG)
            if len(ret) == 1:
                result = ret[0]
            else:
                args, command_items = ret
                result = func(*args)  # type: ignore
                if msgs.FLAG_SKIP_CONVERT_TO_RESP2 not in sig.flags:
                    resp_version = self._resp_version
                    if resp_version == 2:
                        # Dragonfly gives a script's `redis.call` a double as a Lua number whatever protocol the client
                        # that invoked the script speaks.
                        result = convert_to_resp2(result, self.server_type, keep_doubles=from_script and is_dragonfly)
                    if not valid_response_type(result, resp_version):
                        raise AssertionError(f"Invalid response type for {result}")
        except SimpleError as exc:
            result = exc
        for command_item in command_items:
            command_item.writeback(remove_empty_val=msgs.FLAG_LEAVE_EMPTY_VAL not in sig.flags)
        if is_dragonfly:
            dirty_watched_keys(self._db, sig, command_items)
        self._keyspace_notifications(command_items, sig.name.encode())
        for event, key in self._key_events:
            self._server.publish_key_event(self._db_num, event, key)
        self._subkey_notifications(command_items)
        return result

    def _decode_error(self, error: SimpleError) -> ResponseErrorType:
        is_valkey = self._client_class.__module__.startswith("valkey")
        return _error_parser(is_valkey).parse_error(error.value)  # type: ignore[no-any-return]

    def _decode_result(self, result: Any) -> Any:
        """Convert SimpleString and SimpleError, recursively"""
        if isinstance(result, list):
            return [r if type(r) in _PLAIN_RESULT_TYPES else self._decode_result(r) for r in result]
        elif isinstance(result, SimpleString):
            return result.value
        elif isinstance(result, SimpleError):
            return self._decode_error(result)
        else:
            return result

    def _blocking(
        self, timeout: float | None, func: Callable[[bool], Any], shape: Callable[[Any], Any] | None = None
    ) -> Any:
        """Run a function until it succeeds or timeout is reached.

        The timeout is in seconds, and 0 means infinite. The function is called with a boolean to indicate whether this
        is the first call. If it returns None, it is considered to have "failed" and is retried each time the condition
        variable is notified, until the timeout is reached.

        `shape` turns the outcome into the reply the command sends, the timed-out None
        included. It belongs here rather than around the call because the async socket answers a command that blocks
        outside the command's own control flow, so anything the command does with the return value would be skipped
        there. The timed-out reply is shaped when the timeout fires, so it can report what is there by then (TS.READ).

        Returns the function return value, or None if the timeout has passed.
        """
        ret = func(True)  # Call with first_pass=True
        if ret is not None or self._in_transaction:
            return ret if shape is None else shape(ret)

        def empty() -> Any:
            return None if shape is None else shape(None)

        deadline = time.time() + timeout if timeout else None
        self._blocked = True
        try:
            while True:
                timeout = (deadline - time.time()) if deadline is not None else None
                if timeout is not None and timeout <= 0:
                    return empty()
                if self._db.condition.wait(timeout=timeout) is False:
                    return empty()  # Timeout expired
                if self._unblock_reason is not None:
                    self._take_unblock_reason()
                    return empty()  # Unblocked with TIMEOUT: same empty result as a timeout
                ret = func(False)  # Second pass => first_pass=False
                if ret is not None:
                    return ret if shape is None else shape(ret)
        finally:
            self._blocked = False
            self._unblock_reason = None

    def _take_unblock_reason(self) -> None:
        """Consume a pending CLIENT UNBLOCK request, raising if it asked for ERROR."""
        reason, self._unblock_reason = self._unblock_reason, None
        if reason == b"error":
            raise SimpleError(msgs.UNBLOCKED_MSG)

    def _name_to_func(self, cmd_name: str) -> tuple[Callable[[Any], Any] | None, Signature]:
        """Get the signature and the method from the command name."""
        sig = SUPPORTED_COMMANDS.get(cmd_name)
        if sig is None or not sig.exists_in(self.features):
            container = SUPPORTED_COMMANDS.get(cmd_name.split(" ")[0])
            if container is not None and not container.exists_in(self.features):
                cmd_name = container.name  # without the command, there is no subcommand to speak of
            # redis remaps \r or \n in an error to ' ' to make it legal protocol
            clean_name = cmd_name.replace("\r", " ").replace("\n", " ")
            raise self._unknown_command(clean_name)
        func = getattr(self, sig.func_name, None)
        return func, sig

    def sendall(self, data: AnyStr) -> None:
        if not self._server.connected or self._killed:
            raise self._connection_error_class(msgs.CONNECTION_ERROR_MSG)
        if isinstance(data, str):
            data = data.encode("ascii")  # type: ignore
        self._parser.send(data)
