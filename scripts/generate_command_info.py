"""
Generates fakeredis/commands.json, the metadata the `COMMAND` and `ACL` commands report, from the redis/docs command
list. It maps the name of every implemented command, lowercase, to the fields of its `COMMAND INFO` reply:

{
  "acl": {
    "arity": -1,                    # number of arguments, the command name included; negative: at least that many
    "flags": [],
    "first_key": 0,                 # position of the first key argument, 0 when the command takes no key
    "last_key": 0,                  # position of the last key argument; negative counts from the end
    "step": 0,                      # distance between two key arguments
    "acl_categories": [],           # as of Redis 6.0
    "tips": [],                     # as of Redis 7.0
    "key_specs": [],                # as of Redis 7.0
    "subcommands": ["acl cat", ...], # as of Redis 7.0: the names of the entries of its subcommands
    "since": [6, 0, 0]               # Redis version that added the command, null for module commands
  },
  "acl cat": {...},
  ...
}

A subcommand is named `container subcommand`, and reported as `container|subcommand`.
"""

from __future__ import annotations

import json
import os
from typing import Any

from fakeredis._commands import SUPPORTED_COMMANDS
from fakeredis._core._server import _create_version
from scripts.generate_supported_commands_doc import download_commands

THIS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)))

CATEGORIES = {
    "BF.": "@bloom",
    "CF.": "@cuckoo",
    "CMS.": "@cms",
    "TOPK.": "@topk",
    "TS.": "@timeseries",
    "JSON.": "@json",
    "FT.": "@search",
    "TDIGEST.": "@tdigest",
}


def implemented_commands() -> set:
    res = set(SUPPORTED_COMMANDS.keys())
    if "json.type" not in res:
        raise ValueError("Make sure jsonpath_ng is installed to get accurate documentation")
    if "eval" not in res:
        raise ValueError("Make sure lupa is installed to get accurate documentation")
    return res


def dict_deep_get(d: dict[Any, Any], *keys, default_value: Any = None) -> Any:
    res = d
    for key in keys:
        if isinstance(res, list) and isinstance(key, int):
            res = res[key]
        else:
            res = res.get(key, None)
        if res is None:
            return default_value
    return default_value if res is None else res


def key_specs_array(cmd_info: dict[str, Any]) -> list[Any]:
    return []


def since_version(cmd_info: dict[str, Any]) -> list[int] | None:
    """Module commands have none: their `since` is the module's release, not Redis'"""
    if "since" not in cmd_info or cmd_info.get("module"):
        return None
    return list(_create_version(cmd_info["since"]))


def get_command_info(cmd_name: str, all_commands: dict[str, Any]) -> dict[str, Any]:
    """The entry of `cmd_name`, without its subcommands"""
    print(f"Command {cmd_name}")
    cmd_info = all_commands[cmd_name]
    categories = set(cmd_info.get("acl_categories", []))
    for prefix, category in CATEGORIES.items():
        if cmd_name.startswith(prefix.lower()):
            categories.add(category)
    return {
        "arity": cmd_info.get("arity", -1),
        "flags": cmd_info.get("command_flags", []),
        "first_key": dict_deep_get(cmd_info, "key_specs", 0, "begin_search", "spec", "index", default_value=0),
        "last_key": dict_deep_get(cmd_info, "key_specs", -1, "begin_search", "spec", "index", default_value=0),
        "step": dict_deep_get(cmd_info, "key_specs", 0, "find_keys", "spec", "keystep", default_value=0),
        "acl_categories": sorted(categories),
        "tips": [],
        "key_specs": key_specs_array(cmd_info),
        "subcommands": [],
        "since": since_version(cmd_info),
    }


def container_command_info() -> dict[str, Any]:
    """The entry of a container command that is not implemented itself, only some of its subcommands"""
    return {
        "arity": -1,
        "flags": [],
        "first_key": 0,
        "last_key": 0,
        "step": 0,
        "acl_categories": [],
        "tips": [],
        "key_specs": [],
        "subcommands": [],
        "since": None,
    }


def dumps(command_info_dict: dict[str, dict[str, Any]]) -> str:
    """The JSON of `command_info_dict`, sorted by command, with each field on a line of its own"""
    entries = []
    for cmd in sorted(command_info_dict):
        fields = ",\n".join(
            f"    {json.dumps(name)}: {json.dumps(value)}" for name, value in command_info_dict[cmd].items()
        )
        entries.append(f"  {json.dumps(cmd)}: {{\n{fields}\n  }}")
    return "{\n" + ",\n".join(entries) + "\n}\n"


if __name__ == "__main__":
    implemented = implemented_commands()
    cmds = download_commands()
    command_info_dict: dict[str, dict[str, Any]] = {
        cmd: get_command_info(cmd, cmds) for cmd in cmds if cmd in implemented
    }
    for cmd in sorted(command_info_dict):
        container, _, subcommand = cmd.partition(" ")
        if subcommand:
            command_info_dict.setdefault(container, container_command_info())["subcommands"].append(cmd)
    with open(os.path.join(os.path.dirname(__file__), "..", "fakeredis", "commands.json"), "w") as f:
        f.write(dumps(command_info_dict))
