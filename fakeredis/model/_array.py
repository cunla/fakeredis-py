from __future__ import annotations

import functools
import operator
import re
from collections import Counter
from decimal import Context, Decimal
from typing import Callable

from fakeredis._helpers import compile_pattern
from fakeredis.model._base_type import BaseModel

# Redis keeps 2**64 - 1 as a marker, so the largest index is one less
MAX_ARRAY_INDEX = 2**64 - 2

_BITWISE_OPERATIONS: dict[str, Callable[[int, int], int]] = {
    "and": operator.and_,
    "or": operator.or_,
    "xor": operator.xor,
}
_DECIMAL_NUMBER = re.compile(rb"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)(e[+-]?[0-9]+)?|[+-]?inf(inity)?", re.IGNORECASE)
_HEX_INTEGER = re.compile(rb"[+-]?0x[0-9a-f]+", re.IGNORECASE)
# The precision of a long double, with inf - inf giving nan rather than an exception
_LONG_DOUBLE = Context(prec=34, traps=[])


def _parse_number(value: bytes) -> Decimal | None:
    """The number `value` spells out, or None. Redis reads a C `long double`, which is more precise than a float."""
    if _HEX_INTEGER.fullmatch(value):
        return Decimal(int(value, 16))
    if not _DECIMAL_NUMBER.fullmatch(value):
        return None
    number = Decimal(value.decode())
    if number.is_finite() and number and number.adjusted() > 4932:  # Overflows a long double
        return None
    return number


def _format_number(number: Decimal) -> bytes:
    """What C's `%.17Lg` prints."""
    if number.is_nan():
        return b"nan"
    if number.is_infinite():
        return b"-inf" if number < 0 else b"inf"
    if not number:
        return b"-0" if number.is_signed() else b"0"
    number = Context(prec=17).plus(number)
    exponent = number.adjusted()
    if -4 <= exponent < 17:
        text = f"{number:f}"
        return (text.rstrip("0").rstrip(".") if "." in text else text).encode()
    mantissa = f"{number.scaleb(-exponent):f}"
    return f"{mantissa.rstrip('0').rstrip('.') if '.' in mantissa else mantissa}e{exponent:+03d}".encode()


def compile_regex(pattern: bytes, nocase: bool) -> re.Pattern[bytes]:
    """Compile an ARGREP regular expression, where a dot matches a newline too."""
    return re.compile(pattern, re.DOTALL | (re.IGNORECASE if nocase else 0))


def _compile_predicate(kind: str, pattern: bytes, nocase: bool) -> Callable[[bytes], bool]:
    """The test an ARGREP predicate stands for. Ignoring case is about ASCII letters only, as `bytes` methods do it."""
    if kind == "re":
        regex = compile_regex(pattern, nocase)
        return lambda value: regex.search(value) is not None
    if nocase:
        case_sensitive = _compile_predicate(kind, pattern.lower(), False)
        return lambda value: case_sensitive(value.lower())
    if kind == "exact":
        return lambda value: value == pattern
    if kind == "match":
        return lambda value: pattern in value
    glob = compile_pattern(pattern)
    return lambda value: glob.match(value) is not None


class Array(BaseModel):
    _model_type = b"array"

    def __init__(self) -> None:
        self._data: dict[int, bytes] = {}
        self._cursor: int = 0

    def __len__(self) -> int:
        return len(self._data)

    def length(self) -> int:
        """ARLEN: max_index + 1, or 0 if empty."""
        if not self._data:
            return 0
        return max(self._data) + 1

    def count(self) -> int:
        """ARCOUNT: number of non-empty (set) elements."""
        return len(self._data)

    def slice_sizes(self, slice_size: int) -> list[int]:
        """How many elements there are in each slice of `slice_size` indexes that has any."""
        return list(Counter(index // slice_size for index in self._data).values())

    def get(self, index: int) -> bytes | None:
        return self._data.get(index)

    def set(self, index: int, value: bytes) -> bool:
        """Set value at index. Returns True if slot was previously empty."""
        is_new = index not in self._data
        self._data[index] = value
        return is_new

    def delete(self, index: int) -> bool:
        """Delete element at index. Returns True if something was deleted."""
        if index in self._data:
            del self._data[index]
            return True
        return False

    def resize_ring(self, size: int) -> None:
        """Lay the latest items out again, oldest first from index 0, when ARRING is given another ring size.

        That is needed when the ring shrinks, and when it grows after it had wrapped. Only the unbroken run of items
        ending at the last one written is kept: it stops at the first empty index.
        """
        span = self.length()
        wrapped = 0 < self._cursor < span
        if span == 0 or size == span or (size > span and not wrapped):
            return
        index = (self._cursor - 1) % span if self._cursor else span - 1
        kept: list[bytes] = []
        while len(kept) < min(size, span) and index in self._data:
            kept.append(self._data[index])
            index = (index - 1) % span
        self._data = dict(enumerate(reversed(kept)))
        self._cursor = len(kept)

    def lastitems(self, count: int) -> list[bytes | None]:
        """The values at `count` indexes, newest first: walking back from the last insert, or else from the end.

        This follows positions rather than a history of inserts, so an empty index on the way gives None.
        """
        length = self.length()
        index = (self._cursor or length) - 1
        items: list[bytes | None] = []
        for _ in range(count):
            items.append(self._data.get(index))
            index = (index or length) - 1
        return items

    def scan_range(self, start: int, end: int, limit: int | None = None) -> list[tuple[int, bytes]]:
        """Return existing index-value pairs in [start, end] (inclusive).

        If start > end the range is traversed in descending order. Stops after `limit` pairs if given.
        """
        if start <= end:
            indices = sorted(k for k in self._data if start <= k <= end)
        else:
            indices = sorted((k for k in self._data if end <= k <= start), reverse=True)
        if limit is not None:
            indices = indices[:limit]
        return [(i, self._data[i]) for i in indices]

    def grep_range(
        self,
        start: int,
        end: int,
        predicates: list[tuple[str, bytes]],
        use_and: bool,
        limit: int | None,
        nocase: bool,
    ) -> list[tuple[int, bytes]]:
        """Return (index, value) pairs in range matching the textual predicates."""
        if start <= end:
            indices = sorted(k for k in self._data if start <= k <= end)
        else:
            indices = sorted((k for k in self._data if end <= k <= start), reverse=True)

        tests = [_compile_predicate(kind, pattern, nocase) for kind, pattern in predicates]
        results: list[tuple[int, bytes]] = []
        for idx in indices:
            val = self._data[idx]
            matches = [test(val) for test in tests]
            if not matches:
                continue
            hit = all(matches) if use_and else any(matches)
            if hit:
                results.append((idx, val))
                if limit is not None and len(results) >= limit:
                    break
        return results

    def op_range(self, start: int, end: int, operation: str, operand: bytes | None = None) -> int | bytes | None:
        """Perform an aggregate operation on elements in [start, end]."""
        if start > end:
            start, end = end, start
        values = [self._data[k] for k in self._data if start <= k <= end]

        if operation == "used":
            return len(values)
        if operation == "match":
            return sum(1 for v in values if v == operand)

        if not values:
            return None

        if operation in _BITWISE_OPERATIONS:
            # Fractions are cut off, and what does not fit a 64-bit integer is ignored
            numbers = [n for n in map(_parse_number, values) if n is not None and abs(n) <= 2**63]
            integers = [n for n in map(int, numbers) if -(2**63) <= n < 2**63]
            return functools.reduce(_BITWISE_OPERATIONS[operation], integers) if integers else None

        numbers = [n for n in map(_parse_number, values) if n is not None]
        if not numbers:
            return None
        if operation == "sum":
            return _format_number(functools.reduce(_LONG_DOUBLE.add, numbers))
        return _format_number(min(numbers) if operation == "min" else max(numbers))
