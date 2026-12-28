from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Callable

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Int
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._helpers import (
    DRAGONFLY_MAX_STRING_SIZE,
    MAX_STRING_SIZE,
    SimpleError,
    casematch,
    fix_range,
    fix_range_string,
)
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase

_BITFIELD_RO_MSG = "ERR BITFIELD_RO only supports the GET subcommand"


class BitfieldEncoding:
    signed: bool
    size: int

    def __init__(self, encoding: bytes) -> None:
        match = re.match(rb"^([ui])(\d+)$", encoding)
        if match is None:
            raise SimpleError(msgs.INVALID_BITFIELD_TYPE)

        self.signed = match[1] == b"i"
        self.size = int(match[2])

        if self.size < 1 or self.size > (64 if self.signed else 63):
            raise SimpleError(msgs.INVALID_BITFIELD_TYPE)


class BitOffset(Int):
    """Argument converter for unsigned bit positions"""

    DECODE_ERROR = msgs.INVALID_BIT_OFFSET_MSG
    MIN_VALUE = 0
    MAX_VALUE = 8 * MAX_STRING_SIZE - 1  # Redis imposes 512MB limit on keys

    @classmethod
    def decode_offset(cls, value: bytes, size: int) -> int:
        if value[:1] == b"#":
            result = super().decode(value[1:]) * size
        else:
            result = super().decode(value)
        if result > cls.MAX_VALUE:
            raise SimpleError(msgs.INVALID_BIT_OFFSET_MSG)
        return result


class BitValue(Int):
    DECODE_ERROR = msgs.INVALID_BIT_VALUE_MSG
    MIN_VALUE = 0
    MAX_VALUE = 1


class BitmapCommandsMixin(CommandsMixinBase):
    @staticmethod
    def _bytes_as_bin_string(value: bytes) -> str:
        return "".join([bin(i).lstrip("0b").rjust(8, "0") for i in value])

    @command((Key(bytes), Int), (bytes,), flags=msgs.FLAG_DO_NOT_CREATE)
    def bitpos(self, key: CommandItem, bit: int, *args: bytes) -> int:
        if bit != 0 and bit != 1:
            raise SimpleError(msgs.BIT_ARG_MUST_BE_ZERO_OR_ONE)
        if len(args) > 3:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if len(args) == 3 and self.version < (7,) and self._server.server_type != "dragonfly":
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        bit_mode = False
        if len(args) == 3 and (self.version >= (7,) or self._server.server_type == "dragonfly"):
            bit_mode = casematch(args[2], b"bit")
            if not bit_mode and not casematch(args[2], b"byte"):
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        if key.value is None:
            if self.version >= (7, 4):  # Since 7.4 the range arguments are validated even when the key is missing
                for arg in args[:2]:
                    Int.decode(arg)
            return -1 if bit == 1 else 0  # The first clear bit is at 0, the first set bit is not found (-1).

        start = 0 if len(args) == 0 else Int.decode(args[0])
        value_bytes: bytes = key.value
        source_value: str = self._bytes_as_bin_string(value_bytes) if bit_mode else value_bytes.decode("latin-1")
        end = len(source_value) if len(args) <= 1 else Int.decode(args[1])
        length = len(source_value)
        start, end = fix_range(start, end, length)
        if start == end == -1:
            return -1
        source_value = source_value[start:end] if bit_mode else self._bytes_as_bin_string(value_bytes[start:end])

        result = source_value.find(str(bit))
        if result != -1:
            result += start if bit_mode else (start * 8)
        elif bit == 0 and len(args) <= 1:
            # Redis treats the value as padded with zero bytes to an infinity if the user is looking for the first clear
            # bit and no end is set.
            result = len(key.value) * 8
        return result

    @command(name="BITCOUNT", fixed=(Key(bytes),), repeat=(bytes,), flags=msgs.FLAG_DO_NOT_CREATE)
    def bitcount(self, key: CommandItem, *args: bytes) -> int:
        # Redis checks the argument count before decoding integers. That's why we can't declare them as Int.
        if len(args) == 0:
            if key.value is None:
                return 0
            return bin(int.from_bytes(key.value, "little")).count("1")

        if not 2 <= len(args) <= 3:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if key.value is None and self.version < (7, 4):
            # Before 7.4 a missing key returned 0 without validating the range arguments
            return 0
        # The BYTE/BIT unit only exists from 7.0; older servers reject the extra argument before looking at the range,
        # so this check comes first.
        if len(args) == 3 and self.version < (7,) and self._server.server_type != "dragonfly":
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        start = Int.decode(args[0])
        end = Int.decode(args[1])
        bit_mode = False
        if len(args) == 3:
            bit_mode = casematch(args[2], b"bit")
            if not bit_mode and not casematch(args[2], b"byte"):
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        if key.value is None:
            return 0
        if bit_mode:
            value = self._bytes_as_bin_string(key.value if key.value else b"")
            start, end = fix_range_string(start, end, len(value))
            res: int = value.count("1", start, end)
            return res
        start, end = fix_range_string(start, end, len(key.value))
        value = key.value[start:end]

        return bin(int.from_bytes(value, "little")).count("1")

    @command(fixed=(Key(bytes), BitOffset))
    def getbit(self, key: CommandItem, offset: int) -> int:
        value = key.get(b"")
        byte = offset // 8
        remaining = offset % 8
        actual_bitoffset = 7 - remaining
        try:
            actual_val = value[byte]
        except IndexError:
            return 0
        return 1 if (1 << actual_bitoffset) & actual_val else 0

    @command(name="setbit", fixed=(Key(bytes), BitOffset, BitValue))
    def setbit(self, key: CommandItem, offset: int, value: int) -> int:
        # Dragonfly's 256MB cap on a value bounds the bit offset with it.
        if self.server_type == "dragonfly" and offset >= 8 * DRAGONFLY_MAX_STRING_SIZE:
            raise SimpleError(msgs.INVALID_BIT_OFFSET_MSG)
        val = key.value if key.value is not None else b"\x00"
        byte = offset // 8
        remaining = offset % 8
        actual_bitoffset = 7 - remaining
        if len(val) - 1 < byte:
            # We need to expand val so that we can set the appropriate bit.
            needed = byte - (len(val) - 1)
            val += b"\x00" * needed
        old_byte = val[byte]
        if value == 1:
            new_byte = old_byte | (1 << actual_bitoffset)
        else:
            new_byte = old_byte & ~(1 << actual_bitoffset)
        old_value = value if old_byte == new_byte else 1 - value
        reconstructed = bytearray(val)
        reconstructed[byte] = new_byte
        # Dragonfly dirties the key for any SETBIT, so a no-op still invalidates a WATCH, whereas redis only does so
        # when the stored value actually changes.
        if (
            bytes(reconstructed) != key.value
            or (self.version == (6,) and old_byte != new_byte)
            or self._server.server_type == "dragonfly"
        ):
            key.update(bytes(reconstructed))
        return old_value

    @staticmethod
    def _bitop(op: Callable[[Any, Any], Any], *keys: CommandItem) -> Any:
        # Missing keys count as empty strings and shorter strings are padded with zero bytes up to the longest one.
        values = [key.value if key.value is not None else b"" for key in keys]
        size = max(len(value) for value in values)
        ans = values[0].ljust(size, b"\x00")
        for value in values[1:]:
            ans = bytes(op(a, b) for a, b in zip(ans, value.ljust(size, b"\x00")))
        return ans

    @command((bytes, Key()), (Key(bytes),))
    def bitop(self, op_name: bytes, dst: CommandItem, *keys: CommandItem) -> int:
        if len(keys) == 0:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("bitop"))
        if casematch(op_name, b"and"):
            res = self._bitop(lambda a, b: a & b, *keys)
        elif casematch(op_name, b"or"):
            res = self._bitop(lambda a, b: a | b, *keys)
        elif casematch(op_name, b"xor"):
            res = self._bitop(lambda a, b: a ^ b, *keys)
        elif casematch(op_name, b"not"):
            if len(keys) != 1:
                raise SimpleError(msgs.BITOP_NOT_ONE_KEY_ONLY)
            val = keys[0].value or b""
            res = bytes([((1 << 8) - 1 - val[i]) for i in range(len(val))])
        else:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("bitop"))
        # An empty result deletes the destination key instead of storing an empty string.
        dst.value = res or None
        return len(res)

    def _bitfield_get(self, key: CommandItem, encoding: BitfieldEncoding, offset: int) -> int:
        ans = 0
        for i in range(encoding.size):
            ans <<= 1
            if self.getbit(key, offset + i):
                ans += -1 if encoding.signed and i == 0 else 1
        return ans

    def _bitfield_set(
        self,
        key: CommandItem,
        encoding: BitfieldEncoding,
        offset: int,
        overflow: bytes,
        value: int | None = None,
        incr: int = 0,
    ) -> int | None:
        if encoding.signed:
            min_value = -(1 << (encoding.size - 1))
            max_value = (1 << (encoding.size - 1)) - 1
        else:
            min_value = 0
            max_value = (1 << encoding.size) - 1

        ans = self._bitfield_get(key, encoding, offset)
        new_value = ans if value is None else value
        if not encoding.signed:
            new_value &= (1 << 64) - 1  # force cast to uint64_t

        if overflow == b"FAIL" and not (min_value <= new_value + incr <= max_value):
            return None  # yes, failing in this context is not writing the value
        elif overflow == b"SAT":
            if new_value + incr > max_value:
                new_value, incr = max_value, 0
            # REDIS only checks for unsigned underflow on negative incr:
            if (encoding.signed or incr < 0) and new_value + incr < min_value:
                new_value, incr = min_value, 0

        new_value += incr
        new_value &= (1 << encoding.size) - 1
        # normalize signed number by changing the sign associated to higher bit:
        if encoding.signed and new_value > max_value:
            new_value -= 1 << encoding.size

        for i in range(encoding.size):
            bit = (new_value >> (encoding.size - i - 1)) & 1
            self.setbit(key, offset + i, bit)
        return new_value if value is None else ans

    @command(name="bitfield", fixed=(Key(bytes),), repeat=(bytes,))
    def bitfield(self, key: CommandItem, *args: bytes) -> list[int | None]:
        return self._bitfield(key, args)

    @command(name="BITFIELD_RO", fixed=(Key(bytes),), repeat=(bytes,))
    def bitfield_ro(self, key: CommandItem, *args: bytes) -> list[int | None]:
        return self._bitfield(key, args, read_only=True)

    def _bitfield(self, key: CommandItem, args: Sequence[bytes], read_only: bool = False) -> list[int | None]:
        overflow = b"WRAP"
        results: list[int | None] = []
        i = 0
        while i < len(args):
            if casematch(args[i], b"overflow") and i + 1 < len(args):
                overflow = args[i + 1].upper()
                if overflow not in (b"WRAP", b"SAT", b"FAIL"):
                    raise SimpleError(msgs.INVALID_OVERFLOW_TYPE)
                i += 2
            elif casematch(args[i], b"get") and i + 2 < len(args):
                encoding = BitfieldEncoding(args[i + 1])
                offset = BitOffset.decode_offset(args[i + 2], encoding.size)
                results.append(self._bitfield_get(key, encoding, offset))
                i += 3
            elif read_only and (casematch(args[i], b"set") or casematch(args[i], b"incrby")) and i + 3 < len(args):
                raise SimpleError(_BITFIELD_RO_MSG)
            elif casematch(args[i], b"set") and i + 3 < len(args):
                encoding = BitfieldEncoding(args[i + 1])
                old_value = self._bitfield_set(
                    key=key,
                    encoding=encoding,
                    offset=BitOffset.decode_offset(args[i + 2], encoding.size),
                    value=Int.decode(args[i + 3]),
                    overflow=overflow,
                )
                results.append(old_value)
                i += 4
            elif casematch(args[i], b"incrby") and i + 3 < len(args):
                encoding = BitfieldEncoding(args[i + 1])
                old_value = self._bitfield_set(
                    key=key,
                    encoding=encoding,
                    offset=BitOffset.decode_offset(args[i + 2], encoding.size),
                    incr=Int.decode(args[i + 3]),
                    overflow=overflow,
                )
                results.append(old_value)
                i += 4
            else:
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        return results
