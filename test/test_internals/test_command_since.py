"""Commands that a server type only has from some version on: the `since` option of `@command`."""

from __future__ import annotations

from typing import Any

import pytest

import fakeredis
from fakeredis._commands import Signature
from fakeredis._core import ServerFeatures
from fakeredis._typing import ServerType
from test.conftest import ClientType
from test.testtools import RESPONSE_ERRORS

_NEVER = "0"


def _before(redis_ver: str, valkey_ver: str = _NEVER) -> pytest.MarkDecorator:
    """Run only against a Redis or Valkey that is older than the command: `max_*_ver` includes the version given."""
    return pytest.mark.supported_server_versions(max_redis_ver=redis_ver, max_valkey_ver=valkey_ver)


@pytest.mark.unsupported_server_types("dragonfly", "kividb")
@pytest.mark.parametrize(
    "command",
    [
        pytest.param(("SINTERCARD", 1, "key"), marks=_before("6.99")),
        pytest.param(("EVAL_RO", "return 1", 0), marks=_before("6.99")),
        pytest.param(("FCALL", "func", 0), marks=_before("6.99")),
        pytest.param(("FUNCTION", "LIST"), marks=_before("6.99")),
        pytest.param(("DIGEST", "key"), marks=_before("8.3", "100")),
        pytest.param(("DELEX", "key"), marks=_before("8.3", "9.1.99")),
        pytest.param(("INCREX", "key"), marks=_before("8.7", "9.1.99")),
        pytest.param(("XNACK", "key", "group", "SILENT", "IDS", 1, "1-1"), marks=_before("8.7", "100")),
        pytest.param(("XDELEX", "key", "IDS", 1, "1-1"), marks=_before(_NEVER, "9.1.99")),
        pytest.param(("XACKDEL", "key", "group", "IDS", 1, "1-1"), marks=_before(_NEVER, "9.1.99")),
    ],
    ids=lambda command: command[0],
)
def test_command_of_a_later_version(r: ClientType, command: tuple[Any, ...]):
    name = command[0].lower()
    with pytest.raises(RESPONSE_ERRORS, match=f"(?i)unknown command ['`]{name}['`]"):
        r.execute_command(*command)
    # Refused before its arguments are looked at
    with pytest.raises(RESPONSE_ERRORS, match=f"(?i)unknown command ['`]{name}['`]"):
        r.execute_command(command[0])
    # Refused when it is queued, so that the whole transaction is
    pipeline = r.pipeline()
    pipeline.set("foo", "bar")
    pipeline.execute_command(*command)
    with pytest.raises(RESPONSE_ERRORS):
        pipeline.execute()
    assert r.get("foo") is None


@pytest.mark.fake_only
@pytest.mark.parametrize(
    "command,server_type,version,known",
    [
        (("SINTERCARD", 1, "key"), "redis", (6, 2), False),
        (("SINTERCARD", 1, "key"), "redis", (7,), True),
        (("DELEX", "key"), "redis", (8, 2), False),
        (("DELEX", "key"), "redis", (8, 4), True),
        (("XDELEX", "key", "IDS", 1, "1-1"), "valkey", (9, 1), False),
        (("XDELEX", "key", "IDS", 1, "1-1"), "valkey", (9, 2), True),
        (("INCREX", "key"), "redis", (7, 0, 15), False),
        (("INCREX", "key"), "kividb", (7, 0, 15), True),
        (("FUNCTION", "NOSUCH"), "redis", (6, 2), False),
        (("FUNCTION", "NOSUCH"), "redis", (7,), True),
    ],
)
def test_command_by_server_type_and_version(
    command: tuple[Any, ...], server_type: ServerType, version: tuple[int, ...], known: bool
):
    r = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer(server_type=server_type, version=version))
    try:
        r.execute_command(*command)
        error = ""
    except RESPONSE_ERRORS as exc:
        error = str(exc)
    assert error.startswith(f"unknown command '{command[0].lower()}'") is not known


def _signature(**kwargs: Any) -> Signature:
    return Signature("cmd", "cmd", (), **kwargs)


def test_since_one_version_is_for_every_server_type():
    sig = _signature(server_types=("redis", "valkey"), since=(7,))
    assert not sig.exists_in(ServerFeatures("redis", (6, 2)))
    assert sig.exists_in(ServerFeatures("redis", (7,)))
    assert sig.exists_in(ServerFeatures("valkey", (8, 1)))
    assert not sig.exists_in(ServerFeatures("dragonfly", (7, 4)))


def test_since_leaves_out_server_types_that_always_had_the_command():
    sig = _signature(server_types=("redis", "kividb"), since={"redis": (8, 8)})
    assert not sig.exists_in(ServerFeatures("redis", (7, 0, 15)))
    assert sig.exists_in(ServerFeatures("kividb", (7, 0, 15)))


def test_since_refuses_a_server_type_without_the_command():
    with pytest.raises(TypeError, match="valkey"):
        _signature(server_types=("redis",), since={"valkey": (9, 2)})
