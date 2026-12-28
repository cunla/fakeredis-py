from __future__ import annotations

import math
import sys
from abc import ABC, abstractmethod
from typing import Any, Callable

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Float, Int, extract_args
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem, delete_keys
from fakeredis._helpers import (
    DRAGONFLY_MAX_STRING_SIZE,
    MAX_STRING_SIZE,
    OK,
    SimpleError,
    SimpleString,
    casematch,
    fix_range_string,
)
from fakeredis._typing import VersionType
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import HyperLogLog

try:
    import xxhash
except ImportError:  # the `digest` extra is not installed
    xxhash = None  # type: ignore[assignment]

# INCREX options that take no value; every other option is followed by one.
_INCREX_FLAGS = {b"SATURATE", b"PERSIST", b"ENX", b"NX", b"XX"}


def _string_value(key: CommandItem) -> bytes | None:
    """The value of a key of any type if it is a string, which a HyperLogLog is as well."""
    if isinstance(key.value, HyperLogLog):
        return key.value.as_string()
    return key.value if isinstance(key.value, bytes) else None


def _lcs(s1: bytes, s2: bytes) -> tuple[int, bytes, list[Any]]:
    l1 = len(s1)
    l2 = len(s2)

    # Opt array to store the optimal solution value till ith and jth position for 2 strings
    opt: list[list[int]] = [[0] * (l2 + 1) for _ in range(l1 + 1)]

    # Pi array to store the direction when calculating the actual sequence
    pi: list[list[int]] = [[0] * (l2 + 1) for _ in range(l1 + 1)]

    # Algorithm to calculate the length of the longest common subsequence
    for r in range(1, l1 + 1):
        for c in range(1, l2 + 1):
            if s1[r - 1] == s2[c - 1]:
                opt[r][c] = opt[r - 1][c - 1] + 1
                pi[r][c] = 0
            elif opt[r][c - 1] >= opt[r - 1][c]:
                opt[r][c] = opt[r][c - 1]
                pi[r][c] = 1
            else:
                opt[r][c] = opt[r - 1][c]
                pi[r][c] = 2
    # Length of the longest common subsequence is saved at opt[n][m]

    # Algorithm to calculate the longest common subsequence using the Pi array
    # Also calculate the list of matches
    r, c = l1, l2
    result = ""
    matches = []
    s1ind, s2ind, curr_length = None, None, 0

    while r > 0 and c > 0:
        if pi[r][c] == 0:
            result = chr(s1[r - 1]) + result
            r -= 1
            c -= 1
            if curr_length == 0:
                # Going backwards, the first character of a match is its end
                s1ind, s2ind = r, c
            curr_length += 1
        elif pi[r][c] == 2:
            r -= 1
        else:
            c -= 1

        if pi[r][c] > 0 and curr_length > 0:
            matches.append([[r, s1ind], [c, s2ind], curr_length])
            s1ind, s2ind, curr_length = None, None, 0
    if curr_length:
        matches.append([[r, s1ind], [c, s2ind], curr_length])

    return opt[l1][l2], result.encode(), matches


class StringCommandsMixin(CommandsMixinBase, ABC):
    add_key_event: Callable[[bytes, bytes], None]

    @property
    @abstractmethod
    def version(self) -> VersionType:
        pass

    def _incrby(self, key: CommandItem, amount: int) -> int:
        c = Int.decode(key.get(b"0")) + amount
        key.update(self._encodeint(c))
        return c

    @command((Key(bytes), bytes))
    def append(self, key: CommandItem, value: bytes) -> int:
        old = key.get(b"")
        self._check_string_size(len(old) + len(value))
        key.update(key.get(b"") + value)
        return len(key.value)

    @command((Key(bytes),))
    def decr(self, key: CommandItem) -> int:
        return self._incrby(key, -1)

    @command((Key(bytes), Int))
    def decrby(self, key: CommandItem, amount: int) -> int:
        return self._incrby(key, -amount)

    def _digest(self, value: bytes) -> bytes:
        if xxhash is None:
            raise SimpleError(msgs.DIGEST_MISSING_XXHASH_MSG)
        return xxhash.xxh3_64_hexdigest(value).encode()

    def _valkey_delex(self, key: CommandItem, *args: bytes) -> int:
        """DELEX key <IFEQ | IFNE> value, as Valkey 9.2 has it.

        Unlike Redis, the condition is required, there are no digest conditions, and the condition is parsed before the
        key is looked at, so a bad one is a syntax error even on a missing key.
        """
        if len(args) != 2:
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("delex"))
        condition, operand = args
        if not (casematch(condition, b"ifeq") or casematch(condition, b"ifne")):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if not key:
            return 0
        value = _string_value(key)
        if value is None:
            raise SimpleError(msgs.WRONGTYPE_MSG)
        matched = (value == operand) == casematch(condition, b"ifeq")
        return delete_keys(key) if matched else 0

    @command(name="DELEX", fixed=(Key(),), repeat=(bytes,), server_types=("redis", "valkey"))
    def delex(self, key: CommandItem, *args: bytes) -> int:
        if self.version < ((9, 2) if self.server_type == "valkey" else (8, 4)):
            raise SimpleError(msgs.UNKNOWN_COMMAND_MSG.format("DELEX"))
        if self.server_type == "valkey":
            return self._valkey_delex(key, *args)
        if len(args) not in (0, 2):
            raise SimpleError(msgs.WRONG_ARGS_MSG6.format("delex"))
        if not key:
            return 0
        if len(args) == 0:
            return delete_keys(key)
        value = _string_value(key)
        if value is None:
            raise SimpleError(msgs.DELEX_NOT_STRING_MSG)
        condition, operand = args
        if casematch(condition, b"ifeq"):
            matched = value == operand
        elif casematch(condition, b"ifne"):
            matched = value != operand
        elif casematch(condition, b"ifdeq") or casematch(condition, b"ifdne"):
            # Only the length is validated; the comparison ignores case.
            if len(operand) != 16:
                raise SimpleError(msgs.DIGEST_INVALID_LENGTH_MSG)
            matched = (self._digest(value) == operand.lower()) == casematch(condition, b"ifdeq")
        else:
            raise SimpleError(msgs.DELEX_INVALID_CONDITION_MSG)
        return delete_keys(key) if matched else 0

    @command(name="DIGEST", fixed=(Key(bytes),), server_types=("redis",))
    def digest(self, key: CommandItem) -> bytes | None:
        if self.version < (8, 4):
            raise SimpleError(msgs.UNKNOWN_COMMAND_MSG.format("DIGEST"))
        if key.value is None:
            return None
        return self._digest(key.value)

    @command((Key(bytes),))
    def get(self, key: CommandItem) -> bytes:
        res: bytes = key.get(None)
        return res

    @command((Key(bytes),))
    def getdel(self, key: CommandItem) -> bytes:
        res: bytes = key.get(None)
        delete_keys(key)
        return res

    @command(name=["GETRANGE", "SUBSTR"], fixed=(Key(bytes), Int, Int))
    def getrange(self, key: CommandItem, start: int, end: int) -> bytes:
        value: bytes = key.get(b"")
        start, end = fix_range_string(start, end, len(value))
        return value[start:end]

    @command(fixed=(Key(bytes), bytes))
    def getset(self, key: CommandItem, value: bytes) -> bytes:
        old: bytes = key.value
        key.value = value
        return old

    @command(fixed=(Key(bytes), Int))
    def incrby(self, key: CommandItem, amount: int) -> int:
        return self._incrby(key, amount)

    @command(fixed=(Key(bytes),))
    def incr(self, key: CommandItem) -> int:
        return self._incrby(key, 1)

    def _increx_bound(self, raw: bytes | None, name: str, float_mode: bool, default: float) -> int | float:
        if raw is None:
            return default
        if float_mode:
            return Float.decode(raw, decode_error=msgs.INCREX_BOUND_NOT_FLOAT_MSG.format(name))
        return Int.decode(raw, decode_error=msgs.INCREX_BOUND_NOT_INTEGER_MSG.format(name))

    @staticmethod
    def _increx_has_repeated_option(args: tuple[bytes, ...]) -> bool:
        """Whether an INCREX option is given twice, which Redis and Valkey reject (e.g. `SATURATE SATURATE`)."""
        seen: set[bytes] = set()
        i = 0
        while i < len(args):
            option = args[i].upper()
            if option in seen:
                return True
            seen.add(option)
            i += 1 if option in _INCREX_FLAGS else 2
        return False

    @command(name="INCREX", fixed=(Key(bytes),), repeat=(bytes,), server_types=("redis", "valkey", "kividb"))
    def increx(self, key: CommandItem, *args: bytes) -> list[Any]:
        # KiviDB reports redis_version 7.0.15 but ships INCREX, so its support is keyed off the
        # server type rather than the version it claims.
        if self.server_type != "kividb" and self.version < ((9, 2) if self.server_type == "valkey" else (8, 8)):
            raise SimpleError(msgs.UNKNOWN_COMMAND_MSG.format("INCREX"))
        (byfloat, byint, saturate, lbound, ubound, ex, px, exat, pxat, persist, enx, nx, xx), _ = extract_args(
            args,
            (
                *("*byfloat", "*byint", "saturate", "*lbound", "*ubound", "+ex", "+px", "+exat", "+pxat", "persist"),
                *("enx", "nx", "xx"),
            ),
        )
        if byfloat is not None and byint is not None or self._increx_has_repeated_option(args):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        # Only Valkey has NX (increment only a missing key) and XX (only an existing one).
        if (nx or xx) and (self.server_type != "valkey" or (nx and xx)):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        expirations = [x for x in (ex, px, exat, pxat) if x is not None]
        if len(expirations) + (1 if persist else 0) > 1:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if enx and persist:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if enx and len(expirations) == 0:
            raise SimpleError(msgs.INCREX_ENX_REQUIRES_EXPIRATION_MSG)
        if (ex is not None and ex <= 0) or (px is not None and px <= 0):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("increx"))
        expire_time: float | None = None
        if exat is not None:
            expire_time = exat
        elif pxat is not None:
            expire_time = pxat / 1000.0
        elif ex is not None:
            expire_time = self._db.time + ex
        elif px is not None:
            expire_time = self._db.time + px / 1000.0
        if expire_time is not None and (expire_time <= 0 or expire_time * 1000 >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("increx"))

        float_mode = byfloat is not None
        # Note: real Redis uses long double in BYFLOAT mode; Python only has double.
        lower = self._increx_bound(lbound, "LBOUND", float_mode, -sys.float_info.max if float_mode else Int.MIN_VALUE)
        upper = self._increx_bound(ubound, "UBOUND", float_mode, sys.float_info.max if float_mode else Int.MAX_VALUE)
        if lower > upper:
            raise SimpleError(msgs.INCREX_LBOUND_GT_UBOUND_MSG)

        # The increment is checked before the stored value.
        amount = self._increx_bound(byfloat if float_mode else byint, "Increment", float_mode, 1)
        if float_mode and math.isinf(amount):
            raise SimpleError(msgs.INCREX_INFINITE_INCREMENT_MSG)
        current: int | float = Float.decode(key.get(b"0")) if float_mode else Int.decode(key.get(b"0"))
        result = current + amount
        out_of_bounds = result < lower or result > upper or (float_mode and not math.isfinite(result))
        if (nx and key) or (xx and not key) or (out_of_bounds and not saturate):
            # Skip the operation, leaving the key and its TTL untouched.
            if self._resp_version == 2 and float_mode:
                return [self._encodefloat(current, True), self._encodefloat(0.0, True)]
            return [current, 0]
        if out_of_bounds:
            result = min(max(result, lower), upper)
            amount = result - current
            if float_mode:
                if not math.isfinite(amount):
                    raise SimpleError(msgs.NONFINITE_MSG)
                # Real redis computes the saturated delta in long double; rounding to 15 significant digits hides the
                # artifacts of computing it in a 64-bit double (e.g. 7.4-5).
                amount = float(f"{amount:.15g}")
            elif not Int.valid(int(amount)):
                raise SimpleError(msgs.OVERFLOW_MSG)

        key.update(self._encodefloat(result, True) if float_mode else self._encodeint(result))  # type: ignore[arg-type]
        if persist:
            key.expireat = None
        elif expire_time is not None and not (enx and key.expireat is not None):
            key.expireat = expire_time
        if float_mode and self._resp_version == 2:
            return [self._encodefloat(result, True), self._encodefloat(amount, True)]
        return [result, amount]

    @command(fixed=(Key(bytes), Float))
    def incrbyfloat(self, key: CommandItem, amount: float) -> bytes | float:
        c = Float.decode(key.get(b"0")) + amount
        if not math.isfinite(amount):
            raise SimpleError(msgs.NONFINITE_MSG)
        encoded = self._encodefloat(c, True)
        key.update(encoded)
        # Redis replies with a bulk string, Dragonfly with a double.
        return c if self.server_type == "dragonfly" else encoded

    @command(fixed=(Key(),), repeat=(Key(),))
    def mget(self, *keys: CommandItem) -> list[bytes | None]:
        return [_string_value(key) for key in keys]

    @command((Key(), bytes), (Key(), bytes))
    def mset(self, *args: Any) -> SimpleString:
        for i in range(0, len(args), 2):
            args[i].value = args[i + 1]
        return OK

    @command((Key(), bytes), (Key(), bytes))
    def msetnx(self, *args: Any) -> int:
        for i in range(0, len(args), 2):
            if args[i]:
                return 0
        for i in range(0, len(args), 2):
            args[i].value = args[i + 1]
        return 1

    @command((Key(), Int, bytes))
    def psetex(self, key: CommandItem, ms: int, value: bytes) -> SimpleString:
        if ms <= 0 or self._db.time * 1000 + ms >= 2**63:
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("psetex"))
        key.value = value
        key.expireat = self._db.time + ms / 1000.0
        self.add_key_event(b"expire", key.key)
        return OK

    @command(name="SET", fixed=(Key(), bytes), repeat=(bytes,))
    def set_(self, key: CommandItem, value: bytes, *args: bytes) -> Any:
        (ex, px, exat, pxat, xx, nx, keepttl, get), _ = extract_args(
            args, ("+ex", "+px", "+exat", "+pxat", "xx", "nx", "keepttl", "get")
        )
        if ex is not None and (ex <= 0 or (self._db.time + ex) * 1000 >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("set"))
        if px is not None and (px <= 0 or self._db.time * 1000 + px >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("set"))
        if exat is not None and (exat <= 0 or exat * 1000 >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("set"))
        if pxat is not None and (pxat <= 0 or pxat >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("set"))

        if (xx and nx) or (sum(x is not None for x in [ex, px, exat, pxat]) + keepttl > 1):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if nx and get and self.version < (7,):
            # The command docs say this is allowed from Redis 7.0.
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        old_value = None
        if get:
            old_value = _string_value(key)
            if key and old_value is None:
                raise SimpleError(msgs.WRONGTYPE_MSG)

        if nx and key:
            return old_value
        if xx and not key:
            return old_value
        if not keepttl:
            key.value = value
        else:
            key.update(value)
        if exat is not None:
            key.expireat = exat
        if pxat is not None:
            key.expireat = pxat / 1000.0
        if ex is not None:
            key.expireat = self._db.time + ex
        if px is not None:
            key.expireat = self._db.time + px / 1000.0
        if any(expiry is not None for expiry in (ex, px, exat, pxat)):
            self.add_key_event(b"expire", key.key)
        return OK if not get else old_value

    @command((Key(), Int, bytes))
    def setex(self, key: CommandItem, seconds: int, value: bytes) -> SimpleString:
        if seconds <= 0 or (self._db.time + seconds) * 1000 >= 2**63:
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("setex"))
        key.value = value
        key.expireat = int(self._db.time + seconds)
        self.add_key_event(b"expire", key.key)
        return OK

    @command((Key(), bytes))
    def setnx(self, key: CommandItem, value: bytes) -> int:
        if key:
            return 0
        key.value = value
        return 1

    def _check_string_size(self, size: int) -> None:
        """Refuse a string the server under test would not store.

        Dragonfly caps a value at 256MB where redis allows 512MB, and words the refusal without redis'
        `(proto-max-bulk-len)`.
        """
        if self.server_type == "dragonfly":
            if size > DRAGONFLY_MAX_STRING_SIZE:
                raise SimpleError(msgs.DRAGONFLY_STRING_OVERFLOW_MSG)
        elif size > MAX_STRING_SIZE:
            raise SimpleError(msgs.STRING_OVERFLOW_MSG)

    @command((Key(bytes), Int, bytes))
    def setrange(self, key: CommandItem, offset: int, value: bytes) -> int:
        if offset < 0:
            raise SimpleError(msgs.INVALID_OFFSET_MSG)
        elif not value:
            return len(key.get(b""))
        self._check_string_size(offset + len(value))
        out = key.get(b"")
        if len(out) < offset:
            out += b"\x00" * (offset - len(out))
        out = out[0:offset] + value + out[offset + len(value) :]
        key.update(out)
        return len(out)

    @command((Key(bytes),))
    def strlen(self, key: CommandItem) -> int:
        return len(key.get(b""))

    @command((Key(bytes),), (bytes,))
    def getex(self, key: CommandItem, *args: bytes) -> Any:
        i, count_options, expire_time, diff = 0, 0, None, None

        while i < len(args):
            count_options += 1
            if casematch(args[i], b"ex") and i + 1 < len(args):
                diff = Int.decode(args[i + 1])
                expire_time = self._db.time + diff
                i += 2
            elif casematch(args[i], b"px") and i + 1 < len(args):
                diff = Int.decode(args[i + 1])
                expire_time = (self._db.time * 1000 + diff) / 1000.0
                i += 2
            elif casematch(args[i], b"exat") and i + 1 < len(args):
                expire_time = Int.decode(args[i + 1])
                i += 2
            elif casematch(args[i], b"pxat") and i + 1 < len(args):
                expire_time = Int.decode(args[i + 1]) / 1000.0
                i += 2
            elif casematch(args[i], b"persist"):
                expire_time = None
                i += 1
            else:
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if (expire_time is not None and (expire_time <= 0 or expire_time * 1000 >= 2**63)) or (
            diff is not None and (diff <= 0 or diff * 1000 >= 2**63)
        ):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG.format("getex"))
        if count_options > 1:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        if count_options > 0:
            key.expireat = None if expire_time is None else int(expire_time)
        return key.get(None)

    @command(fixed=(Key(bytes), Key(bytes)), repeat=(bytes,), server_types=("redis", "valkey", "kividb"))
    def lcs(self, k1: CommandItem, k2: CommandItem, *args: bytes) -> bytes | int | dict[bytes, Any]:
        s1 = k1.value or b""
        s2 = k2.value or b""

        (arg_idx, arg_len, arg_minmatchlen, arg_withmatchlen), _ = extract_args(
            args, ("idx", "len", "+minmatchlen", "withmatchlen")
        )
        if arg_idx and arg_len:
            raise SimpleError(msgs.LCS_CANT_HAVE_BOTH_LEN_AND_IDX)
        lcs_len, lcs_val, matches = _lcs(s1, s2)
        if not arg_idx and not arg_len:
            return lcs_val
        if arg_len:
            return lcs_len
        arg_minmatchlen = arg_minmatchlen if arg_minmatchlen else 0
        results: list[Any] = list(filter(lambda x: x[2] >= arg_minmatchlen, matches))
        if not arg_withmatchlen:
            results = [[x[0], x[1]] for x in results]
        return {b"matches": results, b"len": lcs_len}

    @command(name="MSETEX", fixed=(Int,), repeat=(bytes,))
    def msetex(self, num_keys: int, *args: Any) -> int:
        if num_keys <= 0:
            raise SimpleError("ERR invalid numkeys value")
        if len(args) < num_keys * 2:
            raise SimpleError("ERR wrong number of key-value pairs")
        mapping = {args[i]: args[i + 1] for i in range(0, num_keys * 2, 2)}
        args = args[num_keys * 2 :]
        (ex, px, exat, pxat, xx, nx, keepttl), _ = extract_args(
            args, ("+ex", "+px", "+exat", "+pxat", "xx", "nx", "keepttl")
        )
        if ex is not None and (ex <= 0 or (self._db.time + ex) * 1000 >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("msetex"))
        if px is not None and (px <= 0 or self._db.time * 1000 + px >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("msetex"))
        if exat is not None and (exat <= 0 or exat * 1000 >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("msetex"))
        if pxat is not None and (pxat <= 0 or pxat >= 2**63):
            raise SimpleError(msgs.INVALID_EXPIRE_MSG_REDIS_8.format("msetex"))

        if (xx and nx) or (sum(x is not None for x in [ex, px, exat, pxat]) + keepttl > 1):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)

        should_set = True
        for k in mapping:
            item = CommandItem(k, self._db, item=self._db.get(k))
            if nx and item.value is not None:
                should_set = False
                break
            if xx and item.value is None:
                should_set = False
                break
        if not should_set:
            return 0

        expireat = None
        if exat is not None:
            expireat = exat
        if pxat is not None:
            expireat = pxat / 1000.0
        if ex is not None:
            expireat = self._db.time + ex
        if px is not None:
            expireat = self._db.time + px / 1000.0

        for k, v in mapping.items():
            item = CommandItem(k, self._db, item=self._db.get(k))
            item.update(v)
            if not keepttl:
                item.expireat = expireat
            item.writeback()

        return 1
