"""Strict-TDD coverage for the Option A release fast path (docs/issues/0014).

Fast path: when nothing in any of the 29 content-tracked tables changed
between an offer's prepare and its release (``content_revision`` unchanged),
and every other existing release check still passes -- including a live
recompute of every exported field this codebase could not prove is derived
from those tables (``basis``, ``legacy_owned_table_gaps``) -- release returns
the RETAINED prepare-time export instead of calling the export factory a
second time. Any mismatch anywhere in that chain falls back to exactly
today's unconditional re-export and digest comparison.
"""

from contextlib import closing
import json
import sqlite3
import time

import pytest

from agent_session_tools.exporters.codex import CodexExporter
from agent_session_tools.replication import coordinator, ledger, snapshot
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.policy import ReplicaError, negotiate
from agent_session_tools.replication.progress import NullReporter


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    """Two nodes, ``a`` and ``b``, sharing a ``personal`` grant -- the same shape
    as ``test_replica_coordinator.py``'s own fixture, duplicated here (not
    imported: pytest fixtures are not meant to be shared across modules without
    a conftest, and this module is self-contained by design) so every helper
    below (``local``, ``count``, ``exchange``) matches it exactly.
    """
    nodes = {}
    for name, peer in (("a", "b"), ("b", "a")):
        root = tmp_path / name
        root.mkdir()
        db, cfg = root / "sessions.db", root / "config.json"
        config = {
            "database": {"path": str(db)},
            "logging": {"path": str(root / "test.log"), "level": "WARNING"},
            "memory": {
                "default_scope": "personal",
                "projects": {
                    scope: {"scope": scope, "roots": [str(root / scope)]}
                    for scope in ("personal", "work")
                },
                "sync": {
                    "node_id": name,
                    "peers": {peer: {"allowed_scopes": ["personal"]}},
                },
            },
        }
        cfg.write_text(json.dumps(config))
        monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
        monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
        from agent_session_tools.context import records
        from agent_session_tools.context.scope import ScopePolicy, apply_policy

        with closing(records.connect(db)) as conn:
            apply_policy(
                conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False
            )
            native = root / "native"
            native.mkdir()
            for scope in ("personal", "work"):
                rows = [
                    {
                        "type": "session_meta",
                        "payload": {"id": name + scope, "cwd": str(root / scope)},
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": name + "_STAGE38_" + scope.upper(),
                                }
                            ],
                        },
                    },
                ]
                (native / f"rollout-{name}-{scope}.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows)
                )
            assert CodexExporter(native).export_all(conn).added == 2
        nodes[name] = {"db": db, "cfg": cfg, "config": config, "peer": peer}
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(nodes["a"]["cfg"]))
    return nodes


def local(node, *, reporter=None):
    return Endpoint(
        node["peer"],
        db=node["db"],
        loader=lambda: json.loads(node["cfg"].read_text()),
        reporter=reporter,
    )


def count(node, text):
    with closing(sqlite3.connect(node["db"])) as conn:
        return conn.execute(
            "SELECT count(*) FROM messages WHERE content=?", (text,)
        ).fetchone()[0]


def add_message(db, session_id, text):
    """A committed, in-scope write -- content_revision always moves for this."""
    with ledger._write(db) as conn:
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES "
            "(hex(randomblob(8)),?,'user',?)",
            (session_id, text),
        )


def count_collect_calls(monkeypatch):
    """Every real invocation of ``snapshot.collect`` -- the expensive row read
    the fast path exists to skip -- for the rest of this test.
    """
    calls = []
    original = snapshot.collect

    def collect(conn, policy, scope, **kwargs):
        # Counted on a SUCCESSFUL return only: a snapshot-mode attempt that
        # raises SnapshotTooLarge before falling back to staged mode is not
        # "an export of the scope" -- it never produces a result.
        result = original(conn, policy, scope, **kwargs)
        calls.append(1)
        return result

    monkeypatch.setattr(snapshot, "collect", collect)
    return calls


class RecordingReporter(NullReporter):
    def __init__(self):
        self.phases: list[str | None] = []

    def phase(self, **kwargs):
        self.phases.append(kwargs.get("phase"))


# ---------------------------------------------------------------------------
# a. Quiet database: collect() runs exactly once, snapshot and staged modes.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("force_staged", [False, True])
def test_quiet_push_calls_collect_once_in_snapshot_and_staged_mode(
    replicas, monkeypatch, force_staged
):
    if force_staged:
        monkeypatch.setattr(snapshot, "MAX_ROWS", 0)
    calls = count_collect_calls(monkeypatch)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["committed"]
    assert result["transfers"][0]["mode"] == ("stream" if force_staged else "snapshot")
    assert len(calls) == 1
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1


# ---------------------------------------------------------------------------
# b. An unrelated, out-of-scope write between prepare and release: falls
#    back, collect runs twice, the push still succeeds (today's tolerated
#    case).
# ---------------------------------------------------------------------------


def test_unrelated_out_of_scope_write_between_prepare_and_release_still_succeeds(
    replicas, monkeypatch
):
    calls = count_collect_calls(monkeypatch)
    original_release = Endpoint._release

    def release_with_concurrent_write(self, offer):
        add_message(replicas["a"]["db"], "codex_rollout-a-work", "unrelated work body")
        return original_release(self, offer)

    monkeypatch.setattr(Endpoint, "_release", release_with_concurrent_write)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["committed"]
    assert len(calls) == 2
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    assert count(replicas["b"], "unrelated work body") == 0


# ---------------------------------------------------------------------------
# c. An edit to an offered row between prepare and release: still refuses.
#    (test_push_still_refuses_an_offered_row_changed_before_release in
#    test_replica_coordinator.py is kept passing, unmodified, separately.)
# ---------------------------------------------------------------------------


def test_edited_offered_row_between_prepare_and_release_still_refuses(
    replicas, monkeypatch
):
    a, b = local(replicas["a"]), local(replicas["b"])
    original_release = a._release

    def change_then_release(offer):
        # session_clean-style: a plain edit of an offered row, landing after
        # prepare pinned the offer's own snapshot/hash.
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content) VALUES "
                "('edited','codex_rollout-a-personal','user','changed before release')"
            )
        return original_release(offer)

    monkeypatch.setattr(a, "_release", change_then_release)
    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


# ---------------------------------------------------------------------------
# d. An access/grant change between prepare and release still refuses.
# ---------------------------------------------------------------------------


def test_access_change_between_prepare_and_release_still_refuses(replicas, monkeypatch):
    a, b = local(replicas["a"]), local(replicas["b"])
    original_release = a._release

    def bump_access_then_release(offer):
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute(
                "UPDATE context_access_state SET revision=revision+1 WHERE id=1"
            )
        return original_release(offer)

    monkeypatch.setattr(a, "_release", bump_access_then_release)
    with pytest.raises(ReplicaError):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


# ---------------------------------------------------------------------------
# e. Retirement and permission-generation changes between prepare and
#    release still refuse exactly as before -- checks that run BEFORE the
#    fast path decision and are untouched by it.
# ---------------------------------------------------------------------------


def test_retirement_between_prepare_and_release_still_refuses(replicas, monkeypatch):
    from agent_session_tools.context import records
    from agent_session_tools.context.lifecycle import purge_session
    from agent_session_tools.context.store import ContextStore

    a, b = local(replicas["a"]), local(replicas["b"])
    original_release = a._release

    def retire_then_release(offer):
        with closing(records.connect(replicas["a"]["db"])) as conn:
            with ContextStore(conn)._atomic():
                purge_session(conn, "codex_rollout-a-personal")
        return original_release(offer)

    monkeypatch.setattr(a, "_release", retire_then_release)
    with pytest.raises(ReplicaError, match="retired before release"):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_permission_withdrawal_between_prepare_and_release_still_refuses(
    replicas, monkeypatch
):
    from agent_session_tools.replication import permissions

    a, b = local(replicas["a"]), local(replicas["b"])
    original_release = a._release

    def withdraw_then_release(offer):
        permissions.prepare_change(
            replicas["a"]["db"], replicas["a"]["config"], "b", "personal", "withdraw"
        )
        return original_release(offer)

    monkeypatch.setattr(a, "_release", withdraw_then_release)
    with pytest.raises(ReplicaError, match="permission generation"):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


# ---------------------------------------------------------------------------
# f. A rolled-back write does not disable the fast path; a committed write
#    that restores identical content DOES fall back (counter moved) and
#    then succeeds by hash.
# ---------------------------------------------------------------------------


def test_rolled_back_write_does_not_disable_the_fast_path(replicas, monkeypatch):
    calls = count_collect_calls(monkeypatch)
    original_release = Endpoint._release

    def release_with_rolled_back_write(self, offer):
        try:
            with ledger._write(replicas["a"]["db"]) as conn:
                conn.execute(
                    "INSERT INTO messages(id,session_id,role,content) VALUES "
                    "('rolled-back','codex_rollout-a-personal','user','never committed')"
                )
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        return original_release(self, offer)

    monkeypatch.setattr(Endpoint, "_release", release_with_rolled_back_write)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["committed"]
    assert len(calls) == 1  # the rollback never moved content_revision
    assert count(replicas["b"], "never committed") == 0


def test_committed_write_restoring_identical_content_falls_back_and_succeeds(
    replicas, monkeypatch
):
    calls = count_collect_calls(monkeypatch)
    original_release = Endpoint._release

    def release_with_noop_round_trip(self, offer):
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content) VALUES "
                "('temp','codex_rollout-a-personal','user','temporary')"
            )
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute("DELETE FROM messages WHERE id='temp'")
        return original_release(self, offer)

    monkeypatch.setattr(Endpoint, "_release", release_with_noop_round_trip)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["committed"]
    # content_revision moved twice (insert, delete); the fast path correctly
    # fell back, and the fresh re-export matched the offer by hash anyway
    # because the final content really is identical.
    assert len(calls) == 2
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    assert count(replicas["b"], "temporary") == 0


# ---------------------------------------------------------------------------
# g. The retained snapshot is never used for a different offer: prepare A,
#    prepare B, release A must not send B's rows (falls back or refuses,
#    never mixes); after any exception the slot is empty and its stage
#    closed.
# ---------------------------------------------------------------------------


def test_retained_slot_never_crosses_offers_and_clears_on_error(replicas, monkeypatch):
    monkeypatch.setattr(snapshot, "MAX_ROWS", 0)  # staged mode: a real Stage to inspect
    a, b = local(replicas["a"]), local(replicas["b"])
    first = coordinator.synchronize(a, b, direction="push")
    assert first["transfers"][0]["committed"]

    add_message(replicas["a"]["db"], "codex_rollout-a-personal", "content for offer A")
    plan_a = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer_a = a.call("prepare_transfer", {"plan": plan_a, "scope": "personal"})["offer"]
    acceptance_a = b.call("accept", {"offer": offer_a})
    a.call("record_acceptance", {"offer": offer_a, "acceptance": acceptance_a})
    assert a._retained.offer_id == offer_a["id"]

    add_message(
        replicas["a"]["db"], "codex_rollout-a-personal", "content for offer B after A"
    )
    plan_b = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer_b = a.call("prepare_transfer", {"plan": plan_b, "scope": "personal"})["offer"]
    # Preparing B discarded A's retained stage; B's is now the only one held.
    assert a._retained.offer_id == offer_b["id"]
    b_stage_conn = a._retained.snapshot.stage.conn
    acceptance_b = b.call("accept", {"offer": offer_b})
    a.call("record_acceptance", {"offer": offer_b, "acceptance": acceptance_b})

    # Releasing the now-stale offer A must never be served B's retained rows:
    # it falls back to a fresh export for A, which the live content (B's
    # extra message already committed) no longer matches -- a refusal, never
    # a mix-up. A was prepared in staged/stream mode (MAX_ROWS=0 above), so
    # its release operation is "stream_open", not "release".
    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        a.call("stream_open", {"offer": offer_a})

    # The exception closed the whole connection (Endpoint.call's existing
    # contract, docs/issues/0014 design item 2): the slot is empty and B's
    # stage -- never consumed -- is closed, not leaked.
    assert a._retained.offer_id is None
    assert a._retained.snapshot is None
    with pytest.raises(sqlite3.ProgrammingError):
        b_stage_conn.execute("SELECT 1")


# ---------------------------------------------------------------------------
# h. Serve side: the same properties hold when the sender is the "remote"
#    endpoint of a pull.
# ---------------------------------------------------------------------------


def test_pull_direction_also_uses_the_fast_path_on_the_sending_endpoint(
    replicas, monkeypatch
):
    calls = count_collect_calls(monkeypatch)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="pull")
    assert result["transfers"][0]["direction"] == "pull"
    assert result["transfers"][0]["committed"]
    assert len(calls) == 1
    assert count(replicas["a"], "b_STAGE38_PERSONAL") == 1


# ---------------------------------------------------------------------------
# i. The reporter sees 'reused' vs 're-exported' correctly for a and b.
# ---------------------------------------------------------------------------


def test_reporter_distinguishes_reused_from_reexported(replicas, monkeypatch):
    reporter = RecordingReporter()
    a, b = local(replicas["a"], reporter=reporter), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push", reporter=reporter)
    assert result["transfers"][0]["committed"]
    assert "release (reused)" in reporter.phases
    assert "release (re-exported)" not in reporter.phases

    original_release = Endpoint._release

    def release_with_concurrent_write(self, offer):
        add_message(replicas["a"]["db"], "codex_rollout-a-work", "forces re-export")
        return original_release(self, offer)

    monkeypatch.setattr(Endpoint, "_release", release_with_concurrent_write)
    add_message(
        replicas["a"]["db"], "codex_rollout-a-personal", "new content for second push"
    )
    reporter.phases.clear()
    result2 = coordinator.synchronize(a, b, direction="push", reporter=reporter)
    assert result2["transfers"][0]["committed"]
    assert "release (re-exported)" in reporter.phases


# ---------------------------------------------------------------------------
# The counter the fast path trusts cannot be set back (migration 49). Hand-edited
# SQL that tampers with an offered body row and then tries to roll
# ``context_replica_content_state.revision`` back to the value ``prepare``
# captured is refused at the rollback, so the generation stays moved, the fast
# path falls back to the full re-export, and the release refuses the changed
# row exactly as it did before the fast path existed.
#
# What remains is schema tampering: dropping the guard by hand first. The
# second test pins that bound, so the residual risk rests on a test and not
# only on prose (docs/issues/0014).
# ---------------------------------------------------------------------------


def _accepted_offer_then_tamper(replicas, *, drop_guard):
    """An accepted offer carrying one message, then a plain-SQL edit of that
    message followed by an attempt to roll the generation back. Returns the
    sender endpoint, the offer, and whether the rollback was refused.
    """
    a, b = local(replicas["a"]), local(replicas["b"])
    first = coordinator.synchronize(a, b, direction="push")
    assert first["transfers"][0]["committed"]

    add_message(replicas["a"]["db"], "codex_rollout-a-personal", "content for offer")
    plan = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer = a.call("prepare_transfer", {"plan": plan, "scope": "personal"})["offer"]
    acceptance = b.call("accept", {"offer": offer})
    a.call("record_acceptance", {"offer": offer, "acceptance": acceptance})

    # Not through ``ledger``/``ContextStore``: a plain connection, the access
    # a hand-edited-SQL session would have.
    query = "SELECT revision FROM context_replica_content_state WHERE id=1"
    with closing(sqlite3.connect(replicas["a"]["db"])) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        if drop_guard:
            conn.execute("DROP TRIGGER replica_generation_guard_update")
        before = conn.execute(query).fetchone()[0]
        conn.execute(
            "UPDATE messages SET content='TAMPERED' WHERE content='content for offer'"
        )
        assert conn.execute(query).fetchone()[0] != before  # the bump trigger fired
        try:
            conn.execute(
                "UPDATE context_replica_content_state SET revision=? WHERE id=1",
                (before,),
            )
            refused = False
        except sqlite3.IntegrityError as exc:
            assert "Replica content generation can only advance" in str(exc)
            refused = True
        conn.commit()
        assert (conn.execute(query).fetchone()[0] == before) is not refused
    return a, offer, refused


def test_counter_rollback_after_tampering_is_refused_and_release_refuses(replicas):
    a, offer, refused = _accepted_offer_then_tamper(replicas, drop_guard=False)
    assert refused

    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        a.call("release", {"offer": offer})
    assert count(replicas["b"], "content for offer") == 0
    assert count(replicas["b"], "TAMPERED") == 0


def test_dropping_the_guard_by_hand_is_the_remaining_residual_risk(replicas):
    a, offer, refused = _accepted_offer_then_tamper(replicas, drop_guard=True)
    assert not refused

    result = a.call("release", {"offer": offer})
    served = {r["content"] for r in result["tables"]["messages"]}
    # The bound, made concrete: with the guard removed by hand and the counter
    # rolled back, every fast-path check passes and the prepare-time body is
    # served while the live row holds "TAMPERED". A change that closes this
    # should fail here; update it alongside that change, not before.
    assert a.last_release_reused is True
    assert "content for offer" in served and "TAMPERED" not in served
    assert count(replicas["a"], "TAMPERED") == 1


# ---------------------------------------------------------------------------
# AMENDMENT (iii): an unrelated offer for the same peer+scope being
# acknowledged between prepare and release (so choose_basis changes with
# neither counter moving) must NOT be served by the fast path with a stale
# basis; it falls back, matching today's (unmodified, no-fast-path)
# behaviour exactly.
# ---------------------------------------------------------------------------


def test_unrelated_offer_acknowledgement_changing_basis_is_not_served_stale(
    replicas, monkeypatch
):
    a, b = local(replicas["a"]), local(replicas["b"])
    first = coordinator.synchronize(a, b, direction="push")
    assert first["transfers"][0]["committed"]

    # O3: prepared and accepted, but never acknowledged yet -- choose_basis
    # does not pick it up while it stays in 'accepted'.
    add_message(replicas["a"]["db"], "codex_rollout-a-personal", "content for o3")
    plan_o3 = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer_o3 = a.call("prepare_transfer", {"plan": plan_o3, "scope": "personal"})[
        "offer"
    ]
    acceptance_o3 = b.call("accept", {"offer": offer_o3})
    a.call("record_acceptance", {"offer": offer_o3, "acceptance": acceptance_o3})

    # O2: prepared after O3, while O3 is still only 'accepted' -- O2's own
    # retained "basis" field reflects O1 (the last ACKNOWLEDGED offer), not O3.
    add_message(replicas["a"]["db"], "codex_rollout-a-personal", "content for o2")
    plan_o2 = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer_o2 = a.call("prepare_transfer", {"plan": plan_o2, "scope": "personal"})[
        "offer"
    ]
    acceptance_o2 = b.call("accept", {"offer": offer_o2})
    a.call("record_acceptance", {"offer": offer_o2, "acceptance": acceptance_o2})

    # Between O2's prepare and its release: O3 becomes 'acknowledged' via
    # exactly the schema-valid transition ledger.acknowledge_content persists
    # (direction='out': accepted -> acknowledged is allowed by
    # replica_offer_transition; a NULL->non-NULL receipt_json is allowed too).
    # This is the amendment's premise: a trigger-level event on
    # context_replica_offers, a table with NO content_revision-bumping
    # trigger at all.
    with ledger._write(replicas["a"]["db"]) as conn:
        before = conn.execute(
            "SELECT revision FROM context_replica_content_state"
        ).fetchone()[0]
        conn.execute(
            "UPDATE context_replica_offers SET status='acknowledged',receipt_json=? "
            "WHERE id=? AND direction='out'",
            (json.dumps({"fake": "receipt"}), offer_o3["id"]),
        )
        after = conn.execute(
            "SELECT revision FROM context_replica_content_state"
        ).fetchone()[0]
    assert before == after  # the amendment's premise: content_revision is unmoved

    # Pin today's (no-fast-path) behaviour directly: release_content called
    # with no retained slot at all (`retained=None`) is byte-for-byte the
    # original, unconditional-re-export code path -- it already refuses this,
    # purely because the hashed snapshot includes "basis".
    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        ledger.release_content(
            replicas["a"]["db"], replicas["a"]["config"], "b", offer_o2
        )

    # The fast path (retention enabled, via the Endpoint) must reach the
    # exact same refusal, not silently serve O2's now-stale retained basis.
    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        a.call("release", {"offer": offer_o2})


# ---------------------------------------------------------------------------
# Structural guard (AMENDMENT i): every top-level field of a real export's
# result is classified; a future unclassified field fails this test instead
# of silently being trusted as either row-derived or already covered.
# ---------------------------------------------------------------------------


def test_export_result_fields_are_fully_classified(replicas):
    a, b = replicas["a"], replicas["b"]
    plan = negotiate(_hello_for(a, "b"), _hello_for(b, "a"))
    exported = snapshot.export_snapshot(a["db"], a["config"], plan, "personal")
    classified = (
        ledger.ROW_DERIVED_FIELDS
        | ledger.GRANT_PLAN_SCOPE_FIELDS
        | ledger.RECOMPUTED_AT_RELEASE_FIELDS
    )
    unclassified = (set(exported) - {"sha256"}) - classified
    assert not unclassified, (
        f"_export gained unclassified field(s) {unclassified}; classify them in "
        "ledger.py's Option A field sets (docs/issues/0014) before shipping a "
        "fast path that trusts content_revision alone"
    )


def _hello_for(node, peer):
    from agent_session_tools.replication.policy import PeerPolicy, open_read, hello

    with closing(open_read(node["db"])) as conn:
        return hello(conn, PeerPolicy.from_config(node["config"], peer))


# ---------------------------------------------------------------------------
# j. Benchmark: not a wall-clock flakiness risk -- only collect() call counts
#    are asserted; timings are printed for the report.
# ---------------------------------------------------------------------------


def test_benchmark_release_fast_path_vs_forced_off(replicas, monkeypatch, capsys):
    n = 4000
    with closing(sqlite3.connect(replicas["a"]["db"])) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executemany(
            "INSERT INTO messages(id,session_id,role,content,model,timestamp,metadata,seq) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    f"bench-{i}",
                    "codex_rollout-a-personal",
                    "user",
                    f"benchmark message body {i}" * 4,
                    None,
                    None,
                    "{}",
                    100 + i,
                )
                for i in range(n)
            ],
        )
        conn.commit()

    calls = count_collect_calls(monkeypatch)
    a, b = local(replicas["a"]), local(replicas["b"])

    # Whole-push wall time: dominated by the RECEIVER applying thousands of
    # brand-new rows -- identical work in both scenarios below, so this
    # number alone understates (or even hides) the sender-side saving.
    # Measured anyway, exactly as asked; the isolated release timing right
    # after isolates the mechanism the call-count assertions actually pin.
    started = time.monotonic()
    result = coordinator.synchronize(a, b, direction="push")
    fast_push_elapsed = time.monotonic() - started
    assert result["transfers"][0]["committed"]
    fast_calls = len(calls)

    add_message(
        replicas["a"]["db"], "codex_rollout-a-personal", "isolated release probe A"
    )
    plan = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer = a.call("prepare_transfer", {"plan": plan, "scope": "personal"})["offer"]
    acceptance = b.call("accept", {"offer": offer})
    a.call("record_acceptance", {"offer": offer, "acceptance": acceptance})
    started = time.monotonic()
    a.call("release", {"offer": offer})
    release_fast_elapsed = time.monotonic() - started

    calls.clear()
    monkeypatch.setattr(ledger, "_fast_path_eligible", lambda *args, **kwargs: False)

    add_message(
        replicas["a"]["db"], "codex_rollout-a-personal", "isolated release probe B"
    )
    plan2 = negotiate(a.call("hello", {}), b.call("hello", {}))
    offer2 = a.call("prepare_transfer", {"plan": plan2, "scope": "personal"})["offer"]
    acceptance2 = b.call("accept", {"offer": offer2})
    a.call("record_acceptance", {"offer": offer2, "acceptance": acceptance2})
    started = time.monotonic()
    a.call("release", {"offer": offer2})
    release_forced_off_elapsed = time.monotonic() - started

    calls.clear()
    add_message(
        replicas["a"]["db"], "codex_rollout-a-personal", "forces a real second push"
    )
    a2, b2 = local(replicas["a"]), local(replicas["b"])
    started = time.monotonic()
    result2 = coordinator.synchronize(a2, b2, direction="push")
    forced_off_push_elapsed = time.monotonic() - started
    assert result2["transfers"][0]["committed"]
    forced_off_calls = len(calls)

    print(
        f"\n[docs/issues/0014 benchmark] {n} messages on one session:\n"
        f"  whole push:       fast collect()={fast_calls} ({fast_push_elapsed:.3f}s)  "
        f"forced-off collect()={forced_off_calls} ({forced_off_push_elapsed:.3f}s)\n"
        f"  isolated release: fast=({release_fast_elapsed:.3f}s)  "
        f"forced-off=({release_forced_off_elapsed:.3f}s)"
    )
    # Deterministic, never flaky: the call-count difference IS the
    # optimization. No wall-clock ratio is asserted.
    assert fast_calls == 1
    assert forced_off_calls == 2
