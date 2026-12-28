"""What RESTORE accepts: the payloads of DUMP, and no other pickle."""

from __future__ import annotations

import hashlib
import os
import pickle
from pathlib import Path
from typing import Any

import pytest

import fakeredis
from test.testtools import RESPONSE_ERRORS

pytestmark = pytest.mark.fake


def _payload(value: Any) -> bytes:
    data = pickle.dumps(value)
    return hashlib.sha1(data).digest() + data


class _Calls:
    """Pickles as a call, which unpickling makes."""

    def __init__(self, func: Any, *args: Any) -> None:
        self.call = func, args

    def __reduce__(self) -> Any:
        return self.call


def test_restore_does_not_run_code(tmp_path: Path):
    r = fakeredis.FakeRedis()
    target = tmp_path / "created"
    calls = [_Calls(os.mkdir, str(target)), _Calls(eval, f"__import__('os').mkdir({str(target)!r})")]
    for call in calls:
        for value in (call, [call]):
            with pytest.raises(RESPONSE_ERRORS, match="Bad data format"):
                r.restore("key", 0, _payload(value))
    assert not target.exists()
    assert r.exists("key") == 0


def test_restore_does_not_read_files(tmp_path: Path):
    bloom = pytest.importorskip("probables").BloomFilter
    path = tmp_path / "filter"
    bloom(10, 0.01).export(path)
    with pytest.raises(RESPONSE_ERRORS, match="Bad data format"):
        fakeredis.FakeRedis().restore("key", 0, _payload([_Calls(bloom, None, None, str(path))]))


def test_restore_refuses_numpy_objects():
    np = pytest.importorskip("numpy")
    # An array of objects made from bytes: the client would choose the addresses of the objects
    for value in (_Calls(np.ndarray, (1,), "O", b"A" * 8), np.zeros(1)):
        with pytest.raises(RESPONSE_ERRORS, match="Bad data format"):
            fakeredis.FakeRedis().restore("key", 0, _payload([value]))


def test_vector_set_works_after_restore():
    pytest.importorskip("numpy")
    r = fakeredis.FakeRedis()
    for i in range(12):
        r.execute_command("VADD", "key", "VALUES", 2, i, 1, f"e{i}")
    r.execute_command("VREM", "key", "e3")
    r.restore("copy", 0, r.dump("key"))
    for key in ("key", "copy"):
        r.execute_command("VADD", key, "VALUES", 2, 1, 5, "new")
    commands = (
        ["VSIM", "{}", "VALUES", 2, 1, 1, "WITHSCORES"],
        ["VCARD", "{}"],
        ["VEMB", "{}", "e5"],
        ["VINFO", "{}"],
    )
    for command in commands:
        name, _, *args = command
        assert r.execute_command(name, "copy", *args) == r.execute_command(name, "key", *args)


@pytest.mark.parametrize("value", [1, "text", {"a": 1}, None, fakeredis.FakeServer], ids=str)
def test_restore_refuses_what_is_no_value(value: Any):
    with pytest.raises(RESPONSE_ERRORS, match="Bad data format"):
        fakeredis.FakeRedis().restore("key", 0, _payload(value))


def test_restore_refuses_a_malformed_pickle():
    data = b"not a pickle"
    with pytest.raises(RESPONSE_ERRORS, match="Bad data format"):
        fakeredis.FakeRedis().restore("key", 0, hashlib.sha1(data).digest() + data)


@pytest.mark.parametrize(
    "commands,read",
    [
        (["SET key 1"], "GET key"),
        (["RPUSH key a b"], "LRANGE key 0 -1"),
        (["SADD key a"], "SMEMBERS key"),
        (["HSET key a 1", "HEXPIRE key 100 FIELDS 1 a"], "HGETALL key"),
        (["ZADD key 1 a 2 b"], "ZRANGE key 0 -1 WITHSCORES"),
        (["XADD key 1-1 a 1", "XGROUP CREATE key g 0", "XREADGROUP GROUP g c STREAMS key >"], "XPENDING key g"),
        (["PFADD key a b"], "PFCOUNT key"),
        (["ARSET key 1 a"], "ARGET key 1"),
    ],
    ids=lambda x: x[0].split()[0] if isinstance(x, list) else None,
)
@pytest.mark.parametrize("protocol", [2, 3])
def test_round_trip(commands: list[str], read: str, protocol: int):
    _check_round_trip(commands, read, protocol)


@pytest.mark.parametrize(
    "module,commands,read",
    [
        ("jsonpath_ng", ['JSON.SET key $ {"a":[1,2.5,null]}'], "JSON.GET key"),
        ("probables", ["BF.ADD key a"], "BF.EXISTS key a"),
        ("probables", ["CF.ADD key a"], "CF.EXISTS key a"),
        ("probables", ["CMS.INITBYDIM key 10 5", "CMS.INCRBY key a 3"], "CMS.QUERY key a"),
        ("probables", ["TOPK.RESERVE key 3", "TOPK.ADD key a"], "TOPK.LIST key"),
        ("probables", ["TDIGEST.CREATE key", "TDIGEST.ADD key 1 2"], "TDIGEST.MAX key"),
        ("numpy", ["VADD key VALUES 2 1 2 a", "VADD key VALUES 2 2 1 b"], "VEMB key a"),
    ],
    ids=lambda x: x[0].split()[0] if isinstance(x, list) else None,
)
def test_round_trip_of_module_types(module: str, commands: list[str], read: str):
    pytest.importorskip(module)
    _check_round_trip(commands, read, 2)


def _check_round_trip(commands: list[str], read: str, protocol: int) -> None:
    r = fakeredis.FakeRedis(protocol=protocol)
    for command in commands:
        r.execute_command(*command.split())
    before = r.execute_command(*read.split())
    payload = r.dump("key")
    r.copy("key", "copy")
    r.delete("key")
    r.restore("key", 0, payload)
    assert r.execute_command(*read.split()) == before
    r.rename("copy", "key")
    assert r.execute_command(*read.split()) == before
