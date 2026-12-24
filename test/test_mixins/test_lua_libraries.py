"""The `bit` library of Lua scripts, and `redis.sha1hex`."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from fakeredis._typing import ClientType
from test.conftest import ServerDetails
from test.testtools import RESPONSE_ERRORS

_ = pytest.importorskip("lupa")

# KiviDB has libraries of its own by these names, which differ in many details
pytestmark = [pytest.mark.unsupported_server_types("kividb")]


def _eval_list(r: ClientType, values: str) -> Any:
    return r.eval("return {" + values + "}", 0)


def test_sha1hex(r: ClientType):
    empty = hashlib.sha1(b"").hexdigest().encode()
    assert _eval_list(r, "redis.sha1hex(''), redis.sha1hex(nil), redis.sha1hex({})") == [empty] * 3
    expected = [hashlib.sha1(text).hexdigest().encode() for text in (b"abc", b"12", b"0.1")]
    assert _eval_list(r, "redis.sha1hex('abc'), redis.sha1hex(12), redis.sha1hex(0.1)") == expected
    for args in ("", "'a', 'b'"):
        with pytest.raises(RESPONSE_ERRORS, match="wrong number of arguments"):
            r.eval(f"return redis.sha1hex({args})", 0)


@pytest.mark.parametrize(
    "values,expected",
    [
        ("bit.band(5, 3), bit.bor(5, 3), bit.bxor(5, 3), bit.bnot(0)", [1, 7, 6, -1]),
        ("bit.band(7), bit.band(7, 6, 12), bit.band('5', 3)", [7, 4, 1]),
        ("bit.lshift(1, 31), bit.lshift(1, 32), bit.rshift(-1, 28)", [-(2**31), 1, 15]),
        ("bit.arshift(-256, 4), bit.rol(1, 33), bit.ror(1, 1), bit.bswap(1)", [-16, 2, -(2**31), 2**24]),
        ("bit.tobit(4294967295), bit.tobit(2147483648), bit.tobit(1.5), bit.tobit(2.5)", [-1, -(2**31), 2, 2]),
        ("bit.tohex(255), bit.tohex(255, 4), bit.tohex(255, -4)", [b"000000ff", b"00ff", b"00FF"]),
        ("bit.tohex(-1), bit.tohex(1, 0)", [b"ffffffff", b""]),
    ],
)
def test_bit(r: ClientType, values: str, expected: list[Any]):
    assert _eval_list(r, values) == expected


@pytest.mark.parametrize(
    "call,error",
    [
        ("bit.band()", r"bad argument #1 to 'band' \(number expected, got no value\)"),
        ("bit.band('x', 1)", r"bad argument #1 to 'band' \(number expected, got string\)"),
    ],
)
def test_library_errors(r: ClientType, real_server_details: ServerDetails, call: str, error: str):
    # Dragonfly 1.40 counts one line too many, later versions do not
    line = "[23]" if real_server_details.server_type == "dragonfly" else "2"
    with pytest.raises(RESPONSE_ERRORS, match=f"user_script:{line}: {error}"):
        r.eval(f"local x = 1\nreturn {call}", 0)
    assert r.eval(f"local ok = pcall(function() return {call} end); return ok", 0) is None


@pytest.mark.supported_server_versions(min_redis_ver="7")
@pytest.mark.unsupported_server_types("dragonfly", "kividb")
def test_libraries_in_functions(r: ClientType):
    code = """#!lua name=libraries
    redis.register_function('packed', function() return {bit.bor(1, 2)} end)
    redis.register_function('bad', function() return bit.band() end)
    """
    r.function_load(code, replace=True)
    try:
        assert r.fcall("packed", 0) == [3]
        with pytest.raises(RESPONSE_ERRORS, match="user_function:3: bad argument #1 to 'band'"):
            r.fcall("bad", 0)
    finally:
        r.function_delete("libraries")
