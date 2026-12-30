from __future__ import annotations

import functools
import operator
import re
import sys
from collections.abc import Sequence
from typing import Callable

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


_BITOPS: dict[bytes, Callable[[int, int], int]] = {b"and": operator.and_, b"or": operator.or_, b"xor": operator.xor}
_FLIP_BYTES = bytes(range(255, -1, -1))

if sys.version_info >= (3, 10):

    def _count_set_bits(value: bytes) -> int:
        return int.from_bytes(value, "little").bit_count()

else:

    def _count_set_bits(value: bytes) -> int:
        return bin(int.from_bytes(value, "little")).count("1")


def _bytes_as_bin_string(value: bytes) -> str:
    return f"{int.from_bytes(value, 'big'):0{8 * len(value)}b}" if value else ""


class BitmapCommandsMixin(CommandsMixinBase):
    @command((Key(bytes), Int), (bytes,), flags=msgs.FLAG_DO_NOT_CREATE)
    def bitpos(self, key: CommandItem, bit: int, *args: bytes) -> int:
        if bit != 0 and bit != 1:
            raise SimpleError(msgs.BIT_ARG_MUST_BE_ZERO_OR_ONE)
        if len(args) > 3:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if len(args) == 3 and not self.features.has_bitmap_range_unit:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        bit_mode = False
        if len(args) == 3:
            bit_mode = casematch(args[2], b"bit")
            if not bit_mode and not casematch(args[2], b"byte"):
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        if key.value is None:
            if self.features.validates_bitmap_range_of_missing_key:
                for arg in args[:2]:
                    Int.decode(arg)
            return -1 if bit == 1 else 0  # The first clear bit is at 0, the first set bit is not found (-1).

        start = 0 if len(args) == 0 else Int.decode(args[0])
        value_bytes: bytes = key.value
        source_value: str = _bytes_as_bin_string(value_bytes) if bit_mode else value_bytes.decode("latin-1")
        end = len(source_value) if len(args) <= 1 else Int.decode(args[1])
        length = len(source_value)
        start, end = fix_range(start, end, length)
        if start == end == -1:
            return -1
        source_value = source_value[start:end] if bit_mode else _bytes_as_bin_string(value_bytes[start:end])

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
            return _count_set_bits(key.value)

        if not 2 <= len(args) <= 3:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if key.value is None and not self.features.validates_bitmap_range_of_missing_key:
            return 0
        # The BYTE/BIT unit only exists from 7.0; older servers reject the extra argument before looking at the range,
        # so this check comes first.
        if len(args) == 3 and not self.features.has_bitmap_range_unit:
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
            value = _bytes_as_bin_string(key.value)
            start, end = fix_range_string(start, end, len(value))
            res: int = value.count("1", start, end)
            return res
        start, end = fix_range_string(start, end, len(key.value))
        return _count_set_bits(key.value[start:end])

    @staticmethod
    def _load_bits(key: CommandItem, offset: int, size: int) -> int:
        """The `size` bits from `offset` on, as an unsigned number. Bits past the end of the value are 0."""
        end = offset + size
        first_byte, end_byte = offset // 8, (end + 7) // 8
        chunk = key.get(b"")[first_byte:end_byte].ljust(end_byte - first_byte, b"\x00")
        return (int.from_bytes(chunk, "big") >> (8 * end_byte - end)) & ((1 << size) - 1)

    def _store_bits(self, key: CommandItem, offset: int, size: int, bits: int) -> None:
        """Overwrite the `size` bits from `offset` on, extending the value with zero bytes to hold them."""
        end = offset + size
        # Dragonfly's 256MB cap on a value bounds the bit offset with it.
        if self.server_type == "dragonfly" and end > 8 * DRAGONFLY_MAX_STRING_SIZE:
            raise SimpleError(msgs.INVALID_BIT_OFFSET_MSG)
        first_byte, end_byte = offset // 8, (end + 7) // 8
        value = key.get(b"")
        changed = len(value) < end_byte or self._load_bits(key, offset, size) != bits
        # Dragonfly dirties the key for any SETBIT, so a no-op still invalidates a WATCH, whereas redis only does so
        # when the stored value actually changes.
        if not changed and self.server_type != "dragonfly":
            return
        updated = bytearray(value.ljust(end_byte, b"\x00"))
        shift = 8 * end_byte - end
        chunk = int.from_bytes(updated[first_byte:end_byte], "big")
        chunk = chunk & ~(((1 << size) - 1) << shift) | bits << shift
        updated[first_byte:end_byte] = chunk.to_bytes(end_byte - first_byte, "big")
        key.update(bytes(updated))

    @command(fixed=(Key(bytes), BitOffset))
    def getbit(self, key: CommandItem, offset: int) -> int:
        return self._load_bits(key, offset, 1)

    @command(name="setbit", fixed=(Key(bytes), BitOffset, BitValue))
    def setbit(self, key: CommandItem, offset: int, value: int) -> int:
        old_value = self._load_bits(key, offset, 1)
        self._store_bits(key, offset, 1, value)
        return old_value

    @staticmethod
    def _bitop(op: Callable[[int, int], int], *keys: CommandItem) -> bytes:
        # Missing keys count as empty strings and shorter strings are padded with zero bytes up to the longest one.
        values = [key.value or b"" for key in keys]
        size = max(len(value) for value in values)
        return functools.reduce(op, (int.from_bytes(value, "little") for value in values)).to_bytes(size, "little")

    @command((bytes, Key()), (Key(bytes),))
    def bitop(self, op_name: bytes, dst: CommandItem, *keys: CommandItem) -> int:
        if len(keys) == 0:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("bitop"))
        if op_name.lower() in _BITOPS:
            res = self._bitop(_BITOPS[op_name.lower()], *keys)
        elif casematch(op_name, b"not"):
            if len(keys) != 1:
                raise SimpleError(msgs.BITOP_NOT_ONE_KEY_ONLY)
            res = (keys[0].value or b"").translate(_FLIP_BYTES)
        else:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("bitop"))
        # An empty result deletes the destination key instead of storing an empty string.
        dst.value = res or None
        return len(res)

    def _bitfield_get(self, key: CommandItem, encoding: BitfieldEncoding, offset: int) -> int:
        bits = self._load_bits(key, offset, encoding.size)
        is_negative = encoding.signed and bits >> (encoding.size - 1)
        return bits - (1 << encoding.size) if is_negative else bits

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

        self._store_bits(key, offset, encoding.size, new_value & ((1 << encoding.size) - 1))
        return new_value if value is None else ans

    @command(name="bitfield", fixed=(Key(bytes),), repeat=(bytes,))
    def bitfield(self, key: CommandItem, *args: bytes) -> list[int | None]:
        return self._bitfield(key, args)

    @command(name="BITFIELD_RO", fixed=(Key(bytes),), repeat=(bytes,))
    def bitfield_ro(self, key: CommandItem, *args: bytes) -> list[int | None]:
        return self._bitfield(key, args, read_only=True)

    def _bitfield(self, key: CommandItem, args: Sequence[bytes], read_only: bool = False) -> list[int | None]:
        # Like redis, parse all the operations before running any, so that a malformed one leaves the value untouched.
        operations: list[Callable[[], int | None]] = []
        overflow = b"WRAP"
        i = 0
        while i < len(args):
            subcommand, following = args[i].lower(), len(args) - i - 1
            if subcommand == b"overflow" and following >= 1:
                overflow = args[i + 1].upper()
                if overflow not in (b"WRAP", b"SAT", b"FAIL"):
                    raise SimpleError(msgs.INVALID_OVERFLOW_TYPE)
                i += 2
                continue
            if not (subcommand == b"get" and following >= 2 or subcommand in (b"set", b"incrby") and following >= 3):
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
            if read_only and subcommand != b"get":
                raise SimpleError(_BITFIELD_RO_MSG)
            encoding = BitfieldEncoding(args[i + 1])
            offset = BitOffset.decode_offset(args[i + 2], encoding.size)
            if subcommand == b"get":
                operations.append(functools.partial(self._bitfield_get, key, encoding, offset))
                i += 3
                continue
            amount = {"value" if subcommand == b"set" else "incr": Int.decode(args[i + 3])}
            operations.append(functools.partial(self._bitfield_set, key, encoding, offset, overflow, **amount))
            i += 4
        return [operation() for operation in operations]
