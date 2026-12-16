"""Design F (docs/issues/0013): a bounded automatic re-run after one of the
two optimistic refusals (docs/issues/0005, 0008) -- unchanged, exactly as
strict as they always were; only the INITIATOR's response to hitting one
changes.

``coordinator.run``'s retry wrapper is tested directly (not through the CLI):
each attempt calls ``ssh.connect`` for its "remote" side, which is
monkeypatched here to return a real, plain, in-process ``Endpoint`` for node
``b`` instead of spawning ssh -- the two sides are exactly as real as
``tests/test_replica_coordinator.py``'s own ``local()`` helper, just wired
through the seam ``coordinator.run`` actually uses. The injections reuse the
same techniques as ``test_replica_coordinator.py``'s
``test_push_still_refuses_an_access_change_during_snapshot_selection`` /
``..._offered_row_changed_before_release``, firing only on an explicit call
count so attempt 2 sees no further interference.
"""

from __future__ import annotations

import json
import time

import pytest

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.replication import coordinator, ledger, run_lock, snapshot, ssh
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import refusal, refusal_reason


def _write_node(tmp_path, name, peers):
    root = tmp_path / name
    root.mkdir()
    db = root / "sessions.db"
    config = {
        "database": {"path": str(db)},
        "logging": {"path": str(root / "test.log"), "level": "WARNING"},
        "memory": {
            "default_scope": "personal",
            "projects": {"p": {"scope": "personal", "roots": [str(root / "personal")]}},
            "sync": {
                "node_id": name,
                "peers": {p: {"allowed_scopes": ["personal"]} for p in peers},
            },
        },
    }
    conn = records.connect(db)
    apply_policy(conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False)
    conn.execute(
        "INSERT INTO sessions(id,source,project_path) VALUES ('s1','codex',?)",
        (config["memory"]["projects"]["p"]["roots"][0],),
    )
    conn.execute(
        "INSERT INTO messages(id,session_id,role,content) VALUES ('s1-m','s1','user','hi')"
    )
    conn.commit()
    apply_policy(conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False)
    conn.close()
    return {"db": db, "config": config}


@pytest.fixture
def nodes(tmp_path, monkeypatch):
    result = {
        "a": _write_node(tmp_path, "a", ("b",)),
        "b": _write_node(tmp_path, "b", ("a",)),
    }
    cfg_path = tmp_path / "a-config.json"
    cfg_path.write_text(json.dumps(result["a"]["config"]))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg_path))
    monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
    return result


def _patch_fake_remote(monkeypatch, nodes):
    """``ssh.connect`` returns a real, plain, in-process Endpoint for node b."""

    def fake_connect(config, peer, *, user=None, reporter=None):
        node = nodes[peer]
        return Endpoint(
            "a", db=node["db"], loader=lambda: node["config"], reporter=reporter
        )

    monkeypatch.setattr(ssh, "connect", fake_connect)


def _racy_collect_on_call(monkeypatch, db, statement, *, only_call):
    """``snapshot.collect`` triggers ``statement`` on a second connection, but
    only on the ``only_call``-th invocation across the WHOLE test -- so a
    retried second attempt sees no further interference."""
    calls = []
    original = snapshot.collect

    def collect(conn, policy, scope, **kwargs):
        rows = original(conn, policy, scope, **kwargs)
        calls.append(1)
        if len(calls) == only_call:
            with ledger._write(db) as writer:
                writer.execute(statement)
        return rows

    monkeypatch.setattr(snapshot, "collect", collect)
    return calls


# ---------------------------------------------------------------------------
# 9a. an injected access-revision bump between negotiation and export makes
#     attempt 1 refuse and attempt 2 succeed with a receipt.
# ---------------------------------------------------------------------------


def test_access_change_between_negotiation_and_export_retries_and_succeeds(
    nodes, monkeypatch
):
    _patch_fake_remote(monkeypatch, nodes)
    calls = _racy_collect_on_call(
        monkeypatch,
        nodes["a"]["db"],
        "UPDATE context_access_state SET revision=revision+1 WHERE id=1",
        only_call=1,
    )
    seen_retries = []
    import agent_session_tools.replication.progress as progress_mod

    class Recorder(progress_mod.NullReporter):
        def retry(self, *, reason, attempt):
            seen_retries.append((attempt, reason))

    result = coordinator.run(
        "b", direction="push", db=nodes["a"]["db"], retries=2, reporter=Recorder()
    )

    assert result["canonical_phase_completed"]
    # Attempt 1's prepare calls collect() once and refuses before reaching
    # release. Attempt 2's prepare calls collect() once more; its OWN release
    # right after -- nothing having changed since THAT prepare -- now takes
    # the docs/issues/0014 fast path instead of re-exporting, so it adds no
    # further call (one fewer than before that change).
    assert len(calls) == 2, calls
    assert len(seen_retries) == 1
    assert seen_retries[0][0] == 1
    assert "Sender access changed" in seen_retries[0][1]


# ---------------------------------------------------------------------------
# 9b. an injected offered-row change before release likewise.
# ---------------------------------------------------------------------------


def test_offered_row_changed_before_release_retries_and_succeeds(nodes, monkeypatch):
    # direction="push" means the SENDER calling ``release`` is the LOCAL
    # Endpoint (node a), constructed inside ``coordinator.run`` itself, not
    # the fake remote this test controls directly -- so the race is injected
    # at the class level and keyed to fire on the first call only.
    _patch_fake_remote(monkeypatch, nodes)
    original_release = Endpoint._release
    release_calls = []

    def racy_release(self, offer):
        release_calls.append(1)
        if len(release_calls) == 1:
            with ledger._write(nodes["a"]["db"]) as writer:
                writer.execute(
                    "INSERT INTO messages(id,session_id,role,content) VALUES "
                    "('raced','s1','user','changed before release')"
                )
        return original_release(self, offer)

    monkeypatch.setattr(Endpoint, "_release", racy_release)

    result = coordinator.run("b", direction="push", db=nodes["a"]["db"], retries=2)

    assert result["canonical_phase_completed"]
    assert len(release_calls) == 2, (
        "attempt 1's release must have run (and raced) once; attempt 2's "
        "release must have run again and succeeded"
    )


# ---------------------------------------------------------------------------
# 9c. with --retries 0 the run fails as today with the original message.
# ---------------------------------------------------------------------------


def test_retries_zero_fails_immediately_with_the_original_message(nodes, monkeypatch):
    _patch_fake_remote(monkeypatch, nodes)
    calls = _racy_collect_on_call(
        monkeypatch,
        nodes["a"]["db"],
        "UPDATE context_access_state SET revision=revision+1 WHERE id=1",
        only_call=1,
    )

    with pytest.raises(ReplicaError, match="Sender access changed"):
        coordinator.run("b", direction="push", db=nodes["a"]["db"], retries=0)

    assert len(calls) == 1, "retries=0 must not attempt a second connection"


# ---------------------------------------------------------------------------
# 9d. a non-retryable ReplicaError is not retried.
# ---------------------------------------------------------------------------


def test_a_non_retryable_replica_error_is_not_retried(nodes, monkeypatch):
    _patch_fake_remote(monkeypatch, nodes)
    calls = []

    def always_refuse(conn, policy, scope, **kwargs):
        calls.append(1)
        raise ReplicaError("Unrelated, non-retryable refusal")

    monkeypatch.setattr(snapshot, "collect", always_refuse)

    with pytest.raises(ReplicaError, match="Unrelated, non-retryable refusal"):
        coordinator.run("b", direction="push", db=nodes["a"]["db"], retries=2)

    assert len(calls) == 1, "a non-retryable refusal must not be retried"


# ---------------------------------------------------------------------------
# 9e. retries are bounded: a refusal on every attempt fails after retries+1
#     attempts with the last refusal.
# ---------------------------------------------------------------------------


def test_retries_are_bounded_and_the_last_refusal_is_raised(nodes, monkeypatch):
    _patch_fake_remote(monkeypatch, nodes)
    calls = []
    original = snapshot.collect

    def always_racy(conn, policy, scope, **kwargs):
        rows = original(conn, policy, scope, **kwargs)
        calls.append(1)
        with ledger._write(nodes["a"]["db"]) as writer:
            writer.execute(
                "UPDATE context_access_state SET revision=revision+1 WHERE id=1"
            )
        return rows

    monkeypatch.setattr(snapshot, "collect", always_racy)

    with pytest.raises(ReplicaError, match="Sender access changed"):
        coordinator.run("b", direction="push", db=nodes["a"]["db"], retries=2)

    assert len(calls) == 3, "retries=2 must mean exactly 3 attempts total"


# ---------------------------------------------------------------------------
# 9f. a refusal reported by the REMOTE side as a refusal reason is
#     recognised too (same trick run_lock.is_peer_busy already uses).
# ---------------------------------------------------------------------------


def test_remote_reported_refusal_reason_is_recognised_as_retryable():
    local_error = ReplicaError("Sender access changed during snapshot selection")
    envelope = refusal(local_error)
    assert envelope is not None, "the refusal marker must survive the wire's cap"
    reason = refusal_reason(envelope)
    reconstructed = ReplicaError(
        "Remote replica refused prepare_transfer; no completion is claimed"
        + (f": {reason}" if reason else "")
    )
    assert coordinator._is_retryable_refusal(reconstructed), str(reconstructed)


def test_an_unrelated_remote_refusal_is_not_recognised_as_retryable():
    envelope = refusal(
        ReplicaError("Replica request limit exceeded; retry remaining work")
    )
    reason = refusal_reason(envelope)
    reconstructed = ReplicaError(
        "Remote replica refused heads; no completion is claimed"
        + (f": {reason}" if reason else "")
    )
    assert not coordinator._is_retryable_refusal(reconstructed)


# ---------------------------------------------------------------------------
# 9g. the four refusals caused by a SECOND structured run racing this one's
#     content (docs/issues/0012's actual symptom family) stay retryable --
#     but an operator editing a peer's sync policy mid-run (a DIFFERENT root
#     cause an automatic retry cannot fix) must not be silently retried and
#     hidden behind one stderr line.
# ---------------------------------------------------------------------------


def test_the_four_concurrent_sync_refusals_remain_retryable():
    for message in (
        "Sender access changed during snapshot selection",
        "Sender state changed after negotiation",
        "Sender state changed while preparing offer",
        "Accepted snapshot changed before release",
    ):
        assert coordinator._is_retryable_refusal(ReplicaError(message)), message


def test_configuration_changed_refusals_are_not_retried():
    for message in (
        "Sender configuration changed during snapshot selection",
        "Sender configuration changed while preparing offer",
    ):
        assert not coordinator._is_retryable_refusal(ReplicaError(message)), message


# ---------------------------------------------------------------------------
# 9h. ``lock_timeout`` bounds time spent WAITING for the lock across every
#     attempt, not the real work a slow, uncontended, ultimately-refused
#     attempt does once it already holds it. A slow failed attempt must not
#     eat into the budget a LATER attempt gets to wait its fair turn.
# ---------------------------------------------------------------------------


def test_lock_timeout_budget_is_not_eaten_by_uncontended_attempt_work(
    nodes, monkeypatch
):
    _patch_fake_remote(monkeypatch, nodes)

    recorded_timeouts = []
    real_run_locked = run_lock.run_locked

    def recording_run_locked(db_path, body, *, timeout, **kwargs):
        recorded_timeouts.append(timeout)
        return real_run_locked(db_path, body, timeout=timeout, **kwargs)

    monkeypatch.setattr(run_lock, "run_locked", recording_run_locked)

    calls = []
    original_synchronize = coordinator.synchronize

    def slow_then_refuse(local, remote, *, direction, reporter):
        calls.append(1)
        time.sleep(0.3)  # stands in for a slow, uncontended real export
        if len(calls) <= 2:
            raise ReplicaError("Sender access changed during snapshot selection")
        return original_synchronize(
            local, remote, direction=direction, reporter=reporter
        )

    monkeypatch.setattr(coordinator, "synchronize", slow_then_refuse)

    coordinator.run(
        "b", direction="push", db=nodes["a"]["db"], retries=2, lock_timeout=1.0
    )

    assert len(calls) == 3
    assert len(recorded_timeouts) == 3
    # Nothing ever contended the (uncontended, local) run lock, so none of
    # the three attempts spent any real time WAITING for it. The budget
    # passed to ``run_lock.run_locked`` must therefore stay close to the
    # original 1.0s on every attempt -- not shrink by the ~0.3s of real,
    # uncontended work each slow, failed attempt did before refusing.
    for timeout in recorded_timeouts:
        assert timeout > 0.9, recorded_timeouts
