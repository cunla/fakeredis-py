from __future__ import annotations

from copy import deepcopy
from typing import Any

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import LLONG_MAX, DbIndex, Float, Int, extract_args
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem, delete_keys
from fakeredis._helpers import OK, SimpleError, SimpleString, casematch, compile_pattern
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import (
    BeforeAny,
    ExpiringMembersSet,
    Hash,
    InvalidDumpError,
    RedisList,
    ZSet,
    dump_value,
    has_valid_checksum,
    load_value,
)

_RESTORE_BAD_FORMAT_MSG = "ERR Bad data format"
_RESTORE_INVALID_IDLETIME_MSG = "ERR Invalid IDLETIME value, must be >= 0"
_RESTORE_INVALID_FREQ_MSG = "ERR Invalid FREQ value, must be >= 0 and <= 255"
_WAIT_TIMEOUT_MSG = "ERR timeout is not an integer or out of range"


class SortFloat(Float):
    DECODE_ERROR = msgs.INVALID_SORT_FLOAT_MSG

    @classmethod
    def decode(
        cls,
        value: bytes,
        allow_leading_whitespace: bool = True,
        allow_erange: bool = False,
        allow_empty: bool = True,
        crop_null: bool = True,
        decode_error: str | None = None,
    ) -> float:
        return super().decode(value, allow_leading_whitespace=True, allow_empty=True, crop_null=True)


# Dragonfly refuses to store an expiry deadline more than 2**28-1 seconds away. A relative expiry (EXPIRE, PEXPIRE, SET
# EX) is silently clamped to that horizon, whereas an absolute one (EXPIREAT, PEXPIREAT) beyond it is rejected outright.
_DRAGONFLY_MAX_EXPIRE_SECONDS = 2**28 - 1


class GenericCommandsMixin(CommandsMixinBase):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._db_num: int

    def _lookup_key(self, key: bytes, pattern: bytes) -> bytes | None:
        """Python implementation of lookupKeyByPattern from redis"""
        if pattern == b"#":
            return key
        if self.server_type == "dragonfly":
            # Dragonfly substitutes the '*' into a plain key name. It neither requires the pattern to contain a '*' nor
            # understands redis' '->' hash-field syntax, so "w_*->f" resolves to the literal key "w_<element>->f".
            new_key = pattern.replace(b"*", key, 1)
            value = CommandItem(new_key, self._db, item=self._db.get(new_key)).value
            return value if isinstance(value, bytes) else None
        p = pattern.find(b"*")
        if p == -1:
            return None
        prefix = pattern[:p]
        suffix = pattern[p + 1 :]
        arrow = suffix.find(b"->", 0, -1)
        if arrow != -1:
            field = suffix[arrow + 2 :]
            suffix = suffix[:arrow]
        else:
            field = None
        new_key = prefix + key + suffix
        item = CommandItem(new_key, self._db, item=self._db.get(new_key))
        if item.value is None:
            return None
        if field is not None:
            if not isinstance(item.value, Hash):
                return None
            return item.value.get(field)  # type: ignore
        else:
            if not isinstance(item.value, bytes):
                return None
            return item.value

    def _expireat(self, key: CommandItem, timestamp: float, *args: bytes, invalid_in: str | None = None) -> int:
        """Set `key` to expire at `timestamp`, honoring the NX/XX/GT/LT options in `args`.

        `invalid_in` names the command when its expire time is out of range; that error is raised after the options are
        validated and before the key is looked at, as Redis does.
        """
        is_dragonfly = self.server_type == "dragonfly"
        unsupported_option = (
            msgs.DRAGONFLY_EXPIRE_UNSUPPORTED_OPTION if is_dragonfly else msgs.EXPIRE_UNSUPPORTED_OPTION
        )
        ((nx, xx, gt, lt), _) = extract_args(args, ("nx", "xx", "gt", "lt"), exception=unsupported_option)
        if not self.features.has_expire_options and any((nx, xx, gt, lt)):
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("expire"))
        if is_dragonfly:
            # Dragonfly rejects only the two directly contradictory pairs; unlike redis it accepts NX alongside GT or LT
            # and then applies both conditions.
            if nx and xx:
                raise SimpleError(msgs.DRAGONFLY_NX_XX_ERROR_MSG)
            if gt and lt:
                raise SimpleError(msgs.DRAGONFLY_GT_LT_ERROR_MSG)
        else:
            counter = (nx, gt, lt).count(True)
            if (counter > 1) or (nx and xx):
                raise SimpleError(msgs.NX_XX_GT_LT_ERROR_MSG)
        if invalid_in is not None:
            quoted = self.features.has_quoted_expire_error
            msg = msgs.INVALID_EXPIRE_MSG_REDIS_8 if quoted else msgs.INVALID_EXPIRE_MSG
            raise SimpleError(msg.format(invalid_in))
        if (
            not key
            or (xx and key.expireat is None)
            or (nx and key.expireat is not None)
            # A key with no expiry is treated as infinity: GT never sets it (nothing is greater than infinity) while LT
            # always does. GT/LT are also strict, so an equal timestamp must not set either.
            or (gt and (key.expireat is None or timestamp <= key.expireat))
            or (lt and key.expireat is not None and timestamp >= key.expireat)
        ):
            return 0
        key.expireat = timestamp
        return 1

    @command(name="DEL", fixed=(Key(),), repeat=(Key(),))
    def del_(self, *keys: CommandItem) -> int:
        return delete_keys(*keys)

    @command(name="DUMP", fixed=(Key(missing_return=None),))
    def dump(self, key: CommandItem) -> bytes | None:
        return dump_value(key.value)

    @command(name="EXISTS", fixed=(Key(),), repeat=(Key(),))
    def exists(self, *keys: CommandItem) -> int:
        ret = 0
        for key in keys:
            if key:
                ret += 1
        return ret

    def _clamp_relative_expiry(self, timestamp: float) -> float:
        """Clamp a relative expiry deadline to what the server is willing to store."""
        if self.server_type != "dragonfly":
            return timestamp
        return min(timestamp, self._db.time + _DRAGONFLY_MAX_EXPIRE_SECONDS)

    def _check_absolute_expiry(self, timestamp: float) -> None:
        """Reject an absolute expiry deadline the server considers too far in the future."""
        if self.server_type == "dragonfly" and timestamp > self._db.time + _DRAGONFLY_MAX_EXPIRE_SECONDS:
            raise SimpleError(msgs.EXPIRY_OUT_OF_RANGE_MSG)

    def _invalid_expire_in(self, name: str, when: int, unit_ms: int, relative: bool) -> str | None:
        """`name` if Redis rejects the expire time `when`, given in units of `unit_ms` milliseconds, else None.

        Mirrors the overflow checks of `expireGenericCommand`: the time, converted to milliseconds and offset by the
        current time when `relative`, must fit in a signed 64-bit integer. Dragonfly clamps or range-checks instead.
        """
        if self.server_type == "dragonfly":
            return None
        if unit_ms == 1000 and abs(when) > LLONG_MAX // 1000:
            return name
        basetime_ms = int(self._db.time * 1000) if relative else 0
        return name if when * unit_ms > LLONG_MAX - basetime_ms else None

    @command(name="EXPIRE", fixed=(Key(), Int), repeat=(bytes,))
    def expire(self, key: CommandItem, seconds: int, *args: bytes) -> int:
        invalid_in = self._invalid_expire_in("expire", seconds, 1000, relative=True)
        return self._expireat(key, self._clamp_relative_expiry(self._db.time + seconds), *args, invalid_in=invalid_in)

    @command(name="EXPIREAT", fixed=(Key(), Int), repeat=(bytes,))
    def expireat(self, key: CommandItem, timestamp: int, *args: bytes) -> int:
        self._check_absolute_expiry(float(timestamp))
        invalid_in = self._invalid_expire_in("expireat", timestamp, 1000, relative=False)
        return self._expireat(key, float(timestamp), *args, invalid_in=invalid_in)

    @command(name="KEYS", fixed=(bytes,))
    def keys(self, pattern: bytes) -> list[bytes]:
        if pattern == b"*":
            return list(self._db)
        else:
            regex = compile_pattern(pattern)
            return [key for key in self._db if regex.match(key)]

    @command(name="MOVE", fixed=(Key(), DbIndex))
    def move(self, key: CommandItem, db: int) -> int:
        if db == self._db_num:
            raise SimpleError(msgs.SRC_DST_SAME_MSG)
        if not key or key.key in self._server.dbs[db]:
            return 0
        # The stored item carries its expiry with it. The source key's watchers are told on writeback, but the
        # destination key changes behind the target database's back, so tell its watchers here.
        self._server.dbs[db][key.key] = self._server.dbs[self._db_num][key.key]
        self._server.dbs[db].notify_watch(key.key)
        key.value = None  # Causes deletion
        return 1

    @command(name="PERSIST", fixed=(Key(),))
    def persist(self, key: CommandItem) -> int:
        if key.expireat is None:
            return 0
        key.expireat = None
        return 1

    @command(name="PEXPIRE", fixed=(Key(), Int), repeat=(bytes,))
    def pexpire(self, key: CommandItem, ms: int, *args: bytes) -> int:
        invalid_in = self._invalid_expire_in("pexpire", ms, 1, relative=True)
        return self._expireat(
            key, self._clamp_relative_expiry(self._db.time + ms / 1000.0), *args, invalid_in=invalid_in
        )

    @command(name="PEXPIREAT", fixed=(Key(), Int), repeat=(bytes,))
    def pexpireat(self, key: CommandItem, ms_timestamp: int, *args: bytes) -> int:
        self._check_absolute_expiry(ms_timestamp / 1000.0)
        return self._expireat(key, ms_timestamp / 1000.0, *args)

    @command(name="PTTL", fixed=(Key(),))
    def pttl(self, key: CommandItem) -> int:
        return self._ttl(key, 1000.0)

    @command(name="EXPIRETIME", fixed=(Key(),))
    def expiretime(self, key: CommandItem) -> int:
        if key.value is None:
            return -2
        if key.expireat is None:
            return -1
        return int(key.expireat)

    @command(name="PEXPIRETIME", fixed=(Key(),))
    def pexpiretime(self, key: CommandItem) -> int:
        if key.value is None:
            return -2
        if key.expireat is None:
            return -1
        return int(key.expireat * 1000)

    @command(name="RANDOMKEY", fixed=())
    def randomkey(self) -> bytes | None:
        return self._db.random_key()

    @command(name="RENAME", fixed=(Key(), Key()))
    def rename(self, key: CommandItem, newkey: CommandItem) -> SimpleString:
        if not key:
            raise SimpleError(msgs.NO_KEY_MSG)
        if newkey.key != key.key:
            newkey.value = key.value
            newkey.expireat = key.expireat
            key.value = None
        return OK

    @command(name="RENAMENX", fixed=(Key(), Key()))
    def renamenx(self, key: CommandItem, newkey: CommandItem) -> int:
        if not key:
            raise SimpleError(msgs.NO_KEY_MSG)
        if newkey:
            return 0
        self.rename(key, newkey)
        return 1

    @command(name="RESTORE", fixed=(Key(), Int, bytes), repeat=(bytes,))
    def restore(self, key: CommandItem, ttl: int, value: bytes, *args: bytes) -> SimpleString:
        (replace, absttl, idletime, freq), _ = extract_args(args, ("replace", "absttl", "+idletime", "+freq"))
        # Neither is tracked, so they are only validated
        if idletime is not None and freq is not None:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if idletime is not None and idletime < 0:
            raise SimpleError(_RESTORE_INVALID_IDLETIME_MSG)
        if freq is not None and not 0 <= freq <= 255:
            raise SimpleError(_RESTORE_INVALID_FREQ_MSG)
        if key and not replace:
            raise SimpleError(msgs.RESTORE_KEY_EXISTS)
        if ttl < 0:
            raise SimpleError(msgs.RESTORE_INVALID_TTL_MSG)
        if not has_valid_checksum(value):
            raise SimpleError(msgs.RESTORE_INVALID_CHECKSUM_MSG)
        try:
            restored = load_value(value)
        except InvalidDumpError:
            raise SimpleError(_RESTORE_BAD_FORMAT_MSG) from None
        expireat = None if ttl == 0 else ttl / 1000 + (0 if absttl else self._db.time)
        if expireat is not None and expireat <= self._db.time:
            key.value = None  # it expired already, which leaves no key
            return OK
        key.value = restored
        key.expireat = expireat
        return OK

    @command(name="SCAN", fixed=(Int,), repeat=(bytes, bytes))
    def scan(self, cursor: int, *args: bytes) -> list[bytes | list[bytes]]:
        return self._scan(self._db, cursor, *args)

    @command(name="SORT", fixed=(Key(),), repeat=(bytes,))
    def sort(self, key: CommandItem, *args: bytes) -> int | list[Any]:
        return self._sort(key, args, allow_store=True)

    @command(name="SORT_RO", fixed=(Key(),), repeat=(bytes,))
    def sort_ro(self, key: CommandItem, *args: bytes) -> int | list[Any]:
        return self._sort(key, args, allow_store=False)

    def _sort(self, key: CommandItem, args: tuple[bytes, ...], allow_store: bool) -> int | list[Any]:
        if key.value is not None and not isinstance(key.value, (ExpiringMembersSet, RedisList, ZSet)):
            raise SimpleError(msgs.WRONGTYPE_MSG)
        ((_asc, desc, alpha, store, sortby, (limit_start, limit_count)), left_args) = extract_args(
            args,
            ("asc", "desc", "alpha", "*store", "*by", "++limit"),
            error_on_unexpected=False,
            left_from_first_unexpected=False,
        )
        if store is not None and not allow_store:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        limit_start = limit_start or 0
        limit_count = -1 if limit_count is None else limit_count
        dontsort = sortby is not None and b"*" not in sortby

        i = 0
        get = []
        while i < len(left_args):
            if casematch(left_args[i], b"get") and i + 1 < len(left_args):
                get.append(left_args[i + 1])
                i += 2
            else:
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        # A set has no order of its own, so where the result must be reproducible -- stored under a key, or returned to
        # a script -- redis sorts it lexicographically even when BY asks for no sorting.
        if (
            dontsort
            and isinstance(key.value, ExpiringMembersSet)
            and (store is not None or self._script_resp is not None)
            and self.server_type != "dragonfly"
        ):
            dontsort, alpha, sortby = False, True, None
        items = list(key.value) if key.value is not None else []

        # These transformations are based on the redis implementation, but changed to produce a half-open range.
        start = max(limit_start, 0)
        end = len(items) if limit_count < 0 else start + limit_count
        if start >= len(items):
            start = end = len(items) - 1
        end = min(end, len(items))

        if not get:
            get.append(b"#")
        if sortby is None:
            sortby = b"#"

        if not dontsort:

            def sort_key(val: bytes) -> bytes | BeforeAny:
                byval = self._lookup_key(val, sortby)
                if byval is None:
                    return BeforeAny()
                return byval

            def sort_key_score(val: bytes) -> tuple[float, bytes]:
                byval = self._lookup_key(val, sortby)
                score = SortFloat.decode(byval) if byval is not None else 0.0
                # Redis breaks ties on the element itself, while dragonfly sorts on the weight alone and so leaves
                # equally weighted elements in their order.
                return (score, b"") if self.server_type == "dragonfly" else (score, val)

            sort_func = sort_key if alpha else sort_key_score
            items.sort(key=sort_func, reverse=desc)
        # A `BY` pattern with no `*` means "don't sort": keep natural order (insertion order for lists, score order for
        # zsets) and only reverse when DESC is given. Dragonfly ignores DESC in this case.
        elif desc and isinstance(key.value, (RedisList, ZSet)) and self.server_type != "dragonfly":
            items.reverse()

        out: list[Any] = []
        # Dragonfly reports an unresolvable GET pattern as an empty string rather than nil.
        empty_get = store is not None or self.server_type == "dragonfly"
        for row in items[start:end]:
            for g in get:
                v = self._lookup_key(row, g)
                if v is None and empty_get:
                    v = b""
                out.append(v)
        if store is not None:
            item = CommandItem(store, self._db, item=self._db.get(store))
            item.value = RedisList(out)
            item.writeback()
            return len(out)
        else:
            return out

    @command(name="TOUCH", fixed=(Key(),), repeat=(Key(),))
    def touch(self, *keys: CommandItem) -> int:
        # Like EXISTS, it counts a key as often as it is given. There is no access time to update.
        return sum(1 for key in keys if key)

    @command(name="TTL", fixed=(Key(),))
    def ttl(self, key: CommandItem) -> int:
        return self._ttl(key, 1.0)

    @command(name="TYPE", fixed=(Key(),))
    def type_cmd(self, key: CommandItem) -> SimpleString:
        return self._key_value_type(key)

    @command(name="WAIT", fixed=(bytes, bytes))
    def wait(self, numreplicas: bytes, timeout: bytes) -> int:
        """There are never any replicas, so rather than wait for the timeout to pass this answers 0 at once."""
        if self.server_type == "kividb":
            return 0  # KiviDB does not look at the arguments
        replicas = Int.decode(numreplicas)
        if self.server_type == "dragonfly":
            if replicas < 0 or Int.decode(timeout) < 0:
                raise SimpleError(msgs.INVALID_INT_MSG)
            return 0
        if Int.decode(timeout, _WAIT_TIMEOUT_MSG) < 0:
            raise SimpleError(msgs.TIMEOUT_NEGATIVE_MSG)
        return 0

    # KiviDB has no UNLINK at all; DEL is the only way to remove a key there.
    @command(name="UNLINK", fixed=(Key(),), repeat=(Key(),), server_types=("redis", "valkey", "dragonfly"))
    def unlink(self, *keys: CommandItem) -> int:
        return delete_keys(*keys)

    @command(name="COPY", fixed=(Key(), Key()), repeat=(bytes,))
    def copy(self, key: CommandItem, newkey: CommandItem, *args: bytes) -> int:
        if self._server.server_type == "dragonfly" and any(casematch(arg, b"db") for arg in args):
            # Dragonfly's COPY has no DB option at all, so it never even parses the index.
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        (db_num, replace), _ = extract_args(args, ("+db", "replace"))
        if db_num is not None and not DbIndex.MIN_VALUE <= db_num <= DbIndex.MAX_VALUE:
            raise SimpleError(msgs.INVALID_DB_MSG)
        db_num = self._db_num if db_num is None else db_num
        if key.key == newkey.key and db_num == self._db_num:
            raise SimpleError(msgs.SRC_DST_SAME_MSG)
        if (newkey.key in self._server.dbs[db_num] and not replace) or (key.key not in self._server.dbs[self._db_num]):
            return 0

        # A time series refers to its database; share that rather than copy it.
        newkey.value = deepcopy(key.value, {id(db): db for db in self._server.dbs.values()})
        newkey.expireat = key.expireat
        newkey.db = self._server.dbs[db_num]  # where the item is stored once the command is done
        return 1
