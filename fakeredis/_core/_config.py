"""The settings CONFIG GET reports: what a server with no configuration file starts with.

These are the settings a client is likely to look at, not all of them. Most have no effect on fakeredis.
"""

from __future__ import annotations

from fakeredis._core._features import ServerFeatures

_SETTINGS = {
    b"acllog-max-len": b"128",
    b"aclfile": b"",
    b"activedefrag": b"no",
    b"appendfsync": b"everysec",
    b"appendonly": b"no",
    b"client-output-buffer-limit": b"normal 0 0 0 slave 268435456 67108864 60 pubsub 33554432 8388608 60",
    b"client-query-buffer-limit": b"1073741824",
    b"cluster-enabled": b"no",
    b"databases": b"16",
    b"dbfilename": b"dump.rdb",
    b"dir": b"/data",
    b"hll-sparse-max-bytes": b"3000",
    b"hz": b"10",
    b"io-threads": b"1",
    b"latency-monitor-threshold": b"0",
    b"lazyfree-lazy-eviction": b"no",
    b"lazyfree-lazy-expire": b"no",
    b"lazyfree-lazy-user-del": b"no",
    b"lazyfree-lazy-user-flush": b"no",
    b"list-compress-depth": b"0",
    b"logfile": b"",
    b"loglevel": b"notice",
    b"lua-time-limit": b"5000",
    b"maxclients": b"10000",
    b"maxmemory": b"0",
    b"maxmemory-policy": b"noeviction",
    b"maxmemory-samples": b"5",
    b"min-replicas-to-write": b"0",
    b"notify-keyspace-events": b"",
    b"port": b"6379",
    b"proto-max-bulk-len": b"536870912",
    b"protected-mode": b"no",
    b"rdbchecksum": b"yes",
    b"rdbcompression": b"yes",
    b"replica-read-only": b"yes",
    b"requirepass": b"",
    b"save": b"3600 1 300 100 60 10000",
    b"set-max-intset-entries": b"512",
    b"slowlog-log-slower-than": b"10000",
    b"slowlog-max-len": b"128",
    b"stop-writes-on-bgsave-error": b"yes",
    b"stream-node-max-bytes": b"4096",
    b"stream-node-max-entries": b"100",
    b"tcp-keepalive": b"300",
    b"timeout": b"0",
    b"tracking-table-max-keys": b"1000000",
}
# Settings Redis 7 renamed from ziplist to listpack, keeping the old name as an alias
_LISTPACK_SETTINGS = {
    b"hash-max-listpack-entries": b"512",
    b"hash-max-listpack-value": b"64",
    b"list-max-listpack-size": b"-2",
    b"zset-max-listpack-entries": b"128",
    b"zset-max-listpack-value": b"64",
}
_VALKEY_SETTINGS = {
    b"lazyfree-lazy-eviction": b"yes",
    b"lazyfree-lazy-expire": b"yes",
    b"lazyfree-lazy-user-del": b"yes",
    b"lazyfree-lazy-user-flush": b"yes",
}
# Dragonfly's settings are flags of its own, named with underscores
_DRAGONFLY_SETTINGS = {
    b"aclfile": b"",
    b"dbfilename": b"dump-{timestamp}",
    b"dir": b"",
    b"maxclients": b"64000",
    b"maxmemory": b"0",
    b"notify_keyspace_events": b"",
    b"requirepass": b"",
    b"slowlog_log_slower_than": b"10000",
    b"slowlog_max_len": b"20",
    b"tcp_keepalive": b"300",
    b"timeout": b"0",
}


def _ziplist_name(name: bytes) -> bytes:
    return name.replace(b"listpack", b"ziplist")


def current_settings(config: dict[bytes, bytes], features: ServerFeatures) -> dict[bytes, bytes]:
    """The value of every known setting, given the ones that were set in `config`."""
    server_type = features.server_type
    if server_type == "dragonfly":
        settings = dict(_DRAGONFLY_SETTINGS)
    else:
        settings = {**_SETTINGS, **_LISTPACK_SETTINGS}
        if server_type == "valkey":
            settings.update(_VALKEY_SETTINGS)
        if features.has_busy_reply_threshold:
            settings[b"busy-reply-threshold"] = settings[b"lua-time-limit"]
        if features.has_set_listpack_settings:
            settings.update({b"set-max-listpack-entries": b"128", b"set-max-listpack-value": b"64"})
    listpack_names = {_ziplist_name(name): name for name in _LISTPACK_SETTINGS}
    for name, value in config.items():
        name = name.lower()
        settings[listpack_names.get(name, name)] = value
    if server_type != "dragonfly":
        for name in _LISTPACK_SETTINGS:
            value = settings[name] if features.has_listpack_settings else settings.pop(name)
            settings[_ziplist_name(name)] = value
    return settings
