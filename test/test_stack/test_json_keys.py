"""JSON documents as keys: generic commands on them, and JSON commands on keys of other types."""

from __future__ import annotations

import json

import pytest

from fakeredis._typing import ClientType
from test.conftest import ServerDetails
from test.testtools import RESPONSE_ERRORS, raw_command

pytest.importorskip("jsonpath_ng")

pytestmark = [pytest.mark.unsupported_server_types("valkey")]

DOCUMENTS = ["[]", "{}", "false", "0", '""', "null", "[1]", '["a"]', '{"a":1}', '"abc"', "1.5"]


@pytest.mark.parametrize("document", DOCUMENTS)
def test_generic_commands(r: ClientType, document: str):
    raw_command(r, "JSON.SET", "doc", "$", document)
    assert r.exists("doc") == 1
    assert r.type("doc") == b"ReJSON-RL"
    assert r.ttl("doc") == -1
    assert r.expire("doc", 100)
    assert r.persist("doc")
    assert r.rename("doc", "renamed")
    assert r.copy("renamed", "copied")
    assert json.loads(raw_command(r, "JSON.GET", "copied")) == json.loads(document)
    assert sorted(r.keys()) == [b"copied", b"renamed"]
    assert r.delete("renamed", "copied") == 2
    assert r.exists("renamed") == 0


@pytest.mark.parametrize("document", DOCUMENTS)
def test_commands_of_other_types(r: ClientType, document: str):
    raw_command(r, "JSON.SET", "doc", "$", document)
    for command in (["GET", "doc"], ["LLEN", "doc"], ["LPUSH", "doc", "a"], ["HGETALL", "doc"], ["SMEMBERS", "doc"]):
        with pytest.raises(RESPONSE_ERRORS, match="WRONGTYPE|wrong kind of value"):
            raw_command(r, *command)


@pytest.mark.parametrize("document", DOCUMENTS)
def test_set_nx_xx_on_existing_document(r: ClientType, document: str):
    raw_command(r, "JSON.SET", "doc", "$", document)
    assert raw_command(r, "JSON.SET", "doc", "$", "2", "NX") is None
    assert json.loads(raw_command(r, "JSON.GET", "doc")) == json.loads(document)
    assert raw_command(r, "JSON.SET", "doc", "$", "2", "XX") in (b"OK", "OK", True)
    assert raw_command(r, "JSON.GET", "doc") == b"2"


@pytest.mark.parametrize(
    "command",
    [
        ("JSON.GET", "key"),
        ("JSON.DEL", "key", "$"),
        ("JSON.TYPE", "key"),
        ("JSON.CLEAR", "key"),
        ("JSON.STRLEN", "key", "$"),
        ("JSON.OBJKEYS", "key"),
        ("JSON.ARRAPPEND", "key", "$", "1"),
        pytest.param(
            ("JSON.MERGE", "key", "$", '{"a":1}'), marks=pytest.mark.supported_server_versions(min_redis_ver="7.1")
        ),
        ("JSON.SET", "key", "$.a", "1"),
    ],
)
def test_json_commands_on_other_types(r: ClientType, real_server_details: ServerDetails, command: tuple[str, ...]):
    is_redis = real_server_details.server_type == "redis"
    r.set("key", "value")
    with pytest.raises(
        RESPONSE_ERRORS, match="Existing key has wrong Redis type" if is_redis else "wrong kind of value"
    ):
        raw_command(r, *command)
    assert r.get("key") == b"value"


@pytest.mark.supported_server_versions(min_redis_ver="7.1")
@pytest.mark.unsupported_server_types("dragonfly", "valkey", "kividb")
def test_set_does_not_replace_other_types(r: ClientType):
    r.set("key", "value")
    for command in (("JSON.SET", "key", "$", "1"), ("JSON.MSET", "other", "$", "1", "key", "$", "1")):
        with pytest.raises(RESPONSE_ERRORS, match="Existing key has wrong Redis type"):
            raw_command(r, *command)
    assert r.get("key") == b"value"
    assert r.exists("other") == 0


def test_mget_of_missing_and_other_types(r: ClientType):
    r.set("string", "value")
    raw_command(r, "JSON.SET", "doc", "$", '{"a":null}')
    assert raw_command(r, "JSON.MGET", "doc", "string", "missing", ".a") == [b"null", None, None]


@pytest.mark.supported_server_versions(min_redis_ver="7.1")
def test_merge_creates_the_key(r: ClientType):
    raw_command(r, "JSON.MERGE", "doc", "$", '{"a":1}')
    assert r.json().get("doc") == {"a": 1}


def test_del_without_a_path(r: ClientType):
    raw_command(r, "JSON.SET", "doc", "$", "[]")
    assert raw_command(r, "JSON.DEL", "doc") == 1
    assert r.exists("doc") == 0
