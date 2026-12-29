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
  The scripting commands it lacks are `SCRIPT DEBUG` / `KILL`; `EVAL`, `EVALSHA`, their read-only `_RO` variants, the
  `SCRIPT` commands, and the `FUNCTION` and `FCALL` family are there. Most of the server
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

- **Commands on one element**, such as `GET`, `HSET`, `ZSCORE`, `SISMEMBER`, `GEOADD`, `TS.ADD` or `PUBLISH`, take
  24–36 µs with fakeredis, against 35–43 µs for a round trip to a Redis server on the same machine. fakeredis' sync
  client is another 4–5 µs faster.
- **Reading a whole collection** depends on how redis-py parses the reply. With redis-py's default parser, fakeredis
  reads a 100,000-element stream, sorted set, hash, set, list or time series 3–30 times faster than a real server,
  because it hands redis-py Python objects and skips the parsing. With [hiredis](https://github.com/redis/hiredis-py)
  installed it is the other way round: the real server is up to 7 times as fast, and close to fakeredis on
  `HGETALL`. A whole JSON document is one string, with nothing to parse, and Redis returns it about 5 times as fast
  with either parser.
- **Some operations slow down as the data grows** in fakeredis, while on Redis they stay well under a
  millisecond. The section for each type says why:
    - `GEOSEARCH` on 100,000 members: 258 ms, against 0.1 ms.
    - Changing one value in a JSON document of 100,000 elements: 93 ms, against 0.17 ms.
    - `PFCOUNT` of 100,000 elements: 11 ms, against 35 µs.
    - `BITOP AND` of two bitmaps of 1,000,000 bits: 7.5 ms, against 50 µs. `BITCOUNT`: 1.6 ms, against 38 µs.
    - `TS.RANGE` of 10 samples from the middle of 100,000: 3.1 ms, against 0.1 ms or less.
    - On 10,000 vectors, `VSIM`: 0.65 ms, against 0.24 ms. Adding and removing a vector: 3.8 ms, against 0.44 ms.
    - `TOPK.INCRBY` by 1,000: 0.75 ms, against 94 µs.

    On small collections the two are close.
- **Pub/sub:** publishing a message and receiving it takes about 31 µs with fakeredis and 52–62 µs with a real
  server.
- **Pipelines:** a real server is faster than fakeredis here, at 10–14 µs per command against about 20 µs.
- **Creating a client** and running its first command costs about 0.2 ms with fakeredis and 0.6–0.7 ms with a real
  server.
- **Valkey** 9.2.2 is within 7% of Redis 8.10 on all but two of the rows both can run, so everything above holds for
  it too. The two are creating a client, 0.61 ms against 0.70 ms without hiredis, and reading a whole list with
  hiredis, 4.6 ms against 5.4 ms. Valkey has no JSON, time series, Top-K or vector set commands.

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
- For strings, the database holds 100,000 keys. The large JSON document holds an array of 100,000 small objects,
  and the large bitmaps have 1,000,000 bits (125 KB). The geo members are spread over one degree of latitude and
  of longitude around London, about 13 per km². The Top-K keeps 10 items, with 7 rows of 1,000 counters and a
  decay of 0.9.
- JSON, time series, Top-K and vector set commands are sent with `execute_command`, so redis-py's module reply
  parsers are not involved on either side.
- Every row was checked to return the same amount of data from fakeredis and from each server.
- Times are in microseconds per call. Those of 1,000 µs or more are given in milliseconds and marked "ms".

### Stream

| µs per call                                        | fakeredis | fakeredis (sync) |   Redis | Redis + hiredis |  Valkey | Valkey + hiredis |
|----------------------------------------------------|----------:|-----------------:|--------:|----------------:|--------:|-----------------:|
| `XADD` (`MAXLEN 1000`)                             |      42.0 |             36.8 |    40.1 |            39.9 |    39.8 |             39.9 |
| `XRANGE` (10 entries)                              |      55.7 |             50.5 |     154 |            46.5 |     154 |             45.9 |
| `XREAD` (10 entries)                               |      55.1 |             50.0 |     160 |            49.4 |     160 |             48.5 |
| `XADD` + `XREADGROUP` + `XACK`                     |       111 |             96.3 |     136 |             122 |     134 |              122 |
| `XRANGE - + COUNT 10` (100,000 entries)            |      55.6 |             50.8 |     153 |            45.3 |     154 |             45.0 |
| `XREAD COUNT 10` from the middle (100,000 entries) |      55.7 |             51.2 |     165 |            53.2 |     163 |             51.2 |
| `XRANGE - +`, all 100,000 entries                  |     369ms |            375ms | 1,280ms |           128ms | 1,280ms |            121ms |

### Pub/sub

| µs per call                                 | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|---------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `PUBLISH` (no subscribers)                  |      24.7 |             20.0 |  36.5 |            36.5 |   36.1 |             36.4 |
| `PUBLISH` + receive, one channel subscriber |      31.2 |             27.0 |  58.9 |            52.0 |   59.9 |             52.7 |
| `PUBLISH` + receive, one pattern subscriber |      31.8 |             27.5 |  61.5 |            52.0 |   62.4 |             52.8 |
| `SUBSCRIBE` + `UNSUBSCRIBE`                 |      49.7 |             40.6 |  90.3 |            77.1 |   89.9 |             76.9 |

Receiving means the subscriber's `get_message()` returning the message. Each subscriber has its own connection.

### Sorted set

| µs per call                                                   | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|---------------------------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `ZADD`                                                        |      29.5 |             25.0 |  36.7 |            36.7 |   36.6 |             37.5 |
| `ZSCORE`                                                      |      25.5 |             21.4 |  36.2 |            36.4 |   36.2 |             36.7 |
| `ZRANGE` (10 members, with scores)                            |      46.3 |             41.2 |   100 |            41.6 |   99.8 |             42.1 |
| `ZSCORE` (100,000 members)                                    |      25.8 |             21.7 |  36.6 |            36.0 |   36.6 |             36.8 |
| `ZRANGE 0 9` (100,000 members)                                |      35.2 |             30.5 |  65.1 |            38.8 |   64.7 |             39.2 |
| `ZRANGEBYSCORE`, 10 members from the middle (100,000 members) |      35.8 |             30.7 |  65.5 |            39.0 |   65.4 |             39.8 |
| `ZRANGE 0 -1 WITHSCORES`, all 100,000 members                 |     157ms |            155ms | 625ms |          37.4ms |  617ms |           37.4ms |

### Hash

| µs per call                   | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|-------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `HSET`                        |      29.7 |             25.0 |  36.8 |            37.2 |   36.4 |             36.7 |
| `HGET`                        |      25.7 |             21.3 |  37.3 |            36.5 |   36.8 |             36.2 |
| `HINCRBY`                     |      30.0 |             25.3 |  36.7 |            36.3 |   36.1 |             36.5 |
| `HGETALL` (10 fields)         |      28.9 |             24.7 |  91.3 |            38.7 |   91.3 |             38.9 |
| `HGET` (100,000 fields)       |      26.1 |             21.7 |  37.6 |            36.3 |   37.1 |             36.3 |
| `HGETALL`, all 100,000 fields |    42.6ms |           43.2ms | 527ms |          35.7ms |  521ms |           35.0ms |

### Set

| µs per call                     | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|---------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `SADD`                          |      27.0 |             22.1 |  36.6 |            35.6 |   35.3 |             36.7 |
| `SISMEMBER`                     |      25.6 |             21.3 |  36.6 |            36.0 |   35.6 |             36.9 |
| `SMEMBERS` (10 members)         |      27.2 |             22.4 |  63.1 |            36.8 |   62.3 |             37.7 |
| `SISMEMBER` (100,000 members)   |      26.0 |             21.4 |  36.4 |            35.9 |   35.9 |             36.5 |
| `SMEMBERS`, all 100,000 members |    54.0ms |           54.3ms | 273ms |          16.6ms |  266ms |           17.2ms |

fakeredis' time for `SMEMBERS` on 100,000 members changed from one run to the next, more than any other row: 54,
27, 24 and 54 ms over four runs. The table shows the Redis run without hiredis, like the other fakeredis figures.

### Strings

| µs per call                          | fakeredis | fakeredis (sync) |  Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|--------------------------------------|----------:|-----------------:|-------:|----------------:|-------:|-----------------:|
| `SET`                                |      30.0 |             24.9 |   38.5 |            38.2 |   38.0 |             39.1 |
| `SET ... EX`                         |      35.4 |             30.1 |   40.7 |            40.2 |   40.3 |             41.1 |
| `GET`                                |      24.0 |             19.7 |   36.7 |            35.5 |   36.1 |             36.1 |
| `INCR`                               |      27.6 |             22.9 |   35.7 |            35.8 |   35.3 |             36.4 |
| `MGET` (10 keys)                     |      46.1 |             40.9 |   66.8 |            43.3 |   67.9 |             43.8 |
| `GET` (100,000 keys in the database) |      24.5 |             19.8 |   36.7 |            35.7 |   36.1 |             36.3 |
| `MGET`, 10,000 keys                  |    28.1ms |           28.0ms | 33.7ms |          8.09ms | 34.8ms |           8.51ms |

fakeredis' `MGET` of 10,000 keys took 28 and 30 ms in the two runs without hiredis, and 63 ms in both runs with
hiredis installed. The table shows the run without.

### Lists

| µs per call                            | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|----------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `RPUSH` + `LPOP`                       |      52.5 |             42.8 |  70.9 |            70.7 |   71.5 |             72.9 |
| `LRANGE` (10 items)                    |      29.2 |             24.6 |  62.2 |            37.5 |   62.6 |             38.6 |
| `LRANGE 0 9` (100,000 items)           |      29.2 |             24.7 |  62.2 |            37.3 |   62.5 |             38.2 |
| `LINDEX` in the middle (100,000 items) |      26.4 |             21.7 |  36.9 |            36.3 |   37.1 |             37.0 |
| `LPUSH` + `LPOP` (100,000 items)       |      53.3 |             43.9 |  71.5 |            72.0 |   71.6 |             72.6 |
| `LRANGE 0 -1`, all 100,000 items       |    8.48ms |           8.41ms | 257ms |          5.42ms |  256ms |           4.58ms |

fakeredis takes the same time to add or remove an item at either end of a list, however long the list is. In 2.42.1 and
earlier the time at the head grew with the list: `LPUSH` + `LPOP` on 100,000 items took 85 µs. The fakeredis figures of
that row were measured again on 2026-12-29, after the change.

### Bitmap

| µs per call                                  | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|----------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `SETBIT`                                     |      27.8 |             23.1 |  35.7 |            35.8 |   35.8 |             37.2 |
| `GETBIT`                                     |      26.0 |             21.5 |  35.3 |            36.1 |   35.3 |             36.6 |
| `BITCOUNT` (128 bits)                        |      24.7 |             20.1 |  34.9 |            35.8 |   34.8 |             37.0 |
| `SETBIT` (1,000,000 bits)                    |      37.5 |             32.7 |  35.5 |            36.6 |   36.0 |             36.8 |
| `GETBIT` (1,000,000 bits)                    |      26.2 |             21.6 |  35.7 |            36.3 |   35.8 |             36.7 |
| `BITCOUNT`, all 1,000,000 bits               |    1.55ms |           1.68ms |  37.5 |            39.0 |   40.1 |             41.1 |
| `BITOP AND` of two bitmaps of 1,000,000 bits |    7.46ms |           7.46ms |  50.0 |            50.7 |   48.6 |             49.7 |

fakeredis counts bits by turning the whole bitmap into a Python integer, and `BITOP` combines bitmaps one byte at
a time in Python, so both take time in proportion to the size of the bitmap.

### HyperLogLog

| µs per call                                  | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|----------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `PFADD` (a new element)                      |      27.5 |             22.7 |  36.3 |            36.2 |   35.7 |             36.9 |
| `PFCOUNT` (10 elements)                      |      26.5 |             22.0 |  35.6 |            35.2 |   34.7 |             36.1 |
| `PFCOUNT` (100,000 elements)                 |    10.9ms |           11.5ms |  35.3 |            35.4 |   34.7 |             36.1 |
| `PFCOUNT` of two keys, 100,000 elements each |    39.0ms |           38.4ms |  47.8 |            48.8 |   49.2 |             50.2 |
| `PFMERGE` of two keys, 100,000 elements each |    16.0ms |           16.8ms |  44.3 |            45.0 |   43.8 |             45.9 |

fakeredis stores a HyperLogLog as a set of every element added. Its counts are exact rather than estimates
(Redis' have a standard error of 0.81%), but `PFCOUNT` copies the set to count it, and `PFMERGE` builds the union,
so both take time in proportion to the number of elements. Redis keeps a fixed-size sketch of at most 12 KB.

### Geo

| µs per call                                                  | fakeredis | fakeredis (sync) | Redis | Redis + hiredis | Valkey | Valkey + hiredis |
|--------------------------------------------------------------|----------:|-----------------:|------:|----------------:|-------:|-----------------:|
| `GEOADD`                                                     |      33.3 |             28.9 |  38.2 |            38.2 |   37.3 |             38.2 |
| `GEOPOS`                                                     |      29.9 |             25.0 |  42.8 |            37.8 |   42.6 |             38.3 |
| `GEODIST`                                                    |      34.4 |             29.5 |  39.4 |            39.1 |   39.0 |             39.3 |
| `GEOSEARCH ... BYRADIUS 2 km ASC COUNT 10` (10 members)      |      74.1 |             69.8 |  56.9 |            47.4 |   57.0 |             47.9 |
| `GEOPOS` (100,000 members)                                   |      30.7 |             25.5 |  43.6 |            37.8 |   42.8 |             38.6 |
| `GEOSEARCH ... BYRADIUS 2 km ASC COUNT 10` (100,000 members) |     258ms |            258ms |   103 |            78.2 |    107 |             82.3 |

fakeredis checks every member of the set for each `GEOSEARCH`, so a search takes time in proportion to the size of
the set. Redis only looks at the members in the geohash cells around the point.

### JSON

| µs per call                                              | fakeredis | fakeredis (sync) |  Redis | Redis + hiredis |
|----------------------------------------------------------|----------:|-----------------:|-------:|----------------:|
| `JSON.SET` (a small document)                            |      32.0 |             27.1 |   36.0 |            36.6 |
| `JSON.GET .` (a small document)                          |      30.0 |             25.2 |   36.3 |            35.6 |
| `JSON.GET $.nested.a.b`                                  |      33.0 |             28.1 |   37.6 |            38.9 |
| `JSON.NUMINCRBY`                                         |      35.8 |             30.5 |   38.0 |            38.1 |
| `JSON.ARRAPPEND` + `JSON.ARRPOP`                         |      73.2 |             62.9 |   77.9 |            76.5 |
| `JSON.GET` of one value (100,000-element array)          |      33.1 |             28.4 |    167 |             167 |
| `JSON.NUMINCRBY` of one value (100,000-element array)    |    93.3ms |            101ms |    170 |             169 |
| `JSON.ARRAPPEND` + `JSON.ARRPOP` (100,000-element array) |     188ms |            202ms |   77.1 |            76.6 |
| `JSON.GET .`, the whole document (100,000-element array) |    27.2ms |           27.7ms | 5.09ms |          5.33ms |

fakeredis copies the whole document for each write, so changing one value of a large document takes time in
proportion to its size. Reading one value does not. A whole document comes back as one string, which redis-py does
not need to parse, so Redis returns it about 5 times as fast with either parser. Valkey has no JSON commands, so it
is not in this table.

### Time series

| µs per call                                              | fakeredis | fakeredis (sync) |  Redis | Redis + hiredis |
|----------------------------------------------------------|----------:|-----------------:|-------:|----------------:|
| `TS.ADD`                                                 |      30.2 |             25.5 |   36.7 |            36.3 |
| `TS.GET`                                                 |      24.2 |             19.6 |   38.7 |            35.5 |
| `TS.RANGE` (10 samples)                                  |      39.4 |             34.4 |   86.1 |            37.2 |
| `TS.RANGE`, 10 samples from the middle (100,000 samples) |    3.11ms |           3.26ms |    102 |            54.2 |
| `TS.RANGE ... AGGREGATION avg 1000`, all 100,000 samples |    29.0ms |           29.3ms | 1.67ms |          1.21ms |
| `TS.RANGE - +`, all 100,000 samples                      |     158ms |            157ms |  492ms |          21.9ms |

A `TS.RANGE` in fakeredis looks at every sample in the series, so it slows down as the series grows even when
it returns only 10 samples: 39 µs from a series of 10 samples, 3.11 ms from the middle of one of 100,000. The
same goes for aggregating it. Redis finds the range without reading the rest of the series. Valkey has no time series
commands, so it is not in this table.

### Top-K

| µs per call              | fakeredis | fakeredis (sync) | Redis | Redis + hiredis |
|--------------------------|----------:|-----------------:|------:|----------------:|
| `TOPK.ADD` (one item)    |      32.9 |             27.6 |  37.6 |            36.2 |
| `TOPK.ADD` (100 items)   |       703 |              691 |   251 |             121 |
| `TOPK.INCRBY` (by 1)     |      35.1 |             29.7 |  38.1 |            36.8 |
| `TOPK.INCRBY` (by 1,000) |       750 |              699 |  94.3 |            91.3 |
| `TOPK.QUERY`             |      26.8 |             22.2 |  37.6 |            36.1 |
| `TOPK.LIST`              |      26.7 |             22.1 |  59.9 |            35.9 |

fakeredis updates its counters once per unit of an increment, so `TOPK.INCRBY` by 1,000 does 1,000 updates in each
of the 7 rows of counters. Valkey has no Top-K commands, so it is not in this table.

### Vector set

| µs per call                          | fakeredis | fakeredis (sync) | Redis | Redis + hiredis |
|--------------------------------------|----------:|-----------------:|------:|----------------:|
| `VADD` + `VREM`                      |       134 |              123 |   102 |             103 |
| `VEMB`                               |      33.6 |             28.9 |  92.0 |            39.4 |
| `VSIM ... COUNT 10` (10 vectors)     |       101 |             94.9 |   166 |             142 |
| `VADD` + `VREM` (10,000 vectors)     |    3.82ms |           4.06ms |   438 |             445 |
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
It needs a real server to compare with, and flushes the database the URL points at. The JSON, time series, Top-K
and vector set rows need Redis 8, which has all four. fakeredis needs its `json` and `vectorset` extras for the
JSON and vector set rows. `--only "Geo,JSON"` runs only the tables named.

```bash
docker run -d --network host redis:8.10 redis-server --port 6398 --save "" --appendonly no

# redis-py's default parser
uv run --extra json --extra vectorset python scripts/benchmark.py --redis-url redis://localhost:6398/15

# with hiredis
uv run --extra json --extra vectorset --with hiredis python scripts/benchmark.py --redis-url redis://localhost:6398/15
```

To measure Valkey, start it on the same port instead and run the same commands. The script names the column after
the server it finds, and the JSON, time series, Top-K and vector set rows read "n/a" for Valkey.

```bash
docker run -d --network host valkey/valkey:9.2 valkey-server --port 6398 --save "" --appendonly no
```

The server runs on the host network because a published container port adds a proxy hop: about 11 µs per command
on the machine used here.
