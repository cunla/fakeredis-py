import socket
import threading
import time
from queue import Queue

import pytest
import redis

pytestmark = []
pytestmark.extend(
    [
        pytest.mark.tcp_server,
    ]
)


def test_pubsub(tcp_server_address: tuple[str, int]):
    def _listen(pubsub: redis.client.PubSub, q: Queue):
        for count, message in enumerate(pubsub.listen(), start=1):
            q.put(message)
            if count == 4:
                pubsub.close()

    channel = "ch1"
    patterns = ["ch1*", "ch[1]", "ch?"]

    with redis.Redis(host=tcp_server_address[0], port=tcp_server_address[1]) as r:
        pubsub = r.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(channel)
        pubsub.psubscribe(*patterns)
        time.sleep(1)

        q = Queue()
        t = threading.Thread(target=_listen, args=(pubsub, q))
        t.start()
        msg = "hello world"
        r.publish(channel, msg)
        t.join()

        msg1 = q.get()
        msg2 = q.get()
        msg3 = q.get()
        msg4 = q.get()

        bpatterns = [pattern.encode() for pattern in patterns]
        bpatterns.append(channel.encode())
        msg = msg.encode()
        assert msg1["data"] == msg
        assert msg1["channel"] in bpatterns
        assert msg2["data"] == msg
        assert msg2["channel"] in bpatterns
        assert msg3["data"] == msg
        assert msg3["channel"] in bpatterns
        assert msg4["data"] == msg
        assert msg4["channel"] in bpatterns


def test_pubsub_messages_are_pushes_in_resp3(tcp_server_address: tuple[str, int]):
    with socket.create_connection(tcp_server_address, timeout=5) as sock, sock.makefile("rb") as reader:
        sock.sendall(b"*2\r\n$9\r\nSUBSCRIBE\r\n$3\r\nfoo\r\n")
        assert reader.read(len(b"*3\r\n")) == b"*3\r\n"
    with socket.create_connection(tcp_server_address, timeout=5) as sock, sock.makefile("rb") as reader:
        sock.sendall(b"*2\r\n$5\r\nHELLO\r\n$1\r\n3\r\n*2\r\n$9\r\nSUBSCRIBE\r\n$3\r\nfoo\r\n")
        line = reader.readline()
        while not line.startswith(b">"):  # skip the reply to HELLO
            line = reader.readline()
        assert line == b">3\r\n"
        assert reader.read(24) == b"$9\r\nsubscribe\r\n$3\r\nfoo\r\n"
