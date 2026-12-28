from __future__ import annotations

import hashlib
import random

from ._base_type import BaseModel

# Private generator, so that decaying neither reseeds nor advances the caller's `random` state.
_random = random.Random()


class Bucket:
    def __init__(self, counter: int, fingerprint: int):
        self.counter = counter
        self.fingerprint = fingerprint

    def add(self, fingerprint: int, incr: int, decay: float) -> int:
        # An incr-by-N add is equivalent to N single-unit adds: each unit either bumps a matching bucket, or gets one
        # chance to decay/evict a colliding one.
        for _ in range(incr):
            self._add_one(fingerprint, decay)
        return self.count(fingerprint)

    def count(self, fingerprint: int) -> int:
        if self.fingerprint == fingerprint:
            return self.counter
        return 0

    def _add_one(self, fingerprint: int, decay: float) -> None:
        if self.counter > 0 and self.fingerprint == fingerprint:
            self.counter += 1
            return
        if self.counter > 0:
            probability = decay**self.counter
            if probability >= 1 or _random.random() < probability:
                self.counter -= 1
        if self.counter == 0:
            # The unit that empties a bucket also claims it.
            self.fingerprint = fingerprint
            self.counter = 1


class HashArray:
    def __init__(self, width: int, decay: float, row: int):
        self.width = width
        self.decay = decay
        self.array = [Bucket(0, 0) for _ in range(width)]
        self._salt = row.to_bytes(8, "little")

    def count(self, item: bytes) -> int:
        return self.get_bucket(item).count(self._hash(item))

    def add(self, item: bytes, incr: int) -> int:
        bucket = self.get_bucket(item)
        return bucket.add(self._hash(item), incr, self.decay)

    def get_bucket(self, item: bytes) -> Bucket:
        return self.array[self._hash(item) % self.width]

    def _hash(self, item: bytes) -> int:
        # Salted per row, so that items colliding in one row are unlikely to collide in the others.
        return int.from_bytes(hashlib.blake2b(item, digest_size=8, salt=self._salt).digest(), "little")


class HeavyKeeper(BaseModel):
    _model_type = b"TopK-TYPE"

    def __init__(self, k: int, width: int = 1024, depth: int = 5, decay: float = 0.9) -> None:
        self.k = k
        self.width = width
        self.depth = depth
        self.decay = decay
        self.hash_arrays = [HashArray(width, decay, row) for row in range(depth)]
        # Min-heap by count alone, always `k` long: unused places have a count of 0 and no item. As in Redis, an item whose
        # count is 0 can hold a place too; `list` leaves it out, but `contains` does not.
        self.min_heap: list[tuple[int, bytes | None]] = [(0, None)] * k

    def _index(self, val: bytes) -> int:
        for ind, item in enumerate(self.min_heap):
            if item[1] == val:
                return ind
        return -1

    def _sift_down(self, ind: int) -> None:
        # Not `heapq`: which of several items with the same count is expelled first shows in the replies. As in Redis, an
        # item changes places with a child of the same count, but only on the first level.
        heap = self.min_heap
        moved = heap[ind]
        is_first_level = True
        while (child := 2 * ind + 1) < len(heap):
            if child + 1 < len(heap) and heap[child + 1][0] < heap[child][0]:
                child += 1
            if heap[child][0] > moved[0] or (heap[child][0] == moved[0] and not is_first_level):
                break
            heap[ind], heap[child] = heap[child], moved
            ind = child
            is_first_level = False

    def add(self, item: bytes, incr: int) -> bytes | None:
        max_count = max(row.add(item, incr) for row in self.hash_arrays)
        if max_count < self.min_heap[0][0]:
            return None
        ind = self._index(item)
        expelled = None
        if ind < 0:
            ind = 0
            expelled = self.min_heap[0][1]
        self.min_heap[ind] = (max_count, item)
        self._sift_down(ind)
        return expelled

    def count(self, item: bytes) -> int:
        max_count = max(row.count(item) for row in self.hash_arrays)
        # A listed item that lost its buckets to others counts as 0 once it is below the rest of the list.
        if max_count < self.min_heap[0][0] and self.contains(item):
            return 0
        return max_count

    def contains(self, item: bytes) -> bool:
        return self._index(item) >= 0

    def list(self, k: int | None = None) -> list[tuple[int, bytes]]:
        listed = [(count, item) for count, item in self.min_heap if item is not None and count > 0]
        listed.sort(key=lambda x: x[0], reverse=True)
        return listed if k is None else listed[:k]
