from __future__ import annotations

from typing import Any

import pytest

from fakeredis._typing import ClientType
from test.conftest import ServerDetails
from test.testtools import RESPONSE_ERRORS, raw_command


def _encoding(r: ClientType, *command: Any) -> bytes:
    """The encoding of the key a command creates."""
    r.delete(command[1])
    raw_command(r, *command)
    return raw_command(r, "OBJECT", "ENCODING", command[1])


@pytest.mark.unsupported_server_types("dragonfly")
def test_object_encoding_of_strings(r: ClientType):
    for value in ("0", "123", "-5", str(2**63 - 1), str(-(2**63))):
        assert _encoding(r, "SET", "k", value) == b"int"
    for value in ("", "abc", "007", "+1", "-0", "1.5", " 1", str(2**63)):
        assert _encoding(r, "SET", "k", value) == b"embstr"
    assert _encoding(r, "SET", "k", "x" * 40) == b"embstr"
    assert _encoding(r, "SET", "k", "x" * 120) == b"raw"


@pytest.mark.supported_server_versions(min_redis_ver="8.2", min_valkey_ver="8.1")
@pytest.mark.unsupported_server_types("dragonfly", "kividb")
def test_object_encoding_of_strings_counts_the_key(r: ClientType, real_server_details: ServerDetails):
    is_valkey = real_server_details.server_type == "valkey"
    version = real_server_details.server_version
    limit = 113 if is_valkey and version >= (9, 1) else 41
    assert _encoding(r, "SET", "k", "x" * (limit - 1)) == b"embstr"
    assert _encoding(r, "SET", "k", "x" * limit) == b"raw"
    assert _encoding(r, "SET", "k" * 10, "x" * (limit - 10)) == b"embstr"
    assert _encoding(r, "SET", "k" * 10, "x" * (limit - 9)) == b"raw"
    # So does the time it expires at, on some versions
    expiring = limit - 8 if is_valkey or version < (8, 6) else limit
    assert _encoding(r, "SET", "k", "x" * (expiring - 1), "EX", 100) == b"embstr"
    assert _encoding(r, "SET", "k", "x" * expiring, "EX", 100) == b"raw"


@pytest.mark.supported_server_versions(min_valkey_ver="9")
@pytest.mark.unsupported_server_types("redis", "dragonfly", "kividb")
def test_object_encoding_of_strings_with_a_long_key(r: ClientType, real_server_details: ServerDetails):
    limit = 113 if real_server_details.server_version >= (9, 1) else 41
    assert _encoding(r, "SET", "k" * 31, "x" * (limit - 31)) == b"embstr"
    assert _encoding(r, "SET", "k" * 32, "x" * (limit - 34)) == b"embstr"
    assert _encoding(r, "SET", "k" * 32, "x" * (limit - 33)) == b"raw"


@pytest.mark.supported_server_versions(max_redis_ver="8.1", max_valkey_ver="8.0")
@pytest.mark.unsupported_server_types("dragonfly")
def test_object_encoding_of_strings_before_keys_were_embedded(r: ClientType):
    assert _encoding(r, "SET", "k" * 100, "x" * 44) == b"embstr"


@pytest.mark.supported_server_versions(min_redis_ver="7.2")
@pytest.mark.unsupported_server_types("dragonfly")
def test_object_encoding_of_collections(r: ClientType):
    assert _encoding(r, "RPUSH", "k", "a", "b") == b"listpack"
    assert _encoding(r, "RPUSH", "k", "x" * 9000) == b"quicklist"
    assert _encoding(r, "SADD", "k", *range(512)) == b"intset"
    assert _encoding(r, "SADD", "k", *range(513)) == b"hashtable"
    assert _encoding(r, "SADD", "k", "a", *range(127)) == b"listpack"
    assert _encoding(r, "SADD", "k", "a", *range(128)) == b"hashtable"
    assert _encoding(r, "SADD", "k", "x" * 64) == b"listpack"
    assert _encoding(r, "SADD", "k", "x" * 65) == b"hashtable"
    assert _encoding(r, "HSET", "k", "f", "x" * 64) == b"listpack"
    assert _encoding(r, "HSET", "k", "f", "x" * 65) == b"hashtable"
    assert _encoding(r, "HSET", "k", "x" * 65, "v") == b"hashtable"
    assert _encoding(r, "HSET", "k", *(i for n in range(512) for i in (n, "v"))) == b"listpack"
    assert _encoding(r, "HSET", "k", *(i for n in range(513) for i in (n, "v"))) == b"hashtable"
    assert _encoding(r, "ZADD", "k", *(i for n in range(128) for i in (n, n))) == b"listpack"
    assert _encoding(r, "XADD", "k", "*", "f", "v") == b"stream"
    assert _encoding(r, "PFADD", "k", "a") == b"raw"


@pytest.mark.supported_server_versions(max_redis_ver="6.2")
@pytest.mark.unsupported_server_types("valkey", "dragonfly", "kividb")
def test_object_encoding_of_collections_before_listpack(r: ClientType):
    assert _encoding(r, "RPUSH", "k", "a") == b"quicklist"
    assert _encoding(r, "SADD", "k", "a") == b"hashtable"
    assert _encoding(r, "SADD", "k", "1") == b"intset"
    assert _encoding(r, "HSET", "k", "f", "v") == b"ziplist"
    assert _encoding(r, "ZADD", "k", 1, "a") == b"ziplist"


@pytest.mark.unsupported_server_types("dragonfly")
@pytest.mark.supported_server_versions(max_redis_ver="8.11", max_valkey_ver="9.1")
def test_object_encoding_of_large_sorted_sets(r: ClientType):
    assert _encoding(r, "ZADD", "k", *(i for n in range(129) for i in (n, n))) == b"skiplist"


@pytest.mark.supported_server_versions(min_redis_ver="8.12", min_valkey_ver="9.2")
@pytest.mark.unsupported_server_types("dragonfly", "kividb")
def test_object_encoding_of_large_sorted_sets_as_btree(r: ClientType):
    assert _encoding(r, "ZADD", "k", *(i for n in range(129) for i in (n, n))) == b"btree"


@pytest.mark.supported_server_versions(min_redis_ver="7.4")
@pytest.mark.unsupported_server_types("valkey", "dragonfly")
def test_object_encoding_of_a_hash_with_field_expiry(r: ClientType):
    r.hset("k", "f", "v")
    raw_command(r, "HEXPIRE", "k", 100, "FIELDS", 1, "f")
    assert raw_command(r, "OBJECT", "ENCODING", "k") == b"listpackex"


@pytest.mark.supported_server_versions(min_redis_ver="8.8")
@pytest.mark.unsupported_server_types("valkey", "dragonfly", "kividb")
def test_object_encoding_of_an_array(r: ClientType):
    assert _encoding(r, "ARSET", "k", 0, "a") == b"sliced-array"


@pytest.mark.unsupported_server_types("dragonfly", "kividb")
@pytest.mark.supported_server_versions(min_redis_ver="7.2")
def test_object_encoding_follows_the_configuration(r: ClientType):
    r.config_set("hash-max-listpack-entries", 2)
    try:
        assert _encoding(r, "HSET", "k", "a", 1, "b", 2) == b"listpack"
        assert _encoding(r, "HSET", "k", "a", 1, "b", 2, "c", 3) == b"hashtable"
    finally:
        r.config_set("hash-max-listpack-entries", 512)


@pytest.mark.unsupported_server_types("dragonfly")
def test_object_encoding_missing_key(r: ClientType):
    assert raw_command(r, "OBJECT", "ENCODING", "nokey") is None


@pytest.mark.unsupported_server_types("dragonfly")  # which leaves out what is stored inline
def test_memory_usage(r: ClientType):
    assert r.memory_usage("nokey") is None
    r.set("short", "x" * 100)
    r.set("long", "x" * 10_000)
    assert 100 <= r.memory_usage("short") < r.memory_usage("long")
    assert r.memory_usage("long") >= 10_000


@pytest.mark.unsupported_server_types("dragonfly")
def test_memory_usage_of_collections(r: ClientType):
    r.rpush("list", *("x" * 50 for _ in range(100)))
    r.sadd("set", *(f"{i:050}" for i in range(100)))
    r.hset("hash", mapping={f"{i:025}": "v" * 25 for i in range(100)})
    r.zadd("zset", {f"{i:050}": i for i in range(100)})
    r.xadd("stream", {"f": "v" * 5000})
    for key in ("list", "set", "hash", "zset", "stream"):
        assert 5000 <= r.memory_usage(key) <= 50_000
        assert r.memory_usage(key, samples=0) >= 5000


@pytest.mark.unsupported_server_types("dragonfly")
def test_memory_usage_arguments_are_checked(r: ClientType):
    r.set("k", "v")
    for key in ("k", "nokey"):
        for args in (("FOO",), ("SAMPLES",), ("SAMPLES", -1), ("FOO", 1), ("SAMPLES", 1, 2)):
            with pytest.raises(RESPONSE_ERRORS, match="syntax error"):
                raw_command(r, "MEMORY", "USAGE", key, *args)
        with pytest.raises(RESPONSE_ERRORS, match="value is not an integer"):
            raw_command(r, "MEMORY", "USAGE", key, "SAMPLES", "x")
