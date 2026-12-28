from __future__ import annotations

from collections.abc import Iterable, Iterator

from ._base_type import BaseModel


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
