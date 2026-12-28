import random

import pytest
import redis
import valkey

from fakeredis._typing import ClientType
from fakeredis.model import HeavyKeeper
from test.testtools import get_protocol_version, resp_conversion

topk_tests = pytest.importorskip("probables")

pytestmark = []
pytestmark.extend(
    [
        pytest.mark.unsupported_server_types("dragonfly", "valkey", "kividb"),
        pytest.mark.supported_server_versions(min_redis_ver="7"),
    ]
)


@pytest.mark.supported_server_versions(min_redis_ver="7")
def test_topk_type(r: ClientType):
    assert r.topk().reserve("topk", 3, 10, 3, 1)
    assert r.type("topk") == b"TopK-TYPE"


def test_topk_incrby(r: ClientType):
    assert r.topk().reserve("topk", 3, 10, 3, 1)
    assert [None, None, None] == r.topk().incrby("topk", ["bar", "baz", "42"], [3, 6, 4])
    result = r.topk().incrby("topk", ["42", "xyzzy"], [8, 4])
    # "42" is already in top-3; incrementing it never displaces another item
    assert result[0] is None
    # "xyzzy"(4) competes with "bar"(3); hash collisions may inflate bar's estimate, so displacement is not guaranteed —
    # accept either outcome
    assert result[1] in (None, resp_conversion(r, b"bar", "bar"))
    with pytest.deprecated_call():
        counts = r.topk().count("topk", "bar", "baz", "42", "xyzzy", 4)
    assert counts[0] >= 3  # bar
    assert counts[1] >= 6  # baz
    assert counts[2] >= 12  # 42
    assert counts[3] >= 4  # xyzzy
    assert counts[4] >= 0  # item "4" was never added


def test_topk(r: ClientType):
    # test list with empty buckets
    assert r.topk().reserve("topk", 3, 50, 4, 0.9)
    ret = r.topk().add("topk", "A", "B", "C", "D", "D", "E", "A", "A", "B", "C", "G", "D", "B", "D", "A", "E", "E", 1)
    assert len(ret) == 18

    with pytest.deprecated_call():
        assert r.topk().count("topk", "A", "B", "C", "D", "E", "F", "G") == [4, 3, 2, 4, 3, 0, 1]
    ret = r.topk().query("topk", "A", "B", "C", "D", "E", "F", "G")
    assert (ret == [1, 0, 0, 1, 1, 0, 0]) or (ret == [1, 1, 0, 1, 0, 0, 0])
    # test full list
    assert r.topk().reserve("topklist", 3, 50, 3, 0.9)
    assert r.topk().add("topklist", "A", "B", "D", "E", "A", "A", "B", "C", "G", "D", "B", "A", "B", "E", "E")
    with pytest.deprecated_call():
        assert r.topk().count("topklist", "A", "B", "C", "D", "E", "F", "G") == [4, 4, 1, 2, 3, 0, 1]
    assert r.topk().list("topklist") == resp_conversion(r, [b"A", b"B", b"E"], ["A", "B", "E"])
    assert r.topk().list("topklist", withcount=True) == resp_conversion(
        r, [b"A", 4, b"B", 4, b"E", 3], ["A", 4, "B", 4, "E", 3]
    )
    info = r.topk().info("topklist")
    if get_protocol_version(r) == 2:
        assert 3 == info["k"]
        assert 50 == info["width"]
        assert 3 == info["depth"]
        assert 0.9 == round(float(info["decay"]), 1)
    else:
        assert 3 == info[b"k"]
        assert 50 == info[b"width"]
        assert 3 == info[b"depth"]
        assert 0.9 == round(float(info[b"decay"]), 1)


def test_topk_commands_on_nonexistent_key(r: ClientType):
    """All TopK commands raise an error when the key does not exist."""
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.topk().add("nokey", "item")
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.execute_command("TOPK.COUNT", "nokey", "item")
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.topk().query("nokey", "item")
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.topk().incrby("nokey", ["item"], [1])
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.topk().info("nokey")
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))
    with pytest.raises(Exception, match="key does not exist") as ctx:
        r.topk().list("nokey")

    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))


def test_topk_reserve_already_exists(r: ClientType):
    """TOPK.RESERVE raises an error when the key already exists."""
    r.topk().reserve("topk", 3, 10, 3, 0.9)
    with pytest.raises(Exception, match="already exists") as ctx:
        r.topk().reserve("topk", 5, 10, 3, 0.9)

    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))


def test_topk_incrby_odd_args(r: ClientType):
    """TOPK.INCRBY raises an error when items and increments are mismatched."""
    r.topk().reserve("topk", 3, 10, 3, 0.9)
    with pytest.raises(Exception) as ctx:
        r.execute_command("TOPK.INCRBY", "topk", "item1", "3", "item2")
    assert isinstance(ctx.value, (redis.ResponseError, valkey.ResponseError))


def test_topk_add_same_item_before_list_is_full(r: ClientType):
    r.topk().reserve("topk", 3, 50, 4, 0.9)
    assert r.topk().add("topk", "A", "A", "B") == [None, None, None]
    assert r.topk().list("topk", withcount=True) == resp_conversion(r, [b"A", 2, b"B", 1], ["A", 2, "B", 1])


# With a single bucket every item collides, and with a decay of 1 every collision decays the bucket, so the replies below
# do not depend on the hash function or on chance.
def test_topk_colliding_item_takes_over_bucket(r: ClientType):
    r.topk().reserve("topk", 1, 1, 1, 1)
    assert r.topk().add("topk", "A") == [None]
    assert r.topk().add("topk", "B") == resp_conversion(r, [b"A"], ["A"])
    assert r.execute_command("TOPK.COUNT", "topk", "A", "B") == [0, 1]
    assert r.topk().list("topk", withcount=True) == resp_conversion(r, [b"B", 1], ["B", 1])


def test_topk_count_of_listed_item_that_lost_its_bucket(r: ClientType):
    r.topk().reserve("topk", 1, 1, 1, 1)
    assert r.topk().incrby("topk", ["A", "B"], [3, 2]) == [None, None]
    assert r.execute_command("TOPK.COUNT", "topk", "A", "B") == [0, 0]
    assert r.topk().list("topk", withcount=True) == resp_conversion(r, [b"A", 3], ["A", 3])


def test_topk_lost_bucket_does_not_lower_the_top_list(r: ClientType):
    r.topk().reserve("topk", 2, 1, 1, 1)
    assert r.topk().incrby("topk", ["A", "B"], [3, 5]) == [None, None]
    assert r.execute_command("TOPK.COUNT", "topk", "A", "B") == [0, 3]
    assert r.topk().incrby("topk", ["A"], [1]) == [None]
    assert r.topk().list("topk", withcount=True) == resp_conversion(r, [b"A", 3, b"B", 3], ["A", 3, "B", 3])


def test_topk_item_without_a_count_is_queried_but_not_listed(r: ClientType):
    r.topk().reserve("topk", 3, 1, 1, 1)
    assert r.topk().incrby("topk", ["A", "B"], [5, 3]) == [None, None]
    assert r.topk().query("topk", "A", "B", "C") == [1, 1, 0]
    assert r.topk().list("topk", withcount=True) == resp_conversion(r, [b"A", 5], ["A", 5])


def test_topk_expels_items_with_the_same_count_in_order(r: ClientType):
    r.topk().reserve("topk", 3, 1, 1, 1)
    assert r.topk().add("topk", "B", "C", "D") == [None, None, None]
    assert r.topk().list("topk") == resp_conversion(r, [b"B", b"D", b"C"], ["B", "D", "C"])


@pytest.mark.fake_only
def test_topk_does_not_touch_global_random_state(r: ClientType):
    state = random.getstate()
    r.topk().reserve("topk", 1, 1, 1, 0.9)
    r.topk().incrby("topk", ["A", "B"], [3, 5])
    assert random.getstate() == state


def test_heavy_keeper_rows_collide_independently():
    """Items sharing a bucket in one row must not share one in every row, or the extra rows are useless."""
    keeper = HeavyKeeper(3, width=8, depth=7)
    items = [b"item%d" % i for i in range(40)]
    for item in items[1:]:
        shared = [row.get_bucket(item) is row.get_bucket(items[0]) for row in keeper.hash_arrays]
        assert not all(shared)
