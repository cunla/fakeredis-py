"""How `FakeSocket` parses the commands it is sent, whatever pieces they come in."""

import pytest

import fakeredis

COMMANDS = b"".join(
    (
        b"*3\r\n$3\r\nSET\r\n$3\r\nkey\r\n$6\r\na\r\nb\nc\r\n",
        b"*2\r\n$3\r\nGET\r\n$3\r\nkey\r\n",
        b"*3\r\n$3\r\nSET\r\n$3\r\nkey\r\n$0\r\n\r\n",
        b"*2\r\n$6\r\nSTRLEN\r\n$3\r\nkey\r\n",
    )
)


@pytest.mark.parametrize("size", [1, 2, 3, 7, 20, len(COMMANDS)])
def test_commands_split_over_pieces(size: int):
    connection = fakeredis.FakeRedis().connection_pool.get_connection()
    connection.connect()
    for start in range(0, len(COMMANDS), size):
        connection._sock.sendall(COMMANDS[start : start + size])
    replies = [connection.read_response() for _ in range(4)]
    assert replies == [b"OK", b"a\r\nb\nc", b"OK", 0]
