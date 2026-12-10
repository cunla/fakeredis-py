"""Benchmark a real Redis server, fakeredis and burner-redis on the same operations.

Prints the Markdown tables shown in docs/comparison.md, one per data type. All three are driven through their asyncio
API, the only one burner-redis has, so the comparison is like for like; fakeredis' sync client is measured next to them
as well.

    uv run --with burner-redis python scripts/benchmark.py --redis-url redis://localhost:6390/15

The database the URL points at is flushed. The server can be Redis or Valkey, and its column is named after it. The
time series and vector set rows need a server with those commands (Redis 8 has both, Valkey neither; rows a server
cannot run read "n/a"), and fakeredis needs its `vectorset` extra. burner-redis is optional: without it, its column
reads "n/a".
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import itertools
import json
import platform
import random
import time
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Awaitable, Callable

import redis
import redis.asyncio

import fakeredis

try:
    from burner_redis import BurnerRedis
except ImportError:  # pragma: no cover
    BurnerRedis = None

ROUNDS = 5
ROUND_SECONDS = 0.15
NA = "n/a"
CHUNK = 1000  # elements loaded per command or pipeline when filling a large collection
DIM = 32  # dimensions of the vectors in the vector sets

Op = Callable[[Any], Awaitable[Any]]


@dataclass
class Row:
    """One timed operation. `setup` runs once per backend before timing, `teardown` once after it.

    `calls` fixes the number of calls per round; by default a round runs for about ROUND_SECONDS.
    """

    label: str
    op: Op
    setup: Op | None = None
    teardown: Op | None = None
    calls: int | None = None


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class SyncAdapter:
    """Lets the sync fakeredis client be driven by the same coroutines as the asyncio clients."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if name == "pipeline" or not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            return _Done(attr(*args, **kwargs))

        return call


class _Done:
    """An already computed value that can be awaited."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def __await__(self) -> Any:
        return self._value
        yield


def new_pipeline(client: Any) -> Any:
    try:
        return client.pipeline(transaction=False)
    except TypeError:  # burner-redis takes no arguments
        return client.pipeline()


async def measure(op: Op, client: Any, calls: int | None = None) -> tuple[float, Any]:
    """Seconds one call of `op` takes, the best of several rounds of back-to-back calls, and the first call's reply."""
    reply = await op(client)
    if calls is None:
        start = time.perf_counter()
        await op(client)
        once = max(time.perf_counter() - start, 1e-7)
        n = max(1, min(20000, int(ROUND_SECONDS / once)))
    else:
        n = calls
    best = float("inf")
    for _ in range(ROUNDS):
        start = time.perf_counter()
        for _ in range(n):
            await op(client)
        best = min(best, (time.perf_counter() - start) / n)
    return best, reply


def reply_size(reply: Any) -> tuple[int, int]:
    """How many scalar values a reply holds, and how many characters they take written out."""
    if isinstance(reply, dict):
        reply = [item for pair in reply.items() for item in pair]
    if isinstance(reply, (list, tuple, set)):
        sizes = [reply_size(item) for item in reply]
        return sum(s[0] for s in sizes), sum(s[1] for s in sizes)
    if reply is None:
        return 1, 0
    return 1, len(reply) if isinstance(reply, (bytes, str)) else len(str(reply))


def same_size(sizes: list[tuple[int, int]]) -> bool:
    """Whether every backend returned the same amount of data.

    The value counts must match. A reply of a single value, such as a JSON document, must also be about as long on
    every backend; longer replies are not compared by length, because numbers come back with more digits from one
    backend than from another.
    """
    counts, lengths = {s[0] for s in sizes}, [s[1] for s in sizes]
    if len(counts) > 1:
        return False
    return counts != {1} or not lengths or max(lengths) <= 2 * min(lengths) + 16


async def run_table(backends: dict[str, Callable[[], Awaitable[Any]]], rows: list[Row]) -> dict[str, dict[str, Any]]:
    """Time every row on every backend, each backend on a fresh client."""
    results: dict[str, dict[str, float | None]] = {row.label: {} for row in rows}
    sizes: dict[str, dict[str, tuple[int, int]]] = {row.label: {} for row in rows}
    for name, make in backends.items():
        client = await make()
        try:
            for row in rows:
                try:
                    if row.setup is not None:
                        await row.setup(client)
                    results[row.label][name], reply = await measure(row.op, client, row.calls)
                    sizes[row.label][name] = reply_size(reply)
                except Exception as e:
                    results[row.label][name] = None
                    print(f"<!-- {name}: {row.label}: {type(e).__name__}: {e} -->")
                finally:
                    if row.teardown is not None:
                        await row.teardown(client)
        finally:
            await close(client)
    for label, by_backend in sizes.items():
        if not same_size(list(by_backend.values())):
            print(f"<!-- {label}: the replies hold different amounts of data: {by_backend} -->")
    return results


def three_figures(number: float) -> str:
    if number >= 1000:
        return f"{float(f'{number:.3g}'):,.0f}"
    return f"{number:.0f}" if number >= 100 else f"{number:.1f}" if number >= 10 else f"{number:.2f}"


def format_cell(value: float | None, scale: float) -> str:
    """Three significant figures. In a microsecond table, 1,000 µs and more are shown in milliseconds, marked "ms"."""
    if value is None:
        return NA
    scaled = value * scale
    if scale == 1e6 and scaled >= 999.5:  # what rounds to 1,000 µs or more
        return three_figures(scaled / 1000) + "ms"
    return three_figures(scaled)


def print_table(title: str, unit: str, scale: float, backends: list[str], results: dict[str, dict[str, Any]]):
    print(f"\n### {title}\n")
    print(f"| {unit} | " + " | ".join(backends) + " |")
    print("|---|" + "---:|" * len(backends))
    for label, row in results.items():
        print(f"| {label} | " + " | ".join(format_cell(row.get(name), scale) for name in backends) + " |")


async def close(client: Any) -> None:
    for name in ("aclose", "close"):
        method = getattr(client, name, None)
        if method is not None:
            await _maybe_await(method())
            return


async def fill(client: Any, n: int, add: Callable[[Any, range], None]) -> None:
    """Load `n` elements in pipelines of CHUNK; `add(pipe, ids)` queues the commands for one chunk."""
    for start in range(0, n, CHUNK):
        pipe = new_pipeline(client)
        add(pipe, range(start, min(start + CHUNK, n)))
        await _maybe_await(pipe.execute())


async def pipeline_of(client: Any, n: int) -> None:
    pipe = new_pipeline(client)
    for i in range(n):
        pipe.set(f"pipe:{i}", "value")
    await _maybe_await(pipe.execute())


def stream_rows(n: int) -> list[Row]:
    mid = n // 2

    async def setup(r: Any) -> None:
        for _ in range(10):
            await r.xadd("stream", {"f": "v"})
        await r.xgroup_create("gstream", "group", id="0", mkstream=True)

    async def read_group(r: Any) -> None:
        await r.xadd("gstream", {"f": "v"})
        res = await r.xreadgroup("group", "consumer", {"gstream": ">"}, count=1)
        stream = res[0] if isinstance(res, list) else next(iter(res.items()))
        await r.xack("gstream", "group", stream[1][0][0])

    async def fill_stream(r: Any) -> None:
        def add(pipe: Any, ids: range) -> None:
            for i in ids:
                pipe.xadd("big:stream", {"n": str(i)}, id=f"{i + 1}-0")

        await fill(r, n, add)

    return [
        Row("`XADD` (`MAXLEN 1000`)", lambda r: r.xadd("capped", {"f": "v"}, maxlen=1000), setup),
        Row("`XRANGE` (10 entries)", lambda r: r.xrange("stream", count=10)),
        Row("`XREAD` (10 entries)", lambda r: r.xread({"stream": "0"}, count=10)),
        Row("`XADD` + `XREADGROUP` + `XACK`", read_group),
        Row(f"`XRANGE - + COUNT 10` ({n:,} entries)", lambda r: r.xrange("big:stream", count=10), fill_stream),
        Row(
            f"`XREAD COUNT 10` from the middle ({n:,} entries)",
            lambda r: r.xread({"big:stream": f"{mid}-0"}, count=10),
        ),
        Row(f"`XRANGE - +`, all {n:,} entries", lambda r: r.xrange("big:stream"), calls=3),
    ]


def pubsub_rows() -> list[Row]:
    subscribers: dict[tuple[int, str], Any] = {}

    async def next_message(ps: Any) -> Any:
        while True:
            message = await _maybe_await(ps.get_message(timeout=1.0))
            if message is not None:
                return message

    def subscriber(key: str, method: str, channel: str) -> tuple[Op, Op]:
        """A setup that opens a subscriber and waits for the confirmation, and a teardown that closes it."""

        async def setup(r: Any) -> None:
            ps = await _maybe_await(r.pubsub())
            await _maybe_await(getattr(ps, method)(channel))
            await next_message(ps)
            subscribers[(id(r), key)] = ps

        async def teardown(r: Any) -> None:
            ps = subscribers.pop((id(r), key), None)
            if ps is not None:
                await close(ps)

        return setup, teardown

    def publish_and_receive(key: str, channel: str) -> Op:
        async def op(r: Any) -> Any:
            await r.publish(channel, "message")
            return await next_message(subscribers[(id(r), key)])

        return op

    async def churn(r: Any) -> None:
        ps = subscribers[(id(r), "churn")]
        await _maybe_await(ps.subscribe("churn"))
        await next_message(ps)
        await _maybe_await(ps.unsubscribe("churn"))
        await next_message(ps)

    channel = subscriber("channel", "subscribe", "news")
    pattern = subscriber("pattern", "psubscribe", "events.*")
    keep = subscriber("churn", "subscribe", "keep")  # stays subscribed, so the client never leaves pub/sub mode
    return [
        Row("`PUBLISH` (no subscribers)", lambda r: r.publish("nobody", "message")),
        Row("`PUBLISH` + receive, one channel subscriber", publish_and_receive("channel", "news"), *channel),
        Row("`PUBLISH` + receive, one pattern subscriber", publish_and_receive("pattern", "events.1"), *pattern),
        Row("`SUBSCRIBE` + `UNSUBSCRIBE`", churn, *keep),
    ]


def zset_rows(n: int) -> list[Row]:
    mid = n // 2

    async def setup(r: Any) -> None:
        await r.zadd("zset", {f"m{i}": i for i in range(10)})

    async def fill_zset(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.zadd("big:zset", {f"member-{i}": i for i in ids}))

    return [
        Row("`ZADD`", lambda r: r.zadd("zset", {"m1": 1}), setup),
        Row("`ZSCORE`", lambda r: r.zscore("zset", "m1")),
        Row("`ZRANGE` (10 members, with scores)", lambda r: r.zrange("zset", 0, -1, withscores=True)),
        Row(f"`ZSCORE` ({n:,} members)", lambda r: r.zscore("big:zset", f"member-{mid}"), fill_zset),
        Row(f"`ZRANGE 0 9` ({n:,} members)", lambda r: r.zrange("big:zset", 0, 9)),
        Row(
            f"`ZRANGEBYSCORE`, 10 members from the middle ({n:,} members)",
            lambda r: r.zrangebyscore("big:zset", mid, mid + 9),
        ),
        Row(
            f"`ZRANGE 0 -1 WITHSCORES`, all {n:,} members",
            lambda r: r.zrange("big:zset", 0, -1, withscores=True),
            calls=3,
        ),
    ]


def hash_rows(n: int) -> list[Row]:
    mid = n // 2

    async def setup(r: Any) -> None:
        await r.hset("hash", mapping={f"f{i}": f"v{i}" for i in range(10)})

    async def fill_hash(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.hset("big:hash", mapping={f"field-{i}": f"value-{i}" for i in ids}))

    return [
        Row("`HSET`", lambda r: r.hset("hash", "f1", "value"), setup),
        Row("`HGET`", lambda r: r.hget("hash", "f1")),
        Row("`HINCRBY`", lambda r: r.hincrby("hash", "n", 1)),
        Row("`HGETALL` (10 fields)", lambda r: r.hgetall("hash")),
        Row(f"`HGET` ({n:,} fields)", lambda r: r.hget("big:hash", f"field-{mid}"), fill_hash),
        Row(f"`HGETALL`, all {n:,} fields", lambda r: r.hgetall("big:hash"), calls=3),
    ]


def set_rows(n: int) -> list[Row]:
    mid = n // 2

    async def setup(r: Any) -> None:
        await r.sadd("set", *[f"m{i}" for i in range(10)])

    async def fill_set(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.sadd("big:set", *[f"member-{i}" for i in ids]))

    return [
        Row("`SADD`", lambda r: r.sadd("set", "m1"), setup),
        Row("`SISMEMBER`", lambda r: r.sismember("set", "m1")),
        Row("`SMEMBERS` (10 members)", lambda r: r.smembers("set")),
        Row(f"`SISMEMBER` ({n:,} members)", lambda r: r.sismember("big:set", f"member-{mid}"), fill_set),
        Row(f"`SMEMBERS`, all {n:,} members", lambda r: r.smembers("big:set"), calls=3),
    ]


def timeseries_rows(n: int) -> list[Row]:
    mid = n // 2
    clock = itertools.count(1)  # TS.ADD timestamps, so that every call appends a new sample
    bucket = 1000

    async def setup(r: Any) -> None:
        await r.execute_command("TS.CREATE", "ts:append")
        await r.execute_command("TS.CREATE", "ts")
        await r.execute_command("TS.MADD", *itertools.chain.from_iterable(("ts", t, t) for t in range(1, 11)))

    async def fill_series(r: Any) -> None:
        await r.execute_command("TS.CREATE", "big:ts")
        await fill(
            r,
            n,
            lambda pipe, ids: pipe.execute_command(
                "TS.MADD", *itertools.chain.from_iterable(("big:ts", i + 1, i % 100) for i in ids)
            ),
        )

    return [
        Row("`TS.ADD`", lambda r: r.execute_command("TS.ADD", "ts:append", next(clock), 1), setup),
        Row("`TS.GET`", lambda r: r.execute_command("TS.GET", "ts")),
        Row("`TS.RANGE` (10 samples)", lambda r: r.execute_command("TS.RANGE", "ts", "-", "+")),
        Row(
            f"`TS.RANGE`, 10 samples from the middle ({n:,} samples)",
            lambda r: r.execute_command("TS.RANGE", "big:ts", mid, mid + 9),
            fill_series,
        ),
        Row(
            f"`TS.RANGE ... AGGREGATION avg {bucket}`, all {n:,} samples",
            lambda r: r.execute_command("TS.RANGE", "big:ts", "-", "+", "AGGREGATION", "avg", bucket),
            calls=3,
        ),
        Row(
            f"`TS.RANGE - +`, all {n:,} samples",
            lambda r: r.execute_command("TS.RANGE", "big:ts", "-", "+"),
            calls=3,
        ),
    ]


def vector(seed: int) -> list[str]:
    rng = random.Random(seed)
    return [f"{rng.uniform(-1, 1):.4f}" for _ in range(DIM)]


def vectorset_rows(n: int) -> list[Row]:
    query = vector(-1)
    extra = vector(-2)

    async def setup(r: Any) -> None:
        for i in range(10):
            await r.execute_command("VADD", "vset", "VALUES", DIM, *vector(i), f"e{i}")

    async def fill_vectors(r: Any) -> None:
        def add(pipe: Any, ids: range) -> None:
            for i in ids:
                pipe.execute_command("VADD", "big:vset", "VALUES", DIM, *vector(i), f"element-{i}")

        await fill(r, n, add)

    def add_remove(key: str) -> Op:
        async def op(r: Any) -> None:
            await r.execute_command("VADD", key, "VALUES", DIM, *extra, "extra")
            await r.execute_command("VREM", key, "extra")

        return op

    def similar(key: str) -> Op:
        return lambda r: r.execute_command("VSIM", key, "VALUES", DIM, *query, "COUNT", 10)

    return [
        Row("`VADD` + `VREM`", add_remove("vset"), setup),
        Row("`VEMB`", lambda r: r.execute_command("VEMB", "vset", "e1")),
        Row("`VSIM ... COUNT 10` (10 vectors)", similar("vset")),
        Row(f"`VADD` + `VREM` ({n:,} vectors)", add_remove("big:vset"), fill_vectors),
        Row(f"`VSIM ... COUNT 10` ({n:,} vectors)", similar("big:vset")),
    ]


def string_rows(n: int) -> list[Row]:
    mid = n // 2
    keys = [f"k{i}" for i in range(10)]
    big_keys = [f"big:key:{i}" for i in range(0, n, 10)]

    async def setup(r: Any) -> None:
        await r.set("str", "value")
        await r.mset({k: "value" for k in keys})

    async def fill_keys(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.mset({f"big:key:{i}": f"value-{i}" for i in ids}))

    return [
        Row("`SET`", lambda r: r.set("str", "value"), setup),
        Row("`SET ... EX`", lambda r: r.set("str", "value", ex=100)),
        Row("`GET`", lambda r: r.get("str")),
        Row("`INCR`", lambda r: r.incr("counter")),
        Row("`MGET` (10 keys)", lambda r: r.mget(*keys)),
        Row(f"`GET` ({n:,} keys in the database)", lambda r: r.get(f"big:key:{mid}"), fill_keys),
        Row(f"`MGET`, {len(big_keys):,} keys", lambda r: r.mget(*big_keys), calls=3),
    ]


def list_rows(n: int) -> list[Row]:
    mid = n // 2

    async def setup(r: Any) -> None:
        await r.rpush("list", *[f"i{i}" for i in range(10)])

    async def fill_list(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.rpush("big:list", *[f"item-{i}" for i in ids]))

    async def queue(r: Any) -> None:
        await r.rpush("queue", "job")
        await r.lpop("queue")

    async def push_front(r: Any) -> None:
        await r.lpush("big:list", "item")
        await r.lpop("big:list")

    return [
        Row("`RPUSH` + `LPOP`", queue, setup),
        Row("`LRANGE` (10 items)", lambda r: r.lrange("list", 0, -1)),
        Row(f"`LRANGE 0 9` ({n:,} items)", lambda r: r.lrange("big:list", 0, 9), fill_list),
        Row(f"`LINDEX` in the middle ({n:,} items)", lambda r: r.lindex("big:list", mid)),
        Row(f"`LPUSH` + `LPOP` ({n:,} items)", push_front),
        Row(f"`LRANGE 0 -1`, all {n:,} items", lambda r: r.lrange("big:list", 0, -1), calls=3),
    ]


def bitmap_rows(bits: int) -> list[Row]:
    small_offsets = itertools.cycle(range(0, 128, 3))
    big_offsets = itertools.cycle(range(0, bits, 7919))

    async def setup(r: Any) -> None:
        await r.set("bits", random.Random(0).randbytes(16))

    async def fill_bitmaps(r: Any) -> None:
        await r.set("big:bits", random.Random(1).randbytes(bits // 8))
        await r.set("big:bits2", random.Random(2).randbytes(bits // 8))

    return [
        Row("`SETBIT`", lambda r: r.setbit("bits", next(small_offsets), 1), setup),
        Row("`GETBIT`", lambda r: r.getbit("bits", 7)),
        Row("`BITCOUNT` (128 bits)", lambda r: r.bitcount("bits")),
        Row(f"`SETBIT` ({bits:,} bits)", lambda r: r.setbit("big:bits", next(big_offsets), 1), fill_bitmaps),
        Row(f"`GETBIT` ({bits:,} bits)", lambda r: r.getbit("big:bits", bits // 2)),
        Row(f"`BITCOUNT`, all {bits:,} bits", lambda r: r.bitcount("big:bits")),
        Row(
            f"`BITOP AND` of two bitmaps of {bits:,} bits", lambda r: r.bitop("AND", "big:and", "big:bits", "big:bits2")
        ),
    ]


def hyperloglog_rows(n: int) -> list[Row]:
    new = itertools.count()

    async def setup(r: Any) -> None:
        await r.pfadd("hll", *[f"e{i}" for i in range(10)])

    async def fill_hlls(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.pfadd("big:hll", *[f"element-{i}" for i in ids]))
        await fill(r, n, lambda pipe, ids: pipe.pfadd("big:hll2", *[f"other-{i}" for i in ids]))

    return [
        Row("`PFADD` (a new element)", lambda r: r.pfadd("hll:append", f"new-{next(new)}"), setup),
        Row("`PFCOUNT` (10 elements)", lambda r: r.pfcount("hll")),
        Row(f"`PFCOUNT` ({n:,} elements)", lambda r: r.pfcount("big:hll"), fill_hlls),
        Row(f"`PFCOUNT` of two keys, {n:,} elements each", lambda r: r.pfcount("big:hll", "big:hll2")),
        Row(
            f"`PFMERGE` of two keys, {n:,} elements each",
            lambda r: r.pfmerge("big:merged", "big:hll", "big:hll2"),
            calls=3,
        ),
    ]


def geo_rows(n: int) -> list[Row]:
    rng = random.Random(0)
    # spread over one degree of longitude and of latitude, around London: about 13 members per km²
    places = [(round(rng.uniform(-0.5, 0.5), 6), round(rng.uniform(51.0, 52.0), 6)) for _ in range(n)]

    async def setup(r: Any) -> None:
        await r.geoadd("geo", [v for i in range(10) for v in (round(-0.009 * i, 6), 51.5, f"p{i}")])

    async def fill_geo(r: Any) -> None:
        await fill(r, n, lambda pipe, ids: pipe.geoadd("big:geo", [v for i in ids for v in (*places[i], f"place-{i}")]))

    def nearest(key: str) -> Op:
        return lambda r: r.geosearch(key, longitude=0.0, latitude=51.5, radius=2, unit="km", sort="ASC", count=10)

    return [
        Row("`GEOADD`", lambda r: r.geoadd("geo", [0.0, 51.5, "p0"]), setup),
        Row("`GEOPOS`", lambda r: r.geopos("geo", "p1")),
        Row("`GEODIST`", lambda r: r.geodist("geo", "p1", "p2", unit="km")),
        Row("`GEOSEARCH ... BYRADIUS 2 km ASC COUNT 10` (10 members)", nearest("geo")),
        Row(f"`GEOPOS` ({n:,} members)", lambda r: r.geopos("big:geo", f"place-{n // 2}"), fill_geo),
        Row(f"`GEOSEARCH ... BYRADIUS 2 km ASC COUNT 10` ({n:,} members)", nearest("big:geo")),
    ]


def json_rows(n: int) -> list[Row]:
    mid = n // 2
    small = json.dumps({"name": "fakeredis", "count": 0, "tags": ["a", "b", "c"], "nested": {"a": {"b": 1}}})
    big = json.dumps({"items": [{"id": i, "name": f"item-{i}"} for i in range(n)]})

    async def setup(r: Any) -> None:
        await r.execute_command("JSON.SET", "doc", "$", small)

    async def fill_doc(r: Any) -> None:
        await r.execute_command("JSON.SET", "big:doc", "$", big)

    def append_pop(key: str, path: str) -> Op:
        async def op(r: Any) -> None:
            await r.execute_command("JSON.ARRAPPEND", key, path, '"x"')
            await r.execute_command("JSON.ARRPOP", key, path)

        return op

    return [
        Row("`JSON.SET` (a small document)", lambda r: r.execute_command("JSON.SET", "doc", "$", small), setup),
        Row("`JSON.GET .` (a small document)", lambda r: r.execute_command("JSON.GET", "doc", ".")),
        Row("`JSON.GET $.nested.a.b`", lambda r: r.execute_command("JSON.GET", "doc", "$.nested.a.b")),
        Row("`JSON.NUMINCRBY`", lambda r: r.execute_command("JSON.NUMINCRBY", "doc", "$.count", 1)),
        Row("`JSON.ARRAPPEND` + `JSON.ARRPOP`", append_pop("doc", "$.tags")),
        Row(
            f"`JSON.GET` of one value ({n:,}-element array)",
            lambda r: r.execute_command("JSON.GET", "big:doc", f"$.items[{mid}].name"),
            fill_doc,
        ),
        Row(
            f"`JSON.NUMINCRBY` of one value ({n:,}-element array)",
            lambda r: r.execute_command("JSON.NUMINCRBY", "big:doc", f"$.items[{mid}].id", 1),
        ),
        Row(f"`JSON.ARRAPPEND` + `JSON.ARRPOP` ({n:,}-element array)", append_pop("big:doc", "$.items")),
        Row(
            f"`JSON.GET .`, the whole document ({n:,}-element array)",
            lambda r: r.execute_command("JSON.GET", "big:doc", "."),
            calls=3,
        ),
    ]


def topk_rows() -> list[Row]:
    items = itertools.cycle([f"item-{i}" for i in range(1000)])

    async def setup(r: Any) -> None:
        await r.execute_command("TOPK.RESERVE", "topk", 10, 1000, 7, 0.9)
        for i in range(100):
            await r.execute_command("TOPK.INCRBY", "topk", f"item-{i}", i + 1)

    return [
        Row("`TOPK.ADD` (one item)", lambda r: r.execute_command("TOPK.ADD", "topk", next(items)), setup),
        Row(
            "`TOPK.ADD` (100 items)",
            lambda r: r.execute_command("TOPK.ADD", "topk", *[next(items) for _ in range(100)]),
        ),
        Row("`TOPK.INCRBY` (by 1)", lambda r: r.execute_command("TOPK.INCRBY", "topk", next(items), 1)),
        Row("`TOPK.INCRBY` (by 1,000)", lambda r: r.execute_command("TOPK.INCRBY", "topk", next(items), 1000)),
        Row("`TOPK.QUERY`", lambda r: r.execute_command("TOPK.QUERY", "topk", "item-99")),
        Row("`TOPK.LIST`", lambda r: r.execute_command("TOPK.LIST", "topk")),
    ]


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--redis-url", default="redis://localhost:6379/15", help="real server to compare with")
    parser.add_argument("--size", type=int, default=100_000, help="elements in the large collections")
    parser.add_argument("--vectors", type=int, default=10_000, help="vectors in the large vector set")
    parser.add_argument("--bits", type=int, default=1_000_000, help="bits in the large bitmaps")
    parser.add_argument("--only", help='comma-separated titles of the tables to run, e.g. "Geo,Top-K"; default: all')
    args = parser.parse_args()

    probe = redis.Redis.from_url(args.redis_url)
    server = probe.info("server")
    probe.close()
    # Valkey still reports a redis_version, for compatibility, next to its own valkey_version
    real_name = "Valkey" if "valkey_version" in server else "Redis"
    real_version = server.get("valkey_version", server["redis_version"])

    async def real() -> Any:
        client = redis.asyncio.Redis.from_url(args.redis_url)
        await client.flushdb()
        return client

    async def fake_async() -> Any:
        return fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(version=(8,)))

    async def fake_sync() -> Any:
        return SyncAdapter(fakeredis.FakeRedis(server=fakeredis.FakeServer(version=(8,))))

    async def burner() -> Any:
        if BurnerRedis is None:
            raise NotImplementedError("burner-redis is not installed")
        return BurnerRedis()

    backends: dict[str, Callable[[], Awaitable[Any]]] = {
        "fakeredis": fake_async,
        "fakeredis (sync)": fake_sync,
        real_name: real,
    }
    if BurnerRedis is not None:
        backends["burner-redis"] = burner
    names = list(backends)

    print(
        f"<!-- {platform.python_implementation()} {platform.python_version()}, {platform.machine()} {platform.system()}"
    )
    print(f"     {real_name} {real_version} at {args.redis_url}, redis-py {metadata.version('redis')}")
    burner_version = metadata.version("burner-redis") if BurnerRedis is not None else "not installed"
    print(f"     fakeredis {metadata.version('fakeredis')}, burner-redis {burner_version} -->")

    async def pipelines() -> None:
        rows = [Row(f"{n:,} `SET`s in one pipeline", lambda r, n=n: pipeline_of(r, n)) for n in (10, 100, 1000)]
        results = await run_table(backends, rows)
        for (label, row), n in zip(results.items(), (10, 100, 1000)):
            results[label] = {name: None if value is None else value / n for name, value in row.items()}
        print_table("Pipelines", "µs per command", 1e6, names, results)

    async def new_client() -> None:
        server_for_new_clients = fakeredis.FakeServer(version=(8,))

        async def new_real() -> Any:
            return redis.asyncio.Redis.from_url(args.redis_url)

        async def new_fake_async() -> Any:
            return fakeredis.FakeAsyncRedis(server=server_for_new_clients)

        async def new_fake_sync() -> Any:
            return SyncAdapter(fakeredis.FakeRedis(server=server_for_new_clients))

        makers = {"fakeredis": new_fake_async, "fakeredis (sync)": new_fake_sync, real_name: new_real}
        if BurnerRedis is not None:
            makers["burner-redis"] = burner
        row: dict[str, float | None] = {}
        for name, make in makers.items():

            async def op(_: Any, make: Callable[[], Awaitable[Any]] = make) -> None:
                client = await make()
                await client.get("str")
                await close(client)

            row[name], _ = await measure(op, None)
        print_table("New client", "µs per call", 1e6, names, {"Create a client, run one `GET`, close it": row})

    tables: dict[str, Callable[[], list[Row]]] = {
        "Stream": lambda: stream_rows(args.size),
        "Pub/sub": pubsub_rows,
        "Sorted set": lambda: zset_rows(args.size),
        "Hash": lambda: hash_rows(args.size),
        "Set": lambda: set_rows(args.size),
        "Strings": lambda: string_rows(args.size),
        "Lists": lambda: list_rows(args.size),
        "Bitmap": lambda: bitmap_rows(args.bits),
        "HyperLogLog": lambda: hyperloglog_rows(args.size),
        "Geo": lambda: geo_rows(args.size),
        "JSON": lambda: json_rows(args.size),
        "Time series": lambda: timeseries_rows(args.size),
        "Top-K": topk_rows,
        "Vector set": lambda: vectorset_rows(args.vectors),
    }
    special = {"Pipelines": pipelines, "New client": new_client}
    selected = [*tables, *special] if args.only is None else [s.strip() for s in args.only.split(",")]
    unknown = [s for s in selected if s not in tables and s not in special]
    if unknown:
        parser.error(f"unknown tables {unknown}; choose from {[*tables, *special]}")
    for title in selected:
        if title in special:
            await special[title]()
        else:
            print_table(title, "µs per call", 1e6, names, await run_table(backends, tables[title]()))


if __name__ == "__main__":
    asyncio.run(main())
