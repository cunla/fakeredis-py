from __future__ import annotations

from typing import Any

from ._base_type import BaseModel


class JSONDocument(BaseModel):
    """A JSON document. Every document is a value, also an empty one and `null`, so it is always true."""

    _model_type = b"ReJSON-RL"

    def __init__(self, value: Any) -> None:
        self.value = value
