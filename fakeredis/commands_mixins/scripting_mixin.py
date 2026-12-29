from __future__ import annotations

import functools
import hashlib
import importlib
import itertools
import json
import logging
import os
import re
from typing import Any, AnyStr, Callable

import lupa

from fakeredis._command_args_parsing import Float, Int
from fakeredis._commands import COMMANDS_WITH_SUB, Signature, command
from fakeredis._helpers import (
    OK,
    SimpleError,
    SimpleString,
    compile_pattern,
    decode_command_bytes,
    null_terminate,
)
from fakeredis.model import is_write_command

from .. import _msgs as msgs
from .._core import FakeServer
from .._typing import ServerType, VersionType
from ._lua_functions import FunctionsEngine, _lua_error_text, _sha1hex
from ._lua_libraries import LuaLibraryError, lua_libraries
from ._lua_sandbox import create_lua_runtime, is_compiled
from ._mixin_base import CommandsMixinBase

__LUA_RUNTIMES_MAP = {
    "5.1": "lupa.lua51",
    "5.2": "lupa.lua52",
    "5.3": "lupa.lua53",
    "5.4": "lupa.lua54",
}
LUA_VERSION = os.getenv("FAKEREDIS_LUA_VERSION", "5.1")

with lupa.allow_lua_module_loading():
    LUA_MODULE = importlib.import_module(__LUA_RUNTIMES_MAP[LUA_VERSION])

LOGGER = logging.getLogger("fakeredis")
REDIS_LOG_LEVELS = {
    b"LOG_DEBUG": 0,
    b"LOG_VERBOSE": 1,
    b"LOG_NOTICE": 2,
    b"LOG_WARNING": 3,
}
REDIS_LOG_LEVELS_TO_LOGGING = {
    0: logging.DEBUG,
    1: logging.INFO,
    2: logging.INFO,
    3: logging.WARNING,
}

_lua_cjson_null = object()  # sentinel value

# Reading a global that does not exist is an error rather than nil, so that a typo in a script does not go unnoticed.
_LUA_REFUSE_MISSING_GLOBALS = """
local error, getinfo, tostring = error, debug.getinfo, tostring
return function()
  setmetatable(_G, {__index = function(_, name)
    local caller = getinfo(2, "l")
    if not caller or caller.currentline < 0 then
      return nil  -- lupa looks for `debug` from C whenever it calls Lua, where an error would end the process
    end
    error("user_script:" .. caller.currentline .. ": Script attempted to access nonexistent global variable '" .. tostring(name) .. "'", 0)
  end})
end
"""
_COMPILED_SCRIPT_MSG = "ERR Error compiling script (new function): user_script:1: unexpected symbol near 'char(27)'"
# The line of the script that is running, seen from a Python function it called.
_LUA_CURRENT_LINE = """
local getinfo = debug.getinfo
return function()
  local level = 2
  while true do
    local caller = getinfo(level, "l")
    if not caller then
      return 0
    end
    if caller.currentline > 0 then
      return caller.currentline
    end
    level = level + 1
  end
end
"""
_MISSING_GLOBAL_ERROR = re.compile(
    r"^user_script:(-?\d+): (Script attempted to access nonexistent global variable .*)", re.DOTALL
)

# Dragonfly's SCRIPT HELP text, verbatim: the trailing space on the "following flags" line and the "sript" typo.
DRAGONFLY_SCRIPT_HELP = [
    "SCRIPT <subcommand> [<arg> [value] [opt] ...]",
    "Subcommands are:",
    "EXISTS <sha1> [<sha1> ...]",
    "   Return information about the existence of the scripts in the script cache.",
    "FLUSH",
    "   Flush the Lua scripts cache. Very dangerous on replicas.",
    "LOAD <script>",
    "   Load a script into the scripts cache without executing it.",
    "FLAGS <sha> [flags ...]",
    "   Set specific flags for script. Can be called before the sript is loaded.",
    "   The following flags are possible: ",
    "      - Use 'allow-undeclared-keys' to allow accessing undeclared keys",
    "      - Use 'disable-atomicity' to allow running scripts non-atomically",
    "      - Use 'legacy-float' to return floats as integers",
    "LIST",
    "   Lists loaded scripts.",
    "LATENCY",
    "   Prints latency histograms in usec for every called function.",
    "GC",
    "   Invokes garbage collection on all unused interpreter instances.",
    "HELP",
    "   Prints this help.",
]

# Commands that do not write but that replicas may be sent, which Redis refuses in a read-only script as well.
_REPLICATED_COMMANDS = frozenset({"publish", "spublish", "pfcount"})

# Servers that have Redis Functions. Dragonfly and KiviDB answer FUNCTION and FCALL as unknown commands.
_FUNCTION_SERVER_TYPES: tuple[ServerType, ...] = ("redis", "valkey")


class ScriptingCommandsMixin(CommandsMixinBase):
    _name_to_func: Callable[[str], tuple[Callable[..., Any] | None, Signature]]
    _run_command: Callable[[Callable[..., Any], Signature, list[Any], bool], Any]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._script_read_only = False  # Whether an EVAL_RO or EVALSHA_RO is running
        self.load_lua_modules: set[str] = kwargs.pop("lua_modules", None) or set()
        super().__init__(*args, **kwargs)

    def _convert_redis_result(self, lua_runtime: Any, result: Any) -> Any:
        if isinstance(result, (bytes, int)):
            return result
        if isinstance(result, float):
            # Redis hands a double reply (ZSCORE, INCRBYFLOAT, ...) to Lua as a string under RESP2 and {double=...}
            # under RESP3. Dragonfly always hands it over as a plain number, so it is checked first.
            if self.server_type == "dragonfly":
                return result
            if self._resp_version == 3:
                return lua_runtime.table_from({b"double": result})
            return Float.encode(result, humanfriendly=False)
        elif isinstance(result, SimpleString):
            return lua_runtime.table_from({b"ok": result.value})
        elif result is None:
            return False
        elif isinstance(result, str):
            return result.encode()
        elif isinstance(result, list):
            converted = [self._convert_redis_result(lua_runtime, item) for item in result]
            return lua_runtime.table_from(converted)
        if isinstance(result, dict):
            # RESP3 keeps a map a map, keyed as {map={...}}. RESP2 flattens it to key, value, ...
            if self._resp_version == 3:
                converted_map = {
                    self._convert_redis_result(lua_runtime, k): self._convert_redis_result(lua_runtime, v)
                    for k, v in result.items()
                }
                return lua_runtime.table_from({b"map": lua_runtime.table_from(converted_map)})
            result = list(itertools.chain(*result.items()))
            converted = [self._convert_redis_result(lua_runtime, item) for item in result]
            return lua_runtime.table_from(converted)
        elif isinstance(result, SimpleError):
            if result.value.startswith("ERR wrong number of arguments"):
                raise SimpleError(msgs.WRONG_ARGS_MSG7)
            raise result
        else:
            raise TypeError(f"Unexpected return type from redis: {type(result)}")

    def _convert_lua_result(self, result: Any, nested: bool = True) -> Any:
        if LUA_MODULE.lua_type(result) == "table":
            # Tables are probed with lookups throughout: `in` on a Lua table iterates over all of its keys.
            for key in (b"ok", b"err"):
                value = result[key]
                if value is not None:
                    msg = self._convert_lua_result(value)
                    if not isinstance(msg, bytes):
                        raise SimpleError(msgs.LUA_WRONG_NUMBER_ARGS_MSG)
                    if key == b"ok":
                        return SimpleString(msg)
                    elif nested:
                        return SimpleError(msg.decode("utf-8", "replace"))
                    else:
                        raise SimpleError(msg.decode("utf-8", "replace"))
            # The RESP3 shapes a script can hand back, mirroring what redis.call produces for a script that ran
            # redis.setresp(3). A RESP2 client still gets the RESP2 rendering of these — a bulk string for a double, a
            # flat array for a map. Dragonfly, which has no redis.setresp, knows `map` but not `double`: a table keyed
            # `double` has no array part left, so it comes back as an empty array.
            double = result[b"double"]
            if double is not None and self.server_type != "dragonfly":
                if isinstance(double, bool) or not isinstance(double, (int, float)):
                    raise SimpleError(msgs.LUA_WRONG_NUMBER_ARGS_MSG)
                return float(double)
            lua_map = result[b"map"]
            if lua_map is not None:
                return {self._convert_lua_result(k): self._convert_lua_result(v) for k, v in lua_map.items()}
            # Convert Lua tables into lists, starting from index 1, mimicking the behavior of StrictRedis.
            result_list = []
            for index in itertools.count(1):
                item = result[index]
                if item is None:
                    break
                result_list.append(self._convert_lua_result(item))
            return result_list
        elif isinstance(result, str):
            return result.encode()
        elif isinstance(result, float):
            # Redis truncates every Lua number to an integer. Dragonfly, whose interpreter is Lua 5.4, keeps a
            # non-integral one and replies with a double. It tells 3 from 3.0 through Lua 5.4's integer subtype, which
            # the 5.1 runtime used here does not have, so a whole number is returned as an integer either way.
            if self.server_type == "dragonfly" and not result.is_integer():
                return result
            return int(result)
        elif isinstance(result, bool):
            return 1 if result else None
        return result

    def _lua_redis_call(self, lua_runtime: Any, expected_globals: set[Any], op: bytes, *args: Any) -> Any:
        # Check if we've set any global variables before making any change.
        _check_for_lua_globals(lua_runtime, expected_globals)
        cmd = decode_command_bytes(op)
        if cmd in COMMANDS_WITH_SUB and args:
            # A container command: its subcommand is part of the name it is registered under.
            cmd += " " + decode_command_bytes(_convert_redis_arg(args[0]))
            args = args[1:]
        func, sig = self._name_to_func(cmd)
        if func is None:
            raise SimpleError(msgs.WRONG_ARGS_MSG7)
        if self._script_read_only and self._is_refused_read_only(sig.name):
            raise SimpleError(msgs.SCRIPT_READ_ONLY_WRITE_MSG)
        new_args = [_convert_redis_arg(arg) for arg in args]
        result = self._run_command(func, sig, new_args, True)
        result = self._convert_redis_result(lua_runtime, result)
        return result

    def _is_refused_read_only(self, name: str) -> bool:
        """Whether a read-only script may not call the command."""
        if name in _REPLICATED_COMMANDS and self.server_type != "dragonfly":
            return True
        return is_write_command(name.encode())

    def _lua_setresp(self, lua_runtime: Any, expected_globals: set[Any], *args: Any) -> None:
        """`redis.setresp(n)` — pick the RESP version `redis.call` replies in for this script."""
        _check_for_lua_globals(lua_runtime, expected_globals)
        if len(args) != 1:
            raise SimpleError(msgs.LUA_SETRESP_ARGS_MSG)
        resp = args[0]
        if isinstance(resp, bytes):
            # redis reads the argument with lua_tonumber, which coerces a numeric string.
            try:
                resp = float(resp)
            except ValueError:
                raise SimpleError(msgs.LUA_SETRESP_VERSION_MSG)
        # Lua has one number type, so 3 arrives as 3.0; anything that is not exactly 2 or 3 is an error.
        if isinstance(resp, bool) or not isinstance(resp, (int, float)) or resp not in (2, 3):
            raise SimpleError(msgs.LUA_SETRESP_VERSION_MSG)
        self._script_resp = int(resp)

    def _lua_redis_pcall(self, lua_runtime: Any, expected_globals: set[Any], op: bytes, *args: Any) -> Any:
        try:
            return self._lua_redis_call(lua_runtime, expected_globals, op, *args)
        except Exception as ex:
            return lua_runtime.table_from({b"err": str(ex)})

    def _get_server_runtime(self, server: FakeServer) -> Any:
        s: Any = server
        if not hasattr(s, "_lua_runtime"):
            lua_runtime, remove_unsafe_globals = create_lua_runtime(LUA_MODULE)

            valid_modules: set[str] = set()
            for module in self.load_lua_modules:
                try:
                    lua_runtime.require(module.encode())
                    valid_modules.add(module)
                except LUA_MODULE.LuaError as ex:
                    LOGGER.error(f'Failed to load LUA module "{module}", make sure it is installed: {ex}')
            self.load_lua_modules = valid_modules

            modules_import_str = "\n".join([f"{module} = require('{module}')" for module in self.load_lua_modules])
            log_levels_str = "\n".join(
                [f"redis.{level.decode()} = {value}" for level, value in REDIS_LOG_LEVELS.items()]
            )
            # Valkey exposes a `server` alias for the `redis` global in Lua scripts
            server_alias_str = "server = redis" if server.server_type == "valkey" else ""
            # Dragonfly has no `redis.setresp`; leaving the field unset makes a script that calls it fail the way the
            # real server does, with "attempt to call a nil value (field 'setresp')".
            setresp_str = "" if server.server_type == "dragonfly" else "redis.setresp = redis_setresp"

            # Create initialization function that sets up callbacks once
            set_globals_init = lua_runtime.eval(
                f"""
                (function(require) return function(
                    redis_call, redis_pcall, redis_log, redis_setresp, redis_sha1hex,
                    cjson_encode, cjson_decode, cjson_null, libraries
                )
                    redis = {{}}
                    redis.call = redis_call
                    redis.pcall = redis_pcall
                    redis.log = redis_log
                    redis.sha1hex = redis_sha1hex
                    {setresp_str}
                    {log_levels_str}
                    redis.error_reply = function(msg) return {{err=msg}} end
                    redis.status_reply = function(msg) return {{ok=msg}} end
                    {server_alias_str}

                    cjson = {{}}
                    cjson.encode = cjson_encode
                    cjson.decode = cjson_decode
                    cjson.null = cjson_null
                    bit = libraries.bit
                    cmsgpack = libraries.cmsgpack
                    struct = libraries.struct

                    KEYS = {{}}
                    ARGV = {{}}
                    {modules_import_str}
                end end)(require)
                """
            )
            current_line = lua_runtime.execute(_LUA_CURRENT_LINE)
            refuse_missing_globals = lua_runtime.execute(_LUA_REFUSE_MISSING_GLOBALS)
            remove_unsafe_globals()

            # Create function to update just KEYS/ARGV per call
            s._lua_set_keys_argv = lua_runtime.eval(
                """
                function(keys, argv)
                    KEYS = keys
                    ARGV = argv
                end
                """
            )

            # Capture expected globals before setting up callbacks
            set_globals_init(
                lambda *args: None,
                lambda *args: None,
                lambda *args: None,
                lambda *args: None,
                lambda *args: None,
                lambda *args: None,
                lambda *args: None,
                _lua_cjson_null,
                lua_runtime.table_from({b"bit": {}, b"cmsgpack": {}, b"struct": {}}),
            )
            s._lua_expected_globals = set(lua_runtime.globals().keys())
            expected_globals = s._lua_expected_globals

            # Container to hold current socket - callbacks will look this up
            s._lua_current_socket = [None]

            # Create wrapper callbacks that look up the current socket dynamically
            def make_redis_call_wrapper() -> Callable[..., Any]:
                def wrapper(op: bytes, *args: Any) -> Any:
                    socket = s._lua_current_socket[0]
                    return socket._lua_redis_call(lua_runtime, expected_globals, op, *args)

                return wrapper

            def make_redis_pcall_wrapper() -> Callable[..., Any]:
                def wrapper(op: bytes, *args: Any) -> Any:
                    socket = s._lua_current_socket[0]
                    return socket._lua_redis_pcall(lua_runtime, expected_globals, op, *args)

                return wrapper

            def make_setresp_wrapper() -> Callable[..., Any]:
                def wrapper(*args: Any) -> Any:
                    socket = s._lua_current_socket[0]
                    return socket._lua_setresp(lua_runtime, expected_globals, *args)

                return wrapper

            # Cache the callback wrappers and static partials
            s._lua_redis_call_wrapper = make_redis_call_wrapper()
            s._lua_redis_pcall_wrapper = make_redis_pcall_wrapper()
            s._lua_setresp_wrapper = make_setresp_wrapper()
            s._lua_log_partial = functools.partial(_lua_redis_log, lua_runtime, expected_globals, server.server_type)
            s._lua_cjson_encode_partial = functools.partial(_lua_cjson_encode, lua_runtime, expected_globals)
            s._lua_cjson_decode_partial = functools.partial(_lua_cjson_decode, lua_runtime, expected_globals)

            def located(func: Callable[..., Any]) -> Callable[..., Any]:
                """Add the line of the script that called `func` to the errors it raises."""

                def wrapper(*args: Any) -> Any:
                    try:
                        return func(*args)
                    except LuaLibraryError as error:
                        raise LuaLibraryError(error.message, current_line()) from None

                return wrapper

            # Set up all callbacks once
            set_globals_init(
                s._lua_redis_call_wrapper,
                s._lua_redis_pcall_wrapper,
                s._lua_log_partial,
                s._lua_setresp_wrapper,
                _sha1hex,
                s._lua_cjson_encode_partial,
                s._lua_cjson_decode_partial,
                _lua_cjson_null,
                lua_runtime.table_from(lua_libraries(LUA_MODULE, lua_runtime, located)),
            )
            refuse_missing_globals()
            s._lua_runtime = lua_runtime  # only now, so that no script runs in an interpreter that is half set up

        return s._lua_runtime

    @command((bytes, Int), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def eval(self, script: bytes, numkeys: int, *keys_and_args: bytes) -> Any:
        self._check_numkeys(numkeys, keys_and_args)
        if is_compiled(script):
            raise SimpleError(_COMPILED_SCRIPT_MSG)
        sha1 = hashlib.sha1(script).hexdigest().encode()
        self._server.script_cache[sha1] = script

        lua_runtime = self._get_server_runtime(self._server)
        s: Any = self._server
        expected_globals = s._lua_expected_globals

        # Update the current socket so cached callbacks can find it
        s._lua_current_socket[0] = self
        # Every script starts at RESP2 whatever the calling client speaks; `redis.setresp` does not carry over.
        self._script_resp = 2
        # A script sees none of the caller's HIMPORT fieldsets, and the ones it prepares end with it.
        caller_fieldsets, self._fieldsets = self._fieldsets, {}

        # Only update KEYS and ARGV per call (callbacks are already set up)
        s._lua_set_keys_argv(
            lua_runtime.table_from(keys_and_args[:numkeys]),
            lua_runtime.table_from(keys_and_args[numkeys:]),
        )

        try:
            result = lua_runtime.execute(script)
        except SimpleError as ex:
            error_msg = ex.value
            if isinstance(ex, LuaLibraryError):
                error_msg = error_msg[len("ERR ") :]
                if self.server_type != "dragonfly" and self.version >= (7,):
                    error_msg = self._script_error_with_location(error_msg, sha1, ex.line)
                elif self.server_type != "dragonfly":
                    error_msg = msgs.SCRIPT_ERROR_MSG.format(sha1.decode(), error_msg)
            elif error_msg == msgs.LUA_COMMAND_ARG_MSG:
                error_msg = _get_lua_bad_command_arg_msg(self._server.server_type, self.version)
            elif self.version < (7,):
                error_msg = msgs.SCRIPT_ERROR_MSG.format(sha1.decode(), error_msg)
            if self.server_type == "dragonfly":
                error_msg = msgs.DRAGONFLY_SCRIPT_ERROR_MSG.format(sha1.decode(), error_msg)
            raise SimpleError(error_msg)
        except LUA_MODULE.LuaError as lua_error:
            message = str(lua_error)
            missing_global = _MISSING_GLOBAL_ERROR.match(_lua_error_text(lua_error))
            if missing_global is not None:
                message, line, reason = missing_global.group(0, 1, 2)
                if self.server_type == "kividb":
                    raise SimpleError(f"ERR {reason}")
                if self.server_type != "dragonfly" and self.version >= (7,):
                    raise SimpleError(self._script_error_with_location(message, sha1, line))
            if self.server_type == "dragonfly":
                raise SimpleError(msgs.DRAGONFLY_SCRIPT_ERROR_MSG.format(sha1.decode(), message))
            raise SimpleError(msgs.SCRIPT_ERROR_MSG.format(sha1.decode(), message))
        finally:
            # Back to the client's own protocol, so the EVAL reply itself is shaped for it.
            self._script_resp = None
            self._fieldsets = caller_fieldsets
            # Clean up Lua tables (KEYS/ARGV) created for this script execution
            lua_runtime.execute("collectgarbage()")

        _check_for_lua_globals(lua_runtime, expected_globals)

        return self._convert_lua_result(result, nested=False)

    def _script_error_with_location(self, message: str, sha1: bytes, line: str | int) -> str:
        """An error as Redis 7 and Valkey report it, with the script and the line it comes from."""
        # Valkey 9.1 dropped the SHA1, but not the word before it
        script = "" if self.server_type == "valkey" and self.version >= (9, 1) else f"{sha1.decode()}, "
        return f"ERR {message} script: {script}on @user_script:{line}."

    def _check_numkeys(self, numkeys: int, keys_and_args: tuple[bytes, ...]) -> None:
        if numkeys > len(keys_and_args):
            raise SimpleError(msgs.TOO_MANY_KEYS_MSG)
        if numkeys < 0:
            raise SimpleError(msgs.INVALID_INT_MSG if self.server_type == "dragonfly" else msgs.NEGATIVE_KEYS_MSG)

    @command(name="EVALSHA", fixed=(bytes, bytes), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def evalsha(self, sha1: bytes, numkeys: bytes, *keys_and_args: bytes) -> Any:
        script = self._server.script_cache.get(sha1.lower())
        # What is not even the length of a SHA1 is no script, whatever comes after it. KiviDB always looks for the script
        # first, and Dragonfly always checks the number of keys first.
        no_sha1 = len(sha1) != 40 and self.server_type != "dragonfly"
        if script is None and (no_sha1 or self.server_type == "kividb"):
            raise SimpleError(msgs.NO_MATCHING_SCRIPT_MSG)
        keys_count = Int.decode(numkeys)
        self._check_numkeys(keys_count, keys_and_args)
        if script is None:
            raise SimpleError(msgs.NO_MATCHING_SCRIPT_MSG)
        return self.eval(script, keys_count, *keys_and_args)

    @command(name="EVAL_RO", fixed=(bytes, Int), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def eval_ro(self, script: bytes, numkeys: int, *keys_and_args: bytes) -> Any:
        self._require_version_7("eval_ro")
        self._script_read_only = True
        try:
            return self.eval(script, numkeys, *keys_and_args)
        finally:
            self._script_read_only = False

    @command(name="EVALSHA_RO", fixed=(bytes, bytes), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def evalsha_ro(self, sha1: bytes, numkeys: bytes, *keys_and_args: bytes) -> Any:
        self._require_version_7("evalsha_ro")
        self._script_read_only = True
        try:
            return self.evalsha(sha1, numkeys, *keys_and_args)
        finally:
            self._script_read_only = False

    @command(name="SCRIPT LOAD", fixed=(bytes,), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def script_load(self, *args: bytes) -> bytes:
        if len(args) != 1:
            raise SimpleError(msgs.BAD_SUBCOMMAND_MSG.format("SCRIPT"))
        script = args[0]
        sha1 = hashlib.sha1(script).hexdigest().encode()
        self._server.script_cache[sha1] = script
        return sha1

    @command(name="SCRIPT EXISTS", fixed=(), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def script_exists(self, *args: bytes) -> list[int]:
        if self.version >= (7,) and len(args) == 0:
            raise SimpleError(msgs.WRONG_ARGS_MSG7)
        return [int(sha1 in self._server.script_cache) for sha1 in args]

    @command(name="SCRIPT FLUSH", fixed=(), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def script_flush(self, *args: bytes) -> SimpleString:
        # Dragonfly has no ASYNC/SYNC mode for SCRIPT FLUSH and ignores whatever follows.
        if self.server_type != "dragonfly" and (
            len(args) > 1 or (len(args) == 1 and null_terminate(args[0]) not in {b"sync", b"async"})
        ):
            raise SimpleError(msgs.BAD_SUBCOMMAND_MSG.format("SCRIPT"))
        self._server.script_cache = {}
        return OK

    @command((), flags=msgs.FLAG_NO_SCRIPT)
    def script(self, *args: bytes) -> None:
        raise SimpleError(msgs.BAD_SUBCOMMAND_MSG.format("SCRIPT"))

    @command(name="SCRIPT HELP", fixed=())
    def script_help(self, *args: bytes) -> list[bytes]:
        if self.server_type == "dragonfly":
            return [s.encode() for s in DRAGONFLY_SCRIPT_HELP]
        if self.server_type == "kividb":
            # KiviDB's SCRIPT has no HELP subcommand.
            raise SimpleError(msgs.KIVIDB_UNKNOWN_SCRIPT_SUBCOMMAND_MSG.format("help"))
        help_strings = [
            "SCRIPT <subcommand> [<arg> [value] [opt] ...]. Subcommands are:",
            "DEBUG (YES|SYNC|NO)",
            "    Set the debug mode for subsequent scripts executed.",
            "EXISTS <sha1> [<sha1> ...]",
            "    Return information about the existence of the scripts in the script cache.",
            "FLUSH [ASYNC|SYNC]",
            "    Flush the Lua scripts cache. Very dangerous on replicas.",
            "    When called without the optional mode argument, the behavior is determined by the",
            "    lazyfree-lazy-user-flush configuration directive. Valid modes are:",
            "    * ASYNC: Asynchronously flush the scripts cache.",
            "    * SYNC: Synchronously flush the scripts cache.",
            "KILL",
            "    Kill the currently executing Lua script.",
            "LOAD <script>",
            "    Load a script into the scripts cache without executing it.",
            "HELP",
            ("    Prints this help." if self.version < (7, 1) else "    Print this help."),
        ]

        return [s.encode() for s in help_strings]

    def _functions(self) -> FunctionsEngine:
        s: Any = self._server
        if getattr(s, "_lua_functions", None) is None:
            s._lua_functions = FunctionsEngine(
                LUA_MODULE,
                s.server_type,
                s.version,
                _lua_redis_log,
                _lua_cjson_encode,
                _lua_cjson_decode,
                _lua_cjson_null,
            )
        engine: FunctionsEngine = s._lua_functions
        return engine

    def _require_version_7(self, command_name: str) -> None:
        """Functions and the read-only variants of EVAL arrived in Redis 7."""
        if self.version < (7,):
            raise SimpleError(msgs.UNKNOWN_COMMAND_MSG.format(command_name))

    def _function_redis_call(self, lua_runtime: Any, read_only: bool, *args: Any) -> Any:
        """`redis.call` from a function: EVAL's, plus refusing writes to a read-only function, in Redis 7's wording."""
        valkey = self.server_type == "valkey"
        if not args:
            raise SimpleError(msgs.LUA_CALL_NO_ARGS_MSG)
        try:
            op, *call_args = [_convert_redis_arg(arg) for arg in args]
        except SimpleError:
            raise SimpleError(msgs.VALKEY_FUNCTION_COMMAND_ARG_MSG if valkey else msgs.LUA_COMMAND_ARG_MSG) from None
        wrong_args_msg = msgs.VALKEY_WRONG_ARGS_MSG7 if valkey else msgs.WRONG_ARGS_MSG7
        cmd = decode_command_bytes(op)
        if cmd in COMMANDS_WITH_SUB and call_args:
            # A container command: its subcommand is part of the name it is registered under.
            cmd += " " + decode_command_bytes(call_args.pop(0))
        try:
            func, sig = self._name_to_func(cmd)
        except SimpleError:
            raise SimpleError(
                msgs.VALKEY_SCRIPT_UNKNOWN_COMMAND_MSG if valkey else msgs.SCRIPT_UNKNOWN_COMMAND_MSG
            ) from None
        if func is None:
            raise SimpleError(wrong_args_msg)
        try:
            sig.check_arity(call_args)
        except SimpleError:
            raise SimpleError(wrong_args_msg) from None
        if read_only and is_write_command(sig.name.encode()):
            raise SimpleError(msgs.SCRIPT_READ_ONLY_WRITE_MSG)
        result = self._run_command(func, sig, call_args, True)
        return self._convert_redis_result(lua_runtime, result)

    @command(
        name="FUNCTION LOAD",
        fixed=(bytes,),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def function_load(self, *args: bytes) -> bytes:
        self._require_version_7("function")
        replace = False
        for option in args[:-1]:
            if option.lower() != b"replace":
                text = option.decode("utf-8", "replace").replace("\r", " ").replace("\n", " ")
                raise SimpleError(msgs.FUNCTION_UNKNOWN_OPTION_MSG.format(text))
            replace = True
        return self._functions().load(args[-1], replace)

    @command(name="FUNCTION DELETE", fixed=(bytes,), flags=msgs.FLAG_NO_SCRIPT, server_types=_FUNCTION_SERVER_TYPES)
    def function_delete(self, library_name: bytes) -> SimpleString:
        self._require_version_7("function")
        self._functions().delete(library_name)
        return OK

    @command(
        name="FUNCTION FLUSH",
        fixed=(),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def function_flush(self, *args: bytes) -> SimpleString:
        self._require_version_7("function")
        if len(args) > 1:
            raise SimpleError(msgs.FUNCTION_SUBCOMMAND_SYNTAX_MSG.format("FLUSH"))
        if args and args[0].lower() not in (b"sync", b"async"):
            raise SimpleError(msgs.FUNCTION_FLUSH_MODE_MSG)
        self._functions().libraries.clear()
        return OK

    @command(
        name="FUNCTION LIST",
        fixed=(),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def function_list(self, *args: bytes) -> list[dict[bytes, Any]]:
        self._require_version_7("function")
        with_code = False
        pattern: bytes | None = None
        i = 0
        while i < len(args):
            arg = args[i]
            if not with_code and arg.lower() == b"withcode":
                with_code = True
            elif pattern is None and arg.lower() == b"libraryname":
                if i == len(args) - 1:
                    raise SimpleError(msgs.FUNCTION_LIST_NO_LIBRARY_NAME_MSG)
                i += 1
                pattern = args[i]
            else:
                raise SimpleError(msgs.FUNCTION_LIST_UNKNOWN_ARG_MSG.format(arg.decode("utf-8", "replace")))
            i += 1
        # LIBRARYNAME matches library names case-insensitively.
        regex = compile_pattern(pattern.lower()) if pattern is not None else None
        result = []
        for library in self._functions().libraries.values():
            if regex is not None and not regex.match(library.name.lower()):
                continue
            info: dict[bytes, Any] = {
                b"library_name": library.name,
                b"engine": b"LUA",
                b"functions": [
                    {b"name": function.name, b"description": function.description, b"flags": list(function.flags)}
                    for function in library.functions.values()
                ],
            }
            if with_code:
                info[b"library_code"] = library.code
            result.append(info)
        return result

    @command(name="FUNCTION STATS", fixed=(), flags=msgs.FLAG_NO_SCRIPT, server_types=_FUNCTION_SERVER_TYPES)
    def function_stats(self) -> dict[bytes, Any]:
        self._require_version_7("function")
        libraries = self._functions().libraries.values()
        return {
            b"running_script": None,
            b"engines": {
                b"LUA": {
                    b"libraries_count": len(libraries),
                    b"functions_count": sum(len(library.functions) for library in libraries),
                }
            },
        }

    @command(name="FUNCTION KILL", fixed=(), flags=msgs.FLAG_NO_SCRIPT, server_types=_FUNCTION_SERVER_TYPES)
    def function_kill(self) -> None:
        self._require_version_7("function")
        # A function runs to completion under the server lock, so there is never one to kill.
        raise SimpleError(msgs.FUNCTION_NOTBUSY_MSG)

    @command(name="FUNCTION DUMP", fixed=(), flags=msgs.FLAG_NO_SCRIPT, server_types=_FUNCTION_SERVER_TYPES)
    def function_dump(self) -> bytes:
        self._require_version_7("function")
        return self._functions().dump()

    @command(
        name="FUNCTION RESTORE",
        fixed=(bytes,),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def function_restore(self, payload: bytes, *args: bytes) -> SimpleString:
        self._require_version_7("function")
        if len(args) > 1:
            raise SimpleError(msgs.FUNCTION_SUBCOMMAND_SYNTAX_MSG.format("RESTORE"))
        policy = args[0].lower() if args else b"append"
        if policy not in (b"append", b"replace", b"flush"):
            raise SimpleError(msgs.FUNCTION_RESTORE_POLICY_MSG)
        self._functions().restore(payload, policy)
        return OK

    @command(name="FUNCTION", fixed=(), flags=msgs.FLAG_NO_SCRIPT, server_types=_FUNCTION_SERVER_TYPES)
    def function(self) -> None:
        self._require_version_7("function")
        raise SimpleError(msgs.WRONG_ARGS_MSG6.format("function"))

    @command(name="FUNCTION HELP", fixed=(), server_types=_FUNCTION_SERVER_TYPES)
    def function_help(self) -> list[bytes]:
        self._require_version_7("function")
        # Redis 7.0 still listed the library description it had dropped, and still said "Prints".
        before_7_1 = self.version < (7, 1)
        help_strings = [
            "FUNCTION <subcommand> [<arg> [value] [opt] ...]. Subcommands are:",
            "LOAD [REPLACE] <FUNCTION CODE>",
            "    Create a new library with the given library name and code.",
            "DELETE <LIBRARY NAME>",
            "    Delete the given library.",
            "LIST [LIBRARYNAME PATTERN] [WITHCODE]",
            "    Return general information on all the libraries:",
            "    * Library name",
            "    * The engine used to run the Library",
            *(["    * Library description"] if before_7_1 else []),
            "    * Functions list",
            "    * Library code (if WITHCODE is given)",
            "    It also possible to get only function that matches a pattern using LIBRARYNAME argument.",
            "STATS",
            "    Return information about the current function running:",
            "    * Function name",
            "    * Command used to run the function",
            "    * Duration in MS that the function is running",
            "    If no function is running, return nil",
            "    In addition, returns a list of available engines.",
            "KILL",
            "    Kill the current running function.",
            "FLUSH [ASYNC|SYNC]",
            "    Delete all the libraries.",
            "    When called without the optional mode argument, the behavior is determined by the",
            "    lazyfree-lazy-user-flush configuration directive. Valid modes are:",
            "    * ASYNC: Asynchronously flush the libraries.",
            "    * SYNC: Synchronously flush the libraries.",
            "DUMP",
            "    Return a serialized payload representing the current libraries, can be restored using FUNCTION RESTORE command",
            "RESTORE <PAYLOAD> [FLUSH|APPEND|REPLACE]",
            "    Restore the libraries represented by the given payload, it is possible to give a restore policy to",
            "    control how to handle existing libraries (default APPEND):",
            "    * FLUSH: delete all existing libraries.",
            "    * APPEND: appends the restored libraries to the existing libraries. On collision, abort.",
            "    * REPLACE: appends the restored libraries to the existing libraries, On collision, replace the old",
            "      libraries with the new libraries (notice that even on this option there is a chance of failure",
            "      in case of functions name collision with another library).",
            "HELP",
            "    Prints this help." if before_7_1 else "    Print this help.",
        ]
        return [s.encode() for s in help_strings]

    @command(
        name="FCALL",
        fixed=(bytes, bytes),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def fcall(self, function_name: bytes, numkeys: bytes, *keys_and_args: bytes) -> Any:
        return self._fcall("fcall", function_name, numkeys, keys_and_args, read_only_command=False)

    @command(
        name="FCALL_RO",
        fixed=(bytes, bytes),
        repeat=(bytes,),
        flags=msgs.FLAG_NO_SCRIPT,
        server_types=_FUNCTION_SERVER_TYPES,
    )
    def fcall_ro(self, function_name: bytes, numkeys: bytes, *keys_and_args: bytes) -> Any:
        return self._fcall("fcall_ro", function_name, numkeys, keys_and_args, read_only_command=True)

    def _fcall(
        self,
        command_name: str,
        function_name: bytes,
        numkeys_arg: bytes,
        keys_and_args: tuple[bytes, ...],
        read_only_command: bool,
    ) -> Any:
        self._require_version_7(command_name)
        engine = self._functions()
        function = engine.find(function_name)
        if function is None:
            raise SimpleError(msgs.FUNCTION_NOT_FOUND_MSG)
        numkeys = Int.decode(numkeys_arg, decode_error=msgs.FUNCTION_BAD_NUMKEYS_MSG)
        if numkeys > len(keys_and_args):
            raise SimpleError(msgs.TOO_MANY_KEYS_MSG)
        if numkeys < 0:
            raise SimpleError(msgs.NEGATIVE_KEYS_MSG)
        read_only = b"no-writes" in function.flags
        if read_only_command and not read_only:
            raise SimpleError(msgs.FUNCTION_WRITE_FLAG_RO_MSG)
        # Like an EVAL script, a function starts at RESP2 whatever its caller speaks.
        self._script_resp = 2
        # And like a script, it sees none of the caller's HIMPORT fieldsets, and the ones it prepares end with it.
        caller_fieldsets, self._fieldsets = self._fieldsets, {}
        try:
            result = engine.call(self, function, keys_and_args[:numkeys], keys_and_args[numkeys:], read_only)
        finally:
            self._script_resp = None
            self._fieldsets = caller_fieldsets
        return self._convert_lua_result(result, nested=False)


def _ensure_str(s: AnyStr, encoding: str, replaceerr: str) -> str:
    if isinstance(s, bytes):
        res = s.decode(encoding=encoding, errors=replaceerr)
    else:
        res = str(s)
    return res


def _convert_redis_arg(value: Any) -> bytes:
    # Type checks are exact to avoid issues like bool being a subclass of int.
    if type(value) is bytes:
        return value
    elif type(value) in {int, float}:
        return f"{value:.17g}".encode()
    else:
        raise SimpleError(msgs.LUA_COMMAND_ARG_MSG)


def _check_for_lua_globals(lua_runtime: Any, expected_globals: set[Any]) -> None:
    lua_globals = lua_runtime.globals()
    unexpected_globals = set(lua_globals.keys()) - expected_globals
    if len(unexpected_globals) > 0:
        # The runtime is shared by every script on the server: drop the globals now, or each later script fails too.
        for var in unexpected_globals:
            lua_globals[var] = None
        unexpected = [_ensure_str(var, "utf-8", "replace") for var in unexpected_globals]
        raise SimpleError(msgs.GLOBAL_VARIABLE_MSG.format(", ".join(unexpected)))


def _lua_redis_log(lua_runtime: Any, expected_globals: set[Any], server_type: ServerType, lvl: int, *args: Any) -> None:
    _check_for_lua_globals(lua_runtime, expected_globals)
    if len(args) < 1:
        raise SimpleError(msgs.REQUIRES_MORE_ARGS_MSG.format("redis.log()", "two"))
    if lvl not in REDIS_LOG_LEVELS_TO_LOGGING:
        # Dragonfly accepts any level and drops the message rather than erroring.
        if server_type == "dragonfly":
            return
        raise SimpleError(msgs.LOG_INVALID_DEBUG_LEVEL_MSG)
    msg = " ".join([x.decode("utf-8") if isinstance(x, bytes) else str(x) for x in args if not isinstance(x, bool)])
    LOGGER.log(REDIS_LOG_LEVELS_TO_LOGGING[lvl], msg)


def _cjson_python_to_lua(obj: Any) -> Any:
    """Convert a pure python object obtained after JSON deserialization into a usable object in the lua runtime."""
    if obj is None:
        return _lua_cjson_null
    if isinstance(obj, str):
        return obj.encode()
    if isinstance(obj, list):
        return [_cjson_python_to_lua(item) for item in obj]
    if isinstance(obj, dict):
        return {_cjson_python_to_lua(key): _cjson_python_to_lua(value) for key, value in obj.items()}
    return obj


def _cjson_lua_to_python(obj: Any) -> Any:
    """Convert a passed lua runtime object obtained before JSON serialization into a pure python object."""
    if obj is _lua_cjson_null:
        return None
    if isinstance(obj, bytes):
        return obj.decode()

    lua_type = LUA_MODULE.lua_type(obj)
    if lua_type != "table":
        return obj

    # Check for array-like structure: integer keys from 1 to len(items) (this check matches what cjson does, e.g. tables
    # like {"a", "b", c=3} are treated as dicts with int keys for the array-like parts)
    keys = list(obj.keys())
    if not keys:
        return {}  # cjson cannot tell an empty array from an empty object, and picks the object
    is_array = all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1))

    if is_array:
        return [_cjson_lua_to_python(item) for item in obj.values()]

    # We're working with a dict
    d = dict(obj)
    return {_cjson_lua_to_python(key): _cjson_lua_to_python(value) for key, value in d.items()}


def _lua_cjson_encode(lua_runtime: Any, expected_globals: set[Any], value: Any) -> bytes:
    _check_for_lua_globals(lua_runtime, expected_globals)
    value = _cjson_lua_to_python(value)
    return json.dumps(value, separators=(",", ":")).encode()


def _lua_cjson_decode(lua_runtime: Any, expected_globals: set[Any], json_str: str) -> Any:
    _check_for_lua_globals(lua_runtime, expected_globals)
    json_obj = json.loads(json_str)
    json_obj = _cjson_python_to_lua(json_obj)
    if isinstance(json_obj, (dict, list)):
        json_obj = lua_runtime.table_from(json_obj, recursive=True)
    return json_obj


def _get_lua_bad_command_arg_msg(server_type: ServerType, server_version: VersionType) -> str:
    if server_type == "valkey":
        return msgs.VALKEY_LUA_COMMAND_ARG_MSG
    # Dragonfly kept the pre-7 wording, which names `redis()` rather than "redis lib".
    if server_type == "dragonfly" or server_version < (7,):
        return msgs.LUA_COMMAND_ARG_MSG6
    return msgs.LUA_COMMAND_ARG_MSG
