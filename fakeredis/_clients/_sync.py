from __future__ import annotations

import queue
import time
import warnings
from collections.abc import Sequence
from typing import Any, cast

import redis

from fakeredis import _msgs as msgs
from fakeredis._clients._base import FakeBaseConnectionMixin
from fakeredis._clients._setup import build_client_kwds
from fakeredis._core import DEFAULT_VERSION, FakeSelector, FakeServer
from fakeredis._helpers import PushMessage
from fakeredis._socket import FakeSocket
from fakeredis._typing import RaiseErrorTypes, Self, ServerType, VersionType


class FakeBaseConnection(FakeBaseConnectionMixin):
    _connection_error_class = redis.ConnectionError
    _timeout_error_class: type[Exception] = redis.TimeoutError

    @staticmethod
    def _health_check_clock() -> float:
        """The clock the client library's check_health() compares next_health_check against."""
        # redis-py<6 times its health checks with the wall clock, later versions with a monotonic one.
        return time.monotonic()

    def connect(self) -> None:
        if self._sock:
            # redis-py calls this before every command; an open connection already has its selector.
            return
        super().connect()  # type: ignore
        # The selector is set in redis.Connection.connect() after _connect() is called
        self._selector: FakeSelector | None = FakeSelector(self._sock)

    def activate_maint_notifications_handling_if_enabled(self, *args: Any, **kwargs: Any) -> None:
        # redis-py>=8.0 performs a real socket.getaddrinfo() DNS lookup here to determine the endpoint type for RESP3
        # maintenance notifications. A fake server never sends those notifications, so we skip the handshake entirely to
        # avoid any real network calls. See https://github.com/cunla/fakeredis-py/issues/513
        return None

    def _add_maint_notifications_to_handshake(self, *args: Any, **kwargs: Any) -> None:
        # redis-py>=8.2 sends the maintenance notifications command along with the rest of the handshake instead of
        # through activate_maint_notifications_handling_if_enabled(); skip it for the same reason.
        return None

    def _connect(self) -> FakeSocket:
        if not self._server.connected:
            raise self._connection_error_class(msgs.CONNECTION_ERROR_MSG)
        return FakeSocket(
            self._server,
            client_class=self._client_class,
            db=self.db,
            lua_modules=self._lua_modules,
            client_info=self._client_info,
        )

    def can_read(self, timeout: float | None = 0) -> bool:
        if not self._server.connected:
            return True
        if not self._sock:
            self.connect()
        # We use check_can_read rather than can_read, because on redis-py<3.2, FakeSelector inherits from a stub
        # BaseSelector which doesn't implement can_read. Normally can_read provides retries on EINTR, but that's not
        # necessary for the implementation of FakeSelector.check_can_read.
        return self._selector is not None and self._selector.check_can_read(timeout)

    def read_response(self, **kwargs: Any) -> Any:
        if not self._sock:
            raise self._connection_error_class(msgs.CONNECTION_ERROR_MSG)
        # Newer client libraries pass a timeout for this read, where None waits forever. Anything else, their "not given"
        # sentinel included, leaves it to the socket_timeout of the connection.
        timeout = kwargs.get("timeout", self.socket_timeout)
        if timeout is not None and not isinstance(timeout, (int, float)):
            timeout = self.socket_timeout
        deadline = None if timeout is None else time.monotonic() + timeout
        disconnect_on_error = kwargs.get("disconnect_on_error", True)
        response = self._next_response(deadline, disconnect_on_error)
        # Like the RESP3 parser of the client library: a push message is no reply to a command, so unless the caller
        # (PubSub) asks for those, drop it and wait for the reply.
        while isinstance(response, PushMessage) and not kwargs.get("push_request", False):
            response = self._next_response(deadline, disconnect_on_error)

        self._defer_health_check(self._health_check_clock())
        if isinstance(response, RaiseErrorTypes):
            raise response
        res = response if kwargs.get("disable_decoding", False) else self._decode(response)
        return res

    def _next_response(self, deadline: float | None, disconnect_on_error: bool) -> Any:
        """Take the next response off the queue, waiting for it until `deadline` (on time.monotonic)."""
        conn = cast(Any, self)  # disconnect() belongs to the client library's connection class
        responses = conn._sock.responses
        if self._server.connected and deadline is None:
            if conn._sock.publish_expired_keys() and not FakeSelector(conn._sock).check_can_read(None):
                raise self._connection_error_class(msgs.CONNECTION_ERROR_MSG)  # closed in the meantime
            return responses.get()
        try:
            return responses.get_nowait()
        except queue.Empty:
            pass
        error: Exception
        if not self._server.connected:
            error = self._connection_error_class(msgs.CONNECTION_ERROR_MSG)
        elif FakeSelector(self._sock).check_can_read(deadline - time.monotonic()):  # type: ignore[operator]
            return responses.get()
        else:
            error = self._timeout_error_class(self._timeout_message())
        if disconnect_on_error:
            conn.disconnect()
        raise error

    def _get_from_local_cache(self, command: Sequence[str]) -> None:
        return None

    def get_socket(self) -> FakeSocket:
        if not self._sock:
            self.connect()
        return self._sock  # type: ignore


class FakeRedisConnection(FakeBaseConnection, redis.Connection):
    _connection_error_class = redis.ConnectionError


def FakeConnection(*args: Any, **kwargs: Any) -> FakeRedisConnection:
    warnings.warn("FakeConnection is deprecated. Use FakeRedisConnection instead", DeprecationWarning, 2)
    return FakeRedisConnection(*args, **kwargs)


class FakeRedisMixin:
    def __init__(
        self,
        *args: Any,
        server: FakeServer | None = None,
        version: VersionType | str | int = DEFAULT_VERSION,
        server_type: ServerType = "redis",
        lua_modules: set[str] | None = None,
        client_class: type[redis.Redis] = redis.Redis,
        connection_class: type[FakeBaseConnection] = FakeRedisConnection,
        connection_pool_class: type[redis.ConnectionPool] = redis.ConnectionPool,
        **kwargs: Any,
    ) -> None:
        """
        :param server: The FakeServer instance to use for this connection.
        :param version: The Redis version to use, as a tuple (major, minor).
        :param server_type: The type of server, e.g., "redis", "valkey", "dragonfly", "kividb".
        :param lua_modules: A set of Lua modules to load.
        :param client_class: The Redis client class to use, e.g., redis.Redis or valkey.Valkey.
        """
        # Sync clients ignore the `connected` flag, preserving historical behavior.
        kwargs.pop("connected", None)
        kwds = build_client_kwds(
            *args,
            client_class=client_class,
            connection_class=connection_class,
            connection_pool_class=connection_pool_class,
            version=version,
            server_type=server_type,
            lua_modules=lua_modules,
            server=server,
            **kwargs,
        )
        super().__init__(**kwds)

    @classmethod
    def from_url(cls, *args: Any, **kwargs: Any) -> Self:
        kwargs.setdefault("version", DEFAULT_VERSION)
        kwargs.setdefault("server_type", "redis")
        connection_pool_class = kwargs.pop("connection_pool_class", redis.ConnectionPool)
        pool = connection_pool_class.from_url(*args, **kwargs)
        # Now override how it creates connections
        pool.connection_class = kwargs.get("connection_class", FakeRedisConnection)
        return cls(*args, connection_pool=pool, **kwargs)


class FakeStrictRedis(FakeRedisMixin, redis.StrictRedis):
    pass


class FakeRedis(FakeRedisMixin, redis.Redis):
    pass
