from __future__ import annotations

from typing import Any

import probables

from ._base_type import BaseModel


class CountMinSketch(probables.CountMinSketch, BaseModel):
    _model_type = b"CMSk-TYPE"

    def __init__(
        self,
        width: int | None = None,
        depth: int | None = None,
        probability: float | None = None,
        error_rate: float | None = None,
    ):
        super().__init__(width=width, depth=depth, error_rate=error_rate, confidence=probability)

    def __reduce_ex__(self, protocol: Any) -> tuple[Any, ...]:
        # One slot holds a private function of the library, which only the latest Python versions can pickle
        reduced: Any = super().__reduce_ex__(protocol)
        func, args, (attributes, slots), *rest = reduced
        slots = {name: value for name, value in slots.items() if not name.endswith("__query_method")}
        return (func, args, (attributes, slots), *rest)

    def __setstate__(self, state: tuple[dict[str, Any] | None, dict[str, Any]]) -> None:
        attributes, slots = state
        for name, value in {**(attributes or {}), **slots}.items():
            setattr(self, name, value)
        self.query_type = "min"
