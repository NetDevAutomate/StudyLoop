"""Tests for kiro-cli's directory session store (issue #49).

kiro-cli stopped writing to the sqlite store ``test_exporter_kiro.py``
exercises and now keeps one ``<uuid>.json`` + ``<uuid>.jsonl`` pair per
session under ``~/.kiro/sessions/cli/`` (``KiroCliExporter.sessions_dir``).
Fixtures live in ``tests/fixtures/kiro_cli_store/`` (synthetic; see that
directory's README for what each one exercises) and are copied into a fresh
``tmp_path`` per test so a test may mutate its own copy freely.

These tests must never change the behaviour ``test_exporter_kiro.py`` already
locks in for the legacy sqlite store; that file is untouched.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from agent_session_tools.exporters.kiro import KiroCliExporter

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "kiro_cli_store"


def _copy_store(tmp_path: Path, *stems: str) -> Path:
    """Copy every fixture file/dir whose stem is in ``stems`` into a fresh
    store directory. With no ``stems``, copy the whole fixture directory."""
    store = tmp_path / "cli"
    store.mkdir()
    for entry in FIXTURES_DIR.iterdir():
        if entry.name == "README.md":
            continue
        if stems and entry.stem not in stems:
            continue
        if entry.is_dir():
            shutil.copytree(entry, store / entry.name)
        else:
            shutil.copy2(entry, store / entry.name)
    return store


def _exporter(store_dir: Path) -> KiroCliExporter:
    return KiroCliExporter(sessions_dir=store_dir)


def _messages(conn: sqlite3.Connection, session_id: str) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT role, content, model, timestamp FROM messages "
            "WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
    ]


# ---------------------------------------------------------------------------
# One parametrized case table: fixture -> expected stats bucket, and the
# ordered (role, content, model, timestamp) message list when a session is
# actually imported (None when it is not).
# ---------------------------------------------------------------------------

CASES = [
    pytest.param(
        "11111111-1111-4111-8111-111111111111",
        "added",
        [
            (
                "user",
                "Example prompt text (synthetic).",
                None,
                "2026-09-21T14:13:20+00:00",
            ),
            (
                "assistant",
                "Example assistant reply text (synthetic).",
                "auto",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="normal-session",
    ),
    pytest.param(
        "22222222-2222-4222-8222-222222222222", "empty", None, id="zero-byte-jsonl"
    ),
    pytest.param(
        "33333333-3333-4333-8333-333333333333",
        "added",
        [
            (
                "user",
                "Still waiting on a reply (synthetic).",
                None,
                "2026-09-21T14:15:00+00:00",
            ),
        ],
        id="prompt-with-no-reply-yet-and-stale-lock",
    ),
    pytest.param(
        "44444444-4444-4444-8444-444444444444",
        "skipped",
        None,
        id="kirocrew-overlap-by-agent-name-and-cwd",
    ),
    pytest.param(
        "55555555-5555-4555-8555-555555555555",
        "added",
        [
            (
                "user",
                "What is a Python decorator? (synthetic)",
                None,
                "2026-09-21T14:18:20+00:00",
            ),
            (
                "assistant",
                "A decorator is... (synthetic mentor reply)",
                "claude-opus-5.5",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="studyloop-acp-session-not-kirocrew",
    ),
    pytest.param(
        "66666666-6666-4666-8666-666666666666", "errors", None, id="truncated-json"
    ),
    pytest.param(
        "77777777-7777-4777-8777-777777777777",
        "errors",
        None,
        id="one-corrupt-jsonl-line",
    ),
    pytest.param(
        "88888888-8888-4888-8888-888888888888",
        "added",
        [
            (
                "user",
                "sidecar fixture prompt (synthetic)",
                None,
                "2026-09-21T14:23:20+00:00",
            ),
            (
                "assistant",
                "sidecar fixture reply (synthetic)",
                "auto",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="task-dir-and-history-sidecars-ignored",
    ),
    pytest.param(
        "99999999-9999-4999-8999-999999999999",
        "added",
        [
            (
                "user",
                "A prompt before the unknown record (synthetic).",
                None,
                "2026-09-21T14:25:00+00:00",
            ),
            (
                "assistant",
                "Reply after the unknown record (synthetic).",
                "auto",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="unknown-record-and-content-kinds-ignored",
    ),
    pytest.param(
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "errors",
        None,
        id="unsupported-transcript-version",
    ),
    pytest.param(
        "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "empty",
        None,
        id="json-with-no-sibling-jsonl",
    ),
    pytest.param(
        "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        "added",
        [
            (
                "user",
                "Give me the answer in two parts (synthetic).",
                None,
                "2026-09-21T14:28:20+00:00",
            ),
            (
                "assistant",
                "Part one (synthetic).\nPart two (synthetic).",
                "auto",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="multiple-text-blocks-joined",
    ),
    pytest.param(
        "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        "added",
        [
            (
                "user",
                "Run a command and call an MCP tool (synthetic).",
                None,
                "2026-09-21T14:30:00+00:00",
            ),
            (
                "assistant",
                "Done running both tools (synthetic).",
                "auto",
                "2026-11-01T09:04:58.000000Z",
            ),
        ],
        id="builtin-and-mcp-tool-use-with-error-result",
    ),
]


@pytest.mark.parametrize(("uuid", "stat", "expected_messages"), CASES)
def test_directory_store_cases(tmp_path, migrated_db, uuid, stat, expected_messages):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, uuid)
    stats = _exporter(store).export_all(conn)

    for field in ("added", "updated", "skipped", "empty", "errors"):
        assert getattr(stats, field) == (1 if field == stat else 0), stats

    session_id = f"kiro_{uuid}"
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if expected_messages is None:
        assert row is None
    else:
        assert row is not None
        assert _messages(conn, session_id) == expected_messages


def test_is_available_reflects_directory_store(tmp_path, monkeypatch):
    import agent_session_tools.exporters.kiro as kiro_mod

    monkeypatch.setattr(kiro_mod, "KIRO_DB", tmp_path / "no-sqlite-here")
    exporter = _exporter(tmp_path / "absent")
    assert exporter.is_available() is False
    store = _copy_store(tmp_path)
    assert KiroCliExporter(sessions_dir=store).is_available() is True


def test_project_path_and_session_metadata_markers(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "11111111-1111-4111-8111-111111111111")
    _exporter(store).export_all(conn)
    session = conn.execute(
        "SELECT project_path, created_at, updated_at, metadata FROM sessions "
        "WHERE id = 'kiro_11111111-1111-4111-8111-111111111111'"
    ).fetchone()
    assert session["project_path"] == "/tmp/example-project"
    assert session["created_at"] == "2026-11-01T09:00:00.000000Z"
    assert session["updated_at"] == "2026-11-01T09:05:00.000000Z"
    metadata = json.loads(session["metadata"])
    assert metadata["kiro_store"] is True
    assert metadata["kiro_store_agent_name"] == "kiro_default"
    assert metadata["kiro_store_title"] == "Fixture: normal interactive session"


def test_unknown_kinds_are_counted_in_session_metadata(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "99999999-9999-4999-8999-999999999999")
    stats = _exporter(store).export_all(conn)
    assert stats.added == 1
    metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM sessions WHERE id = "
            "'kiro_99999999-9999-4999-8999-999999999999'"
        ).fetchone()[0]
    )
    assert metadata["kiro_store_unknown_record_kinds"] == {"FutureRecordKind": 1}
    assert metadata["kiro_store_unknown_content_kinds"] == {"futureContentKind": 1}


# ---------------------------------------------------------------------------
# Native-evidence capture
# ---------------------------------------------------------------------------


def _evidence(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT native_kind, origin, call_id, target, body, harness, parser_version "
        "FROM context_evidence WHERE session_id = ? ORDER BY rowid",
        (session_id,),
    ).fetchall()


def test_native_evidence_shares_the_harnesss_canonical_parser_version(
    tmp_path, migrated_db
):
    """Directory-store evidence must tag ``parser_version='kiro-native-v1'``
    -- the same string the sqlite store's evidence, ``NATIVE_PARSERS["kiro_cli"]``
    and ``@capture_run`` all use -- so ``capture_health`` correlates both
    stores as one harness instead of treating every directory-store session
    as still needing a native backfill."""
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "11111111-1111-4111-8111-111111111111")
    _exporter(store).export_all(conn)
    rows = _evidence(conn, "kiro_11111111-1111-4111-8111-111111111111")
    assert rows
    assert all(r["harness"] == "kiro_cli" for r in rows)
    assert all(r["parser_version"] == "kiro-native-v1" for r in rows)


def test_native_evidence_excludes_thinking_and_captures_tool_use_and_result(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "11111111-1111-4111-8111-111111111111")
    _exporter(store).export_all(conn)
    session_id = "kiro_11111111-1111-4111-8111-111111111111"
    rows = _evidence(conn, session_id)
    bodies = [r["body"] for r in rows]
    assert not any("hidden reasoning" in b for b in bodies), (
        "a thinking block must never be captured as evidence"
    )
    kinds = [r["native_kind"] for r in rows]
    assert "toolUse" in kinds and "ToolResults" in kinds
    tool_use = next(r for r in rows if r["native_kind"] == "toolUse")
    assert tool_use["call_id"] == "toolu_fixture0000000000000001"
    assert tool_use["origin"] == "unknown"
    result = next(r for r in rows if r["native_kind"] == "ToolResults")
    assert result["call_id"] == "toolu_fixture0000000000000001"
    assert result["origin"] == "tool_result"
    assert result["target"] == "BuiltIn.ExecuteCmd"


def test_native_evidence_pairs_builtin_and_mcp_tool_results_including_error(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    _exporter(store).export_all(conn)
    session_id = "kiro_dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    rows = _evidence(conn, session_id)
    results = {r["call_id"]: r for r in rows if r["native_kind"] == "ToolResults"}
    assert results["toolu_fixture_builtin_0001"]["target"] == "BuiltIn.ExecuteCmd"
    assert (
        "command exited with status 1" in results["toolu_fixture_builtin_0001"]["body"]
    )
    assert results["toolu_fixture_mcp_0001"]["target"] == "Mcp.gortex/search"
    tool_uses = {r["call_id"]: r for r in rows if r["native_kind"] == "toolUse"}
    assert tool_uses["toolu_fixture_builtin_0001"]["origin"] == "unknown"
    assert tool_uses["toolu_fixture_mcp_0001"]["origin"] == "unknown"


# ---------------------------------------------------------------------------
# Incremental behaviour: unchanged / changed, second run never re-reads
# ---------------------------------------------------------------------------


def test_second_run_is_skipped_without_reading_file_contents(
    tmp_path, migrated_db, monkeypatch
):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "11111111-1111-4111-8111-111111111111")
    exporter = _exporter(store)
    assert exporter.export_all(conn).added == 1

    real_read_text = Path.read_text

    def spy_read_text(self, *args, **kwargs):
        if self.suffix in (".json", ".jsonl") and store in self.parents:
            raise AssertionError(f"re-read {self} on an unchanged second run")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    stats = exporter.export_all(conn)
    assert stats.skipped == 1
    assert stats.added == 0


def test_changed_title_alone_is_picked_up_as_updated(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "11111111-1111-4111-8111-111111111111")
    exporter = _exporter(store)
    assert exporter.export_all(conn).added == 1

    meta_path = store / "11111111-1111-4111-8111-111111111111.json"
    data = json.loads(meta_path.read_text())
    data["title"] = "Renamed title"
    meta_path.write_text(json.dumps(data))

    stats = exporter.export_all(conn)
    assert stats.updated == 1
    assert stats.skipped == 0
    metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM sessions WHERE id = "
            "'kiro_11111111-1111-4111-8111-111111111111'"
        ).fetchone()[0]
    )
    assert metadata["kiro_store_title"] == "Renamed title"
    assert exporter.export_all(conn).skipped == 1


def test_appended_turn_is_picked_up_without_losing_the_prefix(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = _copy_store(tmp_path, "33333333-3333-4333-8333-333333333333")
    exporter = _exporter(store)
    assert exporter.export_all(conn).added == 1

    jsonl_path = store / "33333333-3333-4333-8333-333333333333.jsonl"
    with jsonl_path.open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "version": "v1",
                    "kind": "AssistantMessage",
                    "data": {
                        "message_id": "msg-asst-0001",
                        "content": [
                            {
                                "kind": "text",
                                "data": {
                                    "modelId": "auto",
                                    "text": "Finally replying (synthetic).",
                                    "signature": None,
                                    "redactedContent": [],
                                },
                            }
                        ],
                    },
                }
            )
            + "\n"
        )

    stats = exporter.export_all(conn)
    assert stats.updated == 1
    session_id = "kiro_33333333-3333-4333-8333-333333333333"
    assert _messages(conn, session_id) == [
        (
            "user",
            "Still waiting on a reply (synthetic).",
            None,
            "2026-09-21T14:15:00+00:00",
        ),
        (
            "assistant",
            "Finally replying (synthetic).",
            "auto",
            "2026-11-01T09:04:58.000000Z",
        ),
    ]


def test_store_is_left_byte_identical(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = _copy_store(tmp_path)
    before = {
        p: (p.stat().st_mtime_ns, p.read_bytes())
        for p in sorted(store.rglob("*"))
        if p.is_file()
    }
    _exporter(store).export_all(conn)
    after = {
        p: (p.stat().st_mtime_ns, p.read_bytes())
        for p in sorted(store.rglob("*"))
        if p.is_file()
    }
    assert before == after


# ---------------------------------------------------------------------------
# Same conversation id in both stores: the sqlite row wins, no duplicate.
# ---------------------------------------------------------------------------


def test_same_conversation_id_in_both_stores_sqlite_wins_no_duplicate(
    tmp_path, migrated_db, monkeypatch
):
    import agent_session_tools.exporters.kiro as kiro_mod

    conn, _ = migrated_db
    shared_uuid = "11111111-1111-4111-8111-111111111111"

    sqlite_db = tmp_path / "kiro-data.sqlite3"
    src = sqlite3.connect(sqlite_db)
    src.execute(
        "CREATE TABLE conversations_v2 (key TEXT NOT NULL, conversation_id TEXT NOT NULL, "
        "value TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
        "PRIMARY KEY (key, conversation_id))"
    )
    sqlite_history = [
        {
            "user": {"content": {"Prompt": {"prompt": "sqlite-origin question"}}},
            "assistant": {"Response": {"content": "sqlite-origin answer"}},
        }
    ]
    src.execute(
        "INSERT INTO conversations_v2 VALUES (?, ?, ?, ?, ?)",
        (
            "/sqlite/project",
            shared_uuid,
            json.dumps({"conversation_id": shared_uuid, "history": sqlite_history}),
            1000,
            1000,
        ),
    )
    src.commit()
    src.close()
    monkeypatch.setattr(kiro_mod, "KIRO_DB", sqlite_db)

    store = _copy_store(tmp_path, shared_uuid)
    stats = _exporter(store).export_all(conn)

    session_id = f"kiro_{shared_uuid}"
    assert stats.added == 1  # the sqlite row only
    assert stats.skipped == 1  # the directory-store entry, as a collision
    assert stats.errors == 0
    rows = _messages(conn, session_id)
    assert rows == [
        ("user", "sqlite-origin question", None, None),
        ("assistant", "sqlite-origin answer", None, None),
    ]
    metadata = json.loads(
        conn.execute(
            "SELECT metadata FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()[0]
    )
    assert metadata["source_path"] == str(sqlite_db)
    assert "kiro_store_fingerprint" not in metadata


# ---------------------------------------------------------------------------
# Old-store default and performance sanity
# ---------------------------------------------------------------------------


def test_default_sessions_dir_is_the_isolated_kiro_store_dir():
    """``_isolated_kiro_exporter_paths`` (conftest) must take effect before
    this constructor call reads the module default."""
    import agent_session_tools.exporters.kiro as kiro_mod

    exporter = KiroCliExporter()
    assert exporter.sessions_dir == kiro_mod.KIRO_STORE_DIR
    assert not exporter.sessions_dir.exists()


def test_two_thousand_unchanged_sessions_rescan_quickly(tmp_path, migrated_db):
    conn, _ = migrated_db
    store = tmp_path / "cli"
    store.mkdir()
    base_json = json.loads(
        (FIXTURES_DIR / "11111111-1111-4111-8111-111111111111.json").read_text()
    )
    base_jsonl = (
        FIXTURES_DIR / "11111111-1111-4111-8111-111111111111.jsonl"
    ).read_text()
    count = 2000
    for index in range(count):
        uuid = f"perf{index:08d}-0000-4000-8000-000000000000"
        data = dict(base_json)
        data["session_id"] = uuid
        data["session_state"] = dict(base_json["session_state"])
        data["session_state"]["rts_model_state"] = dict(
            base_json["session_state"]["rts_model_state"]
        )
        data["session_state"]["rts_model_state"]["conversation_id"] = uuid
        (store / f"{uuid}.json").write_text(json.dumps(data))
        (store / f"{uuid}.jsonl").write_text(base_jsonl)

    exporter = _exporter(store)
    stats = exporter.export_all(conn)
    assert stats.added == count

    start = time.monotonic()
    stats = exporter.export_all(conn)
    elapsed = time.monotonic() - start

    assert stats.skipped == count
    assert stats.added == 0
    # Generous bound (real cost is two stats per session, well under a
    # second) so this never flakes on a loaded CI runner.
    assert elapsed < 5.0, f"unchanged rescan of {count} sessions took {elapsed:.2f}s"
