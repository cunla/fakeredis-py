from __future__ import annotations

from typing import Any, Callable

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Int, parse_random_count_args
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._helpers import OK, SimpleError, SimpleString, casematch
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import ExpiringMembersSet, HyperLogLog


def _calc_setop(op: Callable[..., Any], stop_if_missing: bool, key: CommandItem, *keys: CommandItem) -> Any:
    if stop_if_missing and not key.value:
        return set()
    value = key.value
    if not isinstance(value, ExpiringMembersSet):
        raise SimpleError(msgs.WRONGTYPE_MSG)
    ans = value.copy()
    for other in keys:
        value = other.value if other.value is not None else ExpiringMembersSet()
        if not isinstance(value, ExpiringMembersSet):
            raise SimpleError(msgs.WRONGTYPE_MSG)
        if stop_if_missing and not value:
            return set()
        ans = op(ans, value)
    return ans


def _setop(
    op: Callable[..., Any], stop_if_missing: bool, dst: CommandItem | None, key: CommandItem, *keys: CommandItem
) -> Any:
    """Apply one of SINTER[STORE], SUNION[STORE], SDIFF[STORE].

    If `stop_if_missing`, the output will be made an empty set as soon as an empty input set is encountered (use for
    SINTER[STORE]). May assume that `key` is a set (or empty), but `keys` could be anything.
    """
    ans = _calc_setop(op, stop_if_missing, key, *keys)
    if dst is None:
        return list(ans)
    else:
        dst.value = ans
        return len(dst.value)


def _parse_setop_card_args(args: tuple[bytes, ...], allow_approx: bool) -> tuple[tuple[bytes, ...], int]:
    """Parse the `numkeys key [key ...] [APPROX] [LIMIT limit]` arguments of SUNIONCARD and SDIFFCARD.

    Returns the keys and the limit (0 for none). Options may repeat, the last LIMIT winning.
    """
    numkeys = Int.decode(args[0], msgs.NUMKEYS_GREATER_THAN_ZERO_MSG)
    if numkeys < 1:
        raise SimpleError(msgs.NUMKEYS_GREATER_THAN_ZERO_MSG)
    if numkeys > len(args) - 1:
        raise SimpleError(msgs.TOO_MANY_KEYS_MSG)
    keys, options = args[1 : 1 + numkeys], args[1 + numkeys :]
    limit, i = 0, 0
    while i < len(options):
        if casematch(options[i], b"limit") and i + 1 < len(options):
            limit = Int.decode(options[i + 1], msgs.LIMIT_NEGATIVE_MSG)
            if limit < 0:
                raise SimpleError(msgs.LIMIT_NEGATIVE_MSG)
            i += 2
        elif allow_approx and casematch(options[i], b"approx"):
            i += 1  # The exact count is always within the approximation's error, so compute it exactly.
        else:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
    return keys, limit


class SetCommandsMixin(CommandsMixinBase):
    def _setop_card(self, op: Callable[..., Any], args: tuple[bytes, ...], allow_approx: bool) -> int:
        keys, limit = _parse_setop_card_args(args, allow_approx)
        items = [CommandItem(key, self._db, item=self._db.get(key), default=ExpiringMembersSet()) for key in keys]
        res = len(_calc_setop(op, False, *items))
        return res if limit == 0 else min(limit, res)

    @command(name="SUNIONCARD", fixed=(bytes, bytes), repeat=(bytes,), server_types=("redis",))
    def sunioncard(self, *args: bytes) -> int:
        """SUNIONCARD numkeys key [key ...] [APPROX] [LIMIT limit]"""
        return self._setop_card(lambda a, b: a | b, args, allow_approx=True)

    @command(name="SDIFFCARD", fixed=(bytes, bytes), repeat=(bytes,), server_types=("redis",))
    def sdiffcard(self, *args: bytes) -> int:
        """SDIFFCARD numkeys key [key ...] [LIMIT limit]"""
        return self._setop_card(lambda a, b: a - b, args, allow_approx=False)

    @command((Key(ExpiringMembersSet), bytes), (bytes,))
    def sadd(self, key: CommandItem, *members: bytes) -> int:
        old_size = len(key.value)
        key.value.update(members)
        key.updated()
        return len(key.value) - old_size

    @command((Key(ExpiringMembersSet),))
    def scard(self, key: CommandItem) -> int:
        return len(key.value)

    @command((Key(ExpiringMembersSet),), (Key(ExpiringMembersSet),))
    def sdiff(self, *keys: CommandItem) -> Any:
        return _setop(lambda a, b: a - b, False, None, *keys)

    @command((Key(), Key(ExpiringMembersSet)), (Key(ExpiringMembersSet),))
    def sdiffstore(self, dst: CommandItem, *keys: CommandItem) -> Any:
        return _setop(lambda a, b: a - b, False, dst, *keys)

    @command((Key(ExpiringMembersSet),), (Key(ExpiringMembersSet),))
    def sinter(self, *keys: CommandItem) -> Any:
        res = _setop(lambda a, b: a & b, True, None, *keys)
        return res

    @command((Int, bytes), (bytes,))
    def sintercard(self, numkeys: int, *args: bytes) -> int:
        if self.version < (7,):
            raise SimpleError(msgs.UNKNOWN_COMMAND_MSG.format("sintercard"))
        if numkeys < 1:
            if self.server_type != "dragonfly":
                raise SimpleError(msgs.NUMKEYS_GREATER_THAN_ZERO_MSG)
            raise SimpleError(msgs.INVALID_INT_MSG if numkeys < 0 else msgs.DRAGONFLY_AT_LEAST_ONE_KEY_MSG)
        limit = 0
        if len(args) >= 2 and casematch(args[-2], b"limit"):
            limit = Int.decode(args[-1])
            if limit < 0:
                raise SimpleError(
                    msgs.DRAGONFLY_LIMIT_NEGATIVE_MSG if self.server_type == "dragonfly" else msgs.LIMIT_NEGATIVE_MSG
                )
            args = args[:-2]
        if numkeys > len(args):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG if self.server_type == "dragonfly" else msgs.TOO_MANY_KEYS_MSG)
        elif numkeys < len(args):
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        keys = [CommandItem(args[i], self._db, item=self._db.get(args[i])) for i in range(numkeys)]
        # A key of another type is an error even if a key is missing, but a missing key
        # (in any position) is an empty set, so the intersection is empty.
        for key in keys:
            if key.value is not None and not isinstance(key.value, ExpiringMembersSet):
                raise SimpleError(msgs.WRONGTYPE_MSG)
        if any(key.value is None for key in keys):
            return 0

        res = _setop(lambda a, b: a & b, False, None, *keys)
        return len(res) if limit == 0 else min(limit, len(res))

    @command((Key(), Key(ExpiringMembersSet)), (Key(ExpiringMembersSet),))
    def sinterstore(self, dst: CommandItem, *keys: CommandItem) -> Any:
        return _setop(lambda a, b: a & b, True, dst, *keys)

    @command((Key(ExpiringMembersSet), bytes))
    def sismember(self, key: CommandItem, member: bytes) -> int:
        return int(member in key.value)

    @command((Key(ExpiringMembersSet), bytes), (bytes,))
    def smismember(self, key: CommandItem, *members: bytes) -> list[int]:
        return [self.sismember(key, member) for member in members]

    @command((Key(ExpiringMembersSet),))
    def smembers(self, key: CommandItem) -> list[bytes]:
        return list(key.value)

    @command((Key(ExpiringMembersSet), Key(), bytes))
    def smove(self, src: CommandItem, dst: CommandItem, member: bytes) -> int:
        src_exists = src.key in self._db
        dst_wrong_type = dst.value is not None and not isinstance(dst.value, ExpiringMembersSet)
        # Redis only looks at the destination once the source key exists, while dragonfly checks its type up front -- so
        # moving out of a missing set into a string fails there and answers 0 on redis.
        if dst_wrong_type and (src_exists or self.server_type == "dragonfly"):
            raise SimpleError(msgs.WRONGTYPE_MSG)
        if not src_exists or member not in src.value:
            return 0
        src.value.remove(member)
        src.updated()
        if dst.value is None:
            dst.update(ExpiringMembersSet())
        # A member already in the destination leaves it untouched, so its watchers are not told -- except on dragonfly,
        # which counts the destination as modified all the same.
        if member not in dst.value or self.server_type == "dragonfly":
            dst.value.add(member)
            dst.updated()
        return 1

    @command((Key(ExpiringMembersSet),), (Int,))
    def spop(self, key: CommandItem, count: int | None = None) -> bytes | list[bytes] | None:
        if count is None:
            if not key.value:
                return None
            item: bytes = key.value.pop_random()
            key.updated()
            return item
        else:
            if count < 0:
                # Dragonfly rejects the negative count while decoding it, so it reports the generic integer error rather
                # than redis' "must be positive".
                if self.server_type == "dragonfly":
                    raise SimpleError(msgs.INVALID_INT_MSG)
                raise SimpleError(msgs.INDEX_NEGATIVE_ERROR_MSG)
            items: list[bytes] = []
            for _ in range(min(count, len(key.value))):
                items.append(key.value.pop_random())
                key.updated()  # Inside the loop because redis special-cases count=0
            return items

    @command((Key(),), (bytes,))
    def srandmember(self, key: CommandItem, *args: bytes) -> bytes | list[bytes] | None:
        count, _ = parse_random_count_args("srandmember", args, None, self.server_type)
        members = key.value
        if members is not None and type(members) is not ExpiringMembersSet:  # checked after the arguments
            raise SimpleError(msgs.WRONGTYPE_MSG)
        if count is None:
            items: list[bytes] = members.random_members(1) if members is not None else []
            return items[0] if items else None
        if members is None:
            return []
        if count >= 0:
            return members.random_members(count)
        return members.random_members(-count, distinct=False)

    @command((Key(ExpiringMembersSet), bytes), (bytes,))
    def srem(self, key: CommandItem, *members: bytes) -> int:
        old_size = len(key.value)
        for member in members:
            key.value.discard(member)
        deleted = old_size - len(key.value)
        if deleted:
            key.updated()
        return deleted

    @command((Key(ExpiringMembersSet), Int), (bytes, bytes))
    def sscan(self, key: CommandItem, cursor: int, *args: bytes) -> Any:
        return self._scan(key.value, cursor, *args, scanned_key=key.key)

    @command((Key(ExpiringMembersSet),), (Key(ExpiringMembersSet),))
    def sunion(self, *keys: CommandItem) -> Any:
        return _setop(lambda a, b: a | b, False, None, *keys)

    @command((Key(), Key(ExpiringMembersSet)), (Key(ExpiringMembersSet),))
    def sunionstore(self, dst: CommandItem, *keys: CommandItem) -> Any:
        return _setop(lambda a, b: a | b, False, dst, *keys)

    # Hyperloglog commands
    # These are not quite the same as the real redis ones, which are approximate and store the results in a string.
    # Instead, a HyperLogLog keeps every element added, so counts are exact.

    @command((Key(HyperLogLog),), (bytes,), flags=msgs.FLAG_DO_NOT_CREATE)
    def pfadd(self, key: CommandItem, *elements: bytes) -> int:
        # Per the documentation: 1 if at least 1 HyperLogLog internal register was altered, 0 otherwise. Creating the
        # key counts as altering it, even with no elements.
        if key.value is None:
            key.value = HyperLogLog(elements)
            return 1
        if key.value.add(elements):
            key.updated()
            return 1
        return 0

    @command((Key(HyperLogLog),), (Key(HyperLogLog),), flags=msgs.FLAG_DO_NOT_CREATE)
    def pfcount(self, *keys: CommandItem) -> int:
        """Return the approximated cardinality of the set observed by the HyperLogLog at key(s)."""
        return len(set().union(*(key.value for key in keys if key)))

    @command((Key(HyperLogLog),), (Key(HyperLogLog),), flags=msgs.FLAG_DO_NOT_CREATE)
    def pfmerge(self, dest: CommandItem, *sources: CommandItem) -> SimpleString:
        """Merge the sources into dest, creating it if missing; an existing dest counts as one of the sources."""
        elements = set().union(*(source.value for source in sources if source))
        if dest.value is None:
            dest.value = HyperLogLog(elements)
        else:
            dest.value.add(elements)
            dest.updated()
        return OK
