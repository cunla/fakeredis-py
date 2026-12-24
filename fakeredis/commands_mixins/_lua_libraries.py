"""The libraries Redis gives its Lua scripts besides cjson: `bit`.

It follows the C library Redis bundles, Lua BitOp. The functions take what lupa hands over for Lua values: bytes, bool,
int or float, None, and Lua objects.
"""

from __future__ import annotations

import math
from typing import Any, Callable

from fakeredis._helpers import SimpleError


class LuaLibraryError(SimpleError):
    """An error raised by a library function. Like `luaL_error`, it says which line of the script made the call."""

    def __init__(self, message: str, line: int = 0) -> None:
        super().__init__(f"ERR user_script:{line}: {message}")
        self.message = message
        self.line = line


def _bad_argument(position: int, function: str, reason: str) -> LuaLibraryError:
    return LuaLibraryError(f"bad argument #{position} to '{function}' ({reason})")


def _type_name(lua_module: Any, value: Any) -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, bytes):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return str(lua_module.lua_type(value) or "userdata")


def _to_number(value: Any) -> float | None:
    """What `lua_tonumber` makes of a value: strings that spell a number are converted."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, bytes) and b"_" not in value:
        text = value.strip().lower()
        try:
            return int(text, 16) if text.lstrip(b"+-").startswith(b"0x") else float(text)
        except ValueError:
            return None
    return None


def to_lua_string(value: Any) -> bytes | None:
    """What `lua_tolstring` makes of a value: numbers are converted."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return b"%.14g" % value
    return None


class _Arguments:
    """The arguments of a call, checked the way the `luaL_check*` functions do."""

    def __init__(self, lua_module: Any, function: str, args: tuple[Any, ...]) -> None:
        self._lua_module = lua_module
        self._function = function
        self._args = args

    def _wrong_type(self, position: int, expected: str, missing: str) -> LuaLibraryError:
        found = _type_name(self._lua_module, self._args[position - 1]) if position <= len(self._args) else missing
        return _bad_argument(position, self._function, f"{expected} expected, got {found}")

    def get(self, position: int) -> Any:
        return self._args[position - 1] if position <= len(self._args) else None

    def number(self, position: int, missing: str = "no value") -> float:
        number = _to_number(self.get(position))
        if number is None:
            raise self._wrong_type(position, "number", missing)
        return number


# bit


def _to_bits(number: float) -> int:
    """The number modulo 2**32, unsigned. A fraction is rounded, halves to the even neighbour."""
    return round(number) & 0xFFFFFFFF if math.isfinite(number) else 0


def _signed(bits: int) -> int:
    bits &= 0xFFFFFFFF
    return bits - 2**32 if bits & 0x80000000 else bits


def _bit_library(lua_module: Any) -> dict[str, Callable[..., Any]]:
    def unary(name: str, operation: Callable[[int], int]) -> Callable[..., int]:
        def function(*args: Any) -> int:
            return _signed(operation(_to_bits(_Arguments(lua_module, name, args).number(1))))

        return function

    def variadic(name: str, operation: Callable[[int, int], int]) -> Callable[..., int]:
        def function(*args: Any) -> int:
            arguments = _Arguments(lua_module, name, args)
            result = _to_bits(arguments.number(1))
            for position in range(2, len(args) + 1):
                result = operation(result, _to_bits(arguments.number(position)))
            return _signed(result)

        return function

    def shift(name: str, operation: Callable[[int, int], int]) -> Callable[..., int]:
        def function(*args: Any) -> int:
            arguments = _Arguments(lua_module, name, args)
            bits = _to_bits(arguments.number(1))
            return _signed(operation(bits, _to_bits(arguments.number(2)) & 31))  # only the low 5 bits count

        return function

    def tohex(*args: Any) -> bytes:
        arguments = _Arguments(lua_module, "tohex", args)
        bits = _to_bits(arguments.number(1))
        digits = 8 if arguments.get(2) is None else _signed(_to_bits(arguments.number(2)))
        width = min(abs(digits), 8)
        text = f"{bits:08x}"[8 - width :]
        return (text.upper() if digits < 0 else text).encode()

    return {
        "tobit": unary("tobit", lambda a: a),
        "bnot": unary("bnot", lambda a: ~a),
        "bswap": unary("bswap", lambda a: int.from_bytes(a.to_bytes(4, "little"), "big")),
        "band": variadic("band", lambda a, b: a & b),
        "bor": variadic("bor", lambda a, b: a | b),
        "bxor": variadic("bxor", lambda a, b: a ^ b),
        "lshift": shift("lshift", lambda a, n: a << n),
        "rshift": shift("rshift", lambda a, n: a >> n),
        "arshift": shift("arshift", lambda a, n: _signed(a) >> n),
        "rol": shift("rol", lambda a, n: a << n | a >> (32 - n)),
        "ror": shift("ror", lambda a, n: a >> n | a << (32 - n)),
        "tohex": tohex,
    }


def lua_libraries(
    lua_module: Any, lua_runtime: Any, wrap: Callable[[Callable[..., Any]], Callable[..., Any]]
) -> dict[bytes, Any]:
    """The tables to set as the global `bit`, with `wrap` applied to every function."""
    libraries = {
        b"bit": _bit_library(lua_module),
    }
    return {
        name: lua_runtime.table_from({key.encode(): wrap(function) for key, function in functions.items()})
        for name, functions in libraries.items()
    }
