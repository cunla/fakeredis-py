"""The libraries Redis gives its Lua scripts besides cjson: `bit`, `cmsgpack` and `struct`.

Each follows the C library Redis bundles: Lua BitOp, lua-cmsgpack 0.4.0 and Roberto Ierusalimschy's struct 0.2. The
functions take what lupa hands over for Lua values: bytes, bool, int or float, None, and Lua objects.
"""

from __future__ import annotations

import math
import struct
import sys
from collections.abc import Iterator
from typing import Any, Callable

from fakeredis._helpers import SimpleError

_MAX_EXACT_INTEGER = 2**53  # Lua 5.1 numbers are doubles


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


def _to_lua_number(value: int) -> float:
    return value if abs(value) <= _MAX_EXACT_INTEGER else float(value)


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

    def integer(self, position: int, default: int) -> int:
        return default if self.get(position) is None else _truncate(self.number(position))

    def string(self, position: int, missing: str = "no value") -> bytes:
        string = to_lua_string(self.get(position))
        if string is None:
            raise self._wrong_type(position, "string", missing)
        return string


def _truncate(number: float) -> int:
    return int(number) if math.isfinite(number) else 0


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


# cmsgpack

_MSGPACK_MAX_NESTING = 16  # Tables nested deeper are packed as nil
# The first byte of each integer and float type, with the struct format of what follows
_MSGPACK_NUMBERS = {
    0xCA: ">f",
    0xCB: ">d",
    0xCC: ">B",
    0xCD: ">H",
    0xCE: ">I",
    0xCF: ">Q",
    0xD0: ">b",
    0xD1: ">h",
    0xD2: ">i",
    0xD3: ">q",
}
# Likewise for the types that start with a length
_MSGPACK_STRINGS = {0xD9: ">B", 0xDA: ">H", 0xDB: ">I"}
_MSGPACK_ARRAYS = {0xDC: ">H", 0xDD: ">I"}
_MSGPACK_MAPS = {0xDE: ">H", 0xDF: ">I"}


def _msgpack_number(number: float) -> bytes:
    if isinstance(number, float) and not (number.is_integer() and abs(number) < 2**63):
        try:
            single = struct.pack(">f", number)
            if struct.unpack(">f", single)[0] == number:
                return b"\xca" + single
        except OverflowError:
            pass
        return b"\xcb" + struct.pack(">d", number)
    value = int(number)
    if -32 <= value <= 127:
        return struct.pack(">b", value)
    for first_byte in (0xCC, 0xCD, 0xCE, 0xCF) if value >= 0 else (0xD0, 0xD1, 0xD2, 0xD3):
        try:
            return bytes([first_byte]) + struct.pack(_MSGPACK_NUMBERS[first_byte], value)
        except struct.error:
            continue
    return b"\xcb" + struct.pack(">d", value)


def _msgpack_header(length: int, short_type: int, short_limit: int, long_types: dict[int, str]) -> bytes:
    if length <= short_limit:
        return bytes([short_type | length])
    for first_byte, length_format in long_types.items():
        if length < 1 << 8 * struct.calcsize(length_format):
            return bytes([first_byte]) + struct.pack(length_format, length)
    raise LuaLibraryError("value is too long")


def _msgpack_pack(lua_module: Any, value: Any, level: int = 0) -> bytes:
    if isinstance(value, bool):
        return b"\xc3" if value else b"\xc2"
    if isinstance(value, bytes):
        return _msgpack_header(len(value), 0xA0, 31, _MSGPACK_STRINGS) + value
    if isinstance(value, (int, float)):
        return _msgpack_number(value)
    if lua_module.lua_type(value) != "table" or level == _MSGPACK_MAX_NESTING:
        return b"\xc0"
    items = list(value.items())
    indexes = {key for key, _ in items if isinstance(key, int) and not isinstance(key, bool) and key > 0}
    if len(indexes) == len(items) and max(indexes, default=0) == len(items):
        array = [_msgpack_pack(lua_module, value[index], level + 1) for index in range(1, len(items) + 1)]
        return _msgpack_header(len(items), 0x90, 15, _MSGPACK_ARRAYS) + b"".join(array)
    packed = [_msgpack_pack(lua_module, part, level + 1) for item in items for part in item]
    return _msgpack_header(len(items), 0x80, 15, _MSGPACK_MAPS) + b"".join(packed)


class _MsgpackReader:
    def __init__(self, lua_runtime: Any, data: bytes, position: int) -> None:
        self._lua_runtime = lua_runtime
        self._data = data
        self.position = position

    def at_end(self) -> bool:
        return self.position >= len(self._data)

    def _take(self, size: int) -> bytes:
        if self.position + size > len(self._data):
            raise LuaLibraryError("Missing bytes in input.")
        self.position += size
        return self._data[self.position - size : self.position]

    def _unpack(self, data_format: str) -> Any:
        return struct.unpack(data_format, self._take(struct.calcsize(data_format)))[0]

    def _array(self, length: int) -> Any:
        return self._lua_runtime.table_from([self.read() for _ in range(length)])

    def _map(self, length: int) -> Any:
        table = self._lua_runtime.table()
        for _ in range(length):
            key, value = self.read(), self.read()
            if key is None or (isinstance(key, float) and math.isnan(key)):
                raise LuaLibraryError("Bad data format in input.")
            table[key] = value
        return table

    def read(self) -> Any:
        first = self._take(1)[0]
        if first <= 0x7F:
            return first
        if first >= 0xE0:
            return first - 256
        if first <= 0x8F:
            return self._map(first & 0x0F)
        if first <= 0x9F:
            return self._array(first & 0x0F)
        if first <= 0xBF:
            return self._take(first & 0x1F)
        if first in (0xC0, 0xC2, 0xC3):
            return {0xC0: None, 0xC2: False, 0xC3: True}[first]
        if first in _MSGPACK_NUMBERS:
            number = self._unpack(_MSGPACK_NUMBERS[first])
            return _to_lua_number(number) if isinstance(number, int) else number
        if first in _MSGPACK_STRINGS:
            return self._take(self._unpack(_MSGPACK_STRINGS[first]))
        if first in _MSGPACK_ARRAYS:
            return self._array(self._unpack(_MSGPACK_ARRAYS[first]))
        if first in _MSGPACK_MAPS:
            return self._map(self._unpack(_MSGPACK_MAPS[first]))
        raise LuaLibraryError("Bad data format in input.")


def _msgpack_library(lua_module: Any, lua_runtime: Any) -> dict[str, Callable[..., Any]]:
    def pack(*args: Any) -> bytes:
        if not args:
            raise _bad_argument(0, "pack", "MessagePack pack needs input.")
        return b"".join(_msgpack_pack(lua_module, arg) for arg in args)

    def read(data: bytes, limit: int, offset: int) -> tuple[list[Any], int]:
        """Up to `limit` values (0 for all), and the offset of the next one, or -1 after the last."""
        if limit < 0 or offset < 0:
            raise LuaLibraryError(f"Invalid request to unpack with offset of {offset} and limit of {limit}.")
        if offset > len(data):
            raise LuaLibraryError(f"Start offset {offset} greater than input length {len(data)}.")
        reader = _MsgpackReader(lua_runtime, data, offset)
        values: list[Any] = []
        while not reader.at_end() and (limit == 0 or len(values) < limit):
            values.append(reader.read())
        return values, -1 if reader.at_end() else reader.position

    def unpack(*args: Any) -> tuple[Any, ...]:
        return tuple(read(_Arguments(lua_module, "unpack", args).string(1), 0, 0)[0])

    def unpack_one(*args: Any) -> tuple[Any, ...]:
        arguments = _Arguments(lua_module, "unpack_one", args)
        values, position = read(arguments.string(1), 1, arguments.integer(2, 0))
        return (position, *values)

    def unpack_limit(*args: Any) -> tuple[Any, ...]:
        arguments = _Arguments(lua_module, "unpack_limit", args)
        limit = _truncate(arguments.number(2))
        values, position = read(arguments.string(1), limit, arguments.integer(3, 0))
        return (position, *values)

    return {"pack": pack, "unpack": unpack, "unpack_one": unpack_one, "unpack_limit": unpack_limit}


# struct

_STRUCT_SIZES = {"b": 1, "h": 2, "l": 8, "t": 8, "f": 4, "d": 8, "x": 1}
_STRUCT_MAX_INTEGER_SIZE = 32
_STRUCT_MAX_ALIGNMENT = 8


class _StructFormat:
    """Walks over a format string, keeping the byte order and alignment its control characters set."""

    def __init__(self, function: str, text: bytes) -> None:
        self._function = function
        self._text = text.decode("latin-1")
        self._position = 0
        self.little_endian = sys.byteorder == "little"
        self._alignment = 1

    def _number(self, default: int) -> int:
        start = self._position
        while self._text[self._position : self._position + 1] in tuple("0123456789"):
            self._position += 1
        return int(self._text[start : self._position]) if self._position > start else default

    def _size(self, option: str) -> int:
        if option == "c":
            return self._number(1)
        if option in "iI":
            size = self._number(4)
            if size > _STRUCT_MAX_INTEGER_SIZE:
                raise LuaLibraryError(f"integral size {size} is larger than limit of {_STRUCT_MAX_INTEGER_SIZE}")
            return size
        # These come in both cases, signed and unsigned, but for T, f, d and x
        return _STRUCT_SIZES[option.lower()] if option in "bBhHlLTfdx" else 0

    def _control(self, option: str) -> None:
        if option == " ":
            return
        if option in "<>":
            self.little_endian = option == "<"
        elif option == "!":
            alignment = self._number(_STRUCT_MAX_ALIGNMENT)
            if alignment == 0 or alignment & (alignment - 1):
                raise LuaLibraryError(f"alignment {alignment} is not a power of 2")
            self._alignment = alignment
        else:
            raise _bad_argument(1, self._function, f"invalid format option '{option}'")

    def options(self) -> Iterator[tuple[str, int]]:
        """The options that stand for data, each with its size."""
        while self._position < len(self._text):
            option = self._text[self._position]
            self._position += 1
            size = self._size(option)
            if option in "bBhHlLTfdxcsiI":
                yield option, size
            elif self._function != "size" or not option.isalnum():
                self._control(option)

    def padding(self, position: int, option: str, size: int) -> int:
        if size == 0 or option == "c":
            return 0
        return -position % min(size, self._alignment)


def _struct_library(lua_module: Any) -> dict[str, Callable[..., Any]]:
    def pack(*args: Any) -> bytes:
        arguments = _Arguments(lua_module, "pack", args)
        struct_format = _StructFormat("pack", arguments.string(1))
        out = bytearray()
        position = 1
        for option, size in struct_format.options():
            out += bytes(struct_format.padding(len(out), option, size))
            if option == "x":
                out += b"\0"
                continue
            position += 1
            if option in "cs":
                data = arguments.string(position, missing="nil")
                if len(data) < size:
                    raise _bad_argument(position + 1, "pack", "string too short")
                out += data[:size] if size else data
                if option == "s":
                    out += b"\0"
                continue
            number = arguments.number(position, missing="nil")
            order = "<" if struct_format.little_endian else ">"
            if option in "fd":
                try:
                    out += struct.pack(order + option, number)
                except OverflowError:  # too large for a float: C converts it to infinity
                    out += struct.pack(order + option, math.copysign(math.inf, number))
            else:
                bits = _truncate(number) & 0xFFFFFFFFFFFFFFFF
                data = bits.to_bytes(max(size, 8), "little")[:size]
                out += data if struct_format.little_endian else data[::-1]
        return bytes(out)

    def unpack(*args: Any) -> tuple[Any, ...]:
        arguments = _Arguments(lua_module, "unpack", args)
        struct_format = _StructFormat("unpack", arguments.string(1))
        data = arguments.string(2)
        position = arguments.integer(3, 1) - 1
        if position < 0:
            raise _bad_argument(3, "unpack", "offset must be 1 or greater")
        values: list[Any] = []
        for option, size in struct_format.options():
            position += struct_format.padding(position, option, size)
            if option == "c" and size == 0:
                # The value before gives the length, and is replaced by the string
                length = _to_number(values[-1]) if values else None
                if length is None:
                    raise LuaLibraryError("format 'c0' needs a previous size")
                values.pop()
                size = _truncate(length)
            if size < 0 or position + size > len(data):
                raise _bad_argument(2, "unpack", "data string too short")
            chunk = data[position : position + size]
            if option == "c":
                values.append(chunk)
            elif option == "s":
                end = data.find(b"\0", position)
                if end < 0:
                    raise LuaLibraryError("unfinished string in data")
                values.append(data[position:end])
                size = end - position + 1
            elif option in "fd":
                values.append(struct.unpack(("<" if struct_format.little_endian else ">") + option, chunk)[0])
            elif option != "x":
                low_bytes = chunk[:8] if struct_format.little_endian else chunk[-8:]
                order = "little" if struct_format.little_endian else "big"
                number = int.from_bytes(low_bytes, order, signed=option.islower())  # type: ignore[arg-type]
                values.append(_to_lua_number(number))
            position += size
        return (*values, position + 1)

    def size(*args: Any) -> int:
        struct_format = _StructFormat("size", _Arguments(lua_module, "size", args).string(1))
        position = 0
        for option, option_size in struct_format.options():
            if option == "s" or (option == "c" and option_size == 0):
                name = "s" if option == "s" else "c0"
                raise _bad_argument(1, "size", f"option '{name}' has no fixed size")
            position += struct_format.padding(position, option, option_size) + option_size
        return position

    return {"pack": pack, "unpack": unpack, "size": size}


def lua_libraries(
    lua_module: Any, lua_runtime: Any, wrap: Callable[[Callable[..., Any]], Callable[..., Any]]
) -> dict[bytes, Any]:
    """The tables to set as the globals `bit`, `cmsgpack` and `struct`, with `wrap` applied to every function."""
    libraries = {
        b"bit": _bit_library(lua_module),
        b"cmsgpack": _msgpack_library(lua_module, lua_runtime),
        b"struct": _struct_library(lua_module),
    }
    tables = {
        name: lua_runtime.table_from({key.encode(): wrap(function) for key, function in functions.items()})
        for name, functions in libraries.items()
    }
    tables[b"cmsgpack"][b"_NAME"] = b"cmsgpack"
    tables[b"cmsgpack"][b"_VERSION"] = b"lua-cmsgpack 0.4.0"
    return tables
