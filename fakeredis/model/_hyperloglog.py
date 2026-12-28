from __future__ import annotations

from collections.abc import Iterable, Iterator

from ._base_type import BaseModel

_REGISTERS_BITS = 14
_REGISTERS = 1 << _REGISTERS_BITS
_HASH_SEED = 0xADC83B19
_MASK_64 = 0xFFFFFFFFFFFFFFFF
# Redis switches to the dense encoding past `hll-sparse-max-bytes` (this is its default), or for a register over 32
_SPARSE_MAX_BYTES = 3000
_SPARSE_MAX_VALUE = 32
_DENSE, _SPARSE = 0, 1


def _murmur_hash_64a(data: bytes, seed: int) -> int:
    m, r = 0xC6A4A7935BD1E995, 47
    h = seed ^ (len(data) * m & _MASK_64)
    whole = len(data) & ~7
    for i in range(0, whole, 8):
        k = int.from_bytes(data[i : i + 8], "little") * m & _MASK_64
        k = (k ^ (k >> r)) * m & _MASK_64
        h = (h ^ k) * m & _MASK_64
    if len(data) > whole:
        h = (h ^ int.from_bytes(data[whole:], "little")) * m & _MASK_64
    h = (h ^ (h >> r)) * m & _MASK_64
    return h ^ (h >> r)


class HyperLogLog(BaseModel):
    """A HyperLogLog, kept as the set of every element added to it.

    Redis keeps an approximate sketch in a string, so `TYPE` reports `string`; keeping the elements makes counts exact.
    """

    _model_type = b"string"

    def __init__(self, elements: Iterable[bytes] = ()) -> None:
        self._elements: set[bytes] = set(elements)

    def add(self, elements: Iterable[bytes]) -> bool:
        """Add `elements`, returning whether that changed the HyperLogLog."""
        old_len = len(self._elements)
        self._elements.update(elements)
        return len(self._elements) != old_len

    def __bool__(self) -> bool:
        # An empty HyperLogLog is still a key, unlike an empty set
        return True

    def __len__(self) -> int:
        return len(self._elements)

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._elements)

    def as_string(self) -> bytes:
        """The string Redis keeps for these elements, which the string commands work on."""
        registers = self._registers()
        body = _encode_sparse(registers)
        encoding = _SPARSE
        if body is None:
            body, encoding = _encode_dense(registers), _DENSE
        # The magic, the encoding, 3 unused bytes, and the cached count: its highest bit says that it is not up to date
        return b"HYLL" + bytes((encoding, 0, 0, 0)) + b"\x00" * 7 + b"\x80" + body

    def _registers(self) -> dict[int, int]:
        """The registers that are not 0: each holds the longest run of zeros among the hashes that select it."""
        registers: dict[int, int] = {}
        for element in self._elements:
            element_hash = _murmur_hash_64a(element, _HASH_SEED)
            index = element_hash & (_REGISTERS - 1)
            rest = (element_hash >> _REGISTERS_BITS) | (1 << (64 - _REGISTERS_BITS))
            count = (rest & -rest).bit_length()
            registers[index] = max(count, registers.get(index, 0))
        return registers


def _encode_sparse(registers: dict[int, int]) -> bytes | None:
    """Run-length encode the registers, or return None if Redis would not."""
    if any(value > _SPARSE_MAX_VALUE for value in registers.values()):
        return None
    res = bytearray()

    def add_zeros(count: int) -> None:
        if count > 64:
            res.extend((0x40 | ((count - 1) >> 8), (count - 1) & 0xFF))
        elif count > 0:
            res.append(count - 1)

    position = 0  # the first register that is not encoded yet
    indexes = sorted(registers)
    i = 0
    while i < len(indexes):
        index, value = indexes[i], registers[indexes[i]]
        add_zeros(index - position)
        run = 1
        while run < 4 and i + run < len(indexes) and indexes[i + run] == index + run:
            if registers[index + run] != value:
                break
            run += 1
        res.append(0x80 | (value - 1) << 2 | (run - 1))
        position = index + run
        i += run
    add_zeros(_REGISTERS - position)
    return bytes(res) if len(res) <= _SPARSE_MAX_BYTES else None


def _encode_dense(registers: dict[int, int]) -> bytes:
    """Pack the registers, 6 bits each, from the lowest bit up."""
    res = bytearray()
    for start in range(0, _REGISTERS, 4):  # 4 registers are 3 bytes
        packed = sum(registers.get(start + i, 0) << (6 * i) for i in range(4))
        res += packed.to_bytes(3, "little")
    return bytes(res)
