"""The `bit` and `cmsgpack` libraries of Lua scripts, and `redis.sha1hex`."""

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
    "values,expected",
    [
        ("1, -1, 127, 128, -32, -33", [b"\x01", b"\xff", b"\x7f", b"\xcc\x80", b"\xe0", b"\xd0\xdf"]),
        ("200, -200, 70000", [b"\xcc\xc8", b"\xd1\xff\x38", b"\xce\x00\x01\x11\x70"]),
        ("5000000000, -5000000000", [b"\xcf\0\0\0\x01\x2a\x05\xf2\0", b"\xd3\xff\xff\xff\xfe\xd5\xfa\x0e\0"]),
        ("1.5, 0.1", [b"\xca\x3f\xc0\0\0", b"\xcb\x3f\xb9\x99\x99\x99\x99\x99\x9a"]),
        ("'a', string.rep('a', 40)", [b"\xa1a", b"\xd9\x28" + b"a" * 40]),
        ("true, false, nil, redis.call", [b"\xc3", b"\xc2", b"\xc0", b"\xc0"]),
        ("{}, {1, 2, 3}, {a=1}", [b"\x90", b"\x93\1\2\3", b"\x81\xa1a\1"]),
        ("{1, nil, 3}", [b"\x82\1\1\3\3"]),
        ("{" * 18 + "1" + "}" * 18, [b"\x91" * 16 + b"\xc0"]),
    ],
)
def test_cmsgpack_pack(r: ClientType, values: str, expected: list[bytes]):
    # Packing several values at once is the same as packing each and joining them
    assert r.eval(f"return cmsgpack.pack({values})", 0) == b"".join(expected)


@pytest.mark.parametrize("length", [31, 32, 255, 256, 65535, 65536])
def test_cmsgpack_round_trip_of_lengths(r: ClientType, length: int):
    script = """
    local text = cmsgpack.unpack(cmsgpack.pack(string.rep('x', ARGV[1])))
    local list = {}
    for i = 1, ARGV[1] do list[i] = i % 100 end
    local unpacked = cmsgpack.unpack(cmsgpack.pack(list))
    return {#text, #unpacked, unpacked[tonumber(ARGV[1])]}
    """
    assert r.eval(script, 0, length) == [length, length, length % 100]


def test_cmsgpack_unpack(r: ClientType):
    assert _eval_list(r, "cmsgpack.unpack(cmsgpack.pack(1, 'x', true, {1, 2}))") == [1, b"x", 1, [1, 2]]
    assert r.eval("return cmsgpack.unpack(cmsgpack.pack({a={b={1, 2}}})).a.b", 0) == [1, 2]
    assert r.eval("return tostring(cmsgpack.unpack(cmsgpack.pack(0.1)))", 0) == b"0.1"
    assert r.eval("return cmsgpack.unpack('')", 0) is None
    assert _eval_list(r, "cmsgpack.unpack_one(cmsgpack.pack(1, 2))") == [1, 1]
    assert _eval_list(r, "cmsgpack.unpack_one(cmsgpack.pack(1, 2), 1)") == [-1, 2]
    assert _eval_list(r, "cmsgpack.unpack_limit(cmsgpack.pack(1, 2, 3), 2)") == [2, 1, 2]
    assert _eval_list(r, "cmsgpack.unpack_limit(cmsgpack.pack(1, 2, 3), 2, 1)") == [-1, 2, 3]


@pytest.mark.parametrize(
    "call,error",
    [
        ("bit.band()", r"bad argument #1 to 'band' \(number expected, got no value\)"),
        ("bit.band('x', 1)", r"bad argument #1 to 'band' \(number expected, got string\)"),
        ("cmsgpack.pack()", r"bad argument #0 to 'pack' \(MessagePack pack needs input\.\)"),
        (r"cmsgpack.unpack('\146\1')", r"Missing bytes in input\."),
        (r"cmsgpack.unpack('\193')", r"Bad data format in input\."),
        ("cmsgpack.unpack_one('a', 5)", r"Start offset 5 greater than input length 1\."),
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
    redis.register_function('packed', function() return {cmsgpack.pack({1}), bit.bor(1, 2)} end)
    redis.register_function('bad', function() return bit.band() end)
    """
    r.function_load(code, replace=True)
    try:
        assert r.fcall("packed", 0) == [b"\x91\1", 3]
        with pytest.raises(RESPONSE_ERRORS, match="user_function:3: bad argument #1 to 'band'"):
            r.fcall("bad", 0)
    finally:
        r.function_delete("libraries")
