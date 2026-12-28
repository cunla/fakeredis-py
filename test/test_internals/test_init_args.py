import gc
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

import pytest
import redis
import redis.asyncio

import fakeredis
from fakeredis._clients._setup import _get_args_to_warn
from test.testtools import pool_get_connection, run_test_if_redispy_ver


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "6")
@mock.patch("warnings.warn")
def test_deprecated_args_show_warnings_for_retry_on_timeout(warn_mock: mock.MagicMock):
    fakeredis.FakeStrictRedis(host="localhost", port=6390, db=0, retry_on_timeout=True)
    warn_mock.assert_called_once_with(
        "Call to '__init__' function with deprecated usage of input argument/s 'retry_on_timeout'. (TimeoutError is included by default.) -- Deprecated since version 6.0.0.",
        category=DeprecationWarning,
        stacklevel=mock.ANY,
    )


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "7.2")
@mock.patch("warnings.warn")
def test_deprecated_args_show_warnings_for_lib_name(warn_mock: mock.MagicMock):
    fakeredis.FakeStrictRedis(host="localhost", port=6390, db=0, lib_name="SDSS")
    warn_mock.assert_called_once_with(
        "Call to '__init__' function with deprecated usage of input argument/s 'lib_name'. (Use 'driver_info' parameter instead. lib_name and lib_version will be removed in a future version.)",
        category=DeprecationWarning,
        stacklevel=mock.ANY,
    )


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "6")
@mock.patch("warnings.warn")
def test_deprecated_args_no_warnings(warn_mock: mock.MagicMock):
    fakeredis.FakeStrictRedis(host="localhost", port=6390, db=0, version=6)
    warn_mock.assert_not_called()
    fakeredis.FakeAsyncRedis(host="localhost", port=6390, db=0, version=6)
    warn_mock.assert_not_called()


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "7.2")
@pytest.mark.parametrize("client_class", [redis.Redis, redis.asyncio.Redis])
def test_deprecated_args_are_found_in_the_decorator(client_class: type[Any]):
    # Finding none would forward the deprecated defaults and make every client creation warn (redis-py 8.2 moved them
    # out of the wrapper's closure into its `_deprecated_args_layers` attribute, see #636).
    assert {"retry_on_timeout", "lib_name", "lib_version"} <= _get_args_to_warn(client_class.__init__)


@pytest.mark.fake
@pytest.mark.parametrize("server_type", ["redis", "valkey", "dragonfly", "kividb"])
def test_supported_server_types(server_type: str):
    r = fakeredis.FakeStrictRedis(server_type=server_type)
    r.set("foo", "bar")
    assert r.get("foo") == b"bar"


@pytest.mark.fake
def test_unsupported_server_type():
    with pytest.raises(ValueError, match="Unsupported server type: mongo"):
        fakeredis.FakeServer(server_type="mongo")


@pytest.mark.fake
class TestInitArgs:
    def test_singleton(self):
        shared_server = fakeredis.FakeServer()
        r1 = fakeredis.FakeRedis()
        r2 = fakeredis.FakeRedis(server=fakeredis.FakeServer())
        r3 = fakeredis.FakeRedis(server=shared_server)
        r4 = fakeredis.FakeRedis(server=shared_server)

        r1.set("foo", "bar")
        r3.set("bar", "baz")

        assert "foo" in r1
        assert "foo" not in r2
        assert "foo" not in r3

        assert "bar" in r3
        assert "bar" in r4
        assert "bar" not in r1

    def test_host_init_arg(self):
        db = fakeredis.FakeStrictRedis(host="localhost")
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_no_real_dns_lookup_on_connect(self):
        # redis-py>=8.0 performs a real socket.getaddrinfo() call during the RESP3 maintenance-notifications handshake.
        # FakeRedis must not make any real network calls. See https://github.com/cunla/fakeredis-py/issues/513
        def _no_dns(*args: Any, **kwargs: Any):
            raise AssertionError("FakeRedis attempted a real DNS lookup via socket.getaddrinfo")

        with mock.patch("socket.getaddrinfo", _no_dns):
            db = fakeredis.FakeStrictRedis(protocol=3)
            db.set("foo", "bar")
            assert db.get("foo") == b"bar"

    @pytest.mark.asyncio
    async def test_no_real_dns_lookup_on_connect_async(self):
        def _no_dns(*args: Any, **kwargs: Any):
            raise AssertionError("FakeAsyncRedis attempted a real DNS lookup via socket.getaddrinfo")

        with mock.patch("socket.getaddrinfo", _no_dns):
            db = fakeredis.FakeAsyncRedis(protocol=3)
            await db.set("foo", "bar")
            assert await db.get("foo") == b"bar"
            await db.aclose() if hasattr(db, "aclose") else await db.close()

    def test_with_user_password(self):
        username = "fakeredis-user"
        password = "fakeredis-password"
        db = fakeredis.FakeStrictRedis(host="localhost")
        db.acl_setuser(username, enabled=True, passwords=[f"+{password}"], commands=["+set", "+get"])

        db = fakeredis.FakeStrictRedis(host="localhost", username=username, password=password)
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_from_url(self):
        db = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/0")
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_from_url_ping(self):
        client = fakeredis.FakeRedis.from_url("redis://localhost:6390/0")
        client.ping()

    def test_from_url_user(self):
        username = "fakeredis-user"
        db = fakeredis.FakeStrictRedis(host="localhost", port=6390, db=0)
        db.acl_setuser(username, enabled=True, nopass=True, commands=["+set", "+get"])

        db = fakeredis.FakeStrictRedis.from_url(f"redis://{username}@localhost:6390/0")
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_from_url_user_password(self):
        username = "fakeredis-user"
        password = "fakeredis-password"
        server = fakeredis.FakeServer()
        db = fakeredis.FakeStrictRedis(host="localhost", port=6390, server=server)
        db.acl_setuser(username, enabled=True, passwords=[f"+{password}"], commands=["+set", "+get"])

        db = fakeredis.FakeStrictRedis.from_url(f"redis://{username}:{password}@localhost:6390/0", server=server)
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_from_url_with_db_arg(self):
        db = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/0")
        db1 = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/1")
        db2 = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/", db=2)
        db.set("foo", "foo0")
        db1.set("foo", "foo1")
        db2.set("foo", "foo2")
        assert db.get("foo") == b"foo0"
        assert db1.get("foo") == b"foo1"
        assert db2.get("foo") == b"foo2"

    def test_from_url_db_value_error(self):
        # In the case of ValueError, should default to 0, or be absent in redis-py 4.0
        db = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/a")
        assert db.connection_pool.connection_kwargs.get("db", 0) == 0

    def test_can_pass_through_extra_args(self):
        db = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/0", decode_responses=True)
        db.set("foo", "bar")
        assert db.get("foo") == "bar"

    @run_test_if_redispy_ver("lt", "8")
    def test_can_allow_extra_args(self):
        db = fakeredis.FakeStrictRedis.from_url(
            "redis://localhost:6390/0",
            socket_connect_timeout=11,
            socket_timeout=12,
            socket_keepalive=True,
            socket_keepalive_options={60: 30},
            socket_type=1,
            retry_on_timeout=True,
        )
        fake_conn = db.connection_pool.make_connection()
        assert fake_conn.socket_connect_timeout == 11
        assert fake_conn.socket_timeout == 12
        assert fake_conn.socket_keepalive is True
        assert fake_conn.socket_keepalive_options == {60: 30}
        assert fake_conn.socket_type == 1
        assert fake_conn.retry_on_timeout is True

        # Make fallback logic match redis-py
        db = fakeredis.FakeStrictRedis.from_url(
            "redis://localhost:6390/0", socket_connect_timeout=None, socket_timeout=30
        )
        fake_conn = db.connection_pool.make_connection()
        assert fake_conn.socket_connect_timeout == fake_conn.socket_timeout
        assert fake_conn.socket_keepalive_options == {}

    def test_repr(self):
        # repr is human-readable, so we only test that it doesn't crash, and that it contains the db number.
        db = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/11")
        rep = repr(db)
        assert "db=11" in rep

    def test_from_unix_socket(self):
        db = fakeredis.FakeStrictRedis.from_url("unix://a/b/c")
        db.set("foo", "bar")
        assert db.get("foo") == b"bar"

    def test_same_connection_params(self):
        r1 = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/11")
        r2 = fakeredis.FakeStrictRedis.from_url("redis://localhost:6390/11")
        r3 = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
        r1.set("foo", "bar")
        assert r2.get("foo") == b"bar"
        assert not r3.exists("foo")

    def test_same_path_shares_server(self):
        r1 = fakeredis.FakeStrictRedis.from_url("unix:///tmp/fakeredis.sock")
        r2 = fakeredis.FakeStrictRedis.from_url("unix:///tmp/fakeredis.sock")
        r3 = fakeredis.FakeStrictRedis.from_url("unix:///tmp/fakeredis_other.sock")

        r1.set("foo", "bar")

        assert r2.get("foo") == b"bar"
        assert r3.get("foo") is None

    def test_new_server_with_positional_args(self):
        from fakeredis import FakeRedis

        # same host, default port and db index
        fake_redis_1 = FakeRedis("localhost")
        fake_redis_2 = FakeRedis("localhost")

        fake_redis_1.set("foo", "bar")

        assert fake_redis_2.get("foo") == b"bar"

        # same host and port
        fake_redis_1 = FakeRedis("localhost", 6000)
        fake_redis_2 = FakeRedis("localhost", 6000)

        fake_redis_1.set("foo", "bar")

        assert fake_redis_2.get("foo") == b"bar"

        # same connection parameters, but different db index
        fake_redis_1 = FakeRedis("localhost", 6000, 0)
        fake_redis_2 = FakeRedis("localhost", 6000, 1)

        fake_redis_1.set("foo", "bar")

        assert fake_redis_2.get("foo") is None

        # mix of positional arguments and keyword args
        fake_redis_1 = FakeRedis("localhost", port=6000, db=0)
        fake_redis_2 = FakeRedis("localhost", port=6000, db=1)

        fake_redis_1.set("foo", "bar")

        assert fake_redis_2.get("foo") is None


@pytest.mark.fake
def test_major_versions_sharing_a_first_digit_get_separate_servers():
    r1 = fakeredis.FakeRedis(host="versions", version=1)
    r10 = fakeredis.FakeRedis(host="versions", version=10)
    r1.set("foo", "bar")
    assert r10.get("foo") is None


@pytest.mark.fake
def test_client_ids_are_consecutive_and_renewed_on_reconnect():
    server = fakeredis.FakeServer()
    clients = [fakeredis.FakeRedis(server=server) for _ in range(3)]
    assert [client.client_id() for client in clients] == [1, 2, 3]

    conn = pool_get_connection(clients[0].connection_pool)
    conn.disconnect()
    conn.connect()
    assert conn.get_socket()._client_info["id"] == 4


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "7.2")
def test_connections_report_the_client_library_without_looking_its_version_up_again():
    server = fakeredis.FakeServer()
    fakeredis.FakeRedis(server=server).ping()
    with mock.patch("importlib.metadata.version", side_effect=AssertionError("version looked up again")):
        for client in (
            fakeredis.FakeRedis(server=server),
            fakeredis.FakeStrictRedis(server=server, protocol=3),
            fakeredis.FakeRedis.from_url("redis://localhost:6390/0"),
        ):
            info = client.client_info()
            assert info["lib-name"] == "redis-py"
    assert fakeredis.FakeRedis(server=server).client_info()["lib-ver"] == redis.__version__


@pytest.mark.fake
@run_test_if_redispy_ver("gte", "7.2")
def test_connection_keeps_the_driver_info_it_is_given():
    from redis.driver_info import DriverInfo

    server = fakeredis.FakeServer()
    pool = redis.ConnectionPool(
        connection_class=fakeredis.FakeRedisConnection,
        server=server,
        driver_info=DriverInfo(name="my-lib", lib_version="1.2.3"),
    )
    info = redis.Redis(connection_pool=pool).client_info()
    assert info["lib-name"] == "my-lib"
    assert info["lib-ver"] == "1.2.3"

    # Connections do not share one DriverInfo: it is mutable.
    c1 = pool_get_connection(fakeredis.FakeRedis(server=server).connection_pool)
    c2 = pool_get_connection(fakeredis.FakeRedis(server=server).connection_pool)
    assert c1.driver_info == c2.driver_info
    assert c1.driver_info is not c2.driver_info


@pytest.mark.fake
@pytest.mark.parametrize("client_class", [fakeredis.FakeRedis, fakeredis.FakeStrictRedis])
def test_server_of_client_without_address_is_freed_with_the_client(client_class: Any):
    r = client_class()
    r.set("foo", "bar")
    server = weakref.ref(pool_get_connection(r.connection_pool)._server)
    del r
    gc.collect()
    assert server() is None


@pytest.mark.fake
@pytest.mark.asyncio
async def test_server_of_async_client_without_address_is_freed_with_the_client():
    r = fakeredis.FakeAsyncRedis()
    await r.set("foo", "bar")
    server = weakref.ref(r.connection_pool._available_connections[0]._server)
    await r.connection_pool.disconnect()
    del r
    gc.collect()
    assert server() is None


@pytest.mark.fake
def test_server_of_client_without_address_outlives_its_connections():
    r = fakeredis.FakeRedis()
    r.set("foo", "bar")
    r.connection_pool.disconnect()
    r.connection_pool.reset()
    gc.collect()
    assert r.get("foo") == b"bar"


@pytest.mark.fake
def test_client_without_address_shares_its_server_by_connection_kwargs():
    """Libraries such as rq build a second client from the connection kwargs of the first."""
    r = fakeredis.FakeRedis()
    r.set("foo", "bar")
    other = fakeredis.FakeRedis(host=r.connection_pool.connection_kwargs["host"])
    assert other.get("foo") == b"bar"


@pytest.mark.fake
def test_server_of_client_with_address_outlives_the_client():
    fakeredis.FakeRedis(host="outlives-the-client").set("foo", "bar")
    gc.collect()
    assert fakeredis.FakeRedis(host="outlives-the-client").get("foo") == b"bar"


@pytest.mark.fake
def test_default_version_is_the_same_everywhere():
    clients = [
        fakeredis.FakeRedis(),
        fakeredis.FakeStrictRedis(host="default-version"),
        fakeredis.FakeRedis.from_url("redis://default-version:6390/0"),
        fakeredis.FakeRedis(server=fakeredis.FakeServer()),
    ]
    for client in clients:
        assert client.info("server")["redis_version"] == "8.0.0"


@pytest.mark.fake
@pytest.mark.asyncio
async def test_async_default_version():
    for client in (fakeredis.FakeAsyncRedis(), fakeredis.FakeAsyncRedis.from_url("redis://default-version:6390/0")):
        assert (await client.info("server"))["redis_version"] == "8.0.0"
        await client.aclose() if hasattr(client, "aclose") else await client.close()


@pytest.mark.fake
@pytest.mark.parametrize("version", ["7.4.0-rc1", "7.4.0-M02", "7.4.0-int.1", "7.4.0", "7.4", (7, 4)])
def test_version_formats(version: Any):
    assert fakeredis.FakeRedis(version=version).info("server")["redis_version"] == "7.4.0"


@pytest.mark.fake
@pytest.mark.parametrize("version", ["latest", "", "7.", "7.x", "7.4.0rc1", "7.4.0-"])
def test_invalid_version(version: str):
    with pytest.raises(ValueError, match=f"Unsupported version: '{version}'"):
        fakeredis.FakeRedis(version=version)


def test_threads_connecting_to_one_address_share_a_server(monkeypatch: pytest.MonkeyPatch):
    init = fakeredis.FakeServer.__init__

    def slow_init(self: fakeredis.FakeServer, *args: Any, **kwargs: Any) -> None:
        time.sleep(0.05)  # long enough for the other threads to find no server either
        init(self, *args, **kwargs)

    monkeypatch.setattr(fakeredis.FakeServer, "__init__", slow_init)
    key = f"shared-by-threads-{uuid.uuid4()}"
    with ThreadPoolExecutor(4) as executor:
        servers = list(executor.map(lambda _: fakeredis.FakeServer.get_server(key, (8,), "redis"), range(4)))
    assert len({id(server) for server in servers}) == 1
