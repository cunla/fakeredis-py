from __future__ import annotations

import re
from typing import Any

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Int, RedisType
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._helpers import SimpleError, casematch
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model._array import MAX_ARRAY_INDEX, Array, compile_regex

_INVALID_INDEX_MSG = "ERR invalid array index"
_INDEX_OVERFLOW_MSG = "ERR array index overflow"
_INSERT_INDEX_OVERFLOW_MSG = "ERR insert index overflow"
_RANGE_TOO_LONG_MSG = "ERR range exceeds maximum of {} items"
_MAX_RANGE_ITEMS = 1_000_000
_MAX_PREDICATES = 250
_TOO_MANY_PREDICATES_MSG = "ERR too many predicates, maximum is {}"
_MAX_REGEX_LENGTH = 2048
_REGEX_TOO_LONG_MSG = "ERR regular expression is too long, maximum is {} bytes"
_EMPTY_REGEX_MSG = "ERR regular expression is empty"
_INVALID_REGEX_MSG = "ERR invalid regular expression: {}"
# How an error of Python's `re` starts, and what the regular expression library of Redis calls it
_REGEX_ERRORS = {
    "missing )": "Missing ')'",
    "unterminated character set": "Missing ']'",
    "bad character range": "Invalid character range",
    "bad escape (end of pattern)": "Trailing backslash",
    "invalid group reference": "Invalid back reference",
    "min repeat greater": "Invalid contents of {}",
    "multiple repeat": "Invalid use of repetition operators",
}
_LIMIT_NOT_POSITIVE_MSG = "ERR LIMIT must be positive"
_INVALID_COUNT_MSG = "ERR invalid COUNT"
_SLICE_SIZE = 4096
_MIN_SPARSE_SLICE_SIZE = 4
_INVALID_SIZE_MSG = "ERR invalid size"
_SIZE_NOT_POSITIVE_MSG = "ERR size must be positive"
_UNKNOWN_OP = "ERR unknown operation"
_MATCH_NEEDS_VALUE_MSG = "ERR MATCH requires a value argument"


class ArrayIndex(RedisType):
    """Argument converter for an index of an array: an unsigned 64-bit integer, except the largest one."""

    MAX_VALUE = MAX_ARRAY_INDEX

    @classmethod
    def decode(cls, value: bytes) -> int:
        # What strtoull() reads: leading spaces, a plus sign and leading zeros are fine, anything after is not
        if re.fullmatch(rb"\s*\+?[0-9]+", value) is None or int(value) > cls.MAX_VALUE:
            raise SimpleError(_INVALID_INDEX_MSG)
        return int(value)


class ArrayCursor(ArrayIndex):
    """Argument converter for the next index to insert at, which may be one past the last index."""

    MAX_VALUE = MAX_ARRAY_INDEX + 1


def _parse_range_bound(val: bytes, array: Array) -> int:
    """Parse a range's start or end: b'-' → 0, b'+' → max index (0 if empty), otherwise an index."""
    if val == b"-":
        return 0
    if val == b"+":
        return max(array.length() - 1, 0)
    return ArrayIndex.decode(val)


def _check_regex(pattern: bytes) -> None:
    if not pattern:
        raise SimpleError(_EMPTY_REGEX_MSG)
    if len(pattern) > _MAX_REGEX_LENGTH:
        raise SimpleError(_REGEX_TOO_LONG_MSG.format(_MAX_REGEX_LENGTH))
    try:
        compile_regex(pattern, nocase=False)
    except re.error as ex:
        reason = next((text for python_text, text in _REGEX_ERRORS.items() if ex.msg.startswith(python_text)), None)
        raise SimpleError(_INVALID_REGEX_MSG.format(reason or "Invalid regexp"))


def _parse_limit(val: bytes) -> int:
    limit = Int.decode(val)
    if limit <= 0:
        raise SimpleError(_LIMIT_NOT_POSITIVE_MSG)
    return limit


class ArrayCommandsMixin(CommandsMixinBase):
    def _index_reply(self, index: int) -> int | bytes:
        """An index or length in a reply: RESP2 integers are signed, so larger values are sent as strings."""
        return index if index <= Int.MAX_VALUE or self._resp_version == 3 else str(index).encode()

    @command((Key(Array), ArrayIndex, bytes), (bytes,))
    def arset(self, key: CommandItem, index: int, first_val: bytes, *more_vals: bytes) -> int:
        if index + len(more_vals) > MAX_ARRAY_INDEX:
            raise SimpleError(_INDEX_OVERFLOW_MSG)
        arr: Array = key.value
        new_slots = 0
        for i, val in enumerate([first_val] + list(more_vals)):
            if arr.set(index + i, val):
                new_slots += 1
        key.updated()
        return new_slots

    @command((Key(Array), ArrayIndex, bytes), (ArrayIndex, bytes))
    def armset(self, key: CommandItem, *args: Any) -> int:
        # args: index1, val1, index2, val2, ...
        arr: Array = key.value
        new_slots = 0
        for i in range(0, len(args), 2):
            idx, val = args[i], args[i + 1]
            if arr.set(idx, val):
                new_slots += 1
        key.updated()
        return new_slots

    @command((Key(Array), bytes), (bytes,))
    def arinsert(self, key: CommandItem, first_val: bytes, *more_vals: bytes) -> int | bytes:
        arr: Array = key.value
        if arr._cursor + len(more_vals) > MAX_ARRAY_INDEX:
            raise SimpleError(_INSERT_INDEX_OVERFLOW_MSG)
        last_idx = arr._cursor
        for val in [first_val] + list(more_vals):
            arr.set(arr._cursor, val)
            last_idx = arr._cursor
            arr._cursor += 1
        key.updated()
        return self._index_reply(last_idx)

    @command((Key(Array), bytes, bytes), (bytes,))
    def arring(self, key: CommandItem, size_b: bytes, first_val: bytes, *more_vals: bytes) -> int:
        size = Int.decode(size_b, _INVALID_SIZE_MSG)
        if size <= 0:
            raise SimpleError(_SIZE_NOT_POSITIVE_MSG)
        arr: Array = key.value
        arr.resize_ring(size)
        last_idx = 0
        for val in [first_val] + list(more_vals):
            last_idx = arr._cursor % size
            arr.set(last_idx, val)
            # The cursor stays within the ring, up to one past its end
            arr._cursor = last_idx + 1
        key.updated()
        return last_idx

    @command((Key(Array), ArrayIndex), (ArrayIndex,))
    def ardel(self, key: CommandItem, first_idx: int, *more_idx: int) -> int:
        if not key:
            return 0
        arr: Array = key.value
        deleted = 0
        for idx in [first_idx] + list(more_idx):
            if arr.delete(idx):
                deleted += 1
        if deleted:
            key.updated()
        return deleted

    @command((Key(Array), ArrayIndex, ArrayIndex), (ArrayIndex, ArrayIndex))
    def ardelrange(self, key: CommandItem, *args: int) -> int:
        if not key:
            return 0
        arr: Array = key.value
        # args: start1, end1, start2, end2, ...
        to_delete: set[int] = set()
        for i in range(0, len(args), 2):
            start, end = args[i], args[i + 1]
            lo, hi = (start, end) if start <= end else (end, start)
            to_delete.update(k for k in arr._data if lo <= k <= hi)
        for idx in to_delete:
            arr.delete(idx)
        if to_delete:
            key.updated()
        return len(to_delete)

    @command((Key(Array), ArrayCursor))
    def arseek(self, key: CommandItem, index: int) -> int:
        if not key:
            return 0
        arr: Array = key.value
        arr._cursor = index
        key.updated()
        return 1

    # ── read commands ────────────────────────────────────────────────────────

    @command((Key(Array), ArrayIndex))
    def arget(self, key: CommandItem, index: int) -> bytes | None:
        if not key:
            return None
        arr: Array = key.value
        return arr.get(index)

    @command((Key(Array), ArrayIndex, ArrayIndex))
    def argetrange(self, key: CommandItem, start: int, end: int) -> list[bytes | None]:
        if abs(end - start) >= _MAX_RANGE_ITEMS:
            raise SimpleError(_RANGE_TOO_LONG_MSG.format(_MAX_RANGE_ITEMS))
        if start <= end:
            indices = list(range(start, end + 1))
        else:
            indices = list(range(start, end - 1, -1))
        if not key:
            return [None] * len(indices)
        arr: Array = key.value
        return [arr.get(i) for i in indices]

    @command((Key(Array), ArrayIndex), (ArrayIndex,))
    def armget(self, key: CommandItem, first_idx: int, *more_idx: int) -> list[bytes | None]:
        arr: Array = key.value
        return [arr.get(idx) for idx in [first_idx] + list(more_idx)]

    @command((Key(Array, 0),))
    def arlen(self, key: CommandItem) -> int | bytes:
        if not key:
            return 0
        arr: Array = key.value
        return self._index_reply(arr.length())

    @command((Key(Array, 0),))
    def arcount(self, key: CommandItem) -> int:
        if not key:
            return 0
        arr: Array = key.value
        return arr.count()

    @command((Key(Array, 0),))
    def arnext(self, key: CommandItem) -> int | bytes | None:
        if not key:
            return 0
        arr: Array = key.value
        # Past the last index there is nowhere left to insert
        return self._index_reply(arr._cursor) if arr._cursor <= MAX_ARRAY_INDEX else None

    @command((Key(Array), bytes), (bytes,))
    def arlastitems(self, key: CommandItem, count_b: bytes, *args: bytes) -> list[bytes | None]:
        count = Int.decode(count_b, _INVALID_COUNT_MSG)
        if count <= 0:
            return []
        if len(args) > 1:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("arlastitems"))
        if args and not casematch(args[0], b"rev"):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if not key:
            return []
        arr: Array = key.value
        # Empty indexes on the way count too, up to the number of elements, or since 8.12 the length of the array
        newest_first = arr.lastitems(min(count, arr.length() if self.version >= (8, 12) else arr.count()))
        return newest_first if args else newest_first[::-1]

    @command((Key(Array), ArrayIndex, ArrayIndex), (bytes,))
    def arscan(self, key: CommandItem, start: int, end: int, *args: bytes) -> list[Any]:
        if len(args) not in (0, 2):
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("arscan"))
        limit: int | None = None
        if args:
            if not casematch(args[0], b"limit"):
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
            limit = _parse_limit(args[1])
        if not key:
            return []
        arr: Array = key.value
        pairs = arr.scan_range(start, end, limit)
        return [[self._index_reply(idx), val] for idx, val in pairs]

    @command((Key(Array), bytes, bytes), (bytes,))
    def argrep(self, key: CommandItem, start_b: bytes, end_b: bytes, *args: bytes) -> list[Any]:
        arr: Array = key.value
        start = _parse_range_bound(start_b, arr)
        end = _parse_range_bound(end_b, arr)
        if len(args) < 2:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("argrep"))

        predicates: list[tuple[str, bytes]] = []
        use_and = False
        limit: int | None = None
        withvalues = False
        nocase = False

        i = 0
        while i < len(args):
            a = args[i]
            if casematch(a, b"exact") or casematch(a, b"match") or casematch(a, b"glob") or casematch(a, b"re"):
                if i + 1 >= len(args):
                    raise SimpleError(msgs.SYNTAX_ERROR_MSG)
                kind = a.lower().decode()
                if len(predicates) == _MAX_PREDICATES:
                    raise SimpleError(_TOO_MANY_PREDICATES_MSG.format(_MAX_PREDICATES))
                if kind == "re":
                    _check_regex(args[i + 1])
                predicates.append((kind, args[i + 1]))
                i += 2
            elif casematch(a, b"and"):
                use_and = True
                i += 1
            elif casematch(a, b"or"):
                use_and = False
                i += 1
            elif casematch(a, b"limit"):
                if i + 1 >= len(args):
                    raise SimpleError(msgs.SYNTAX_ERROR_MSG)
                limit = _parse_limit(args[i + 1])
                i += 2
            elif casematch(a, b"withvalues"):
                withvalues = True
                i += 1
            elif casematch(a, b"nocase"):
                nocase = True
                i += 1
            else:
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        if not predicates:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if not key:
            return []

        matches = arr.grep_range(start, end, predicates, use_and, limit, nocase)
        result: list[Any] = []
        for idx, val in matches:
            if withvalues:
                result.append([self._index_reply(idx), val])
            else:
                result.append(self._index_reply(idx))
        return result

    @command((Key(Array), ArrayIndex, ArrayIndex, bytes), (bytes,))
    def arop(self, key: CommandItem, start: int, end: int, op_b: bytes, *args: bytes) -> Any:
        op = op_b.lower().decode(errors="replace")
        operand: bytes | None = None
        if op == "match":
            if len(args) != 1:
                raise SimpleError(_MATCH_NEEDS_VALUE_MSG)
            operand = args[0]
        elif op not in ("sum", "min", "max", "and", "or", "xor", "used"):
            raise SimpleError(_UNKNOWN_OP)
        elif args:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("arop"))
        if not key:
            return 0 if op in ("match", "used") else None
        arr: Array = key.value
        return arr.op_range(start, end, op, operand)

    @command((Key(Array),), (bytes,))
    def arinfo(self, key: CommandItem, *args: bytes) -> Any:
        if len(args) > 1 or (args and not casematch(args[0], b"full")):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if not key:
            raise SimpleError(msgs.NO_KEY_MSG)
        arr: Array = key.value
        # Redis stores an array in slices of 4096 indexes; here all of them are reported as sparse
        slices = arr.slice_sizes(_SLICE_SIZE)
        info: list[Any] = [
            b"count",
            arr.count(),
            b"len",
            self._index_reply(arr.length()),
            b"next-insert-index",
            self._index_reply(arr._cursor) if arr._cursor <= MAX_ARRAY_INDEX else 0,
            b"slices",
            len(slices),
            b"directory-size",
            1,
            b"super-dir-entries",
            0,
            b"slice-size",
            _SLICE_SIZE,
        ]
        if args:
            info += [
                b"dense-slices",
                0,
                b"sparse-slices",
                len(slices),
                b"avg-dense-size",
                0.0,
                b"avg-dense-fill",
                0.0,
                b"avg-sparse-size",
                sum(max(size, _MIN_SPARSE_SLICE_SIZE) for size in slices) / len(slices),
            ]
        return info
