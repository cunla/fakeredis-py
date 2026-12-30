from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator
from typing import overload

from ._base_type import BaseModel


class RedisList(BaseModel):
    """A list that is cheap to change at both ends, where a Python list moves every item to change its head.

    It is kept as two Python lists that meet somewhere in the middle: `_head`, in reverse order, and `_tail`. Each has
    its outer end last, which is the end that is cheap to change. When a pop runs out of items on its side, half of the
    other side moves over, so popping a whole list from either end takes a constant time per item on average.
    """

    _model_type = b"list"

    def __init__(self, values: Iterable[bytes] = ()) -> None:
        self._head: list[bytes] = []
        self._tail: list[bytes] = list(values)

    def push_left(self, values: Iterable[bytes]) -> None:
        """Add values at the head one by one, so that the last of them ends up first."""
        self._head.extend(values)

    def push_right(self, values: Iterable[bytes]) -> None:
        self._tail.extend(values)

    def pop_left(self, count: int) -> list[bytes]:
        """Remove up to `count` items from the head, and return them, the first of the list first."""
        return self._pop(self._head, self._tail, count)

    def pop_right(self, count: int) -> list[bytes]:
        """Remove up to `count` items from the tail, and return them, the last of the list first."""
        return self._pop(self._tail, self._head, count)

    @staticmethod
    def _pop(side: list[bytes], other_side: list[bytes], count: int) -> list[bytes]:
        missing = count - len(side)
        if missing > 0 and other_side:
            moved = missing + max(len(other_side) - missing, 0) // 2
            side[:0] = other_side[:moved][::-1]
            del other_side[:moved]
        start = max(len(side) - count, 0)
        popped = side[start:]
        del side[start:]
        popped.reverse()
        return popped

    def insert(self, index: int, value: bytes) -> None:
        """Insert a value before `index`, which is between 0 and the length of the list."""
        from_tail = index - len(self._head)
        if from_tail >= 0:
            self._tail.insert(from_tail, value)
        else:
            self._head.insert(-from_tail, value)

    def index(self, value: bytes) -> int:
        """The index of the first item equal to `value`. Raises ValueError if there is none."""
        if self._head:
            try:
                return self._head[::-1].index(value)
            except ValueError:
                pass
        return len(self._head) + self._tail.index(value)

    def remove(self, value: bytes, count: int) -> int:
        """Remove items equal to `value`: the first `count`, the last `-count` if negative, or all of them if 0.

        Returns how many were removed.
        """
        matches = (i for i, item in enumerate(reversed(self) if count < 0 else self) if item == value)
        found = list(itertools.islice(matches, abs(count) or None))
        if count < 0:
            last = len(self) - 1
            found = [last - i for i in reversed(found)]
        if len(found) == 1:
            del self[found[0]]
        elif found:
            # Deleting one by one would move the items after each of them every time.
            unwanted = set(found)
            self._tail = [item for i, item in enumerate(self) if i not in unwanted]
            self._head = []
        return len(found)

    def _locate(self, index: int) -> tuple[list[bytes], int]:
        """The side that holds the item at `index`, and its index there."""
        size = len(self)
        if index < 0:
            index += size
        if not 0 <= index < size:
            raise IndexError("list index out of range")
        from_tail = index - len(self._head)
        return (self._tail, from_tail) if from_tail >= 0 else (self._head, -from_tail - 1)

    @overload
    def __getitem__(self, index: int) -> bytes: ...

    @overload
    def __getitem__(self, index: slice) -> list[bytes]: ...

    def __getitem__(self, index: int | slice) -> bytes | list[bytes]:
        """An item, or a list of the items in a slice, which cannot have a step."""
        if not isinstance(index, slice):
            side, position = self._locate(index)
            return side[position]
        start, stop, _ = index.indices(len(self))
        size = len(self._head)
        if start >= size:
            return self._tail[start - size : max(stop - size, 0)]
        res = self._head[max(size - stop, 0) : size - start]
        res.reverse()
        if stop > size:
            res += self._tail[: stop - size]
        return res

    def __setitem__(self, index: int, value: bytes) -> None:
        side, position = self._locate(index)
        side[position] = value

    def __delitem__(self, index: int) -> None:
        side, position = self._locate(index)
        del side[position]

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    def __iter__(self) -> Iterator[bytes]:
        return itertools.chain(reversed(self._head), self._tail)

    def __reversed__(self) -> Iterator[bytes]:
        return itertools.chain(reversed(self._tail), self._head)
