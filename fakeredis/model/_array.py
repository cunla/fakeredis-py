from __future__ import annotations

import functools
import operator
import re
from decimal import Context, Decimal
from typing import Callable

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


class Array(BaseModel):
    _model_type = b"array"

    def __init__(self) -> None:
        self._data: dict[int, bytes] = {}
        self._cursor: int = 0
        # ordered dict used as ordered set: index -> None, keyed by last-insert time
        self._insertion_order: dict[int, None] = {}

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
            self._insertion_order.pop(index, None)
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
        self._insertion_order = dict.fromkeys(self._data)
        self._cursor = len(kept)

    def record_insert(self, index: int) -> None:
        """Record an ARINSERT/ARRING insertion for ARLASTITEMS tracking."""
        self._insertion_order.pop(index, None)
        self._insertion_order[index] = None

    def lastitems(self, count: int) -> list[bytes]:
        """Return the last `count` inserted values (oldest-first)."""
        existing = [i for i in self._insertion_order if i in self._data]
        recent = existing[-count:] if count < len(existing) else existing
        return [self._data[i] for i in recent]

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
        predicates: list[tuple[str, str]],
        use_and: bool,
        limit: int | None,
        nocase: bool,
    ) -> list[tuple[int, bytes]]:
        """Return (index, value) pairs in range matching the textual predicates."""
        if start <= end:
            indices = sorted(k for k in self._data if start <= k <= end)
        else:
            indices = sorted((k for k in self._data if end <= k <= start), reverse=True)

        results: list[tuple[int, bytes]] = []
        for idx in indices:
            val = self._data[idx]
            text = val.decode(errors="replace")
            if nocase:
                text = text.lower()

            matches = []
            for kind, pattern in predicates:
                p = pattern.lower() if nocase else pattern
                if kind == "exact":
                    matches.append(text == p)
                elif kind == "match":
                    matches.append(p in text)
                elif kind == "glob":
                    matches.append(_glob_match(p, text))
                elif kind == "re":
                    flags = re.IGNORECASE if nocase else 0
                    matches.append(bool(re.search(pattern, val.decode(errors="replace"), flags)))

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


def _glob_match(pattern: str, text: str) -> bool:
    """Translate a glob pattern to regex and match."""
    regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".").replace(r"\[", "[").replace(r"\]", "]")
    return bool(re.fullmatch(regex, text))
