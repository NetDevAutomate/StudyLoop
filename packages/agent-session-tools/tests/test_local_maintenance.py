"""Tests for Phase 1 lean local SQLite maintenance (prune --local, slim, capping, v50)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from agent_session_tools.context.provenance import Origin, Scope, ScopeAssignment
from agent_session_tools.context.store import (
    Access,
    ContextStore,
    NativeSource,
    _hash,
    _json,
)
from agent_session_tools.export_sessions import init_db
from agent_session_tools.exporters.base import ExportStats, commit_batch
from agent_session_tools.exporters.native import NativeCollector, cap_tool_body
from agent_session_tools.local_maintenance import prune_local, slim_database
from agent_session_tools.maintenance import app as maint_app
from agent_session_tools.migrations import CURRENT_VERSION
from agent_session_tools.replication import retention
from agent_session_tools.tiering import fts_integrity


def _ts(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _seed_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    days_ago: int | None,
    content: str = "hello world conversation",
    source: str = "codex",
) -> str:
    ts = _ts(days_ago) if days_ago is not None else None
    conn.execute(
        "INSERT INTO sessions(id, source, created_at, updated_at) VALUES (?,?,?,?)",
        (session_id, source, ts, ts),
    )
    msg_id = f"msg-{session_id}"
    conn.execute(
        "INSERT INTO messages(id, session_id, role, content, timestamp, seq) VALUES (?,?,?,?,?,?)",
        (msg_id, session_id, "user", content, ts, 1),
    )
    return msg_id


def test_cap_tool_body_and_native_collector_only_caps_non_conversation():
    big_text = ("line-payload-" * 400) + "TAIL_MARKER_END"
    capped = cap_tool_body(big_text, 2048)
    assert len(capped.encode("utf-8")) <= 2048
    assert "truncated" in capped
    assert "TAIL_MARKER_END" in capped

    collector = NativeCollector(
        "sess-1", "codex", "/tmp/sess.jsonl", "1.0", max_tool_bytes=512
    )
    collector.add(
        big_text,
        key="k-conv",
        kind="message:user",
        pointer="p/1",
        origin=Origin.CONVERSATION,
    )
    collector.add(
        big_text,
        key="k-tool",
        kind="tool_result",
        pointer="p/2",
        origin=Origin.TOOL_RESULT,
    )
    collector.add(
        big_text,
        key="k-call",
        kind="tool_use",
        pointer="p/3",
        origin=Origin.UNKNOWN,
    )
    assert collector.sources[0].body == big_text
    assert len(collector.sources[1].body.encode("utf-8")) <= 512
    assert len(collector.sources[2].body.encode("utf-8")) <= 512


def test_v50_schema_uses_external_content_and_selective_evidence_fts(tmp_path: Path):
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_VERSION
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='messages_fts_content'"
        ).fetchone()
        store = ContextStore(conn)
        _seed_session(conn, "s1", days_ago=1)
        conn.commit()
        store.capture(
            NativeSource(
                session_id="s1",
                native_key="k1",
                harness="codex",
                native_kind="message:user",
                native_locator="/tmp/a#1",
                parser_version="1.0",
                machine_id="m1",
                body="unique_conversation_token",
                origin=Origin.CONVERSATION,
            )
        )
        store.capture(
            NativeSource(
                session_id="s1",
                native_key="k2",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/a#2",
                parser_version="1.0",
                machine_id="m1",
                body="unique_tool_dump_token",
                origin=Origin.TOOL_RESULT,
            )
        )
        conn.commit()
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM context_evidence_fts WHERE context_evidence_fts MATCH 'unique_conversation_token'"
            ).fetchone()[0]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM context_evidence_fts WHERE context_evidence_fts MATCH 'unique_tool_dump_token'"
            ).fetchone()[0]
            == 0
        )
        assert fts_integrity(conn).healthy
    finally:
        conn.close()


def test_prune_local_protects_anchored_cited_undated_and_stops_reimport(tmp_path: Path):
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    try:
        store = ContextStore(conn)
        _seed_session(conn, "old-plain", days_ago=120)
        _seed_session(conn, "old-anchored", days_ago=120)
        _seed_session(conn, "old-cited", days_ago=120)
        _seed_session(conn, "undated", days_ago=None)
        _seed_session(conn, "recent", days_ago=5)
        conn.execute(
            "INSERT INTO study_sessions(id, session_id, topic, started_at) VALUES ('st1', 'old-anchored', 'py', ?)",
            (_ts(120),),
        )
        ev_id = store.capture(
            NativeSource(
                session_id="old-cited",
                native_key="k-cite",
                harness="codex",
                native_kind="message:user",
                native_locator="/tmp/cite#1",
                parser_version="1.0",
                machine_id="m1",
                body="important cited statement",
                origin=Origin.CONVERSATION,
            )
        )
        store.configure_project(
            ScopeAssignment(project_id="proj", scope=Scope.PERSONAL, policy_id="p1")
        )
        store.assign_session("old-cited", "proj")
        # Propose assertion citing old-cited evidence
        with store._atomic():
            conn.execute(
                "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) "
                "VALUES ('a1', 'stmt', 'completed', 'test', ?)",
                (_ts(10),),
            )
            conn.execute(
                "INSERT INTO context_citations(assertion_id, evidence_id, start_offset, end_offset, quote) "
                "VALUES ('a1', ?, 0, 9, 'important')",
                (ev_id,),
            )
        # Also populate a peer-ledger row to prove prune_local is NOT blocked by peer sync!
        conn.execute(
            "INSERT INTO context_replica_peers VALUES ('peer-b', 'inst-b', 'node-a', 'inst-a', ?)",
            (_ts(5),),
        )
        conn.commit()
    finally:
        conn.close()

    dry = prune_local(days=90, db=db, dry_run=True)
    assert dry.candidates == 1
    assert dry.skipped_anchored == 1
    assert dry.skipped_cited == 1
    assert dry.skipped_undated == 1

    res = prune_local(days=90, db=db, dry_run=False)
    assert res.sessions_deleted == 1
    assert res.messages_deleted == 1

    conn = sqlite3.connect(db)
    try:
        remaining = {r[0] for r in conn.execute("SELECT id FROM sessions")}
        assert remaining == {"old-anchored", "old-cited", "undated", "recent"}
        # Must NOT write global tombstones
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM context_tombstones WHERE session_id='old-plain'"
            ).fetchone()[0]
            == 0
        )
        # Retention floor recorded
        floor = conn.execute(
            "SELECT retention_days, pruned_before FROM local_retention_state WHERE id=1"
        ).fetchone()
        assert floor[0] == 90 and floor[1]

        # Re-exporting old-plain is skipped by commit_batch due to retention floor
        conn.execute("PRAGMA foreign_keys=ON")
        stats = ExportStats()
        commit_batch(
            conn,
            [
                {
                    "id": "old-plain",
                    "source": "codex",
                    "created_at": _ts(120),
                    "updated_at": _ts(120),
                },
                {
                    "id": "brand-new",
                    "source": "codex",
                    "created_at": _ts(1),
                    "updated_at": _ts(1),
                },
            ],
            [
                {
                    "id": "m-old",
                    "session_id": "old-plain",
                    "role": "user",
                    "content": "old text",
                    "seq": 1,
                },
                {
                    "id": "m-new",
                    "session_id": "brand-new",
                    "role": "user",
                    "content": "new text",
                    "seq": 1,
                },
            ],
            stats,
        )
        assert stats.skipped >= 1
        ids_after = {r[0] for r in conn.execute("SELECT id FROM sessions")}
        assert "old-plain" not in ids_after
        assert "brand-new" in ids_after
    finally:
        conn.close()


def test_slim_database_trims_rekeys_evidence_and_compacts_ledgers(tmp_path: Path):
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        store = ContextStore(conn)
        msg_id = _seed_session(conn, "s1", days_ago=2, content="searchable msg")
        huge_tool = "TOOL_OUTPUT_" + ("A" * 20_000) + "_END"
        huge_cited = "CITED_OUTPUT_" + ("B" * 10_000) + "_END"
        ev_uncited = store.capture(
            NativeSource(
                session_id="s1",
                native_key="k-uncited",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/t#1",
                parser_version="1.0",
                machine_id="m1",
                body=huge_tool,
                origin=Origin.TOOL_RESULT,
            )
        )
        ev_cited = store.capture(
            NativeSource(
                session_id="s1",
                native_key="k-cited",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/t#2",
                parser_version="1.0",
                machine_id="m1",
                body=huge_cited,
                origin=Origin.TOOL_RESULT,
            )
        )
        with store._atomic():
            conn.execute(
                "INSERT INTO context_native_message_sources VALUES (?,?,?)",
                (msg_id, ev_uncited, _hash("searchable msg")),
            )
            conn.execute(
                "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) "
                "VALUES ('a1', 'kept', 'completed', 'test', ?)",
                (_ts(1),),
            )
            conn.execute(
                "INSERT INTO context_citations VALUES ('a1', ?, 0, 12, 'CITED_OUTPUT')",
                (ev_cited,),
            )
            # Retention origins: duplicate receipt_ids + an orphaned session key
            retention.record_native_evidence(conn, ev_cited)
            row_val = dict(
                conn.execute(
                    "SELECT * FROM context_evidence WHERE id=?", (ev_cited,)
                ).fetchone()
            )
            binding = retention._binding(conn, "context_evidence", row_val)
            retention._record(conn, binding, "peer_commit", "peer-b", "offer-1")
            retention._record(conn, binding, "peer_commit", "peer-b", "offer-2")
            orphan_binding = (
                "sessions",
                _hash(_json({"id": "deleted-sess"})),
                _hash("x"),
            )
            retention._record(conn, orphan_binding, "peer_commit", "peer-b", "offer-1")
            # Two completed basis sets for same (peer, scope): older one should be pruned
            local_inst = conn.execute(
                "SELECT instance FROM context_access_state WHERE id=1"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO context_replica_peers VALUES ('peer-b', 'inst-b', 'node-a', ?, ?)",
                (local_inst, _ts(5)),
            )
            offer_payload = json.dumps({"plan": {"sender": {"node": "node-a"}}})
            for oid in ("o1", "o2"):
                conn.execute(
                    "INSERT INTO context_replica_offers VALUES (?,'out','peer-b','personal',?,'acknowledged','{}','{}',?)",
                    (oid, offer_payload, _ts(2)),
                )
                conn.execute(
                    "INSERT INTO context_replica_basis_sets(offer_id, direction, row_count) VALUES (?,'out',1)",
                    (oid,),
                )
                conn.execute(
                    "INSERT INTO context_replica_row_bases VALUES (?,'out','sessions',?,?)",
                    (oid, _hash("k1"), _hash("r1")),
                )
        conn.commit()
    finally:
        conn.close()

    stats = slim_database(db=db, max_tool_bytes=1024, dry_run=False)
    assert stats.evidence_trimmed == 1
    assert stats.basis_sets_deleted == 1
    assert stats.row_bases_deleted == 1
    assert stats.origins_deleted == 2  # 1 duplicate receipt + 1 orphan

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert fts_integrity(conn).healthy
        # Cited evidence stayed untouched
        cited_row = conn.execute(
            "SELECT * FROM context_evidence WHERE id=?", (ev_cited,)
        ).fetchone()
        assert cited_row["body"] == huge_cited
        # Un-cited evidence was trimmed & re-keyed so ContextStore._checked passes!
        store = ContextStore(conn)
        trimmed_rows = conn.execute(
            "SELECT id, body FROM context_evidence WHERE id != ?", (ev_cited,)
        ).fetchall()
        assert len(trimmed_rows) == 1
        new_ev_id = trimmed_rows[0]["id"]
        assert new_ev_id != ev_uncited
        assert len(trimmed_rows[0]["body"].encode("utf-8")) <= 1024
        # ContextStore.source verifies SHA-256 binding
        checked = store.source(
            new_ev_id, Access(scope=Scope.UNCLASSIFIED, include_unassigned=True)
        )
        assert checked is not None and "END" in checked["body"]
        # Link updated to new_ev_id
        linked = conn.execute(
            "SELECT evidence_id FROM context_native_message_sources WHERE message_id=?",
            (msg_id,),
        ).fetchone()
        assert linked[0] == new_ev_id
        # retention.describe still reports peer-b and native_capture!
        facts = retention.describe(conn, "context_evidence", dict(cited_row))
        assert facts["native_capture_observed"] is True
        assert facts["committed_peers"] == ["peer-b"]
        # Only latest basis set (o2) survived
        surviving = [
            r[0]
            for r in conn.execute("SELECT offer_id FROM context_replica_basis_sets")
        ]
        assert surviving == ["o2"]
    finally:
        conn.close()


def test_cli_prune_local_and_slim(tmp_path: Path):
    db = tmp_path / "cli.db"
    conn = init_db(str(db))
    _seed_session(conn, "s-old", days_ago=100)
    conn.commit()
    conn.close()

    runner = CliRunner()
    res_slim = runner.invoke(maint_app, ["slim", "--db", str(db), "--no-dry-run"])
    assert res_slim.exit_code == 0, res_slim.output
    res_prune = runner.invoke(
        maint_app, ["prune", "--db", str(db), "--days", "30", "--local", "--no-dry-run"]
    )
    assert res_prune.exit_code == 0, res_prune.output
    assert "Deleted 1 session(s)" in res_prune.output


# Council findings C-01, C-08, C-09, C-18, C-20 and C-25.


def test_slim_keeps_the_file_and_a_commit_from_a_connection_opened_before_it(
    tmp_path: Path,
):
    """Slim compacts in place: another process's connection stays on the live file."""
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    _seed_session(conn, "s1", days_ago=2)
    conn.commit()
    conn.close()
    inode = db.stat().st_ino

    other = sqlite3.connect(db)
    try:
        assert other.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
        slim_database(db=db, dry_run=False)
        _seed_session(other, "written-after-slim", days_ago=1)
        other.commit()
    finally:
        other.close()

    assert db.stat().st_ino == inode
    assert not list(tmp_path.glob(".sessions.db.slim.*"))
    fresh = sqlite3.connect(db)
    try:
        assert fresh.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert fresh.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert {r[0] for r in fresh.execute("SELECT id FROM sessions")} == {
            "s1",
            "written-after-slim",
        }
    finally:
        fresh.close()


def test_slim_refuses_while_another_connection_is_writing(tmp_path: Path):
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    _seed_session(conn, "s1", days_ago=2)
    conn.commit()
    conn.close()
    inode = db.stat().st_ino

    writer = sqlite3.connect(db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        _seed_session(writer, "in-flight", days_ago=1)
        try:
            slim_database(db=db, dry_run=False)
        except RuntimeError as exc:
            assert "in use by another process" in str(exc)
        else:
            raise AssertionError("slim ran while another connection was writing")
        writer.commit()
    finally:
        writer.close()

    assert db.stat().st_ino == inode
    fresh = sqlite3.connect(db)
    try:
        assert {r[0] for r in fresh.execute("SELECT id FROM sessions")} == {
            "s1",
            "in-flight",
        }
    finally:
        fresh.close()


def test_slim_uses_the_configured_evidence_cap(tmp_path: Path, monkeypatch):
    """``database.max_tool_evidence_bytes`` applies to slim as it does to export."""
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        _seed_session(conn, "s1", days_ago=2)
        conn.commit()
        ContextStore(conn).capture(
            NativeSource(
                session_id="s1",
                native_key="k-tool",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/t#1",
                parser_version="1.0",
                machine_id="m1",
                body="TOOL_" + ("A" * 6_000),
                origin=Origin.TOOL_RESULT,
            )
        )
        conn.commit()
    finally:
        conn.close()

    def body_bytes() -> int:
        check = sqlite3.connect(db)
        try:
            return check.execute(
                "SELECT length(CAST(body AS BLOB)) FROM context_evidence"
            ).fetchone()[0]
        finally:
            check.close()

    uncapped = {"database": {"max_tool_evidence_bytes": 0}}
    assert slim_database(db=db, dry_run=False, config=uncapped).evidence_trimmed == 0
    assert body_bytes() == 6_005

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"database": {"max_tool_evidence_bytes": 4096}}))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(config_file))
    result = CliRunner().invoke(maint_app, ["slim", "--db", str(db), "--no-dry-run"])
    assert result.exit_code == 0, result.output
    assert 2048 < body_bytes() <= 4096

    result = CliRunner().invoke(
        maint_app, ["slim", "--db", str(db), "--max-tool-bytes", "1024", "--no-dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert body_bytes() <= 1024


def test_prune_local_dry_run_does_not_migrate_or_write(tmp_path: Path):
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    _seed_session(conn, "old", days_ago=120)
    conn.commit()
    conn.execute("PRAGMA user_version = 50")
    conn.close()
    before = db.read_bytes()

    stats = prune_local(days=90, db=db, dry_run=True)

    assert stats.candidates == 1 and stats.messages_deleted == 1
    assert "schema 50" in stats.schema_note
    assert str(CURRENT_VERSION) in stats.schema_note
    check = sqlite3.connect(db)
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 50
    finally:
        check.close()
    assert db.read_bytes() == before

    result = CliRunner().invoke(
        maint_app, ["prune", "--db", str(db), "--days", "90", "--local"]
    )
    assert result.exit_code == 0, result.output
    assert "schema 50" in result.output


def test_prune_local_is_one_transaction(tmp_path: Path, monkeypatch):
    """A failure after the purge undoes the purge: no deleted session is left
    without the retention floor that stops its re-import."""
    from agent_session_tools import local_maintenance

    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    _seed_session(conn, "old", days_ago=120)
    conn.commit()
    conn.close()

    def fail(*args: object, **kwargs: object) -> int:
        raise RuntimeError("stopped after the purge")

    monkeypatch.setattr(local_maintenance, "_delete_retention_origins_for_keys", fail)
    try:
        prune_local(days=90, db=db, dry_run=False)
    except RuntimeError as exc:
        assert "stopped after the purge" in str(exc)
    else:
        raise AssertionError("the failure was swallowed")

    check = sqlite3.connect(db)
    try:
        assert {r[0] for r in check.execute("SELECT id FROM sessions")} == {"old"}
        assert check.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert (
            check.execute("SELECT COUNT(*) FROM local_retention_state").fetchone()[0]
            == 0
        )
        assert (
            check.execute("SELECT mode FROM context_lifecycle_mode").fetchone()[0]
            == "ordinary"
        )
    finally:
        check.close()


def test_prune_local_selects_under_the_write_lock(tmp_path: Path, monkeypatch):
    """Candidates are chosen after the lock is taken, so no export can touch a
    session between its selection and its purge."""
    from agent_session_tools import local_maintenance

    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    _seed_session(conn, "old", days_ago=120)
    conn.commit()
    conn.close()

    seen: list[bool] = []
    real = local_maintenance._anchored_session_ids

    def spy(connection: sqlite3.Connection) -> set[str]:
        seen.append(connection.in_transaction)
        return real(connection)

    monkeypatch.setattr(local_maintenance, "_anchored_session_ids", spy)
    stats = prune_local(days=90, db=db, dry_run=False)

    assert stats.sessions_deleted == 1
    assert seen == [True]


def test_failed_mode_reset_keeps_the_compaction_window_uncommittable(tmp_path: Path):
    """The window row goes last: if restoring ``ordinary`` fails, COMMIT is
    still refused, so ``compact`` cannot be committed."""
    from agent_session_tools.local_maintenance import compaction_mode

    db = tmp_path / "sessions.db"
    init_db(str(db)).close()
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute(
            "CREATE TEMP TRIGGER refuse_ordinary BEFORE UPDATE ON context_lifecycle_mode "
            "WHEN NEW.mode = 'ordinary' "
            "BEGIN SELECT RAISE(ABORT, 'mode reset refused'); END"
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            with compaction_mode(conn):
                pass
        except sqlite3.IntegrityError as exc:
            assert "mode reset refused" in str(exc)
        else:
            raise AssertionError("the mode reset was not refused")
        try:
            conn.commit()
        except sqlite3.IntegrityError as exc:
            assert "FOREIGN KEY" in str(exc)
        else:
            raise AssertionError("compact mode was committed")
        conn.rollback()
    finally:
        conn.close()

    check = sqlite3.connect(db)
    try:
        assert (
            check.execute("SELECT mode FROM context_lifecycle_mode").fetchone()[0]
            == "ordinary"
        )
    finally:
        check.close()


def test_slim_keeps_a_whole_origin_row_when_it_drops_duplicates(tmp_path: Path):
    """Of two receipts for one origin, the kept row is one that existed."""
    db = tmp_path / "sessions.db"
    conn = init_db(str(db))
    try:
        _seed_session(conn, "s1", days_ago=2)
        key = _hash(_json({"id": "s1"}))
        conn.executemany(
            "INSERT INTO context_retention_origins VALUES "
            "('sessions', ?, ?, 'peer_commit', 'peer-b', ?, ?)",
            [
                (key, "d" * 64, "offer-1", "2026-06-01T00:00:00+00:00"),
                (key, "d" * 64, "offer-2", "2026-01-01T00:00:00+00:00"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    stats = slim_database(db=db, dry_run=False)

    assert stats.origins_deleted == 1
    check = sqlite3.connect(db)
    try:
        assert check.execute(
            "SELECT receipt_id, recorded_at FROM context_retention_origins"
        ).fetchall() == [("offer-2", "2026-01-01T00:00:00+00:00")]
    finally:
        check.close()
