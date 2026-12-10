# Comparison with Redis

fakeredis gives Python code a Redis to talk to without a server: the real redis-py or valkey-py client, backed by
an in-memory implementation of the commands. This page puts it next to the alternative it is most often weighed
against: a **real Redis server**, usually in a container.

It covers what each one supports first, and [how fast each one is](#performance) second.

## Which one to use

- **fakeredis** when the code under test uses redis-py or valkey-py and should run unchanged, with no server to
  start. It implements most of the command set, the Redis Stack modules, and the differences between Redis, Valkey
  and Dragonfly versions.
- **A real server** when the test is about Redis itself: persistence, replication, clustering, memory limits, or
  timing under load. Nothing else behaves exactly like it.

## Features

|                                                                      | fakeredis                                                       | Redis server                       |
|----------------------------------------------------------------------|-----------------------------------------------------------------|------------------------------------|
| What it is                                                           | A pure-Python library, in-process                               | A server process                   |
| Needs a server or container                                          | No                                                              | Yes                                |
| Client used by the application                                       | redis-py or valkey-py itself, with a fake connection underneath | Any Redis client                   |
| Sync API                                                             | Yes                                                             | Yes                                |
| asyncio API                                                          | Yes                                                             | Yes                                |
| Reachable from other processes and languages                         | Yes, through [`TcpFakeServer`](index.md)                        | Yes                                |
| Client options (`decode_responses`, `db`, `protocol`, `from_url`, …) | Yes, they are redis-py's                                        | Yes                                |
| Multiple databases (`SELECT`)                                        | Yes                                                             | Yes                                |
| RESP2 and RESP3 reply shapes                                         | Yes                                                             | Yes                                |
| Transactions (`MULTI` / `EXEC` / `WATCH`)                            | Yes                                                             | Yes                                |
| Lua scripting                                                        | Lua 5.1 to 5.4, with the `lua` extra                            | Lua 5.1                            |
| Pub/sub                                                              | Yes, including sharded pub/sub                                  | Yes                                |
| Keyspace notifications                                               | Yes                                                             | Yes                                |
| ACL users                                                            | Yes                                                             | Yes                                |
| JSON, time series, probabilistic and vector set commands             | Yes, with extras                                                | Yes (built into Redis 8)           |
| Emulates other servers                                               | Valkey, Dragonfly and KiviDB, and specific versions of each     | –                                  |
| Persistence                                                          | No, memory only                                                 | RDB and AOF                        |
| Python versions                                                      | 3.8 and later                                                   | Any                                |
| Installation                                                         | A pure-Python wheel                                             | A server binary or container image |
| License                                                              | BSD-3-Clause                                                    | RSALv2, SSPLv1 or AGPLv3           |

## Command coverage

Of the 395 core commands Redis documents (cluster commands aside), fakeredis implements **312**. It also implements
all 93 commands of the JSON, time series and probabilistic modules. The
[supported commands](supported-commands/index.md) pages list them group by group.

For comparison, [burner-redis](https://github.com/PrefectHQ/burner-redis), an in-process Redis-compatible database
written in Rust with Python bindings, implements **74** of the core commands in version 0.1.7, and does not support
JSON commands or any of the other module commands. It describes itself as experimental, so expect that to change.

What that means in practice:

- fakeredis implements every command in most groups, including the JSON, time series and probabilistic modules.
  The scripting commands it lacks are the read-only `EVAL_RO` / `EVALSHA_RO` variants and `SCRIPT DEBUG` / `KILL`;
  `EVAL`, `EVALSHA`, the `SCRIPT` commands, and the `FUNCTION` and `FCALL` family are there. Most of the server
  group it lacks is administration of a real server (replication, cluster, memory, latency and module management).
- burner-redis covers streams and lists well, which is what its authors' task queue needs, and the basics of the
  other types. Everyday commands outside that set are missing: `INCR`, `APPEND`, `MSET`, `RENAME`, `TYPE`, `HKEYS`,
  `HLEN`, `SCARD`, `SINTER`, `ZRANK`, `ZINCRBY`, `PING`, `FLUSHDB` and `DBSIZE`, for example. Calling one fails, and
  so does a Lua script that uses it.
- Search (`FT.*`) is not implemented by either library.

## Client and behaviour

- **Drop-in for redis-py.** A `FakeRedis` *is* a `redis.Redis` (or a `valkey.Valkey`), so everything redis-py does on
  the client side works as it does against a server: argument encoding, response callbacks, `decode_responses`,
  connection pools, `from_url`, locks, pipelines and pub/sub objects.
- **Errors.** fakeredis reproduces Redis' error messages, which redis-py turns into the same exception subclasses a
  server would cause.
- **Server differences.** fakeredis takes a `server_type` and a `version`, and answers the way that server does where
  they differ, so a suite can be run against the behaviour of the server used in production.
- **Checked against real servers.** fakeredis' tests run against a real server as well as against fakeredis, and
  have to pass on both.

## Performance

How fast each one answers, measured with the same operations on fakeredis, a Redis server and a Valkey server, one
data type at a time.

!!! note

    These are micro-benchmarks from one machine. Read them for the proportions rather than the absolute values, and
    [run them yourself](#running-the-benchmark) if a decision depends on them.

### In short

- **Commands on one element**, such as `HSET`, `ZSCORE`, `SISMEMBER`, `TS.ADD` or `PUBLISH`, take 24–30 µs with
  fakeredis, against 35–39 µs for a round trip to a Redis server on the same machine. fakeredis' sync client is
  another 4–5 µs faster. The size of the collection makes no difference to either.
- **Reading a whole collection** depends on how redis-py parses the reply. With redis-py's default parser, fakeredis
  reads a 100,000-element stream, sorted set, hash, set or time series 3–12 times faster than a real server, because
  it hands redis-py Python objects and skips the parsing. With [hiredis](https://github.com/redis/hiredis-py)
  installed it is the other way round: the real server is up to 7 times as fast, and close to fakeredis on
  `HGETALL`.
- **Time series and vector sets** slow down with their size in fakeredis. Reading 10 samples from the middle of a
  100,000-sample series takes 3.1 ms, against 0.1 ms or less on Redis. On a set of 10,000 vectors, `VSIM` takes
  0.65 ms against 0.24 ms, and adding and removing a vector 3.8 ms against 0.44 ms. On small ones the two are close.
- **Pub/sub:** publishing a message and receiving it takes about 31 µs with fakeredis and 52–62 µs with a real
  server.
- **Pipelines:** a real server is faster than fakeredis here, at 10–14 µs per command against about 20 µs.
- **Creating a client** and running its first command costs about 0.2 ms with fakeredis and 0.6–0.7 ms with a real
  server.
- **Valkey** 9.2.2 is within about 5% of Redis 8.10 on every row both can run, so everything above holds for it too.
  The exception is creating a client, which takes 0.61 ms against 0.70 ms without hiredis. Valkey has no time series
  or vector set commands.

### What is measured

|                      | What it is                                                                 | How a command reaches it                                                                        |
|----------------------|----------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------|
| **fakeredis**        | `FakeAsyncRedis`, 2.42.0 in development: `master` at `1773ef9d`            | redis-py encodes the command, fakeredis parses and runs it in Python and returns Python objects |
| **fakeredis (sync)** | `FakeRedis`, the same code behind redis-py's sync client                   | As above, without the event loop                                                                |
| **Redis**            | Redis 8.10.5 in a container on the host network, reached over loopback TCP | redis-py encodes the command, the server answers over a socket, redis-py parses the reply       |
| **Redis + hiredis**  | The same server, with the `hiredis` package installed                      | As above, with the reply parsed in C                                                            |
| **Valkey**           | Valkey 9.2.2 in a container on the host network, reached over loopback TCP | As for Redis, with the same redis-py client                                                     |
| **Valkey + hiredis** | The same server, with the `hiredis` package installed                      | As for Redis + hiredis                                                                          |

The Redis and Valkey columns use redis-py's asyncio client, so `FakeAsyncRedis` is the like-for-like comparison; the
sync fakeredis client is listed next to it because it is what most test suites use. Both servers are reached with the
same client, so the only difference between their columns is the server.

### Method

- Machine: 4-core arm64 Linux VM, CPython 3.14.6, redis-py 8.2.0, hiredis 3.5.0. Measured on 2026-12-10, Valkey
  right after Redis. The fakeredis columns are from the Redis run.
- Each operation is awaited back to back on one connection, with no concurrency. The figure is the best of five
  rounds, each long enough to run for about 0.15 s (three calls per round for the reads of a whole collection).
- Keys and values are short strings. The large collections hold 100,000 elements each, except the vector set, which
  holds 10,000: fakeredis' `VADD` slows down as the set grows, and building one of 100,000 would take minutes.
  Vectors have 32 dimensions.
- Time series and vector set commands are sent with `execute_command`, so redis-py's module reply parsers are not
  involved on either side.
- Every row was checked to return the same amount of data from fakeredis and from each server.
- All times are in microseconds per call, so reading a whole collection shows as a large number: 527,000 µs is
  0.53 s.

### Stream

| µs per call                                        | fakeredis | fakeredis (sync) |     Redis | Redis + hiredis |    Valkey | Valkey + hiredis |
|----------------------------------------------------|----------:|-----------------:|----------:|----------------:|----------:|-----------------:|
| `XADD` (`MAXLEN 1000`)                             |      42.0 |             36.8 |      40.1 |            39.9 |      39.8 |             39.9 |
| `XRANGE` (10 entries)                              |      55.7 |             50.5 |       154 |            46.5 |       154 |             45.9 |
| `XREAD` (10 entries)                               |      55.1 |             50.0 |       160 |            49.4 |       160 |             48.5 |
| `XADD` + `XREADGROUP` + `XACK`                     |       111 |             96.3 |       136 |             122 |       134 |              122 |
| `XRANGE - + COUNT 10` (100,000 entries)            |      55.6 |             50.8 |       153 |            45.3 |       154 |             45.0 |
| `XREAD COUNT 10` from the middle (100,000 entries) |      55.7 |             51.2 |       165 |            53.2 |       163 |             51.2 |
| `XRANGE - +`, all 100,000 entries                  |   369,000 |          375,000 | 1,280,000 |         128,000 | 1,280,000 |          121,000 |

### Pub/sub

| µs per call                                 | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|---------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `PUBLISH` (no subscribers)                  |      24.7 |             20.0 |  36.5 |            36.5 |   36.1 |             36.4 |
| `PUBLISH` + receive, one channel subscriber |      31.2 |             27.0 |  58.9 |            52.0 |   59.9 |             52.7 |
| `PUBLISH` + receive, one pattern subscriber |      31.8 |             27.5 |  61.5 |            52.0 |   62.4 |             52.8 |
| `SUBSCRIBE` + `UNSUBSCRIBE`                 |      49.7 |             40.6 |  90.3 |            77.1 |   89.9 |             76.9 |

Receiving means the subscriber's `get_message()` returning the message. Each subscriber has its own connection.

### Sorted set

| µs per call                                                   | fakeredis | fakeredis (sync) |   Redis | Redis + hiredis |  Valkey | Valkey + hiredis |
|---------------------------------------------------------------|----------:|-----------------:|--------:|----------------:|--------:|-----------------:|
| `ZADD`                                                        |      29.5 |             25.0 |    36.7 |            36.7 |    36.6 |             37.5 |
| `ZSCORE`                                                      |      25.5 |             21.4 |    36.2 |            36.4 |    36.2 |             36.7 |
| `ZRANGE` (10 members, with scores)                            |      46.3 |             41.2 |     100 |            41.6 |    99.8 |             42.1 |
| `ZSCORE` (100,000 members)                                    |      25.8 |             21.7 |    36.6 |            36.0 |    36.6 |             36.8 |
| `ZRANGE 0 9` (100,000 members)                                |      35.2 |             30.5 |    65.1 |            38.8 |    64.7 |             39.2 |
| `ZRANGEBYSCORE`, 10 members from the middle (100,000 members) |      35.8 |             30.7 |    65.5 |            39.0 |    65.4 |             39.8 |
| `ZRANGE 0 -1 WITHSCORES`, all 100,000 members                 |   157,000 |          155,000 | 625,000 |          37,400 | 617,000 |           37,400 |

### Hash

| µs per call                   | fakeredis | fakeredis (sync) |   Redis | Redis + hiredis |  Valkey | Valkey + hiredis |
|-------------------------------|----------:|-----------------:|--------:|----------------:|--------:|-----------------:|
| `HSET`                        |      29.7 |             25.0 |    36.8 |            37.2 |    36.4 |             36.7 |
| `HGET`                        |      25.7 |             21.3 |    37.3 |            36.5 |    36.8 |             36.2 |
| `HINCRBY`                     |      30.0 |             25.3 |    36.7 |            36.3 |    36.1 |             36.5 |
| `HGETALL` (10 fields)         |      28.9 |             24.7 |    91.3 |            38.7 |    91.3 |             38.9 |
| `HGET` (100,000 fields)       |      26.1 |             21.7 |    37.6 |            36.3 |    37.1 |             36.3 |
| `HGETALL`, all 100,000 fields |    42,600 |           43,200 | 527,000 |          35,700 | 521,000 |           35,000 |

### Set

| µs per call                     | fakeredis | fakeredis (sync) |   Redis | Redis + hiredis |  Valkey | Valkey + hiredis |
|---------------------------------|----------:|-----------------:|--------:|----------------:|--------:|-----------------:|
| `SADD`                          |      27.0 |             22.1 |    36.6 |            35.6 |    35.3 |             36.7 |
| `SISMEMBER`                     |      25.6 |             21.3 |    36.6 |            36.0 |    35.6 |             36.9 |
| `SMEMBERS` (10 members)         |      27.2 |             22.4 |    63.1 |            36.8 |    62.3 |             37.7 |
| `SISMEMBER` (100,000 members)   |      26.0 |             21.4 |    36.4 |            35.9 |    35.9 |             36.5 |
| `SMEMBERS`, all 100,000 members |    54,000 |           54,300 | 273,000 |          16,600 | 266,000 |           17,200 |

fakeredis' time for `SMEMBERS` on 100,000 members changed from one run to the next, more than any other row: 54,
27, 24 and 54 ms over four runs. The table shows the Redis run without hiredis, like the other fakeredis figures.

### Time series

| µs per call                                              | fakeredis | fakeredis (sync) |   Redis | Redis + hiredis |
|----------------------------------------------------------|----------:|-----------------:|--------:|----------------:|
| `TS.ADD`                                                 |      30.2 |             25.5 |    36.7 |            36.3 |
| `TS.GET`                                                 |      24.2 |             19.6 |    38.7 |            35.5 |
| `TS.RANGE` (10 samples)                                  |      39.4 |             34.4 |    86.1 |            37.2 |
| `TS.RANGE`, 10 samples from the middle (100,000 samples) |     3,110 |            3,260 |     102 |            54.2 |
| `TS.RANGE ... AGGREGATION avg 1000`, all 100,000 samples |    29,000 |           29,300 |   1,670 |           1,210 |
| `TS.RANGE - +`, all 100,000 samples                      |   158,000 |          157,000 | 492,000 |          21,900 |

A `TS.RANGE` in fakeredis looks at every sample in the series, so it slows down as the series grows even when
it returns only 10 samples: 39 µs from a series of 10 samples, 3,110 µs from the middle of one of 100,000. The
same goes for aggregating it. Redis finds the range without reading the rest of the series. Valkey has no time series
commands, so it is not in this table.

### Vector set

| µs per call                          | fakeredis | fakeredis (sync) | Redis | Redis + hiredis |
|--------------------------------------|----------:|-----------------:|------:|----------------:|
| `VADD` + `VREM`                      |       134 |              123 |   102 |             103 |
| `VEMB`                               |      33.6 |             28.9 |  92.0 |            39.4 |
| `VSIM ... COUNT 10` (10 vectors)     |       101 |             94.9 |   166 |             142 |
| `VADD` + `VREM` (10,000 vectors)     |     3,820 |            4,060 |   438 |             445 |
| `VSIM ... COUNT 10` (10,000 vectors) |       651 |              642 |   243 |             222 |

fakeredis compares a query with every vector in the set, and adding or removing a vector also does work for
every vector in it, so all three slow down as the set grows. Redis searches and updates an HNSW graph instead. Valkey
has no vector set commands, so it is not in this table.

### Pipelines

Time per command, in microseconds, for `SET`s sent in one pipeline.

| µs per command               | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| 10 `SET`s in one pipeline    |      20.3 |             18.5 |  14.1 |            13.3 |   14.1 |             13.4 |
| 100 `SET`s in one pipeline   |      19.4 |             18.0 |  11.0 |            10.0 |   11.1 |             10.2 |
| 1,000 `SET`s in one pipeline |      19.8 |             18.3 |  10.7 |            9.76 |   10.8 |             9.95 |

A pipeline removes the per-command round trip, which is where a real server loses most of its time. What is left for
fakeredis is parsing and running each command in Python.

### New client

Time, in microseconds, to create a client, run one `GET` and close it. This matters for test suites that build a
client per test. For fakeredis the client is new but the data store is reused; for Redis it includes opening the
TCP connection.

| µs per call                              | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| Create a client, run one `GET`, close it |       200 |              201 |   703 |             570 |    611 |              586 |

### Running the benchmark

The tables are printed by [`scripts/benchmark.py`](https://github.com/cunla/fakeredis-py/blob/master/scripts/benchmark.py).
It needs a real server to compare with, and flushes the database the URL points at. The time series and vector set
rows need Redis 8, which has both. fakeredis needs its `vectorset` extra for the vector set rows.

```bash
docker run -d --network host redis:8.10 redis-server --port 6398 --save "" --appendonly no

# redis-py's default parser
uv run --extra vectorset python scripts/benchmark.py --redis-url redis://localhost:6398/15

# with hiredis
uv run --extra vectorset --with hiredis python scripts/benchmark.py --redis-url redis://localhost:6398/15
```

To measure Valkey, start it on the same port instead and run the same commands. The script names the column after
the server it finds, and the time series and vector set rows read "n/a" for Valkey.

```bash
docker run -d --network host valkey/valkey:9.2 valkey-server --port 6398 --save "" --appendonly no
```

The server runs on the host network because a published container port adds a proxy hop: about 11 µs per command
on the machine used here.
