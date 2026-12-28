from __future__ import annotations

from typing import Any

from sortedcontainers import SortedList

from ._base_type import BaseModel


class TDigest(SortedList, BaseModel):  # type: ignore[misc]
    _model_type = b"TDIS-TYPE"

    def __init__(self, compression: int = 100) -> None:
        super().__init__()
        self.compression = compression

    def __reduce__(self) -> tuple[Any, ...]:
        # SortedList passes its values to __init__, which takes none here
        return type(self), (self.compression,), list(self)

    def __setstate__(self, values: list[float]) -> None:
        self.update(values)
