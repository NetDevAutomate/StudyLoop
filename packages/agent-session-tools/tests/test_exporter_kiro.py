"""Tests for the Kiro CLI session exporter.

Validates:
- is_available() reflects DB file existence.
- export_all() imports well-formed conversations from both v1 and v2 tables.
- Malformed JSON in the source DB increments stats.errors.
- Incremental mode skips already-imported sessions.
- Updated sessions are re-imported when updated_at changes.
- Empty history is skipped gracefully.
"""

import json
import sqlite3
from pathlib import Path

import pytest

from agent_session_tools.exporters.kiro import (
    KiroCliExporter,
    _epoch_ms_to_iso,
    _extract_text,
)


# ---------------------------------------------------------------------------
# Helpers — Kiro message format builders
# ---------------------------------------------------------------------------


def _make_user_msg(prompt: str) -> dict:
    """Build a Kiro-format user message with a prompt."""
    return {
        "user": {
            "additional_context": "",
            "env_context": {"env_state": {"operating_system": "macos"}},
            "content": {"Prompt": {"prompt": prompt}},
        },
    }


def _make_assistant_msg(text: str) -> dict:
    """Build a Kiro-format assistant message with text in ToolUse.content."""
    return {
        "assistant": {
            "ToolUse": {
                "message_id": "msg-001",
                "content": text,
            },
            "content": {},
        },
    }


def _make_tool_result_msg() -> dict:
    """Build a Kiro-format tool-result user message (no extractable text)."""
    return {
        "user": {
            "content": {"ToolUseResults": [{"result": "ok"}]},
        },
    }


def _make_entry(
    user_prompt: str | None = None,
    assistant_text: str | None = None,
    timestamp_ms: int | None = None,
) -> dict:
    """Build a complete Kiro history entry with optional user + assistant."""
    entry: dict = {}
    if user_prompt is not None:
        entry.update(_make_user_msg(user_prompt))
    if assistant_text is not None:
        entry.update(_make_assistant_msg(assistant_text))
    if timestamp_ms is not None:
        entry["request_metadata"] = {
            "request_id": "req-1",
            "message_id": "msg-1",
            "request_start_timestamp_ms": timestamp_ms,
        }
    return entry


def _make_conversation(
    conversation_id: str = "conv-001",
    history: list[dict] | None = None,
) -> dict:
    """Build a minimal well-formed Kiro conversation payload."""
    if history is None:
        history = [
            _make_entry(
                user_prompt="What is Python?", assistant_text="A programming language."
            ),
        ]
    return {
        "conversation_id": conversation_id,
        "history": history,
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def kiro_db(tmp_path) -> Path:
    """Create a fake Kiro CLI SQLite database with the v2 schema."""
    db_path = tmp_path / "kiro-data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE conversations_v2 ("
        "key TEXT NOT NULL, "
        "conversation_id TEXT NOT NULL, "
        "value TEXT NOT NULL, "
        "created_at INTEGER NOT NULL, "
        "updated_at INTEGER NOT NULL, "
        "PRIMARY KEY (key, conversation_id))"
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture()
def kiro_db_v1(tmp_path) -> Path:
    """Create a fake Kiro CLI SQLite database with the v1 schema only."""
    db_path = tmp_path / "kiro-data-v1.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE conversations (key TEXT, value TEXT)")
    conn.commit()
    conn.close()
    return db_path


def _insert_v2(
    db_path: Path,
    project_key: str,
    data: dict,
    conversation_id: str | None = None,
    created_at: int = 1766936938000,
    updated_at: int = 1766936938000,
) -> None:
    """Insert a row into the conversations_v2 table."""
    conv_id = conversation_id or data.get("conversation_id", "conv-001")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO conversations_v2 (key, conversation_id, value, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (project_key, conv_id, json.dumps(data), created_at, updated_at),
    )
    conn.commit()
    conn.close()


def _insert_v1(db_path: Path, project_key: str, data: dict) -> None:
    """Insert a row into the conversations (v1) table."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO conversations (key, value) VALUES (?, ?)",
        (project_key, json.dumps(data)),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# _extract_text unit tests
# ---------------------------------------------------------------------------


class TestExtractText:
    def test_user_prompt(self):
        entry = _make_entry(user_prompt="Hello world")
        results = _extract_text(entry)
        assert len(results) == 1
        assert results[0][0] == "user"
        assert results[0][1] == "Hello world"

    def test_assistant_tooluse_content(self):
        entry = _make_entry(assistant_text="Here is the answer")
        results = _extract_text(entry)
        assert len(results) == 1
        assert results[0][0] == "assistant"
        assert results[0][1] == "Here is the answer"

    def test_both_user_and_assistant(self):
        entry = _make_entry(user_prompt="Q?", assistant_text="A.")
        results = _extract_text(entry)
        assert len(results) == 2
        roles = [r for r, _, _ in results]
        assert roles == ["user", "assistant"]

    def test_tool_result_yields_nothing(self):
        entry = _make_tool_result_msg()
        results = _extract_text(entry)
        assert results == []

    def test_timestamp_backfilled(self):
        entry = _make_entry(user_prompt="Hi", timestamp_ms=1766936938000)
        results = _extract_text(entry)
        assert len(results) == 1
        assert results[0][2] is not None
        assert "2025" in results[0][2] or "2026" in results[0][2]

    def test_empty_entry(self):
        assert _extract_text({}) == []

    # -- list-shaped entries (the real kiro-cli on-disk format) ------------

    def test_list_entry_user_and_assistant_tooluse(self):
        """Real kiro history entries are 2-element lists [user_turn, asst_turn]."""
        entry = [
            {"content": {"Prompt": {"prompt": "what is my next meeting?"}}},
            {"ToolUse": {"message_id": "x", "content": "Let me check Outlook."}},
        ]
        results = _extract_text(entry)
        assert [(r, t) for r, t, _ in results] == [
            ("user", "what is my next meeting?"),
            ("assistant", "Let me check Outlook."),
        ]

    def test_list_entry_assistant_response_shape(self):
        """Assistant turns can use Response.content instead of ToolUse.content."""
        entry = [
            {"content": {"Prompt": {"prompt": "hi"}}},
            {"Response": {"message_id": "y", "content": "Hello!"}},
        ]
        results = _extract_text(entry)
        assert [(r, t) for r, t, _ in results] == [
            ("user", "hi"),
            ("assistant", "Hello!"),
        ]

    def test_list_entry_tool_result_turn_yields_no_text(self):
        """A user-side ToolUseResults turn carries no prose and must be skipped."""
        entry = [
            {"content": {"ToolUseResults": {"tool_use_results": []}}},
            {"Response": {"content": "done"}},
        ]
        results = _extract_text(entry)
        assert [(r, t) for r, t, _ in results] == [("assistant", "done")]


# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------


class TestKiroIsAvailable:
    def test_available_when_db_exists(self, kiro_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        exporter = KiroCliExporter()
        assert exporter.is_available() is True

    def test_not_available_when_db_missing(self, tmp_path, monkeypatch):
        missing = tmp_path / "no-such-file.sqlite3"
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", missing)
        exporter = KiroCliExporter()
        assert exporter.is_available() is False


# ---------------------------------------------------------------------------
# export_all — v2 happy path
# ---------------------------------------------------------------------------


class TestKiroExportAllV2:
    def test_single_conversation(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        _insert_v2(kiro_db, "/home/user/project-a", _make_conversation())

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)

        assert stats.added == 1
        assert stats.errors == 0

        # Verify session row
        session = conn.execute(
            "SELECT * FROM sessions WHERE id = 'kiro_conv-001'"
        ).fetchone()
        assert session is not None
        assert session["source"] == "kiro_cli"
        assert session["project_path"] == "/home/user/project-a"
        assert session["created_at"] is not None

        # Verify messages
        msgs = conn.execute(
            "SELECT role, content, seq FROM messages WHERE session_id = 'kiro_conv-001' ORDER BY seq"
        ).fetchall()
        assert len(msgs) == 2
        assert msgs[0]["role"] == "user"
        assert msgs[0]["content"] == "What is Python?"
        assert msgs[1]["role"] == "assistant"
        assert msgs[1]["content"] == "A programming language."
        assert msgs[0]["seq"] == 1
        assert msgs[1]["seq"] == 2

    def test_multiple_conversations(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        for i in range(3):
            _insert_v2(
                kiro_db,
                f"/project-{i}",
                _make_conversation(conversation_id=f"conv-{i}"),
                conversation_id=f"conv-{i}",
            )

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)

        assert stats.added == 3
        count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert count == 3

    def test_returns_empty_stats_when_unavailable(
        self, tmp_path, migrated_db, monkeypatch
    ):
        monkeypatch.setattr(
            "agent_session_tools.exporters.kiro.KIRO_DB", tmp_path / "nonexistent.db"
        )
        conn, _ = migrated_db
        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.added == 0
        assert stats.skipped == 0
        assert stats.errors == 0

    def test_tool_result_messages_excluded(self, kiro_db, migrated_db, monkeypatch):
        """ToolUseResults entries should not produce messages."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        history = [
            _make_entry(user_prompt="Do something"),
            _make_tool_result_msg(),  # no extractable text
            _make_entry(assistant_text="Done."),
        ]
        _insert_v2(kiro_db, "/project", _make_conversation(history=history))

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.added == 1

        msgs = conn.execute(
            "SELECT role FROM messages WHERE session_id = 'kiro_conv-001' ORDER BY seq"
        ).fetchall()
        assert len(msgs) == 2
        assert msgs[0]["role"] == "user"
        assert msgs[1]["role"] == "assistant"


# ---------------------------------------------------------------------------
# export_all — v1 fallback
# ---------------------------------------------------------------------------


class TestKiroExportAllV1:
    def test_v1_table_works(self, kiro_db_v1, migrated_db, monkeypatch):
        """The exporter should fall back to the v1 conversations table."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db_v1)
        conn, _ = migrated_db

        _insert_v1(
            kiro_db_v1, "/old-project", _make_conversation(conversation_id="v1-conv")
        )

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)

        assert stats.added == 1
        session = conn.execute(
            "SELECT * FROM sessions WHERE id = 'kiro_v1-conv'"
        ).fetchone()
        assert session is not None
        assert session["source"] == "kiro_cli"


# ---------------------------------------------------------------------------
# Malformed data handling
# ---------------------------------------------------------------------------


class TestKiroMalformedData:
    def test_invalid_json_increments_errors(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        # Insert raw bad JSON directly
        src_conn = sqlite3.connect(kiro_db)
        src_conn.execute(
            "INSERT INTO conversations_v2 (key, conversation_id, value, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("/project", "bad-conv", "{malformed json!!!", 1000, 1000),
        )
        src_conn.commit()
        src_conn.close()

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.errors == 1
        assert stats.added == 0

    def test_empty_history_is_skipped(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        data = {"conversation_id": "empty-conv", "history": []}
        _insert_v2(kiro_db, "/empty-project", data, conversation_id="empty-conv")

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.empty == 1
        assert stats.skipped == 0
        assert stats.added == 0

    def test_missing_history_key_is_skipped(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        data = {"conversation_id": "no-history"}
        _insert_v2(kiro_db, "/project", data, conversation_id="no-history")

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.empty == 1
        assert stats.skipped == 0

    def test_non_dict_messages_in_history_are_ignored(
        self, kiro_db, migrated_db, monkeypatch
    ):
        """Non-dict entries in history should be silently skipped."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        history = [
            "this is a string, not a dict",
            _make_entry(user_prompt="valid message"),
            42,
            None,
        ]
        data = _make_conversation(conversation_id="mixed-conv", history=history)
        _insert_v2(kiro_db, "/project", data, conversation_id="mixed-conv")

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        assert stats.added == 1

        msgs = conn.execute(
            "SELECT * FROM messages WHERE session_id = 'kiro_mixed-conv'"
        ).fetchall()
        assert len(msgs) == 1

    def test_history_with_only_tool_results_is_skipped(
        self, kiro_db, migrated_db, monkeypatch
    ):
        """If all history entries are tool results with no text, skip the session."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        history = [_make_tool_result_msg(), _make_tool_result_msg()]
        data = _make_conversation(conversation_id="tools-only", history=history)
        _insert_v2(kiro_db, "/project", data, conversation_id="tools-only")

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn)
        # No extractable text → no messages → session counted as empty
        assert stats.added == 0
        assert stats.empty == 1
        assert stats.skipped == 0


# ---------------------------------------------------------------------------
# Incremental mode
# ---------------------------------------------------------------------------


class TestKiroIncremental:
    def test_skips_already_imported_session(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        _insert_v2(kiro_db, "/project", _make_conversation())

        exporter = KiroCliExporter()

        # First import
        stats1 = exporter.export_all(conn)
        assert stats1.added == 1

        # Second import — same session should be skipped
        stats2 = exporter.export_all(conn, incremental=True)
        assert stats2.skipped == 1
        assert stats2.added == 0

    def test_updated_session_reimported(self, kiro_db, migrated_db, monkeypatch):
        """When updated_at changes, the session should be re-imported as 'updated'."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        _insert_v2(
            kiro_db,
            "/project",
            _make_conversation(),
            updated_at=1000000,
        )

        exporter = KiroCliExporter()
        stats1 = exporter.export_all(conn)
        assert stats1.added == 1

        # Update the row in Kiro DB with a new updated_at
        src_conn = sqlite3.connect(kiro_db)
        src_conn.execute(
            "UPDATE conversations_v2 SET updated_at = ? WHERE conversation_id = ?",
            (2000000, "conv-001"),
        )
        src_conn.commit()
        src_conn.close()

        stats2 = exporter.export_all(conn, incremental=True)
        assert stats2.updated == 1
        assert stats2.skipped == 0

    def test_non_incremental_reimports(self, kiro_db, migrated_db, monkeypatch):
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        _insert_v2(kiro_db, "/project", _make_conversation())

        exporter = KiroCliExporter()

        stats1 = exporter.export_all(conn)
        assert stats1.added == 1

        # Non-incremental re-import should NOT skip
        stats2 = exporter.export_all(conn, incremental=False)
        assert stats2.updated == 1
        assert stats2.skipped == 0


# ---------------------------------------------------------------------------
# Batching
# ---------------------------------------------------------------------------


class TestKiroBatching:
    def test_batch_size_commits_in_chunks(self, kiro_db, migrated_db, monkeypatch):
        """With batch_size=2 and 5 conversations, all 5 should still be imported."""
        monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
        conn, _ = migrated_db

        for i in range(5):
            _insert_v2(
                kiro_db,
                f"/project-{i}",
                _make_conversation(conversation_id=f"batch-{i}"),
                conversation_id=f"batch-{i}",
            )

        exporter = KiroCliExporter()
        stats = exporter.export_all(conn, batch_size=2)

        assert stats.added == 5
        count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assert count == 5


# ---------------------------------------------------------------------------
# source_name
# ---------------------------------------------------------------------------


class TestKiroSourceName:
    def test_source_name_value(self):
        exporter = KiroCliExporter()
        assert exporter.source_name == "kiro_cli"


def test_dict_response_retains_answer_and_timestamp():
    entry = _make_entry(user_prompt="Question", timestamp_ms=1766936938000)
    entry["assistant"] = {"Response": {"content": "Final answer"}}
    messages = _extract_text(entry)
    assert [(r, text) for r, text, _ in messages] == [
        ("user", "Question"),
        ("assistant", "Final answer"),
    ]
    assert messages[0][2] == "2025-12-28T15:48:58+00:00"
    assert messages[1][2] is None


def test_imports_v1_only_conversations_when_v2_exists(
    kiro_db, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    with sqlite3.connect(kiro_db) as source:
        source.execute("CREATE TABLE conversations (key TEXT, value TEXT)")
    _insert_v1(kiro_db, "/legacy", _make_conversation("legacy"))
    _insert_v1(
        kiro_db,
        "/legacy",
        _make_conversation("shared", [_make_entry(user_prompt="old")]),
    )
    _insert_v2(
        kiro_db,
        "/current",
        _make_conversation("shared", [_make_entry(user_prompt="new")]),
    )
    conn, _ = migrated_db
    stats = KiroCliExporter().export_all(conn)
    assert stats.added == 2
    assert (
        conn.execute(
            "SELECT content FROM messages WHERE session_id='kiro_shared'"
        ).fetchone()[0]
        == "new"
    )


def test_v1_continuation_without_timestamp_is_imported(
    kiro_db_v1, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db_v1)
    data = _make_conversation()
    _insert_v1(kiro_db_v1, "/project", data)
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    exporter.export_all(conn)
    old_ids = [row[0] for row in conn.execute("SELECT id FROM messages ORDER BY seq")]
    data["history"].append({"assistant": {"Response": {"content": "Continued answer"}}})
    with sqlite3.connect(kiro_db_v1) as source:
        source.execute("UPDATE conversations SET value=?", (json.dumps(data),))
    assert exporter.export_all(conn).updated == 1
    rows = conn.execute("SELECT id, content FROM messages ORDER BY seq").fetchall()
    assert len(rows) == 3
    assert [row[0] for row in rows[:2]] == old_ids
    assert rows[-1][1] == "Continued answer"
    assert exporter.export_all(conn).skipped == 1


def test_incomplete_old_import_repaired_without_timestamp_change(
    kiro_db, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    data = _make_conversation(
        history=[
            {
                "user": {"content": {"Prompt": {"prompt": "Question"}}},
                "assistant": {"Response": {"content": "Answer"}},
            }
        ]
    )
    _insert_v2(kiro_db, "/project", data)
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    exporter.export_all(conn)
    conn.execute("DELETE FROM messages WHERE role='assistant'")
    conn.execute("UPDATE sessions SET metadata=NULL")
    conn.commit()
    assert exporter.export_all(conn).updated == 1
    assert [
        row[0] for row in conn.execute("SELECT role FROM messages ORDER BY seq")
    ] == ["user", "assistant"]
    assert exporter.export_all(conn, incremental=False).updated == 1
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_empty_updated_source_preserves_exported_evidence(
    kiro_db, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    _insert_v2(kiro_db, "/project", _make_conversation())
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    exporter.export_all(conn)
    with sqlite3.connect(kiro_db) as source:
        source.execute(
            "UPDATE conversations_v2 SET value=?, updated_at=updated_at+1",
            (json.dumps(_make_conversation(history=[])),),
        )
    assert exporter.export_all(conn).empty == 1
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


@pytest.mark.parametrize("timestamp", ["bad", {}, [], 10**1000])
def test_invalid_metadata_timestamp_does_not_drop_prose(timestamp):
    entry = _make_entry(user_prompt="Still useful", timestamp_ms=timestamp)
    assert _extract_text(entry) == [("user", "Still useful", None)]


def test_native_user_and_response_timestamps_are_distinct():
    entry = _make_entry(
        user_prompt="Question", assistant_text="Answer", timestamp_ms=1766936938000
    )
    entry["user"]["timestamp"] = "2025-12-28T15:48:57+00:00"
    entry["request_metadata"]["stream_end_timestamp_ms"] = 1766936941000
    assert _extract_text(entry) == [
        ("user", "Question", "2025-12-28T15:48:57+00:00"),
        ("assistant", "Answer", "2025-12-28T15:49:01+00:00"),
    ]


def test_model_and_source_limitations_preserved(kiro_db, migrated_db, monkeypatch):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    entry = _make_entry(user_prompt="Question", assistant_text="Answer")
    entry["request_metadata"] = {"model_id": "synthetic-model"}
    data = _make_conversation(history=[entry])
    data.update(
        transcript=["unstructured archival text"],
        latest_summary=["summary"],
        next_message=None,
    )
    _insert_v2(kiro_db, "/project", data)
    conn, _ = migrated_db
    KiroCliExporter().export_all(conn)
    rows = conn.execute(
        "SELECT role, model, timestamp FROM messages ORDER BY seq"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("user", None, None),
        ("assistant", "synthetic-model", None),
    ]
    metadata = json.loads(conn.execute("SELECT metadata FROM sessions").fetchone()[0])
    assert metadata["source_path"] == str(kiro_db)
    assert metadata["kiro_transcript_entries"] == 1
    assert metadata["kiro_has_summary"] is True
    assert metadata["kiro_pending_message"] is False


def test_native_position_stabilizes_repeated_text_with_retained_history(
    kiro_db, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    history = [
        _make_entry(
            user_prompt="Repeat",
            assistant_text="Same answer",
            timestamp_ms=1766936938000,
        ),
        _make_entry(
            user_prompt="Repeat",
            assistant_text="Same answer",
            timestamp_ms=1766936939000,
        ),
    ]
    _insert_v2(kiro_db, "/project", _make_conversation(history=history))
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    exporter.export_all(conn)
    before = [tuple(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")]
    # Historical extra occurrence sorts ahead of current source occurrences.
    conn.execute(
        "INSERT INTO messages(id,session_id,role,content,seq,metadata) VALUES (?,?,?,?,?,?)",
        ("historical-repeat", "kiro_conv-001", "user", "Repeat", -1, "{}"),
    )
    conn.commit()
    exporter.export_all(conn, incremental=False)
    after = [
        tuple(row)
        for row in conn.execute(
            "SELECT * FROM messages WHERE id!='historical-repeat' ORDER BY id"
        )
    ]
    assert before == after
    assert (
        conn.execute(
            "SELECT content FROM messages WHERE id='historical-repeat'"
        ).fetchone()[0]
        == "Repeat"
    )
    exporter.export_all(conn, incremental=False)
    repeated = [
        tuple(row)
        for row in conn.execute(
            "SELECT * FROM messages WHERE id!='historical-repeat' ORDER BY id"
        )
    ]
    assert repeated == after


def _renamed_histories() -> tuple[list[dict], list[dict]]:
    """Two entries under the old key; the same two plus two more under the new."""
    old = [
        _make_entry(user_prompt="First question", assistant_text="First answer"),
        _make_entry(user_prompt="Second question", assistant_text="Second answer"),
    ]
    new = old + [
        _make_entry(user_prompt="Third question", assistant_text="Third answer"),
        _make_entry(user_prompt="Fourth question", assistant_text="Fourth answer"),
    ]
    return old, new


def test_renamed_directory_exports_the_newest_key(kiro_db, migrated_db, monkeypatch):
    """A conversation continued after its directory was renamed is exported in
    full from the row with the greatest updated_at; project_path follows it."""
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    old, new = _renamed_histories()
    _insert_v2(
        kiro_db,
        "/old/name",
        _make_conversation("conv-renamed", old),
        updated_at=1766936938000,
    )
    _insert_v2(
        kiro_db,
        "/new/name",
        _make_conversation("conv-renamed", new),
        updated_at=1766936947000,
    )
    conn, _ = migrated_db
    stats = KiroCliExporter().export_all(conn)
    assert stats.added == 1
    session = conn.execute(
        "SELECT project_path, updated_at FROM sessions WHERE id='kiro_conv-renamed'"
    ).fetchone()
    assert session["project_path"] == "/new/name"
    assert session["updated_at"] == _epoch_ms_to_iso(1766936947000)
    roles = [
        row[0]
        for row in conn.execute(
            "SELECT role FROM messages WHERE session_id='kiro_conv-renamed'"
        )
    ]
    assert len(roles) == 8
    assert roles.count("user") == 4
    assert roles.count("assistant") == 4


def test_reexport_of_renamed_directory_keeps_prefix_ids_and_adds_only_the_tail(
    kiro_db, migrated_db, monkeypatch
):
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    old, new = _renamed_histories()
    _insert_v2(
        kiro_db,
        "/old/name",
        _make_conversation("conv-renamed", old),
        updated_at=1766936938000,
    )
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    assert exporter.export_all(conn).added == 1
    query = (
        "SELECT id, role, content, seq FROM messages "
        "WHERE session_id='kiro_conv-renamed' ORDER BY seq"
    )
    before = [tuple(row) for row in conn.execute(query)]
    assert len(before) == 4

    _insert_v2(
        kiro_db,
        "/new/name",
        _make_conversation("conv-renamed", new),
        updated_at=1766936947000,
    )
    stats = exporter.export_all(conn, incremental=True)
    assert stats.updated == 1
    after = [tuple(row) for row in conn.execute(query)]
    assert len(after) == 8
    assert after[:4] == before
    duplicates = conn.execute(
        "SELECT role, content, seq, count(*) FROM messages "
        "WHERE session_id='kiro_conv-renamed' GROUP BY 1,2,3 HAVING count(*)>1"
    ).fetchall()
    assert duplicates == []
    assert exporter.export_all(conn, incremental=True).skipped == 1


def test_reexport_drops_legacy_twin_rows_that_share_a_seq_with_positioned_rows(
    kiro_db, migrated_db, monkeypatch
):
    """A metadata-less row left by the legacy SQL sync that shares a seq with a
    positioned row (``kiro_source_position``) is dropped on re-export; the
    positioned row keeps its id and the new tail arrives without twins."""
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    old, new = _renamed_histories()
    _insert_v2(
        kiro_db,
        "/project",
        _make_conversation("conv-twins", old),
        updated_at=1766936938000,
    )
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    assert exporter.export_all(conn).added == 1
    query = (
        "SELECT id, role, content, seq FROM messages "
        "WHERE session_id='kiro_conv-twins' ORDER BY seq, id"
    )
    positioned = [tuple(row) for row in conn.execute(query)]
    assert len(positioned) == 4
    # Legacy copies: same role, content and seq, no metadata, their own ids.
    for message_id, role, content, seq in positioned:
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content,seq,metadata,timestamp) "
            "VALUES (?,?,?,?,?,NULL,?)",
            (
                f"legacy-{message_id}",
                "kiro_conv-twins",
                role,
                content,
                seq,
                "2026-03-07T13:49:37.105000+00:00",
            ),
        )
    conn.commit()
    assert len(conn.execute(query).fetchall()) == 8

    with sqlite3.connect(kiro_db) as source:
        source.execute("DELETE FROM conversations_v2")
    _insert_v2(
        kiro_db,
        "/project",
        _make_conversation("conv-twins", new),
        updated_at=1766936947000,
    )
    stats = exporter.export_all(conn, incremental=True)
    assert stats.updated == 1
    assert stats.errors == 0
    after = [tuple(row) for row in conn.execute(query)]
    assert after[:4] == positioned
    assert len(after) == 8
    counts = conn.execute(
        "SELECT count(*), count(DISTINCT seq) FROM messages "
        "WHERE session_id='kiro_conv-twins'"
    ).fetchone()
    assert tuple(counts) == (8, 8)
    assert (
        conn.execute(
            "SELECT count(*) FROM messages WHERE id LIKE 'legacy-%'"
        ).fetchone()[0]
        == 0
    )
    assert exporter.export_all(conn, incremental=True).skipped == 1


def _export_then_reexport_with_extra_rows(
    kiro_db, migrated_db, monkeypatch, rows, before_reexport=None
):
    """Export the short history, insert ``rows(positioned)`` (id, role, content,
    seq) without metadata, call ``before_reexport(conn)`` if given, then
    re-export the longer history. Returns (exporter, conn, stats, positioned
    rows before the re-export)."""
    monkeypatch.setattr("agent_session_tools.exporters.kiro.KIRO_DB", kiro_db)
    old, new = _renamed_histories()
    _insert_v2(
        kiro_db,
        "/project",
        _make_conversation("conv-extra", old),
        updated_at=1766936938000,
    )
    conn, _ = migrated_db
    exporter = KiroCliExporter()
    assert exporter.export_all(conn).added == 1
    positioned = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, role, content, seq FROM messages "
            "WHERE session_id='kiro_conv-extra' ORDER BY seq, id"
        )
    ]
    assert len(positioned) == 4
    for message_id, role, content, seq in rows(positioned):
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content,seq,metadata,timestamp) "
            "VALUES (?,?,?,?,?,NULL,?)",
            (
                message_id,
                "kiro_conv-extra",
                role,
                content,
                seq,
                "2026-03-07T13:49:37.105000+00:00",
            ),
        )
    conn.commit()
    if before_reexport is not None:
        before_reexport(conn)
    with sqlite3.connect(kiro_db) as source:
        source.execute("DELETE FROM conversations_v2")
    _insert_v2(
        kiro_db,
        "/project",
        _make_conversation("conv-extra", new),
        updated_at=1766936947000,
    )
    stats = exporter.export_all(conn, incremental=True)
    assert stats.updated == 1
    assert stats.errors == 0
    return exporter, conn, stats, positioned


def test_reexport_keeps_unstamped_prose_whose_seq_the_history_reuses(
    kiro_db, migrated_db, monkeypatch
):
    """An unstamped row from the pre-position exporter whose text kiro-cli
    compaction removed from the history is not a twin: it sits on a seq the
    export writes, but no positioned row carries its role and content, so it
    survives. The real twin on the next seq is dropped. A copy with a NULL seq
    (the shape the work Mac's legacy rows have) shares no seq and is untouched."""

    def rows(positioned):
        _, _, _, seq_1 = positioned[0]
        twin_id, role, content, seq_2 = positioned[1]
        _, null_role, null_content, _ = positioned[2]
        return [
            ("retained-prose", "user", "Question compacted out of the history", seq_1),
            ("legacy-" + twin_id, role, content, seq_2),
            ("null-seq-copy", null_role, null_content, None),
        ]

    _, conn, stats, positioned = _export_then_reexport_with_extra_rows(
        kiro_db, migrated_db, monkeypatch, rows
    )
    assert stats.kept_copies == 0
    retained = conn.execute(
        "SELECT role, content, seq, metadata FROM messages WHERE id='retained-prose'"
    ).fetchone()
    assert tuple(retained) == (
        "user",
        "Question compacted out of the history",
        positioned[0][3],
        None,
    )
    assert (
        conn.execute(
            "SELECT count(*) FROM messages WHERE id LIKE 'legacy-%'"
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT seq FROM messages WHERE id='null-seq-copy'").fetchone()[0]
        is None
    )
    after = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, role, content, seq FROM messages "
            "WHERE session_id='kiro_conv-extra' "
            "AND id NOT IN ('retained-prose', 'null-seq-copy') ORDER BY seq, id"
        )
    ]
    assert after[:4] == positioned
    assert len(after) == 8


def test_reexport_drops_legacy_twin_rows_whose_seq_is_shifted(
    kiro_db, migrated_db, monkeypatch
):
    """The legacy SQL sync numbered its copies differently, so a copy carries a
    positioned row's role and text at a lower seq that another positioned row
    holds. Such a copy is dropped. A shifted row whose text no positioned row
    holds survives, and a shifted copy that an evidence row cites is kept and
    counted."""
    cited: list[str] = []

    def rows(positioned):
        seqs = [seq for _, _, _, seq in positioned]
        _, role_2, content_2, _ = positioned[1]
        _, role_3, content_3, _ = positioned[2]
        _, role_4, content_4, _ = positioned[3]
        _, role_1, content_1, _ = positioned[0]
        cited.append("cited-shifted")
        return [
            # Positioned text from seq 2 and 3, one seq lower.
            ("legacy-shift-a", role_2, content_2, seqs[0]),
            ("legacy-shift-b", role_3, content_3, seqs[1]),
            # Text from seq 4 at seq 2: still a twin (any positioned seq).
            ("legacy-shift-c", role_4, content_4, seqs[1]),
            # Different text on a positioned seq: compaction-shifted prose.
            (
                "retained-prose",
                "user",
                "Question compacted out of the history",
                seqs[2],
            ),
            # Text from seq 1 at seq 4, cited by evidence: kept and counted.
            (cited[0], role_1, content_1, seqs[3]),
        ]

    def cite(conn):
        conn.execute(
            "INSERT INTO file_references(session_id,message_id,file_path,tool_name) "
            "VALUES (?,?,?,?)",
            ("kiro_conv-extra", cited[0], "/x.py", "Read"),
        )
        conn.commit()

    _, conn, stats, positioned = _export_then_reexport_with_extra_rows(
        kiro_db, migrated_db, monkeypatch, rows, cite
    )
    assert stats.kept_copies == 1
    assert (
        conn.execute(
            "SELECT count(*) FROM messages WHERE id LIKE 'legacy-%'"
        ).fetchone()[0]
        == 0
    )
    retained = conn.execute(
        "SELECT role, content, seq, metadata FROM messages WHERE id='retained-prose'"
    ).fetchone()
    assert tuple(retained) == (
        "user",
        "Question compacted out of the history",
        positioned[2][3],
        None,
    )
    kept = conn.execute(
        "SELECT role, content, seq FROM messages WHERE id=?", (cited[0],)
    ).fetchone()
    assert tuple(kept) == (positioned[0][1], positioned[0][2], positioned[3][3])
    after = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, role, content, seq FROM messages "
            "WHERE session_id='kiro_conv-extra' "
            "AND id NOT IN ('retained-prose', ?) ORDER BY seq, id",
            (cited[0],),
        )
    ]
    assert after[:4] == positioned
    assert len(after) == 8
    counts = conn.execute(
        "SELECT count(*), count(DISTINCT seq) FROM messages "
        "WHERE session_id='kiro_conv-extra'"
    ).fetchone()
    assert tuple(counts) == (10, 8)


def test_reexport_keeps_and_counts_a_twin_that_an_evidence_row_cites(
    kiro_db, migrated_db, monkeypatch
):
    """A twin that a ``message_id`` column still references is kept, and the
    export counts it so an operator can explain a residual row."""
    twin_ids: list[str] = []

    def rows(positioned):
        twin_id, role, content, seq = positioned[0]
        twin_ids.append("legacy-" + twin_id)
        return [(twin_ids[0], role, content, seq)]

    def cite(conn):
        conn.execute(
            "INSERT INTO file_references(session_id,message_id,file_path,tool_name) "
            "VALUES (?,?,?,?)",
            ("kiro_conv-extra", twin_ids[0], "/x.py", "Read"),
        )
        conn.commit()

    _, conn, stats, positioned = _export_then_reexport_with_extra_rows(
        kiro_db, migrated_db, monkeypatch, rows, cite
    )
    assert stats.kept_copies == 1
    twin = conn.execute(
        "SELECT role, content, seq FROM messages WHERE id=?", (twin_ids[0],)
    ).fetchone()
    assert tuple(twin) == positioned[0][1:]
    counts = conn.execute(
        "SELECT count(*), count(DISTINCT seq) FROM messages "
        "WHERE session_id='kiro_conv-extra'"
    ).fetchone()
    assert tuple(counts) == (9, 8)
