from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

import redis

from fakeredis._clients._setup import build_server_key, default_driver_info
from fakeredis._core import DEFAULT_VERSION, FakeSelector, FakeServer
from fakeredis._typing import ServerType, VersionType
from fakeredis.model import ClientInfo

# Exact types (not subclasses) a reply element can have that are handed to the client as they are when it does not
# decode responses.
_UNDECODED_TYPES = frozenset((bytes, int, float, type(None)))


class FakeBaseConnectionMixin:
    # Set by the client library's connection class this mixin is combined with.
    db: int
    socket_timeout: float | None

    def __init__(
        self,
        *args: Any,
        version: VersionType = DEFAULT_VERSION,
        server_type: ServerType = "redis",
        server: FakeServer | None = None,
        client_class: type[redis.Redis] = redis.Redis,
        lua_modules: set[str] | None = None,
        writer: Any = None,
        connected: bool = True,
        **kwargs: Any,
    ) -> None:
        """
        Initializes the class and sets up the required attributes and configurations for the server and client interaction.

        """
        self.client_name: str | None = None
        self.server_key: str
        self._sock = None
        self._selector: FakeSelector | None = None
        self._client_class = client_class
        self._lua_modules = lua_modules
        self._writer = writer
        if server is None:
            if "path" in kwargs:
                address = kwargs.pop("path")
            else:
                host, port = kwargs.get("host"), kwargs.get("port")
                address = f"{host}:{port}"
            self.server_key = build_server_key(address, server_type, version)
            server = FakeServer.get_server(self.server_key, server_type=server_type, version=version)
            server.connected = connected
        self._server: FakeServer = server
        client_info_arg = kwargs.pop("client_info", {})
        driver_info = default_driver_info(type(self), kwargs)
        if driver_info is not None:
            kwargs["driver_info"] = driver_info
        super().__init__(*args, **kwargs)
        protocol = getattr(self, "protocol", 2)

        # The client id is assigned by the socket, one per (re)connection, as redis does.
        client_info = {
            "addr": "127.0.0.1:0",
            "laddr": "127.0.0.1:6379",
            "fd": 8,
            "name": "",
            "idle": 0,
            "flags": "N",
            "db": 0,
            "sub": 0,
            "psub": 0,
            "ssub": 0,
            "multi": -1,
            "qbuf": 48,
            "qbuf_free": 16842,
            "argv_mem": 25,
            "multi_mem": 0,
            "rbs": 1024,
            "rbp": 0,
            "obl": 0,
            "oll": 0,
            "omem": 0,
            "tot_mem": 18737,
            "events": "r",
            "cmd": "auth",
            "redir": -1,
            "resp": protocol,
        }
        client_info.update(client_info_arg)
        self._client_info = ClientInfo(**client_info)

    def _defer_health_check(self, now: float) -> None:
        """Push back the next PING health check, as redis-py does after reading any reply (an error reply too).

        Without this, check_health() sends a PING before every command of a pipelined handshake, and a PING then reads
        another command's reply. See https://github.com/cunla/fakeredis-py/issues/658

        :param now: the current time on the clock the connection's check_health() compares against.
        """
        # The attributes belong to the redis-py/valkey-py connection class this mixin is combined with, which type
        # them differently (int or float).
        conn = cast(Any, self)
        if conn.health_check_interval:
            conn.next_health_check = now + conn.health_check_interval

    def _timeout_message(self) -> str:
        # _host_error() belongs to the client library's connection class.
        return f"Timeout reading from {cast(Any, self)._host_error()}"

    def _decode(self, response: Any) -> Any:
        if isinstance(response, list):
            if not getattr(self.encoder, "decode_responses", True):  # type: ignore[attr-defined]
                # Bulk strings stay bytes, so only what is nested needs a closer look.
                return [item if type(item) in _UNDECODED_TYPES else self._decode(item) for item in response]
            return [self._decode(item) for item in response]
        elif isinstance(response, dict):
            return {self._decode(k): self._decode(v) for k, v in response.items()}
        elif isinstance(response, bytes):
            return self.encoder.decode(response)  # type: ignore[attr-defined]
        else:
            return response

    def _add_to_local_cache(self, command: Sequence[str], response: Any, keys: list[Any]) -> None:
        return None

    def get_resolved_ip(self) -> str | None:
        # redis-py>=8.0 resolves the host with a real socket.getaddrinfo() call (for the maintenance notifications
        # endpoint type, and in debug logs). The host of a fake connection names a server, not a machine, so there is
        # nothing to resolve. See https://github.com/cunla/fakeredis-py/issues/513
        return None

    def repr_pieces(self) -> list[tuple[str, Any]]:
        pieces = [("server", self._server), ("db", self.db)]
        if self.client_name:
            pieces.append(("client_name", self.client_name))
        return pieces

    def __str__(self) -> str:
        return self.server_key
