"""A refused request names its reason when, and only when, the reason is safe to repeat.

On 2026-11-29 two peers refused the work Mac's ``bind`` with the one line
``Remote replica refused bind; no completion is claimed``. The server had raised
``ReplicaError("Peer instance changed; managed reconciliation is required")``,
but ``serve`` sent ``result: null``, ``server.main`` exited 1 without a word and
the client discards the server's stderr, so nothing on either machine recorded
why. A ``ReplicaError`` text is a fixed literal or a count written for the peer,
so the server now carries it in the ``ok: false`` envelope and the client repeats
it. Any other exception's text may name a path or a value and stays hidden.
"""

from contextlib import closing
import sys

import pytest

from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import (
    MAX_REFUSAL_CHARS,
    ProcessConnection,
    refusal,
    refusal_reason,
)

SERVER = (
    "import sys\n"
    "from agent_session_tools.replication import wire\n"
    "from agent_session_tools.replication.policy import ReplicaError\n"
    "class Endpoint:\n"
    "    def call(self, operation, arguments):\n"
    "        if operation == 'replica':\n"
    "            raise ReplicaError('Peer instance changed; managed reconciliation is required')\n"
    "        if operation == 'other':\n"
    "            raise ValueError('/Users/someone/.config/studyloop/sessions.db is odd')\n"
    "        return {'ok': operation}\n"
    "    def check(self): pass\n"
    "    def before_result(self, operation, result): pass\n"
    "wire.serve(Endpoint(), 0, 1, timeout=30)\n"
)


def _peer():
    return ProcessConnection([sys.executable, "-c", SERVER], timeout=30)


def test_a_replica_error_reaches_the_client_verbatim():
    with closing(_peer()) as peer:
        assert peer.call("hello", {}) == {"ok": "hello"}
        with pytest.raises(ReplicaError) as raised:
            peer.call("replica", {})
    assert str(raised.value) == (
        "Remote replica refused replica; no completion is claimed: "
        "Peer instance changed; managed reconciliation is required"
    )


def test_any_other_exception_stays_a_bare_refusal():
    with closing(_peer()) as peer:
        with pytest.raises(ReplicaError) as raised:
            peer.call("other", {})
    assert str(raised.value) == "Remote replica refused other; no completion is claimed"


def test_server_side_reason_is_only_a_short_printable_replica_error():
    assert refusal(ReplicaError("Outgoing scope permission is withdrawn")) == {
        "refused": "Outgoing scope permission is withdrawn"
    }
    assert refusal(ValueError("Outgoing scope permission is withdrawn")) is None
    assert refusal(ReplicaError("")) is None
    assert refusal(ReplicaError("two\nlines")) is None
    assert refusal(ReplicaError("x" * (MAX_REFUSAL_CHARS + 1))) is None
    assert refusal(ReplicaError("caf\u00e9")) is None


def test_client_repeats_only_a_well_formed_reason():
    assert refusal_reason({"refused": "Replica schema mismatch"}) == (
        "Replica schema mismatch"
    )
    assert refusal_reason(None) is None
    assert refusal_reason({"refused": "a", "extra": 1}) is None
    assert refusal_reason({"refused": 7}) is None
    assert refusal_reason({"refused": ""}) is None
    assert refusal_reason({"refused": "x" * (MAX_REFUSAL_CHARS + 1)}) is None
    assert refusal_reason({"refused": "tab\tseparated"}) is None
    assert refusal_reason({"refused": "non-ascii \u2014 dash"}) is None
    assert refusal_reason("Replica schema mismatch") is None
