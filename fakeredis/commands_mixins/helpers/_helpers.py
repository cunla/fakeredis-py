from __future__ import annotations


class SimpleString:
    def __init__(self, value: bytes) -> None:
        if not isinstance(value, bytes):
            raise TypeError("SimpleString value must be bytes")
        self.value = value

    @classmethod
    def decode(cls, value: bytes) -> bytes:
        return value

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.value!r})"


class PushMessage(list):  # type: ignore[type-arg]
    """A message the server sends a RESP3 client on its own account, rather than as the reply to a command.

    Everything pub/sub sends is one: published messages, and the confirmations of (un)subscribing.
    """


class NoResponse:
    """Returned by pub/sub commands to indicate that no response should be returned"""


OK = SimpleString(b"OK")

# Dragonfly stores at most 256MB in one string, where redis allows 512MB.
DRAGONFLY_MAX_STRING_SIZE = 2**28
MAX_STRING_SIZE = 512 * 1024 * 1024


def null_terminate(s: bytes) -> bytes:
    # Redis uses C functions on some strings, which means they stop at the first NULL.
    ind = s.find(b"\0")
    if ind > -1:
        return s[:ind].lower()
    return s.lower()


def casematch_any(a: bytes, *args: bytes) -> bool:
    return any(casematch(a, b) for b in args)


def casematch(a: bytes, b: bytes) -> bool:
    return null_terminate(a) == null_terminate(b)


def decode_command_bytes(s: bytes) -> str:
    return s.decode(encoding="utf-8", errors="replace").lower()


def fix_range(start: int, end: int, length: int) -> tuple[int, int]:
    # Redis handles negative slightly differently for zrange
    if start < 0:
        start = max(0, start + length)
    if end < 0:
        end += length
    if start > end or start >= length:
        return -1, -1
    end = min(end, length - 1)
    return start, end + 1


def fix_range_string(start: int, end: int, length: int) -> tuple[int, int]:
    # Negative number handling is based on the redis source code
    if 0 > start > end and end < 0:
        return -1, -1
    if start < 0:
        start = max(0, start + length)
    if end < 0:
        end = max(0, end + length)
    end = min(end, length - 1)
    return start, end + 1
