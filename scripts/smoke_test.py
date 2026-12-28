"""Runs a few commands of each kind, on a Python version the test suite does not support (see test-no-matrix.yml)."""

import redis

import fakeredis


def main() -> None:
    r = fakeredis.FakeRedis()
    r.set("string", "1", ex=100)
    assert r.incr("string") == 2
    r.rpush("list", 1, 2)
    assert r.lrange("list", 0, -1) == [b"1", b"2"]
    r.hset("hash", mapping={"a": 1})
    r.sadd("set", 1)
    r.zadd("zset", {"a": 1})
    r.xadd("stream", {"a": 1})
    for key in ("string", "list", "hash", "set", "zset", "stream"):
        r.restore("copy", 0, r.dump(key), replace=True)
        assert r.type("copy") == r.type(key)
    assert len(list(r.scan_iter())) == 7
    with r.pipeline() as p:
        p.watch("string")
        p.multi()
        p.get("string")
        assert p.execute() == [b"2"]
    try:
        r.execute_command("EXEC", "foo")
    except redis.exceptions.ExecAbortError:
        pass
    else:
        raise AssertionError("EXEC with an argument is an error")


if __name__ == "__main__":
    main()
