"""A long local operation must not look like a dead client to the server, nor
make the server look dead to the client.

On 2026-11-29 a ``session-sync pull`` committed a 1.3 GB stream locally for
fifteen minutes. The remote ``serve`` saw no frame in that time and left at its
120 s idle deadline; the client's own deadline had not moved since the last
chunk either, so the run ended "Replica connection deadline exceeded" after the
commit had succeeded, and the acknowledgement never reached the sender
(docs/issues/0011). The client now heartbeats for the life of the connection,
the server reads past those frames, and a request resets the client's deadline
when it is sent, so only the server's silence counts against it.
"""

from contextlib import closing
import sys
import time

import pytest

from agent_session_tools.replication import wire
from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import ProcessConnection

SERVER = (
    "import sys\n"
    "from agent_session_tools.replication import wire\n"
    "class Endpoint:\n"
    "    def call(self, operation, arguments):\n"
    "        return {'answered': operation}\n"
    "    def check(self): pass\n"
    "    def before_result(self, operation, result): pass\n"
    "wire.serve(Endpoint(), 0, 1, timeout=float(sys.argv[1]))\n"
)


def _peer(server_timeout, client_timeout):
    return ProcessConnection(
        [sys.executable, "-c", SERVER, str(server_timeout)], timeout=client_timeout
    )


def test_client_heartbeats_carry_a_long_local_operation(monkeypatch):
    monkeypatch.setattr(wire, "HEARTBEAT_SECONDS", 0.05)
    with closing(_peer(0.4, 0.4)) as peer:
        assert peer.call("ready", {}) == {"answered": "ready"}
        time.sleep(1.2)  # a local commit, longer than both idle deadlines
        assert peer.call("again", {}) == {"answered": "again"}
        assert peer._heartbeat.failed is None


def test_without_heartbeats_the_server_leaves_at_its_deadline(monkeypatch):
    monkeypatch.setattr(wire, "HEARTBEAT_SECONDS", 60.0)
    with closing(_peer(0.4, 30)) as peer:
        assert peer.call("ready", {}) == {"answered": "ready"}
        time.sleep(1.2)
        with pytest.raises(ReplicaError):
            peer.call("again", {})


def test_a_client_heartbeat_does_not_move_the_clients_own_deadline(monkeypatch):
    """A heartbeat written by the client is not progress by the server."""
    monkeypatch.setattr(wire, "HEARTBEAT_SECONDS", 0.05)
    slow = (
        "import sys, time\n"
        "from agent_session_tools.replication import wire\n"
        "wire.HEARTBEAT_SECONDS = 60.0\n"  # the server never heartbeats
        "class Endpoint:\n"
        "    def call(self, operation, arguments):\n"
        "        if operation == 'slow': time.sleep(2)\n"
        "        return {'answered': operation}\n"
        "    def check(self): pass\n"
        "    def before_result(self, operation, result): pass\n"
        "wire.serve(Endpoint(), 0, 1, timeout=30)\n"
    )
    with closing(ProcessConnection([sys.executable, "-c", slow], timeout=0.4)) as peer:
        assert peer.call("ready", {}) == {"answered": "ready"}
        began = time.monotonic()
        with pytest.raises(ReplicaError, match="deadline"):
            peer.call("slow", {})
        assert time.monotonic() - began < 1.5, "the silent server was noticed in time"
    assert wire.HEARTBEAT_SECONDS == 0.05
