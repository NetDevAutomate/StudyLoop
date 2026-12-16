"""Tests for optional PostgreSQL 17 + pgvector hub schema, sync logic, and CLI."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from agent_session_tools.context import records
from agent_session_tools.context.provenance import Origin
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.context.store import Access, ContextStore, NativeSource, Scope
from agent_session_tools.export_sessions import _run_export, init_db
from agent_session_tools.hub import (
    HUB_SCHEMA_VERSION,
    hub_init,
    hub_prune,
    hub_pull,
    hub_push,
    hub_search,
    hub_status,
    init_hub_schema,
)
from agent_session_tools.hub.schema import HUB_DDL_STATEMENTS
from agent_session_tools.hub.sync import _clean_text, _sync_key_for
from agent_session_tools.local_maintenance import rekey_evidence_row
from agent_session_tools.sync import app as sync_app


def _ts(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _personal_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *dbs: Path
) -> Path:
    """Make one personal project the active policy and apply it to ``dbs``.

    The hub carries personal sessions only by default, so a spoke with no
    applied policy pushes and pulls nothing. Returns the project root.
    """
    root = tmp_path / "personal"
    config = {
        "memory": {"projects": {"hubrt": {"scope": "personal", "roots": [str(root)]}}}
    }
    path = tmp_path / "hub-policy.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(path))
    for db in dbs:
        conn = records.connect(db)
        try:
            apply_policy(
                conn, ScopePolicy.from_config(config), actor="test", dry_run=False
            )
            conn.commit()
        finally:
            conn.close()
    return root


def test_hub_ddl_tsvector_guard_and_init_schema():
    joined = "\n".join(HUB_DDL_STATEMENTS)
    assert "LEFT(COALESCE(content, ''), 500000)" in joined
    assert "LEFT(COALESCE(body, ''), 500000)" in joined
    assert "COMPRESSION lz4" in joined
    assert "halfvec" in joined

    mock_cur = MagicMock()
    mock_pg = MagicMock()
    mock_pg.cursor.return_value.__enter__.return_value = mock_cur

    init_hub_schema(mock_pg)
    assert mock_cur.execute.call_count == len(HUB_DDL_STATEMENTS) + 1
    mock_pg.commit.assert_called_once()


def test_clean_text_strips_nul_bytes_and_sync_key_is_deterministic():
    assert _clean_text("abc\x00def\x00") == "abcdef"
    assert _clean_text(123) == 123
    assert _clean_text(None) is None

    row = {
        "study_session_id": None,
        "session_id": "s1",
        "title": "Decision note",
        "origin": "body-double",
        "created_by": "web",
        "created_at": "2026-01-01T00:00:00Z",
    }
    k1 = _sync_key_for("study_notes", row)
    k2 = _sync_key_for("study_notes", dict(row))
    assert k1 == k2 and len(k1) == 64

    explicit = _sync_key_for(
        "parked_topics", {"sync_key": "explicit-key", "question": "q"}
    )
    assert explicit == "explicit-key"


def test_rekey_evidence_row_preserves_content_store_hash(tmp_path: Path):
    db = tmp_path / "ev.db"
    conn = init_db(str(db))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO sessions(id, source, created_at, updated_at) VALUES ('s1', 'codex', ?, ?)",
            (_ts(1), _ts(1)),
        )
        store = ContextStore(conn)
        ev_id = store.capture(
            NativeSource(
                session_id="s1",
                native_key="k1",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/t#1",
                parser_version="1.0",
                machine_id="m1",
                body="HEADER_" + ("X" * 8000) + "_TAIL",
                origin=Origin.TOOL_RESULT,
            )
        )
        conn.commit()
        row = dict(
            conn.execute(
                "SELECT * FROM context_evidence WHERE id=?", (ev_id,)
            ).fetchone()
        )
        rekeyed = rekey_evidence_row(row, 1024)
        assert rekeyed is not None
        new_id, new_body, new_sha = rekeyed
        assert len(new_body.encode("utf-8")) <= 1024
        assert "TAIL" in new_body
        conn.execute("DELETE FROM context_evidence WHERE id=?", (ev_id,))
        conn.execute(
            "INSERT INTO context_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id,
                row["source_key"],
                row["session_id"],
                row["harness"],
                row["native_kind"],
                row["native_locator"],
                row["parser_version"],
                row["machine_id"],
                row["recorded_at"],
                row["first_captured_at"],
                new_body,
                new_sha,
                row["origin"],
                row["call_id"],
                row["target"],
                row["revision"],
                row["exit_code"],
            ),
        )
        conn.commit()
        checked = store.source(
            new_id, Access(scope=Scope.UNCLASSIFIED, include_unassigned=True)
        )
        assert checked is not None and checked["body"] == new_body
    finally:
        conn.close()


def test_hub_cli_help_and_subcommands():
    runner = CliRunner()
    res = runner.invoke(sync_app, ["hub", "--help"])
    assert res.exit_code == 0
    for cmd in ("init", "push", "pull", "sync", "status", "prune", "search"):
        assert cmd in res.output


@pytest.mark.parametrize(
    ("hub_url", "reason"),
    [
        # Nothing listens on loopback port 1: the connection fails.
        ("postgresql://studyloop@127.0.0.1:1/studyloop", ""),
        # Not loopback and no TLS required: refused before any connection.
        (
            "postgresql://studyloop@hub.example.invalid:5436/studyloop",
            "sslmode=require",
        ),
    ],
)
def test_export_hub_auto_sync_offline_is_nonfatal(
    hub_url: str,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    import agent_session_tools.hub as hub_package

    db = tmp_path / "sessions.db"
    # With a policy applied the push gets as far as the connection.
    _personal_policy(tmp_path, monkeypatch, db)
    for name in ("STUDYLOOP_HUB_URL", "PGHOST", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(name, raising=False)
    push_kwargs: list[dict[str, object]] = []
    real_hub_push = hub_package.hub_push

    def recording_hub_push(*args: object, **kwargs: object):
        push_kwargs.append(kwargs)
        return real_hub_push(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(hub_package, "hub_push", recording_hub_push)
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.get_semantic_config",
        lambda: {"auto_embed_on_export": False},
    )
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.get_obsidian_config",
        lambda: {"export_enabled": False},
    )
    monkeypatch.setattr(
        "agent_session_tools.tiering.maybe_spawn_sync",
        lambda: False,
    )
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.load_config",
        lambda: {
            "database": {
                "path": str(db),
                "hub_url": hub_url,
                "hub_auto_sync": True,
                "max_tool_evidence_bytes": 2048,
            }
        },
    )
    _run_export(db, set(), incremental=True)
    captured = capsys.readouterr().out
    assert "Hub auto-sync skipped" in captured
    assert reason in captured
    assert [kwargs.get("connect_timeout") for kwargs in push_kwargs] == [3]


@pytest.mark.skipif(
    not os.environ.get("STUDYLOOP_TEST_HUB_URL"),
    reason="STUDYLOOP_TEST_HUB_URL not set",
)
def test_hub_roundtrip_against_real_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    hub_url = os.environ["STUDYLOOP_TEST_HUB_URL"]
    version = hub_init(hub_url)
    assert version == HUB_SCHEMA_VERSION

    spoke_a = tmp_path / "spoke_a.db"
    spoke_b = tmp_path / "spoke_b.db"
    # Both spokes classify the sessions below as personal, which the hub carries.
    project_root = _personal_policy(tmp_path, monkeypatch, spoke_a, spoke_b)
    project_path = str(project_root / "hub")
    conn_a = init_db(str(spoke_a))
    try:
        conn_a.execute("PRAGMA foreign_keys=ON")
        store = ContextStore(conn_a)
        for sid, days, content in (
            ("s-recent", 2, "Postgres\x00 pgvector hub architecture"),
            ("s-old-plain", 420, "Very old ordinary conversation"),
            ("s-old-cited", 420, "Legacy architecture rationale"),
        ):
            conn_a.execute(
                "INSERT INTO sessions(id, source, project_path, created_at, updated_at) VALUES (?,?,?,?,?)",
                (sid, "codex", project_path, _ts(days), _ts(days)),
            )
            conn_a.execute(
                "INSERT INTO messages(id, session_id, role, content, timestamp, seq) VALUES (?,?,?,?,?,1)",
                (f"m-{sid}", sid, "user", content, _ts(days)),
            )

        ev_uncited = store.capture(
            NativeSource(
                session_id="s-recent",
                native_key="k-uncited",
                harness="codex",
                native_kind="tool_result",
                native_locator="/tmp/r#1",
                parser_version="1.0",
                machine_id="spoke-a",
                body="BIG_TOOL_" + ("Z" * 10000) + "_TAIL",
                origin=Origin.TOOL_RESULT,
            )
        )
        ev_cited = store.capture(
            NativeSource(
                session_id="s-old-cited",
                native_key="k-cited",
                harness="codex",
                native_kind="conversation",
                native_locator="/tmp/c#1",
                parser_version="1.0",
                machine_id="spoke-a",
                body="Cited evidence sentence",
                origin=Origin.CONVERSATION,
            )
        )
        with store._atomic():
            conn_a.execute(
                "INSERT INTO context_native_message_sources VALUES ('m-s-recent', ?, 'sha')",
                (ev_uncited,),
            )
            conn_a.execute(
                "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) "
                "VALUES ('a-cited', 'Keep cited session', 'completed', 'test', ?)",
                (_ts(10),),
            )
            conn_a.execute(
                "INSERT INTO context_citations VALUES ('a-cited', ?, 0, 5, 'Cited')",
                (ev_cited,),
            )
            # Learner rows travel with the session they name.
            conn_a.execute(
                "INSERT INTO study_progress(id, topic, concept, confidence, first_seen, last_seen, created_at, updated_at, source_session_id) "
                "VALUES ('sp-1', 'pg', 'halfvec', 'learning', ?, ?, ?, ?, 's-recent')",
                (_ts(5), _ts(1), _ts(5), _ts(1)),
            )
            conn_a.execute(
                "INSERT INTO parked_topics(session_id, question, status, parked_at, source, owner_key, sync_key) "
                "VALUES ('s-recent', 'How does lz4 work?', 'pending', ?, 'parked', 'legacy', 'pt-sync-1')",
                (_ts(3),),
            )
        conn_a.commit()
        apply_policy(
            conn_a,
            ScopePolicy.from_config(
                json.loads((tmp_path / "hub-policy.json").read_text())
            ),
            actor="test",
            dry_run=False,
        )
        conn_a.commit()
    finally:
        conn_a.close()

    pushed = hub_push(
        spoke_a, hub_url, node_id="test-spoke-a", full=True, max_tool_bytes=1024
    )
    assert pushed.sessions_pushed == 3
    assert pushed.messages_pushed == 3
    assert pushed.evidence_capped == 1

    # Status, search and prune filter the hub by the policy applied to a local database.
    st = hub_status(hub_url, db_path=spoke_a)
    assert st.counts["sessions"] >= 3
    hits = hub_search(hub_url, "pgvector architecture", db_path=spoke_a)
    assert any(h["session_id"] == "s-recent" for h in hits)

    pulled1 = hub_pull(spoke_b, hub_url, node_id="test-spoke-b", days=90)
    # s-recent (within 90d) + s-old-cited (cited anchor); s-old-plain excluded
    assert pulled1.sessions_pulled == 2
    pulled2 = hub_pull(spoke_b, hub_url, node_id="test-spoke-b", days=90)
    assert pulled2.sessions_pulled == 2

    conn_b = sqlite3.connect(spoke_b)
    try:
        sids = {r[0] for r in conn_b.execute("SELECT id FROM sessions")}
        assert sids == {"s-recent", "s-old-cited"}
        assert conn_b.execute("SELECT COUNT(*) FROM parked_topics").fetchone()[0] == 1
        assert conn_b.execute("SELECT COUNT(*) FROM study_progress").fetchone()[0] == 1
    finally:
        conn_b.close()

    dry = hub_prune(hub_url, days=365, dry_run=True, db_path=spoke_a)
    assert dry.candidates >= 1
    pruned = hub_prune(hub_url, days=365, dry_run=False, db_path=spoke_a)
    assert pruned.sessions_deleted >= 1
    hits_after = hub_search(hub_url, "Legacy architecture rationale", db_path=spoke_a)
    assert any(h["session_id"] == "s-old-cited" for h in hits_after)
