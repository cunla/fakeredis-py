from __future__ import annotations

import threading
import time
from unittest import mock

import pytest
from redis.client import PubSub

import fakeredis
from fakeredis._typing import AsyncClientType, ClientType

# Dragonfly implements only the `Ex` event class (expired keyevents), enabled with the `--notify_keyspace_events=Ex`
# startup flag; `CONFIG SET notify-keyspace-events` always fails there.
pytestmark = pytest.mark.unsupported_server_types("dragonfly")


def wait_for_message(pubsub: PubSub, timeout: float = 0.5, ignore_subscribe_messages: bool = False):
    now = time.time()
    timeout = now + timeout
    while now < timeout:
        message = pubsub.get_message(ignore_subscribe_messages=ignore_subscribe_messages)
        if message is not None:
            return message
        time.sleep(0.01)
        now = time.time()
    return None


def test_keyspace_notifications_keyspace(r: ClientType):
    # Enable keyspace notifications in redis
    r.config_set("notify-keyspace-events", "KEA")

    p = r.pubsub()
    p.psubscribe("__keyspace@*__:*")

    msg1 = wait_for_message(p)

    assert msg1["type"] == "psubscribe"

    r.set("foo", "bar")

    msgs = []
    msg = wait_for_message(p, timeout=1.0)
    while msg is not None:
        msgs.append(msg)
        msg = wait_for_message(p, timeout=0.1)

    assert len(msgs) >= 1
    keyspace_msg = next((m for m in msgs if m["channel"] == b"__keyspace@2__:foo"), None)

    assert keyspace_msg is not None
    assert keyspace_msg["data"] == b"set"


def test_keyspace_notifications_event(r: ClientType):
    # Enable keyspace notifications in redis
    r.config_set("notify-keyspace-events", "KEA")

    p = r.pubsub()
    p.psubscribe("__keyevent@*__:*")

    msg1 = wait_for_message(p)
    assert msg1["type"] == "psubscribe"

    r.set("foo", "bar")

    msgs = []
    msg = wait_for_message(p, timeout=1.0)
    while msg is not None:
        msgs.append(msg)
        msg = wait_for_message(p, timeout=0.1)

    assert len(msgs) >= 1

    # We are using db=2 based on conftest.py
    keyevent_msg = next((m for m in msgs if m["channel"] == b"__keyevent@2__:set"), None)

    assert keyevent_msg is not None
    assert keyevent_msg["data"] == b"foo"


def _key_events(pubsub: PubSub, timeout: float = 0.3) -> list[tuple[bytes, bytes]]:
    """The events that arrive until there are none for `timeout` seconds."""
    events = []
    while (message := pubsub.get_message(timeout=timeout)) is not None:
        if message["type"] == "pmessage":
            events.append((message["channel"].split(b":", 1)[1], message["data"]))
    return events


@pytest.fixture
def events(r: ClientType):
    r.config_set("notify-keyspace-events", "KEA")
    pubsub = r.pubsub()
    pubsub.psubscribe("__keyevent@2__:*")
    assert pubsub.get_message(timeout=1)["type"] == "psubscribe"
    yield pubsub
    pubsub.close()


def test_expired_event_without_other_commands(r: ClientType, events: PubSub):
    r.set("foo", "bar", px=100)
    assert _key_events(events) == [(b"set", b"foo"), (b"expire", b"foo"), (b"expired", b"foo")]


def test_expired_event_while_waiting(r: ClientType, events: PubSub):
    r.set("foo", "bar")
    r.pexpire("foo", 200)
    assert [events.get_message(timeout=1)["channel"].split(b":")[1] for _ in range(2)] == [b"set", b"expire"]
    start = time.monotonic()
    message = events.get_message(timeout=5)
    assert (message["channel"], message["data"]) == (b"__keyevent@2__:expired", b"foo")
    assert 0.1 <= time.monotonic() - start < 2


def test_expired_event_comes_before_the_next_command(r: ClientType, events: PubSub):
    r.set("foo", "1", px=50)
    time.sleep(0.4)
    r.set("other", "1")
    r.set("foo", "2")
    assert _key_events(events) == [
        (b"set", b"foo"),
        (b"expire", b"foo"),
        (b"expired", b"foo"),
        (b"set", b"other"),
        (b"set", b"foo"),
    ]


def test_expired_event_on_the_keyspace_channel(r: ClientType):
    r.config_set("notify-keyspace-events", "KEA")
    pubsub = r.pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe("__keyspace@2__:foo")
    r.set("foo", "1", px=50)
    r.set("other", "1", px=50)
    events = []
    while (message := pubsub.get_message(timeout=0.3)) is not None or len(events) == 0:
        events.extend([message["data"]] if message is not None else [])
    assert events == [b"set", b"expire", b"expired"]
    pubsub.close()


@pytest.mark.parametrize("command", ["SETEX foo 100 1", "PSETEX foo 100000 1", "SET foo 1 EX 100"])
def test_expire_event_of_set(r: ClientType, events: PubSub, command: str):
    r.execute_command(*command.split())
    r.set("foo", "2", keepttl=True)
    assert _key_events(events, 0.1) == [(b"set", b"foo"), (b"expire", b"foo"), (b"set", b"foo")]


@pytest.mark.asyncio
async def test_expired_event_async(async_redis: AsyncClientType):
    await async_redis.config_set("notify-keyspace-events", "KEA")
    pubsub = async_redis.pubsub(ignore_subscribe_messages=True)
    await pubsub.psubscribe("__keyevent@*__:expired")
    await async_redis.set("foo", "bar", px=100)
    message = None
    for _ in range(20):
        message = message or await pubsub.get_message(timeout=0.2)
    assert message is not None
    assert message["data"] == b"foo"
    await pubsub.aclose() if hasattr(pubsub, "aclose") else await pubsub.close()


@pytest.mark.fake
def test_expired_event_wakes_a_listener_without_timeout():
    server = fakeredis.FakeServer()
    pubsub = fakeredis.FakeRedis(server=server).pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe("__keyevent@0__:expired")
    timer = threading.Timer(0.1, lambda: fakeredis.FakeRedis(server=server).set("foo", "bar", px=50))
    timer.start()
    assert next(message for message in pubsub.listen() if message is not None)["data"] == b"foo"
    timer.join()


@pytest.mark.fake
def test_expired_event_when_time_is_mocked():
    r = fakeredis.FakeRedis()
    pubsub = r.pubsub(ignore_subscribe_messages=True)
    pubsub.subscribe("__keyevent@0__:expired")
    r.set("foo", "bar", ex=1000)
    assert pubsub.get_message() is None
    now = time.time()
    with mock.patch("time.time", return_value=now + 1001):
        assert pubsub.get_message()["data"] == b"foo"
