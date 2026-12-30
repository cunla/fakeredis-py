"""`RedisList`, the value of a list key: it behaves as a plain list, and both of its ends are cheap to change."""

import copy
import pickle
import random
import time

import pytest

import fakeredis
from fakeredis.model import RedisList, dump_value, load_value


def _changed_at_random(rng: random.Random, steps: int) -> "tuple[RedisList, list[bytes]]":
    """A list after random changes, along with a plain list that had the same ones."""
    actual, expected = RedisList(), []
    for step in range(steps):
        values = [b"%d" % rng.randrange(20) for _ in range(rng.randrange(4))]
        count = rng.randrange(6)
        index = rng.randrange(len(expected) + 1)
        change = rng.choice(("push_left", "push_right", "pop_left", "pop_right", "insert", "set", "remove"))
        if change == "push_left":
            actual.push_left(values)
            expected[:0] = values[::-1]
        elif change == "push_right":
            actual.push_right(values)
            expected.extend(values)
        elif change == "pop_left":
            assert actual.pop_left(count) == expected[:count]
            del expected[:count]
        elif change == "pop_right":
            assert actual.pop_right(count) == expected[::-1][:count]
            del expected[max(len(expected) - count, 0) :]
        elif change == "insert":
            actual.insert(index, b"new%d" % step)
            expected.insert(index, b"new%d" % step)
        elif change == "set" and index < len(expected):
            actual[index - len(expected)] = b"set%d" % step
            expected[index - len(expected)] = b"set%d" % step
        elif change == "remove" and index < len(expected):
            del actual[index]
            del expected[index]
        assert list(actual) == expected
    return actual, expected


@pytest.mark.parametrize("seed", range(20))
def test_reads_match_a_plain_list(seed: int):
    rng = random.Random(seed)
    actual, expected = _changed_at_random(rng, 200)
    size = len(expected)
    assert len(actual) == size
    assert bool(actual) == bool(expected)
    assert list(reversed(actual)) == expected[::-1]
    for index in range(-size, size):
        assert actual[index] == expected[index]
    for index in (size, -size - 1):
        with pytest.raises(IndexError):
            actual[index]
        with pytest.raises(IndexError):
            actual[index] = b"x"
    for start in range(-size - 1, size + 2):
        for stop in (*range(-size - 1, size + 2), None):
            assert actual[start:stop] == expected[start:stop]
    for value in set(expected):
        assert actual.index(value) == expected.index(value)
    with pytest.raises(ValueError):
        actual.index(b"missing")


def test_a_copy_is_independent():
    original = RedisList([b"b", b"c"])
    original.push_left([b"a"])
    duplicate = copy.deepcopy(original)
    duplicate.push_left([b"x"])
    duplicate.push_right([b"y"])
    assert list(original) == [b"a", b"b", b"c"]
    assert list(duplicate) == [b"x", b"a", b"b", b"c", b"y"]


def test_a_dump_holds_a_plain_list():
    """As it did before there was a RedisList, so that dumps can be restored by older versions and the other way round."""
    value = RedisList([b"b", b"c"])
    value.push_left([b"a"])
    payload = dump_value(value)
    assert pickle.loads(payload[20:]) == [b"a", b"b", b"c"]
    restored = load_value(payload)
    assert type(restored) is RedisList
    assert list(restored) == [b"a", b"b", b"c"]


def _best_time(func, repeat: int = 200) -> float:
    best = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        func()
        best = min(best, time.perf_counter() - start)
    return best


def test_the_head_of_a_long_list_is_as_cheap_as_its_tail():
    r = fakeredis.FakeRedis()
    r.rpush("long", *range(1_000_000))

    def head():
        r.lpush("long", "x")
        r.lpop("long")

    def tail():
        r.rpush("long", "x")
        r.rpop("long")

    # Shifting a million elements made the head about ten times as slow.
    assert _best_time(head) < 3 * _best_time(tail)


@pytest.mark.parametrize("seed", range(5))
def test_remove(seed: int):
    rng = random.Random(seed)
    for _ in range(100):
        actual, expected = _changed_at_random(rng, 20)
        count = rng.randrange(-4, 5)
        value = rng.choice(expected) if expected else b"1"
        matches = [i for i, item in enumerate(expected) if item == value]
        removed = matches[count:] if count < 0 else matches[: count or None]
        assert actual.remove(value, count) == len(removed)
        assert list(actual) == [item for i, item in enumerate(expected) if i not in removed]
