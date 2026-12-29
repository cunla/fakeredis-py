# Support for KiviDB

[KiviDB][1] is a Rust in-memory database that speaks RESP as a drop-in Redis replacement, so it is used through the
regular Redis clients and only the server behaviour differs.

FakeRedis can be used as a KiviDB replacement for testing and development purposes as well.

Since KiviDB does not have its own unique clients, you can use the `FakeRedis` client to connect to it.

```python
from fakeredis import FakeRedis

client = FakeRedis(server_type="kividb")
client.set("key", "value")
print(client.get("key"))
```

Alternatively, you can start a thread with a fake KiviDB server.

```python
from threading import Thread
from fakeredis import TcpFakeServer

server_address = ("127.0.0.1", 6379)
server = TcpFakeServer(server_address, server_type="kividb")
t = Thread(target=server.serve_forever, daemon=True)
t.start()

import redis

r = redis.Redis(host=server_address[0], port=server_address[1])
r.set("foo", "bar")
assert r.get("foo") == b"bar"
```

## Server version

A real KiviDB reports two versions in `INFO`: a `redis_version`, which is `8.10.0` in KiviDB 1.3.1, and its own
`kividb_version`. The two are unrelated: `kividb_version` counts KiviDB's own releases, and `redis_version` is the Redis
version it emulates.

The `version` argument is the **Redis** version, as it is for every other server type, so set it to the `redis_version`
your KiviDB reports rather than to its `kividb_version`:

```python
from fakeredis import FakeRedis

client = FakeRedis(server_type="kividb", version="8.10")
```

Left unset it defaults to `8`, the same default the other server types get.

## Differences between KiviDB and Redis

The differences below were found by running the fakeredis test suite, and a number of single commands, against a real
`kividb/kividb:v1.3.1-full` container. They are the ones that came up, not a complete list.

KiviDB 1.3.1 is much closer to Redis than KiviDB 1.0.4, which fakeredis was first compared with. Some of what
`FakeRedis(server_type="kividb")` does still follows the older version, as the sections below say.

### Commands fakeredis does not serve

KiviDB 1.3.1 has these commands and options, but `FakeRedis(server_type="kividb")` refuses them, the commands with an
`unknown command` error:

| Group             | Commands                                                                                   |
|-------------------|--------------------------------------------------------------------------------------------|
| Generic           | `UNLINK` (use `DEL`)                                                                       |
| String            | `DELEX`, `DIGEST`, and the `IFEQ`, `IFNE`, `IFDEQ` and `IFDNE` options of `SET`            |
| Bitmap            | the `DIFF`, `DIFF1`, `ANDOR` and `ONE` operations of `BITOP`                               |
| Hash              | `HSETEX`, `HIMPORT`                                                                        |
| List              | `LMOVEM`, `BLMOVEM`                                                                        |
| Set               | `SUNIONCARD`, `SDIFFCARD`                                                                  |
| Sorted set        | `AGGREGATE COUNT` in `ZUNION`, `ZINTER` and their `STORE` forms                            |
| Streams           | `XACKDEL`, `XIDMPRECORD`, and the `IDMP` and `IDMPAUTO` options of `XADD`                  |
| JSON              | the `FPHA` option of `JSON.SET`                                                            |
| Time series       | several aggregators in one `TS.RANGE`, `TS.REVRANGE`, `TS.MRANGE` or `TS.MREVRANGE`        |
| Scripting         | `FUNCTION`, `FCALL`, `FCALL_RO`, `SCRIPT HELP`                                             |

Notifications about hash fields (the `__subkeyspace@` and `__subkeyevent@` channels) are not sent either.

`JSON.NUMPOWBY` and Dragonfly's own [`SADDEX`][2] and `CL.THROTTLE` are unknown commands on both.

### Where fakeredis follows KiviDB

| Command                                                      | Redis 8.10                       | KiviDB and fakeredis                                    |
|--------------------------------------------------------------|----------------------------------|---------------------------------------------------------|
| `SRANDMEMBER key 1 2`                                        | `syntax error`                   | `wrong number of arguments for 'srandmember' command`   |
| `ZINTERSTORE dest 2 x y WEIGHTS 1`, with too few weights     | `syntax error`                   | `weight value is not a float`                           |
| `EVALSHA` of an unknown script, with an invalid key count    | reports the key count            | `NOSCRIPT No matching script`                           |
| `XREADGROUP ... STREAMS key +`                               | explains that `+` is meaningless | `Invalid stream ID specified as stream command argument` |
| `CLIENT LIST TYPE normal ID 1`                               | `syntax error`                   | combines both filters                                   |
| `JSON.SET key $.a 1 XX` on a missing key                     | nil                              | `new objects must be created at the root`               |
| `JSON.ARRINDEX` with a start past the end of the array       | looks at the last element        | finds nothing                                           |
| `TS.GET key LATEST` in a database other than 0               | ignores `LATEST`                 | reports the bucket that is still open                   |

### Where fakeredis still follows an older KiviDB

KiviDB 1.3.1 answers these as Redis does:

| Command                                  | KiviDB 1.3.1                                             | fakeredis                                    |
|------------------------------------------|----------------------------------------------------------|----------------------------------------------|
| An unknown command                       | names the command and its arguments                      | `unknown command`                            |
| An unknown subcommand of `SCRIPT`, `PUBSUB` or `XGROUP` | `unknown subcommand 'NOPE'. Try SCRIPT HELP.` | `unknown command`                    |
| A script that reads a missing global     | names the script and the line                            | names only the global                       |
| `WAIT` with invalid arguments            | an error                                                 | `0`                                          |
| `XTRIM key MAXLEN ~ 1` on a short stream | removes nothing                                          | trims exactly                                |

### Where fakeredis follows Redis, and KiviDB differs

| Command                                                       | KiviDB 1.3.1                                               |
|---------------------------------------------------------------|------------------------------------------------------------|
| `COPY key key`                                                | `0` instead of an error                                    |
| `SORT key BY nosort DESC` on a list                           | keeps the order of the list instead of reversing it        |
| `SORT key BY nosort STORE dest` on a set                      | does not sort the members lexicographically                |
| `BGSAVE FOO`                                                  | starts saving instead of a syntax error                    |
| `XPENDING` on a missing key                                   | `no such key` instead of `NOGROUP ...`                     |
| `XACK` with an invalid ID on a missing key                    | an error instead of `0`                                    |
| `LCS ... IDX` on RESP3                                        | a flat array instead of a map                              |
| `ARINFO` on a missing key                                     | an empty reply instead of an error                         |
| `cjson.encode` of a `cjson.null` field                        | leaves the field out                                       |
| `JSON.STRLEN`, `JSON.ARRLEN`, `JSON.TOGGLE`, `JSON.STRAPPEND` on a missing key | nil instead of an error                   |
| `JSON.CLEAR` on a missing key                                 | `0` instead of an error                                    |
| Time series                                                   | the duplicate policy is `last` by default instead of `block`, `TS.INFO` is a flat array, and errors have other words |
| Vector sets                                                   | `f32` by default instead of `int8`, and no `REDUCE` option |

[1]: https://www.kividb.io/

[2]: https://www.dragonflydb.io/docs/command-reference/sets/saddex
