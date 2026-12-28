"""The Lua interpreters that scripts and functions run in, cut down to what a real server offers them.

The code comes from the client, so it must not get at Python, the operating system, or the internals of the interpreter.
"""

from __future__ import annotations

from typing import Any, Callable, NoReturn

# What scripts may use of the globals that Lua and lupa define, on any server and version. `os` is left with `clock`.
_ALLOWED_GLOBALS = (
    "_G",
    "_VERSION",
    "assert",
    "collectgarbage",
    "coroutine",
    "error",
    "gcinfo",
    "getfenv",
    "getmetatable",
    "ipairs",
    "load",
    "loadstring",
    "math",
    "newproxy",
    "next",
    "os",
    "pairs",
    "pcall",
    "print",
    "rawequal",
    "rawget",
    "rawlen",
    "rawset",
    "select",
    "setfenv",
    "setmetatable",
    "string",
    "table",
    "tonumber",
    "tostring",
    "type",
    "unpack",
    "utf8",
    "warn",
    "xpcall",
)

# Runs first in a new interpreter, with the allowed globals and any Python object. Returns the function that removes the
# other globals, which setting up the interpreter still needs.
_SANDBOX_SOURCE = r"""
local allowed_globals, python_object = ...
local byte, error, select, type = string.byte, error, select, type
local raw_load, raw_loadstring = load, loadstring

-- All Python objects share one metatable, whose functions work on the bare objects.
getmetatable(python_object).__metatable = false

-- Compiled code is not verified, and can corrupt memory. Only its first byte tells it from source code.
local BINARY = 27
local BINARY_ERROR = "unexpected symbol near 'char(27)'"

if setfenv then
  function loadstring(code, ...)
    if type(code) == "string" and byte(code) == BINARY then
      return nil, BINARY_ERROR
    end
    return raw_loadstring(code, ...)
  end

  function load(reader, ...)
    if type(reader) ~= "function" then
      return raw_load(reader, ...)
    end
    local started = false
    return raw_load(function()
      local piece = reader()
      if not started and type(piece) == "string" then
        started = true
        if byte(piece) == BINARY then
          error(BINARY_ERROR, 0)
        end
      end
      return piece
    end, ...)
  end
else
  function load(code, name, _, ...)
    return raw_load(code, name, "t", ...)
  end
  loadstring = loadstring and load
end

local allowed = {}
for _, name in ipairs(allowed_globals) do
  allowed[name] = true
end
local removed = {}
for name in pairs(_G) do
  if not allowed[name] then
    removed[#removed + 1] = name
  end
end

return function()
  for _, name in ipairs(removed) do
    _G[name] = nil
  end
  os = {clock = os.clock}
end
"""


def _refuse_attribute(obj: Any, name: Any, is_setting: bool) -> NoReturn:
    raise AttributeError("not accessible from Lua")


def create_lua_runtime(lua_module: Any) -> tuple[Any, Callable[[], None]]:
    """A Lua interpreter, and the function to call once it is set up, before it runs any code of a client."""
    runtime = lua_module.LuaRuntime(
        encoding=None,
        unpack_returned_tuples=True,
        register_eval=False,
        register_builtins=False,
        attribute_filter=_refuse_attribute,
    )
    allowed = runtime.table_from([name.encode() for name in _ALLOWED_GLOBALS])
    remove_globals: Callable[[], None] = runtime.execute(_SANDBOX_SOURCE, allowed, object())
    return runtime, remove_globals


def is_compiled(code: bytes) -> bool:
    """Whether Lua would take the code for a compiled chunk rather than source code."""
    return code.startswith(b"\x1b")
