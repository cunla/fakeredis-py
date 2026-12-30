from __future__ import annotations

import heapq
import itertools
import random
import threading
import weakref
from collections import defaultdict
from collections.abc import Iterator, MutableMapping
from typing import Any, Callable


class Database(MutableMapping):  # type: ignore
    def __init__(
        self,
        lock: threading.Lock | None,
        *args: Any,
        on_expired: Callable[[bytes], None] | None = None,
        **kwargs: Any,
    ) -> None:
        self._dict: dict[bytes, Any] = dict(*args, **kwargs)
        self._on_expired = on_expired  # called with each key that expires
        self.time = 0.0
        # (expiry, key) for every expiry ever stored, soonest first, so sweeping out expired keys only looks at the
        # ones that are due rather than at every key. Entries are not removed when a key is deleted or its expiry
        # changes: the stored item is the truth, and an entry that no longer matches it is skipped when it surfaces.
        self._expiry_heap: list[tuple[float, bytes]] = []
        # key to the set of connections
        self._watches: dict[bytes, weakref.WeakSet[Any]] = defaultdict(weakref.WeakSet)
        self.condition = threading.Condition(lock)
        self._change_callbacks: set[Callable[[], None]] = set()

    def swap(self, other: Database) -> None:
        """Exchange the data of two databases. A key that is in either of them changes for whoever watches it."""
        for db in (self, other):
            for key in list(db._watches):
                if key in self or key in other:
                    db._mark_watchers(key)
        self._dict, other._dict = other._dict, self._dict
        self._expiry_heap, other._expiry_heap = other._expiry_heap, self._expiry_heap
        self.time, other.time = other.time, self.time
        self.wake_all()
        other.wake_all()

    def _mark_watchers(self, key: bytes) -> None:
        for sock in self._watches.get(key, set()):
            sock.notify_watch()

    def notify_watch(self, key: bytes) -> None:
        self._mark_watchers(key)
        self.wake_all()

    def wake_all(self) -> None:
        """Wake every client blocked on this database, without reporting a key change.

        Used by CLIENT UNBLOCK: woken clients re-check their own state and go back to sleep unless they were the target.
        """
        self.condition.notify_all()
        for callback in self._change_callbacks:
            callback()

    def has_watch(self, key: bytes) -> bool:
        """Whether any client is watching `key`."""
        return bool(self._watches.get(key))

    def add_watch(self, key: bytes, sock: Any) -> None:
        self._watches[key].add(sock)

    def remove_watch(self, key: bytes, sock: Any) -> None:
        watches = self._watches[key]
        watches.discard(sock)
        if not watches:
            del self._watches[key]

    def add_change_callback(self, callback: Callable[[], None]) -> None:
        self._change_callbacks.add(callback)

    def remove_change_callback(self, callback: Callable[[], None]) -> None:
        self._change_callbacks.remove(callback)

    def clear(self) -> None:
        for key in self:
            self.notify_watch(key)
        self._dict.clear()
        self._expiry_heap.clear()

    def expired(self, item: Any) -> bool:
        return item.expireat is not None and item.expireat < self.time

    def schedule_expiry(self, key: bytes, expireat: float | None) -> None:
        """Record that the item stored at `key` now expires at `expireat`, so `remove_expired` will find it."""
        if expireat is None:
            return
        heap = self._expiry_heap
        # Re-setting the same TTLs over and over leaves stale entries behind; rebuild once they outnumber the keys.
        if len(heap) > 2 * len(self._dict) + 64:
            heap[:] = [(item.expireat, k) for k, item in self._dict.items() if item.expireat is not None]
            heapq.heapify(heap)
        heapq.heappush(heap, (expireat, key))

    def remove_expired(self) -> None:
        """Remove every key that is due, the one that expired first going first."""
        heap = self._expiry_heap
        while heap and heap[0][0] < self.time:
            _, key = heapq.heappop(heap)
            item = self._dict.get(key)
            if item is not None and self.expired(item):
                self._expire(key)

    def _expire(self, key: bytes) -> None:
        """Delete a key whose time has come."""
        del self._dict[key]
        self._mark_watchers(key)
        if self._on_expired is not None:
            self._on_expired(key)

    def random_key(self) -> bytes | None:
        """A random live key, or None if there are none, without copying the keys."""
        self.remove_expired()
        if not self._dict:
            return None
        index = random.randrange(len(self._dict))
        return next(itertools.islice(self._dict, index, None))

    def __getitem__(self, key: bytes) -> Any:
        item = self._dict[key]
        if self.expired(item):
            self._expire(key)
            raise KeyError(key)
        return item

    def __setitem__(self, key: bytes, value: Any) -> None:
        self._dict[key] = value
        self.schedule_expiry(key, value.expireat)

    def __delitem__(self, key: bytes) -> None:
        del self._dict[key]

    def __iter__(self) -> Iterator[bytes]:
        self.remove_expired()
        return iter(self._dict)

    def __len__(self) -> int:
        self.remove_expired()
        return len(self._dict)

    # Databases use identity semantics: they are mutable and are keyed by index on the server, never compared by
    # content.
    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self is other


class Item:
    """An item stored in the database"""

    __slots__ = ["expireat", "value"]

    def __init__(self, value: Any) -> None:
        self.value = value
        self.expireat = None


class CommandItem:
    """An item referenced by a command.

    It wraps an Item but has extra fields to manage updates and notifications.
    """

    __slots__ = ["_expireat", "_expireat_modified", "_modified", "_value", "_view", "db", "key"]

    def __init__(
        self,
        key: bytes,
        db: Database,
        item: CommandItem | None = None,
        default: Any = None,
        view: bytes | None = None,
    ) -> None:
        """`view` is what the command sees in place of the value of `item`, which stays until the command changes it."""
        self._expireat: float | None
        if item is None:
            self._value = default
            self._expireat = None
        else:
            self._value = item.value if view is None else view
            self._expireat = item.expireat
        self._view = view
        self.key = key
        self.db = db
        self._modified = False
        self._expireat_modified = False

    @property
    def value(self) -> Any:
        return self._value

    @value.setter
    def value(self, new_value: Any) -> None:
        self._value = new_value
        self._modified = True
        self.expireat = None

    @property
    def expireat(self) -> float | None:
        return self._expireat

    @expireat.setter
    def expireat(self, value: float | None) -> None:
        self._expireat = value
        self._expireat_modified = True
        self._modified = True  # Since redis 6.0.7

    def get(self, default: Any) -> Any:
        return self._value if self else default

    def update(self, new_value: Any) -> None:
        self._value = new_value
        self._modified = True

    def updated(self) -> None:
        self._modified = True

    @property
    def is_modified(self) -> bool:
        return self._modified or self._expireat_modified

    def writeback(self, remove_empty_val: bool = True) -> None:
        if self._modified:
            self.db.notify_watch(self.key)
            if not isinstance(self.value, bytes) and (self.value is None or (not self.value and remove_empty_val)):
                self.db.pop(self.key, None)
                return
            item = self.db.setdefault(self.key, Item(None))
            if self._view is None or self.value is not self._view:
                item.value = self.value
            item.expireat = self.expireat
            self.db.schedule_expiry(self.key, self.expireat)
            return

        if self._expireat_modified and self.key in self.db:
            self.db[self.key].expireat = self.expireat
            self.db.schedule_expiry(self.key, self.expireat)

    def __bool__(self) -> bool:
        return bool(self._value) or isinstance(self._value, bytes)

    __nonzero__ = __bool__  # For Python 2


def delete_keys(*keys: CommandItem) -> int:
    ans = 0
    done = set()
    for key in keys:
        if key and key.key not in done:
            key.value = None
            done.add(key.key)
            ans += 1
    return ans
