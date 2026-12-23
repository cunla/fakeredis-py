"""Tests for Redis Array commands (AR*)."""

from typing import Any

import pytest

from fakeredis._typing import ClientType
from test import testtools
from test.testtools import RESPONSE_ERRORS, raw_command, resp_conversion

pytestmark = [
    pytest.mark.supported_server_versions(min_redis_ver="8.8"),
    testtools.run_test_if_redispy_ver("gte", "8.0"),
    pytest.mark.unsupported_server_types("valkey"),
]
# KiviDB has the array commands too, but differs in the details: errors, limits and number formatting among them
redis_only = pytest.mark.unsupported_server_types("valkey", "kividb")
try:
    from redis.commands.core import ArrayAggregateOperations, ArrayPredicateType
except ImportError:
    pytest.skip("Array commands are not supported in this redis-py version", allow_module_level=True)

# ── ARSET / ARGET ──────────────────────────────────────────────────────────────


def test_arset_single(r: ClientType):
    assert r.arset("arr", 0, "hello") == 1
    assert r.arget("arr", 0) == b"hello"


def test_arset_multi(r: ClientType):
    assert r.arset("arr", 2, "a", "b", "c") == 3
    assert r.arget("arr", 2) == b"a"
    assert r.arget("arr", 3) == b"b"
    assert r.arget("arr", 4) == b"c"


def test_arset_update_returns_zero(r: ClientType):
    r.arset("arr", 0, "first")
    r.arset("arr", 0, "first")
    assert r.arset("arr", 0, "second") == 0
    assert r.arget("arr", 0) == b"second"


def test_arget_missing_key(r: ClientType):
    assert r.arget("nokey", 0) is None


def test_arget_missing_index(r: ClientType):
    r.arset("arr", 0, "x")
    assert r.arget("arr", 5) is None


@pytest.mark.parametrize("index", ["-1", "x", "", "1 ", "1.0", str(2**64 - 1), str(2**64)])
@redis_only
def test_invalid_index(r: ClientType, index: str):
    r.arset("arr", 0, "a", "b")
    for key in ("arr", "nokey"):
        for command in (
            ("ARSET", key, index, "v"),
            ("ARMSET", key, 0, "v", index, "v"),
            ("ARGET", key, index),
            ("ARMGET", key, 0, index),
            ("ARDEL", key, 0, index),
            ("ARDELRANGE", key, 0, index),
            ("ARGETRANGE", key, 0, index),
            ("ARSCAN", key, index, 1),
            ("ARGREP", key, index, "+", "MATCH", "a"),
            ("AROP", key, 0, index, "SUM"),
        ):
            with pytest.raises(RESPONSE_ERRORS, match="invalid array index"):
                raw_command(r, *command)
    assert r.armget("arr", 0, 1) == [b"a", b"b"]
    assert r.exists("nokey") == 0


@redis_only
def test_index_forms(r: ClientType):
    r.arset("arr", 0, "a", "b")
    for index in ("1", "+1", "01", " 1"):
        assert raw_command(r, "ARGET", "arr", index) == b"b"


def _index(value: Any) -> int:
    """An index in a reply: RESP2 has no integers above 2**63 - 1, so those come as strings."""
    return int(value)


@redis_only
def test_largest_index(r: ClientType):
    last = 2**64 - 2
    assert r.arset("arr", last, "z") == 1
    assert r.arget("arr", last) == b"z"
    assert _index(r.arlen("arr")) == last + 1
    assert [_index(index) for index, _ in r.arscan("arr", 0, last)] == [last]
    assert [_index(index) for index in raw_command(r, "ARGREP", "arr", "-", "+", "MATCH", "z")] == [last]
    big = resp_conversion(r, last + 1, str(last + 1).encode())
    assert raw_command(r, "ARLEN", "arr") == big
    with pytest.raises(RESPONSE_ERRORS, match="array index overflow"):
        r.arset("arr", last, "y", "x")
    assert r.arget("arr", last) == b"z"


@redis_only
def test_insert_past_the_largest_index(r: ClientType):
    last = 2**64 - 2
    r.arset("arr", 0, "a")
    assert r.arseek("arr", last) == 1
    with pytest.raises(RESPONSE_ERRORS, match="insert index overflow"):
        r.arinsert("arr", "y", "z")
    assert _index(r.arinsert("arr", "z")) == last
    assert r.arnext("arr") is None
    with pytest.raises(RESPONSE_ERRORS, match="insert index overflow"):
        r.arinsert("arr", "z")


# ── ARMSET / ARMGET ────────────────────────────────────────────────────────────


def test_armset_armget(r: ClientType):
    assert r.armset("arr", {0: "alpha", 5: "beta", 100: "gamma"}) == 3
    assert r.armget("arr", 0, 5, 100, 3) == [b"alpha", b"beta", b"gamma", None]


def test_armget_missing_key(r: ClientType):
    assert r.armget("nokey", 0, 1) == [None, None]


# ── ARLEN / ARCOUNT ───────────────────────────────────────────────────────────


def test_arlen_arcount(r: ClientType):
    r.arset("arr", 0, "a")
    r.arset("arr", 5, "b")
    assert r.arlen("arr") == 6  # max_index=5, 5+1=6
    assert r.arcount("arr") == 2


def test_arlen_arcount_missing(r: ClientType):
    assert r.arlen("nokey") == 0
    assert r.arcount("nokey") == 0


# ── ARDEL ─────────────────────────────────────────────────────────────────────


def test_ardel(r: ClientType):
    r.arset("arr", 0, "a")
    r.arset("arr", 1, "b")
    r.arset("arr", 2, "c")
    assert r.ardel("arr", 1) == 1
    assert r.arget("arr", 1) is None
    assert r.arcount("arr") == 2


def test_ardel_multi(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 2: "c"})
    assert r.ardel("arr", 0, 2) == 2
    assert r.arcount("arr") == 1


def test_ardel_missing_index(r: ClientType):
    r.arset("arr", 0, "x")
    assert r.ardel("arr", 99) == 0


def test_ardel_missing_key(r: ClientType):
    assert r.ardel("nokey", 0) == 0


# ── ARDELRANGE ────────────────────────────────────────────────────────────────


def test_ardelrange(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 2: "c", 3: "d", 4: "e"})
    assert r.ardelrange("arr", (1, 3)) == 3
    assert r.arcount("arr") == 2
    assert r.arget("arr", 0) == b"a"
    assert r.arget("arr", 4) == b"e"


def test_ardelrange_multi_ranges(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 2: "c", 3: "d", 4: "e"})
    assert r.ardelrange("arr", (0, 1), (3, 4)) == 4


def test_ardelrange_missing_key(r: ClientType):
    assert r.ardelrange("nokey", (0, 5)) == 0


# ── ARGETRANGE ────────────────────────────────────────────────────────────────


def test_argetrange_forward(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 3: "d"})
    result = r.argetrange("arr", 0, 3)
    assert result == [b"a", b"b", None, b"d"]


def test_argetrange_reverse(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 2: "c"})
    result = r.argetrange("arr", 2, 0)
    assert result == [b"c", b"b", b"a"]


def test_argetrange_missing_key(r: ClientType):
    assert r.argetrange("nokey", 0, 5) == [None, None, None, None, None, None]


def test_argetrange_too_long(r: ClientType):
    r.arset("arr", 0, "a")
    for key in ("arr", "nokey"):
        for start, end in ((0, 1_000_000), (1_000_000, 0), (0, 2**64 - 2)):
            with pytest.raises(RESPONSE_ERRORS, match="range exceeds maximum of 1000000 items"):
                r.argetrange(key, start, end)


# ── ARINSERT / ARNEXT / ARSEEK ────────────────────────────────────────────────


def test_arinsert_basic(r: ClientType):
    assert r.arinsert("arr", "alpha") == 0
    assert r.arinsert("arr", "beta") == 1
    assert r.arinsert("arr", "gamma") == 2
    assert r.arget("arr", 0) == b"alpha"
    assert r.arget("arr", 1) == b"beta"
    assert r.arget("arr", 2) == b"gamma"


def test_arinsert_multi(r: ClientType):
    assert r.arinsert("arr", "a", "b", "c") == 2


def test_arnext_new_key(r: ClientType):
    assert r.arnext("nokey") == 0


def test_arnext_after_insert(r: ClientType):
    r.arinsert("arr", "a", "b")
    assert r.arnext("arr") == 2


def test_arseek(r: ClientType):
    r.arinsert("arr", "a", "b")
    assert r.arseek("arr", 10) == 1
    assert r.arnext("arr") == 10
    r.arinsert("arr", "c")
    assert r.arget("arr", 10) == b"c"


def test_arseek_missing_key(r: ClientType):
    assert r.arseek("nokey", 5) == 0


# ── ARRING ────────────────────────────────────────────────────────────────────


def test_arring_basic(r: ClientType):
    r.arring("ring", 3, "v0")
    r.arring("ring", 3, "v1")
    r.arring("ring", 3, "v2")
    assert r.arring("ring", 3, "v3") == 0  # wraps to idx 0
    assert r.arget("ring", 0) == b"v3"
    assert r.arcount("ring") == 3


def test_arring_cursor_wraps(r: ClientType):
    assert r.arring("ring", 3, "a", "b", "c") == 2
    assert r.arnext("ring") == 3
    assert r.arring("ring", 3, "d") == 0
    assert r.arnext("ring") == 1
    assert r.arinsert("ring", "e") == 1
    assert r.argetrange("ring", 0, 2) == [b"d", b"e", b"c"]


@redis_only
def test_arring_size_is_checked(r: ClientType):
    for size, error in ((0, "size must be positive"), (-1, "size must be positive"), ("x", "invalid size")):
        with pytest.raises(RESPONSE_ERRORS, match=error):
            raw_command(r, "ARRING", "ring", size, "v")
    assert r.exists("ring") == 0


def test_arring_truncates(r: ClientType):
    r.armset("arr", {0: "a", 5: "b", 9: "c"})
    assert r.arlen("arr") == 10
    r.arring("arr", 3, "x")
    assert r.arlen("arr") <= 3  # truncated to size 3


def test_arring_shrink_keeps_the_latest_items(r: ClientType):
    r.arring("ring", 3, "a", "b", "c", "d")  # d b c
    assert r.arring("ring", 2, "e") == 0
    assert r.argetrange("ring", 0, 2) == [b"e", b"d", None]
    assert r.arnext("ring") == 1


def test_arring_grow_after_wrapping_keeps_the_order(r: ClientType):
    r.arring("ring", 3, "a", "b", "c", "d")  # d b c
    assert r.arring("ring", 5, "e") == 3
    assert r.argetrange("ring", 0, 4) == [b"b", b"c", b"d", b"e", None]


def test_arring_grow_before_wrapping(r: ClientType):
    r.arring("ring", 3, "a", "b", "c")
    assert r.arring("ring", 5, "d") == 3
    assert r.argetrange("ring", 0, 4) == [b"a", b"b", b"c", b"d", None]


def test_arring_grow_after_seeking_to_the_start(r: ClientType):
    r.arring("ring", 3, "a", "b", "c", "d")
    r.arseek("ring", 0)
    assert r.arring("ring", 5, "e") == 0
    assert r.argetrange("ring", 0, 3) == [b"e", b"b", b"c", None]


def test_arring_resize_stops_at_a_hole(r: ClientType):
    r.armset("ring", {0: "a", 2: "c", 3: "d"})
    assert r.arring("ring", 3, "e") == 2
    assert r.argetrange("ring", 0, 3) == [b"c", b"d", b"e", None]


# ── ARLASTITEMS ───────────────────────────────────────────────────────────────


def test_arlastitems(r: ClientType):
    r.arinsert("log", "first")
    r.arinsert("log", "second")
    r.arinsert("log", "third")
    assert r.arlastitems("log", 2) == [b"second", b"third"]


def test_arlastitems_rev(r: ClientType):
    r.arinsert("log", "first")
    r.arinsert("log", "second")
    r.arinsert("log", "third")
    assert r.arlastitems("log", 2, rev=True) == [b"third", b"second"]


def test_arlastitems_ring(r: ClientType):
    r.arring("ring", 3, "v0")
    r.arring("ring", 3, "v1")
    r.arring("ring", 3, "v2")
    r.arring("ring", 3, "v3")  # overwrites v0 at idx 0
    items = r.arlastitems("ring", 3)
    assert b"v3" in items
    assert b"v0" not in items


def test_arlastitems_count_not_positive(r: ClientType):
    r.arinsert("log", "a", "b")
    assert r.arlastitems("log", 0) == []
    assert r.arlastitems("log", -1) == []


@redis_only
def test_arlastitems_follows_positions(r: ClientType):
    r.arinsert("arr", "a", "b", "c")
    r.ardel("arr", 1)
    assert r.arlastitems("arr", 2) == [None, b"c"]
    r.arseek("arr", 10)
    r.arinsert("arr", "d")
    assert r.arlastitems("arr", 2, rev=True) == [b"d", None]


def _sparse_arrays(r: ClientType) -> None:
    r.arset("arr", 3, "x")
    r.arinsert("arr", "y")
    r.arinsert("log", "a", "b", "c")
    r.ardel("log", 1)


@pytest.mark.supported_server_versions(min_redis_ver="8.8", max_redis_ver="8.11")
@redis_only
def test_arlastitems_reads_as_many_indexes_as_there_are_elements(r: ClientType):
    _sparse_arrays(r)
    assert r.arlastitems("arr", 5) == [b"x", b"y"]
    assert r.arlastitems("log", 5) == [None, b"c"]


@pytest.mark.supported_server_versions(min_redis_ver="8.12")
def test_arlastitems_reads_up_to_the_length(r: ClientType):
    _sparse_arrays(r)
    assert r.arlastitems("arr", 5) == [None, None, b"x", b"y"]
    assert r.arlastitems("arr", 3) == [None, b"x", b"y"]
    assert r.arlastitems("log", 5) == [b"a", None, b"c"]


def test_arlastitems_without_inserts_reads_from_the_end(r: ClientType):
    r.arset("arr", 0, "a", "b", "c")
    assert r.arlastitems("arr", 2) == [b"b", b"c"]


@redis_only
def test_arlastitems_arguments_are_checked(r: ClientType):
    for key in ("arr", "nokey"):
        r.arset("arr", 0, "a")
        for args, error in (
            (("x",), "invalid COUNT"),
            ((2, "FOO"), "syntax error"),
            ((2, "REV", "REV"), "wrong number of arguments for 'arlastitems' command"),
        ):
            with pytest.raises(RESPONSE_ERRORS, match=error):
                raw_command(r, "ARLASTITEMS", key, *args)


def test_arlastitems_missing_key(r: ClientType):
    assert r.arlastitems("nokey", 3) == []


# ── ARSCAN ────────────────────────────────────────────────────────────────────


def test_arscan_basic(r: ClientType):
    r.arset("arr", 0, "a")
    r.arset("arr", 5, "b")
    r.arset("arr", 9, "c")
    result = r.arscan("arr", 0, 10)
    assert result == [[0, b"a"], [5, b"b"], [9, b"c"]]


def test_arscan_limit(r: ClientType):
    r.arset("arr", 0, "a")
    r.arset("arr", 5, "b")
    r.arset("arr", 9, "c")
    result = r.arscan("arr", 0, 10, limit=2)
    assert result == [[0, b"a"], [5, b"b"]]


def test_arscan_missing_key(r: ClientType):
    assert r.arscan("nokey", 0, 10) == []


def test_arinfo_slices(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 5000: "c", 10000: "d"})
    info = raw_command(r, "ARINFO", "arr", "FULL")
    if not isinstance(info, dict):
        info = dict(zip(info[::2], info[1::2]))
    info = {k.decode() if isinstance(k, bytes) else k: v for k, v in info.items()}
    assert (info["count"], info["slices"], info["sparse-slices"]) == (4, 3, 3)
    assert float(info["avg-sparse-size"]) == 4.0


@redis_only
def test_arinfo_arguments_are_checked(r: ClientType):
    r.arset("arr", 0, "a")
    for key in ("arr", "nokey"):
        for args in (("FOO",), ("FULL", "FULL")):
            with pytest.raises(RESPONSE_ERRORS, match="syntax error"):
                raw_command(r, "ARINFO", key, *args)
    with pytest.raises(RESPONSE_ERRORS, match="no such key"):
        raw_command(r, "ARINFO", "nokey")


def test_ranges_after_deleting_and_inserting_out_of_order(r: ClientType):
    r.armset("arr", {9: "i", 2: "b", 5: "e", 7: "g"})
    r.ardel("arr", 9, 5)
    r.arset("arr", 4, "d")
    assert r.arlen("arr") == 8
    assert r.arscan("arr", 0, 100) == [[2, b"b"], [4, b"d"], [7, b"g"]]
    assert r.arscan("arr", 7, 3) == [[7, b"g"], [4, b"d"]]
    assert raw_command(r, "ARGREP", "arr", "+", "-", "GLOB", "*") == [7, 4, 2]
    assert raw_command(r, "ARDELRANGE", "arr", 5, 3) == 1
    assert r.arscan("arr", 0, 100) == [[2, b"b"], [7, b"g"]]


# ── ARGREP ────────────────────────────────────────────────────────────────────


def test_argrep_exact(r: ClientType):
    r.armset("log", {0: "boot: ok", 1: "warn: disk", 2: "ERROR: cpu", 3: "info: ready"})
    result = r.argrep("log", 0, 3, [(ArrayPredicateType.EXACT, "info: ready")])
    assert result == [3]


def test_argrep_match(r: ClientType):
    r.armset("log", {0: "boot: ok", 1: "warn: disk", 2: "ERROR: cpu", 3: "info: ready", 4: "error: net"})
    result = r.argrep("log", 0, 4, [(ArrayPredicateType.MATCH, "error")], nocase=True)
    assert result == [2, 4]


def test_argrep_withvalues(r: ClientType):
    r.armset("log", {0: "boot: ok", 1: "warn: disk", 2: "ERROR: cpu"})
    result = r.argrep("log", 0, 2, [(ArrayPredicateType.MATCH, "error")], nocase=True, withvalues=True)
    assert result == [[2, b"ERROR: cpu"]]


def test_argrep_glob(r: ClientType):
    r.armset("arr", {0: "warn: disk", 1: "error: cpu", 2: "info: ok"})
    result = r.argrep("arr", 0, 2, [(ArrayPredicateType.GLOB, "warn:*")])
    assert result == [0]


def test_argrep_re(r: ClientType):
    r.armset("arr", {0: "foo123", 1: "bar456", 2: "baz"})
    result = r.argrep("arr", 0, 2, [(ArrayPredicateType.RE, r"[a-z]+\d+")])
    assert 0 in result
    assert 1 in result
    assert 2 not in result


def test_argrep_limit(r: ClientType):
    r.armset("arr", {0: "error: a", 1: "error: b", 2: "error: c"})
    result = r.argrep("arr", 0, 2, [(ArrayPredicateType.MATCH, "error")], limit=2)
    assert len(result) == 2


def test_argrep_missing_key(r: ClientType):
    assert r.argrep("nokey", 0, 10, [(ArrayPredicateType.MATCH, "x")]) == []


@redis_only
def test_scan_and_grep_arguments_are_checked(r: ClientType):
    r.arset("arr", 0, "a", "b")
    for key in ("arr", "nokey"):
        for command in (("ARSCAN", key, 0, 5), ("ARGREP", key, "-", "+", "MATCH", "a")):
            for limit in (0, -1):
                with pytest.raises(RESPONSE_ERRORS, match="LIMIT must be positive"):
                    raw_command(r, *command, "LIMIT", limit)
            with pytest.raises(RESPONSE_ERRORS, match="value is not an integer or out of range"):
                raw_command(r, *command, "LIMIT", "x")
            with pytest.raises(RESPONSE_ERRORS, match="syntax error"):
                raw_command(r, *command, "FOO", 1)
        for command in (("ARSCAN", key, 0, 5, "LIMIT"), ("ARGREP", key, "-", "+"), ("ARGREP", key, "-", "+", "MATCH")):
            with pytest.raises(RESPONSE_ERRORS, match="wrong number of arguments for 'ar"):
                raw_command(r, *command)
        with pytest.raises(RESPONSE_ERRORS, match="syntax error"):
            raw_command(r, "ARGREP", key, "-", "+", "LIMIT", 1)


@pytest.mark.parametrize(
    "pattern,expected",
    [
        ("[fb]oo", [0, 1]),
        ("[^f]oo", [1, 2]),
        ("f?o", [0]),
        ("a*b", [3]),
        ("\\*", [4]),
        ("[a-g]oo", [0, 1]),
        ("*.*", [5]),
    ],
)
def test_argrep_glob_syntax(r: ClientType, pattern: str, expected: list[int]):
    r.arset("arr", 0, "foo", "boo", "Foo", "a\nb", "*", "x.y")
    assert raw_command(r, "ARGREP", "arr", "-", "+", "GLOB", pattern) == expected


@redis_only
def test_argrep_nocase_is_for_ascii(r: ClientType):
    r.arset("arr", 0, "É", "é", "AB", "ab")
    for kind in ("EXACT", "MATCH", "GLOB", "RE"):
        assert raw_command(r, "ARGREP", "arr", "-", "+", kind, "é", "NOCASE") == [1]
        assert raw_command(r, "ARGREP", "arr", "-", "+", kind, "aB", "NOCASE") == [2, 3]


@redis_only
def test_argrep_regex_dot_matches_a_newline(r: ClientType):
    r.arset("arr", 0, "a\nb", "a-b", "ab")
    assert raw_command(r, "ARGREP", "arr", "-", "+", "RE", "a.b") == [0, 1]


@pytest.mark.parametrize(
    "pattern,error",
    [
        ("", "regular expression is empty"),
        ("x" * 2049, "regular expression is too long, maximum is 2048 bytes"),
        ("(", "invalid regular expression: Missing '\\)'"),
        ("[a", "invalid regular expression: Missing ']'"),
        ("[b-a]", "invalid regular expression: Invalid character range"),
        ("a\\", "invalid regular expression: Trailing backslash"),
        ("\\1", "invalid regular expression: Invalid back reference"),
        ("a**", "invalid regular expression: Invalid use of repetition operators"),
        ("a{3,1}", "invalid regular expression: Invalid contents of {}"),
    ],
)
@redis_only
def test_argrep_invalid_regex(r: ClientType, pattern: str, error: str):
    r.arset("arr", 0, "a")
    for key in ("arr", "nokey"):
        with pytest.raises(RESPONSE_ERRORS, match=error):
            raw_command(r, "ARGREP", key, "-", "+", "RE", pattern)


def test_argrep_too_many_predicates(r: ClientType):
    r.arset("arr", 0, "a")
    assert raw_command(r, "ARGREP", "arr", "-", "+", *["MATCH", "a"] * 250) == [0]
    with pytest.raises(RESPONSE_ERRORS, match="too many predicates, maximum is 250"):
        raw_command(r, "ARGREP", "arr", "-", "+", *["MATCH", "a"] * 251)


# ── AROP ──────────────────────────────────────────────────────────────────────


def test_arop_sum(r: ClientType):
    r.armset("arr", {0: "10", 1: "20", 2: "30"})
    assert r.arop("arr", 0, 2, ArrayAggregateOperations.SUM) == b"60"


def test_arop_min(r: ClientType):
    r.armset("arr", {0: "10", 1: "5", 2: "30"})
    assert r.arop("arr", 0, 2, ArrayAggregateOperations.MIN) == b"5"


def test_arop_max(r: ClientType):
    r.armset("arr", {0: "10", 1: "5", 2: "30"})
    assert r.arop("arr", 0, 2, ArrayAggregateOperations.MAX) == b"30"


def test_arop_used(r: ClientType):
    r.arset("arr", 0, "a")
    r.arset("arr", 5, "b")
    assert r.arop("arr", 0, 9, ArrayAggregateOperations.USED) == 2


def test_arop_match(r: ClientType):
    r.armset("arr", {0: "foo", 1: "bar", 2: "foo"})
    assert r.arop("arr", 0, 2, ArrayAggregateOperations.MATCH, "foo") == 2


@pytest.mark.parametrize(
    "values,and_,or_,xor",
    [
        ((1, 2, 1), 0, 3, 2),
        ((7, 3), 3, 7, 4),
        ((0, 5), 0, 5, 5),
        (("9007199254740993", "9007199254740993"), 9007199254740993, 9007199254740993, 0),
        (("1.9", "-1.9"), 1, -1, -2),
        (("x", "6", "inf", "nan", "1e19"), 6, 6, 6),
        (("x", "inf"), None, None, None),
    ],
)
@redis_only
def test_arop_bitwise(r: ClientType, values: tuple[Any, ...], and_: Any, or_: Any, xor: Any):
    r.arset("arr", 0, *values)
    assert raw_command(r, "AROP", "arr", 0, 9, "AND") == and_
    assert raw_command(r, "AROP", "arr", 0, 9, "OR") == or_
    assert raw_command(r, "AROP", "arr", 0, 9, "XOR") == xor


@pytest.mark.parametrize(
    "values,sum_,min_,max_",
    [
        (("0.1", "0.2"), b"0.3", b"0.1", b"0.2"),
        (("inf", "1"), b"inf", b"1", b"inf"),
        (("nan", "1", "x"), b"1", b"1", b"1"),
        (("9007199254740993", "0"), b"9007199254740993", b"0", b"9007199254740993"),
        (("9223372036854775807",), b"9.2233720368547758e+18", b"9.2233720368547758e+18", b"9.2233720368547758e+18"),
        (("1e-7", "0"), b"1e-07", b"0", b"1e-07"),
        (("1e20", "100"), b"1e+20", b"100", b"1e+20"),
        (("1.9", "-1.9"), b"0", b"-1.9", b"1.9"),
        (("100", "200"), b"300", b"100", b"200"),
        (("x", " 1", "1 ", "1_0"), None, None, None),
    ],
)
@redis_only
def test_arop_arithmetic(r: ClientType, values: tuple[str, ...], sum_: Any, min_: Any, max_: Any):
    r.arset("arr", 0, *values)
    assert raw_command(r, "AROP", "arr", 0, 9, "SUM") == sum_
    assert raw_command(r, "AROP", "arr", 0, 9, "MIN") == min_
    assert raw_command(r, "AROP", "arr", 0, 9, "MAX") == max_


@redis_only
def test_arop_missing_key(r: ClientType):
    for operation in ("SUM", "MIN", "MAX", "AND", "OR", "XOR"):
        assert raw_command(r, "AROP", "nokey", 0, 5, operation) is None
    assert raw_command(r, "AROP", "nokey", 0, 5, "USED") == 0
    assert raw_command(r, "AROP", "nokey", 0, 5, "MATCH", "x") == 0


@redis_only
def test_arop_arguments_are_checked(r: ClientType):
    r.arset("arr", 0, 1)
    for key in ("arr", "nokey"):
        for args, error in (
            (("FOO",), "unknown operation"),
            (("MATCH",), "MATCH requires a value argument"),
            (("MATCH", "a", "b"), "MATCH requires a value argument"),
            (("SUM", "a"), "wrong number of arguments for 'arop' command"),
        ):
            with pytest.raises(RESPONSE_ERRORS, match=error):
                raw_command(r, "AROP", key, 0, 5, *args)


# ── ARINFO ────────────────────────────────────────────────────────────────────


def test_arinfo_basic(r: ClientType):
    r.armset("arr", {0: "a", 1: "b", 100: "c"})
    result = r.arinfo("arr")
    assert result["len"] == 101
    assert result["count"] == 3
    assert result["next-insert-index"] == 0


def test_arinfo_missing_key(r: ClientType):
    with pytest.raises(Exception, match="no such key"):
        r.arinfo("nokey")


def test_arinfo_full(r: ClientType):
    r.arset("arr", 0, "x")
    result = r.arinfo("arr", full=True)
    assert "slices" in result
    assert "dense-slices" in result


# ── WRONGTYPE ─────────────────────────────────────────────────────────────────


def test_arset_wrong_type(r: ClientType):
    r.set("str_key", "value")
    with pytest.raises(Exception) as ctx:
        r.arset("str_key", 0, "x")
    assert "WRONGTYPE" in str(ctx.value)
