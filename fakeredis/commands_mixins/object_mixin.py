"""Commands about how a value is stored: OBJECT ENCODING.

fakeredis keeps plain Python objects, so the encoding is worked out from the value as it is now, with the limits of the
server's configuration. Redis also remembers how the value got there: a set that outgrew its listpack stays a hashtable
when it shrinks, and a string changed by APPEND is `raw` however short.
"""

from __future__ import annotations

from collections.abc import Collection

from fakeredis._command_args_parsing import Int
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._helpers import SimpleError
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import Array, ExpiringMembersSet, Hash, XStream, ZSet

# What a listpack takes besides its items
_LISTPACK_OVERHEAD = 7
# What the time a key expires at takes, where it is stored along with a short string
_EXPIRY_SIZE = 8


def _is_integer(value: bytes) -> bool:
    """Whether Redis stores the string as a 64-bit integer: only when printing the integer gives the same string."""
    try:
        return Int.encode(Int.decode(value)) == value
    except SimpleError:
        return False


class ObjectCommandsMixin(CommandsMixinBase):
    def _limit(self, name: bytes) -> int:
        try:
            return int(self._server.config_settings()[name])
        except (KeyError, ValueError):
            return 0

    def _fits_listpack(self, kind: bytes, count: int, items: Collection[bytes]) -> bool:
        prefix = kind + b"-max-" + (b"listpack" if self.version >= (7,) else b"ziplist")
        return count <= self._limit(prefix + b"-entries") and max(map(len, items), default=0) <= self._limit(
            prefix + b"-value"
        )

    def _string_encoding(self, key: bytes, value: bytes, expires: bool) -> bytes:
        if _is_integer(value):
            return b"int"
        size, limit = len(value), 44
        # Redis 8.2 and Valkey 8.1 store the key along with a short value, so its length counts too
        if self.server_type == "redis" and self.version >= (8, 2):
            size, limit = size + len(key), 41
            if expires and self.version < (8, 6):
                size += _EXPIRY_SIZE
        elif self.server_type == "valkey" and self.version >= (8, 1):
            size, limit = size + len(key), 113 if self.version >= (9, 1) else 41
            if expires:
                size += _EXPIRY_SIZE
            if self.version >= (9,) and len(key) >= 32:
                size += 2  # the longer header of a longer string
        return b"embstr" if size <= limit else b"raw"

    def _has_btree(self) -> bool:
        """Whether large sorted sets are B-trees rather than skiplists."""
        return (self.server_type == "redis" and self.version >= (8, 12)) or (
            self.server_type == "valkey" and self.version >= (9, 2)
        )

    def _encoding(self, item: CommandItem) -> bytes:
        key, value = item.key, item.value
        listpack = b"listpack" if self.version >= (7,) else b"ziplist"
        if isinstance(value, bytes):
            return self._string_encoding(key, value, item.expireat is not None)
        if isinstance(value, list):
            # Redis 7.2 is the first to keep a short list or set of strings in a single listpack
            size = _LISTPACK_OVERHEAD + sum(map(len, value))
            return b"listpack" if self.version >= (7, 2) and size <= 8192 else b"quicklist"
        if isinstance(value, Hash):
            fields = value.getall()
            if value.has_volatile_fields():
                if self.server_type == "valkey":
                    return b"hashtable"
                listpack = b"listpackex"
            return listpack if self._fits_listpack(b"hash", len(fields), [*fields, *fields.values()]) else b"hashtable"
        if isinstance(value, ExpiringMembersSet):
            members = list(value)
            if len(members) <= self._limit(b"set-max-intset-entries") and all(map(_is_integer, members)):
                return b"intset"
            if self.version >= (7, 2) and self._fits_listpack(b"set", len(members), members):
                return b"listpack"
            return b"hashtable"
        if isinstance(value, ZSet):
            if self._fits_listpack(b"zset", len(value), list(value)):
                return listpack
            return b"btree" if self._has_btree() else b"skiplist"
        if isinstance(value, XStream):
            return b"stream"
        if isinstance(value, Array):
            return b"sliced-array"
        return b"raw"  # HyperLogLog, and the types that come from modules

    @command(name="OBJECT ENCODING", fixed=(Key(),), server_types=("redis", "valkey", "kividb"))
    def object_encoding(self, key: CommandItem) -> bytes | None:
        return self._encoding(key) if key else None
