"""Scripts come from the client, and must not get at Python or the operating system."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import redis

import fakeredis
from fakeredis import TcpFakeServer
from test.testtools import RESPONSE_ERRORS

pytest.importorskip("lupa")

pytestmark = pytest.mark.fake

# Each is an expression that is nil or an error in the sandbox.
_ESCAPES = [
    "python.eval('1')",
    "python.builtins",
    "rawget(_G, 'python')",
    "rawget(_G, 'debug')",
    "rawget(_G, 'io')",
    "rawget(_G, 'package')",
    "rawget(_G, 'require')",
    "rawget(_G, 'dofile')",
    "rawget(_G, 'loadfile')",
    "os.execute",
    "os.getenv",
    "os.exit",
    "redis.call.__globals__",
    "redis.sha1hex.__globals__",
    "redis.log.func",
    "cjson.null.__class__",
    "getmetatable(redis.call) or nil",
    "select(2, pcall(redis.call, 'NOPE')).__class__",
    "loadstring('return python')()",
    "loadstring('\\27Lua')",
    "load(function() return '\\27Lua' end)",
]


@pytest.mark.parametrize("expression", _ESCAPES)
def test_eval_sandbox(expression: str):
    r = fakeredis.FakeRedis()
    assert r.eval(f"local ok, value = pcall(function() return {expression} end) return ok and value ~= nil", 0) is None


@pytest.mark.parametrize("expression", _ESCAPES)
def test_function_sandbox(expression: str):
    r = fakeredis.FakeRedis()
    r.function_load(
        "#!lua name=lib\nredis.register_function('f', function()\n"
        f"local ok, value = pcall(function() return {expression} end) return ok and value ~= nil end)"
    )
    assert r.fcall("f", 0) is None


def test_compiled_script_is_refused():
    r = fakeredis.FakeRedis()
    with pytest.raises(RESPONSE_ERRORS, match="Error compiling script"):
        r.eval(b"\x1bLua", 0)
    sha1 = r.script_load(b"\x1bLua")
    with pytest.raises(RESPONSE_ERRORS, match="Error compiling script"):
        r.evalsha(sha1, 0)


def test_loading_source_code_works():
    r = fakeredis.FakeRedis()
    assert r.eval("return load(function() return nil end) and os.clock() * 0 + 1", 0) == 1
    assert r.eval("local p = {'return ', '2'} return load(function() return table.remove(p, 1) end)()", 0) == 2


@pytest.mark.parametrize("payload", ["python.eval(\"open({0!r}, 'w')\")", "os.execute('touch ' .. {0!r})"])
def test_script_sent_over_tcp_cannot_write_files(payload: str, tmp_path: Path):
    target = tmp_path / "created"
    server = TcpFakeServer(("127.0.0.1", 0))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = redis.Redis(host="127.0.0.1", port=server.server_address[1])
        with pytest.raises(redis.ResponseError):
            client.eval(payload.format(str(target)), 0)
        client.close()
    finally:
        server.shutdown()
        server.server_close()
    assert not target.exists()
