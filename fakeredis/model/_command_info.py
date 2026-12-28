from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, AnyStr

from fakeredis._helpers import asbytes
from fakeredis._typing import VersionType


@dataclass(frozen=True)
class CommandInfo:
    """A command's entry in commands.json (see scripts/generate_command_info.py): the fields of its COMMAND INFO reply"""

    name: bytes  # as COMMAND reports it: `container|subcommand` for a subcommand
    arity: int
    flags: tuple[bytes, ...]
    first_key: int
    last_key: int
    step: int
    acl_categories: tuple[bytes, ...]  # each starts with `@`
    tips: tuple[Any, ...]
    key_specs: tuple[Any, ...]
    subcommands: tuple[CommandInfo, ...]
    since: VersionType | None  # the Redis version that added it, None for module commands. Not part of the reply

    def reply(self) -> list[Any]:
        """The reply to COMMAND INFO, whose fields are in this order"""
        return [
            self.name,
            self.arity,
            list(self.flags),
            self.first_key,
            self.last_key,
            self.step,
            list(self.acl_categories),
            _encode_obj(list(self.tips)),
            _encode_obj(list(self.key_specs)),
            [subcommand.reply() for subcommand in self.subcommands],
        ]


_COMMAND_INFO: dict[bytes, CommandInfo] | None = None


def _encode_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return obj.encode()
    if isinstance(obj, list):
        return [_encode_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {_encode_obj(k): _encode_obj(obj[k]) for k in obj}
    return obj


def _load_command_info() -> None:
    global _COMMAND_INFO
    if _COMMAND_INFO is not None:
        return
    with open(os.path.join(os.path.dirname(__file__), "..", "commands.json"), encoding="utf8") as f:
        entries: dict[str, dict[str, Any]] = json.load(f)
    command_info: dict[bytes, CommandInfo] = {}

    def load(cmd: str) -> CommandInfo:
        if cmd.encode() not in command_info:
            entry = entries[cmd]
            command_info[cmd.encode()] = CommandInfo(
                name=cmd.replace(" ", "|").encode(),
                arity=entry["arity"],
                flags=tuple(flag.encode() for flag in entry["flags"]),
                first_key=entry["first_key"],
                last_key=entry["last_key"],
                step=entry["step"],
                acl_categories=tuple(category.encode() for category in entry["acl_categories"]),
                tips=tuple(entry["tips"]),
                key_specs=tuple(entry["key_specs"]),
                subcommands=tuple(load(subcommand) for subcommand in entry["subcommands"]),
                since=tuple(entry["since"]) if entry.get("since") else None,
            )
        return command_info[cmd.encode()]

    for cmd in entries:
        load(cmd)
    _COMMAND_INFO = command_info


def is_command_in_version(cmd: bytes, version: VersionType) -> bool:
    """Compares only the parts `version` has, so `(8,)` has every 8.x command."""
    info = get_all_commands_info().get(cmd)
    return info is None or info.since is None or version >= info.since[: len(version)]


def get_all_commands_info() -> dict[bytes, CommandInfo]:
    _load_command_info()
    return _COMMAND_INFO  # type: ignore[return-value]


def get_command_info(cmd: bytes) -> CommandInfo | None:
    _load_command_info()
    if _COMMAND_INFO is None or cmd not in _COMMAND_INFO:
        return None
    return _COMMAND_INFO.get(cmd, None)


def is_write_command(cmd: bytes) -> bool:
    """Whether the command is flagged as writing to its keys."""
    info = get_command_info(cmd)
    return info is not None and b"write" in info.flags


def get_categories() -> list[bytes]:
    _load_command_info()
    if _COMMAND_INFO is None:
        return []
    return list({category[1:] for info in _COMMAND_INFO.values() for category in info.acl_categories})


def get_commands_by_category(_category: AnyStr) -> list[bytes]:
    _load_command_info()
    if _COMMAND_INFO is None:
        return []
    category = asbytes(_category)
    if category[0] != ord(b"@"):
        category = b"@" + category
    commands = []
    for cmd, info in _COMMAND_INFO.items():
        if category in info.acl_categories:
            commands.append(cmd)
    return commands
