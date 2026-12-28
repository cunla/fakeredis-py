"""The payload of DUMP, which RESTORE turns back into a value.

It is a pickle behind a checksum. RESTORE takes it from the client, and unpickling can call anything the pickle names, so
only the classes that values are made of can be loaded.
"""

from __future__ import annotations

import hashlib
import io
import pickle
from typing import Any

_CHECKSUM_LENGTH = 20

# What the pickles of all value types refer to, by module.
_ALLOWED_GLOBALS: dict[str, frozenset[str]] = {
    "array": frozenset(("array", "_array_reconstructor")),
    "fakeredis.model._array": frozenset(("Array",)),
    "fakeredis.model._cms": frozenset(("CountMinSketch",)),
    "fakeredis.model._expiring_members_set": frozenset(("ExpiringMembersSet",)),
    "fakeredis.model._filters": frozenset(("ScalableBloomFilter", "ScalableCuckooFilter")),
    "fakeredis.model._hash": frozenset(("Hash",)),
    "fakeredis.model._hyperloglog": frozenset(("HyperLogLog",)),
    "fakeredis.model._json": frozenset(("JSONDocument",)),
    "fakeredis.model._stream": frozenset(
        ("PelEntry", "StreamConsumerInfo", "StreamEntryKey", "StreamGroup", "XStream", "_StreamNode")
    ),
    "fakeredis.model._tdigest": frozenset(("TDigest",)),
    "fakeredis.model._topk": frozenset(("Bucket", "HashArray", "HeavyKeeper")),
    "fakeredis.model._vectorset": frozenset(("Vector", "VectorSet")),
    "fakeredis.model._zset": frozenset(("ZSet",)),
    "numpy": frozenset(("dtype", "ndarray")),
    # numpy 2 renamed numpy.core. Before pickle protocol 5, arrays are written with _reconstruct.
    "numpy._core.multiarray": frozenset(("_reconstruct",)),
    "numpy._core.numeric": frozenset(("_frombuffer",)),
    "numpy.core.multiarray": frozenset(("_reconstruct",)),
    "numpy.core.numeric": frozenset(("_frombuffer",)),
    "probables.blooms.bloom": frozenset(("BloomFilter",)),
    "probables.cuckoo.countingcuckoo": frozenset(("CountingCuckooBin",)),
    "probables.hashes": frozenset(("default_fnv_1a", "fnv_1a")),
    "sortedcontainers.sorteddict": frozenset(("SortedDict",)),
    "sortedcontainers.sortedlist": frozenset(("SortedList",)),
}


class InvalidDumpError(Exception):
    """The payload is not one that DUMP writes."""


class _ValueUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        if name not in _ALLOWED_GLOBALS.get(module, ()):
            raise pickle.UnpicklingError(f"{module}.{name} is not part of a value")
        return super().find_class(module, name)


def dump_value(value: Any) -> bytes:
    data = pickle.dumps(value)
    return hashlib.sha1(data).digest() + data


def has_valid_checksum(payload: bytes) -> bool:
    return hashlib.sha1(payload[_CHECKSUM_LENGTH:]).digest() == payload[:_CHECKSUM_LENGTH]


def load_value(payload: bytes) -> Any:
    """The value `payload` was made from. Raises InvalidDumpError if it holds anything else."""
    try:
        value = _ValueUnpickler(io.BytesIO(payload[_CHECKSUM_LENGTH:])).load()
    except Exception as exc:  # a malformed pickle can raise about anything
        raise InvalidDumpError(str(exc)) from exc
    if type(value) not in (bytes, list) and not type(value).__module__.startswith("fakeredis.model."):
        raise InvalidDumpError(f"{type(value).__name__} is not the type of a value")
    return value
