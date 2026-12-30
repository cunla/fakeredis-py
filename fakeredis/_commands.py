"""The command registry: the `@command` decorator, the `Signature` it records for each command, and `Key` markers.

Argument converters live in `_command_args_parsing.py`, and `CommandItem` in `_core/_database.py`.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Callable

from . import _msgs as msgs
from ._command_args_parsing import RedisType
from ._core import CommandItem, Database, ServerFeatures
from ._helpers import SimpleError
from ._typing import ServerType, VersionType
from .model import HyperLogLog

SUPPORTED_COMMANDS: dict[str, Signature] = {}  # Dictionary of supported commands name => Signature
COMMANDS_WITH_SUB: set[str] = set()  # Commands with sub-commands


class Key:
    """Marker to indicate that argument in signature is a key"""

    UNSPECIFIED = object()

    def __init__(self, type_: type[Any] | None = None, missing_return: Any = UNSPECIFIED) -> None:
        self.type_ = type_
        self.missing_return = missing_return


_INVALID_HYPERLOGLOG_MSG = "WRONGTYPE Key is not a valid HyperLogLog string value."

# Where the commands whose signature has no Key take their keys (see Signature.keys)
_KEYS_BEFORE_LAST_ARG = frozenset(("blpop", "brpop", "bzpopmax", "bzpopmin", "json.mget"))
_TWO_KEYS = frozenset(("blmovem", "brpoplpush"))
_NUMKEYS_POSITION: dict[str, int] = {
    **dict.fromkeys(("eval", "eval_ro", "evalsha", "evalsha_ro", "fcall", "fcall_ro", "blmpop", "bzmpop"), 1),
    **dict.fromkeys(("lmpop", "zmpop", "sintercard", "sunioncard", "sdiffcard", "msetex"), 0),
    **dict.fromkeys(("zdiff", "zinter", "zintercard", "zunion", "ts.nrange", "ts.nrevrange"), 0),
}


class Signature:
    def __init__(
        self,
        name: str,
        func_name: str,
        fixed: tuple[type[RedisType | bytes]],
        repeat: tuple[type[RedisType | bytes]] = (),  # type:ignore
        args: tuple[str] = (),  # type:ignore
        flags: str = "",
        server_types: Collection[ServerType] = ("redis", "valkey", "dragonfly", "kividb"),
        since: VersionType | Mapping[ServerType, VersionType] = (),
    ):
        """
        :param server_types: The server types that have the command.
        :param since: The version the command arrived in: one for every server type, or one for each. A server type that
            is left out has the command whatever its version.
        """
        self.name = name
        self.func_name = func_name
        self.fixed = fixed
        self.repeat = repeat
        self.flags = set(flags)
        self.command_args = args
        self.server_types: set[ServerType] = set(server_types)
        if isinstance(since, tuple):
            since = dict.fromkeys(self.server_types, since)
        if not since.keys() <= self.server_types:
            raise TypeError(
                f"{name}: `since` names server types without the command: {since.keys() - self.server_types}"
            )
        self._since: dict[ServerType, VersionType] = {type_: since.get(type_, ()) for type_ in self.server_types}

    def exists_in(self, server: ServerFeatures) -> bool:
        """Whether a server of this type and version has the command."""
        since = self._since.get(server.server_type)
        return since is not None and server.version >= since

    def check_arity(self, args: Sequence[Any]) -> None:
        if len(args) == len(self.fixed):
            return
        delta = len(args) - len(self.fixed)
        if delta < 0 or not self.repeat or delta % len(self.repeat) != 0:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format(self.name))

    def _types(self, count: int) -> tuple[Any, ...]:
        """What each of `count` arguments is: a `Key`, or the type that decodes it."""
        extra = count - len(self.fixed)
        if extra <= 0 or not self.repeat:
            return self.fixed
        return self.fixed + self.repeat * -(-extra // len(self.repeat))

    def keys(self, args: Sequence[bytes]) -> list[bytes]:
        """The keys among the arguments of a call, for ACL rules to be checked against."""
        if any(isinstance(type_, Key) for type_ in (*self.fixed, *self.repeat)):
            return [arg for arg, type_ in zip(args, self._types(len(args))) if isinstance(type_, Key)]
        # The rest take their arguments as plain bytes, and find the keys among them on their own.
        if self.name in _KEYS_BEFORE_LAST_ARG:
            return list(args[:-1])
        if self.name in _TWO_KEYS:
            return list(args[:2])
        if self.name == "ts.read":
            return list(args[:1])
        if self.name in _NUMKEYS_POSITION:
            position = _NUMKEYS_POSITION[self.name]
            if len(args) <= position or not args[position].isdigit():
                return []  # the command itself refuses these
            step = 2 if self.name == "msetex" else 1
            first = position + 1
            return list(args[first : first + int(args[position]) * step : step])
        if self.name in ("xread", "xreadgroup"):
            streams = next((i for i, arg in enumerate(args) if arg.lower() == b"streams"), len(args))
            keys_and_ids = args[streams + 1 :]
            return list(keys_and_ids[: len(keys_and_ids) // 2])
        return []

    def apply(self, args: Sequence[Any], db: Database) -> tuple[Any] | tuple[list[Any], list[CommandItem]]:
        """Returns a tuple, which is either:
        - transformed args and a dict of CommandItems; or
        - a single containing a short-circuit return value
        """
        self.check_arity(args)
        types = self._types(len(args))
        args_list = list(args)
        key_positions = []
        # First pass: convert/validate non-keys, and short-circuit on missing keys
        for i, type_ in enumerate(types):
            if type_ is bytes:
                continue
            if isinstance(type_, Key):
                if type_.missing_return is not Key.UNSPECIFIED and args[i] not in db:
                    return (type_.missing_return,)
                key_positions.append(i)
            else:
                args_list[i] = type_.decode(args[i])

        # Second pass: read keys and check their types
        command_items: list[CommandItem] = []
        for i in key_positions:
            args_list[i] = self._read_key(args[i], types[i].type_, db)
            command_items.append(args_list[i])
        return args_list, command_items

    def _read_key(self, key: bytes, type_: type[Any] | None, db: Database) -> CommandItem:
        """Look a key up for a command that expects a value of `type_`, or of any type if that is None."""
        item = db.get(key)
        if type_ is None:
            return CommandItem(key, db, item)
        if item is None:
            create = type_ is not bytes and msgs.FLAG_DO_NOT_CREATE not in self.flags
            return CommandItem(key, db, default=type_() if create else None)
        if type(item.value) is type_:
            return CommandItem(key, db, item)
        # A HyperLogLog is a string to the string commands, but not the other way around.
        if type_ is HyperLogLog and type(item.value) is bytes:
            raise SimpleError(_INVALID_HYPERLOGLOG_MSG)
        if type_ is bytes and type(item.value) is HyperLogLog:
            return CommandItem(key, db, item, view=item.value.as_string())
        raise SimpleError(msgs.WRONGTYPE_MSG)


def command(*args, **kwargs) -> Callable:  # type:ignore
    def create_signature(func: Callable[..., Any], cmd_name: str) -> None:
        if " " in cmd_name:
            COMMANDS_WITH_SUB.add(cmd_name.split(" ")[0])
        SUPPORTED_COMMANDS[cmd_name] = Signature(cmd_name, func.__name__, *args, **kwargs)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        cmd_names = kwargs.pop("name", func.__name__)
        if isinstance(cmd_names, list):  # Support for alias commands
            for cmd_name in cmd_names:
                create_signature(func, cmd_name.lower())
        elif isinstance(cmd_names, str):
            create_signature(func, cmd_names.lower())
        else:
            raise TypeError("command name should be a string or list of strings")
        return func

    return decorator
