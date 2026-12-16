"""Tests for kiro-cli's workspace session store (``~/.kiro/sessions``).

kiro-cli 3.8.2 and 3.9.0 write each chat to
``~/.kiro/sessions/<workspace id>/sess_<uuid>/`` as a ``session.json`` plus a
``messages.jsonl``; neither of the stores ``test_exporter_kiro.py`` and
``test_exporter_kiro_store.py`` cover. The record shapes below are built in
code, so every test shows the exact lines it feeds the reader. Their key names
and nesting mirror a schema walk of real stores on four machines (key paths
and types only, never real prose); every text value is invented.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agent_session_tools.exporters.kiro import KiroCliExporter

WORKSPACE = "workspace-one"
SESSION = "sess_11111111-1111-4111-8111-111111111111"
SESSION_ID = f"kiro_{SESSION}"


def _session_json(**overrides: object) -> dict:
    data: dict = {
        "schemaVersion": "1.0.0",
        "dataModelVersion": 1,
        "id": SESSION,
        "title": "Fixture: normal chat",
        "agentMode": "vibe",
        "workspacePaths": ["/tmp/example-project"],
        "rootPaths": ["/tmp/example-project"],
        "createdAt": "2026-12-08T21:14:48.275Z",
        "lastModifiedAt": "2026-12-08T22:28:31.627Z",
        "modelId": "claude-fable-5.2",
        "status": "idle",
    }
    data.update(overrides)
    return data


def _line(record_id: str, timestamp: str, **payload: object) -> dict:
    return {"id": record_id, "timestamp": timestamp, "payload": payload}


def _learner(record_id: str, text: str, timestamp: str) -> dict:
    return _line(
        record_id,
        timestamp,
        type="user",
        content=text,
        documents=[],
        images=[],
        _meta={"kiro": {"userMessageTag": "prompt_" + record_id}},
    )


def _reasoning(record_id: str, turn: str, text: str, model: str, ts: str) -> dict:
    return _line(
        record_id,
        ts,
        type="assistant",
        content=text,
        operationType="Reasoning",
        executionId=turn,
        turnId=turn,
        responseMessageId="resp-" + record_id,
        reasoningSignature="sig",
        reasoningModelId=model,
        _meta={"kiro": {"agentMode": "vibe"}},
    )


def _say(record_id: str, turn: str, text: str, ts: str) -> dict:
    return _line(
        record_id,
        ts,
        type="assistant",
        content=text,
        operationType="Say",
        executionId=turn,
        turnId=turn,
        _meta={"kiro": {"agentMode": "vibe"}},
    )


def _tool_call(call_id: str, turn: str, name: str, ts: str) -> dict:
    return _line(
        call_id + "-call",
        ts,
        type="tool_call",
        toolCallId=call_id,
        toolName=name,
        args={"command": "echo synthetic"},
        status="pending",
        title="Run Command",
        executionId=turn,
        turnId=turn,
        responseMessageId="resp-" + call_id,
        _meta={"kiro": {"toolOrigin": "default"}},
    )


def _tool_result(call_id: str, turn: str, content: str, ts: str) -> dict:
    return _line(
        call_id + "-result",
        ts,
        type="tool_result",
        toolCallId=call_id,
        content=content,
        success=True,
        executionId=turn,
        turnId=turn,
        status="completed",
        title="Run Command",
        kind="execute",
        actionType="run_command",
        _meta={"kiro": {"toolOrigin": "default"}},
    )


def _normal_transcript() -> list[dict]:
    """One turn of every record kind the reader must tell apart."""
    turn = "turn-0001"
    return [
        _line(
            "start-0001",
            "2026-12-08T21:14:49.000Z",
            type="session_start",
            agentType="default-v2",
            content="SYSTEM PROMPT (synthetic, never exported)",
            steeringDocuments=[{"id": "doc", "content": "STEERING (synthetic)"}],
        ),
        _line(
            "turn-0001-turn-start",
            "2026-12-08T21:18:44.300Z",
            type="turn_start",
            executionId=turn,
            turnId=turn,
        ),
        _learner(
            "user-0001",
            "What does rsync --delete do? (synthetic)",
            "2026-12-08T21:18:44.405Z",
        ),
        _line(
            "meta-0001",
            "2026-12-08T21:18:45.000Z",
            type="session_metadata",
            key="creditSplit",
            value={"main": 0},
            executionId="",
        ),
        _reasoning(
            "turn-0001-r1-say",
            turn,
            "HIDDEN REASONING (synthetic, never exported)",
            "qdev::claude-fable-5.2",
            "2026-12-08T21:18:50.000Z",
        ),
        _tool_call(
            "toolu_fixture_0001", turn, "execute_bash", "2026-12-08T21:18:51.000Z"
        ),
        _line(
            "run_command_toolu_fixture_0001-pending",
            "2026-12-08T21:18:51.100Z",
            type="pending_interaction",
            interactionType="tool_approval",
            toolCallId="run_command_toolu_fixture_0001",
            question="APPROVAL PROMPT (synthetic)",
        ),
        _tool_result(
            "toolu_fixture_0001",
            turn,
            "TOOL OUTPUT (synthetic)",
            "2026-12-08T21:18:52.000Z",
        ),
        _say(
            "turn-0001-s1-say",
            turn,
            "It removes files the source no longer has. (synthetic)",
            "2026-12-08T21:19:00.000Z",
        ),
        _line(
            "notify-job-0001",
            "2026-12-08T21:20:00.000Z",
            type="user",
            source="steer",
            content="[JOB NOTIFICATION] (synthetic, written by Kiro)",
            _meta={"kiro": {"notification": {"kind": "job"}}},
        ),
        _line(
            "synthetic-0001",
            "2026-12-08T21:20:00.100Z",
            type="user",
            content="[JOB NOTIFICATION] (synthetic, re-injected by Kiro)",
            _meta={
                "kiro": {
                    "syntheticUserMessageReason": "steering-injection",
                    "steeringConsumedIds": ["notify-job-0001"],
                }
            },
        ),
        _line(
            "steering_boundary_0001",
            "2026-12-08T21:20:00.200Z",
            type="user",
            source="steer",
            content="",
            _meta={"kiro": {"steeringClearedIds": ["notify-job-0001"]}},
        ),
        _line(
            "steer-0001",
            "2026-12-08T21:20:30.000Z",
            type="user",
            source="steer",
            content="Also keep the backups, please. (synthetic, typed mid-turn)",
            _meta={},
        ),
        _line(
            "turn-0001-turn-end",
            "2026-12-08T21:21:00.000Z",
            type="turn_end",
            stopReason="end_turn",
            executionId=turn,
            turnId=turn,
        ),
    ]


def _write_session(
    root: Path,
    transcript: list[dict] | None,
    *,
    workspace: str = WORKSPACE,
    session: str = SESSION,
    raw_lines: list[bytes] | None = None,
    **meta: object,
) -> Path:
    """Write one ``<root>/<workspace>/<session>/`` session; returns its dir.

    ``transcript=None`` writes no ``messages.jsonl``. ``raw_lines`` are
    appended byte-for-byte after the records, for unreadable-line cases.
    """
    sdir = root / workspace / session
    sdir.mkdir(parents=True)
    (sdir / "session.json").write_text(json.dumps(_session_json(id=session, **meta)))
    if transcript is not None:
        body = b"".join(json.dumps(r).encode() + b"\n" for r in transcript)
        body += b"".join(raw_lines or [])
        (sdir / "messages.jsonl").write_bytes(body)
    return sdir


def _exporter(root: Path) -> KiroCliExporter:
    return KiroCliExporter(sessions_dir=root / "cli", sessions_root=root)


def _messages(conn: sqlite3.Connection, session_id: str = SESSION_ID) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT role, content, model, timestamp FROM messages "
            "WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
    ]


def _metadata(conn: sqlite3.Connection, session_id: str = SESSION_ID) -> dict:
    row = conn.execute(
        "SELECT metadata FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return json.loads(row[0])


def _evidence(conn: sqlite3.Connection, session_id: str = SESSION_ID) -> list:
    return conn.execute(
        "SELECT native_kind, origin, call_id, target, body, harness, parser_version "
        "FROM context_evidence WHERE session_id = ? ORDER BY rowid",
        (session_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# What becomes a message
# ---------------------------------------------------------------------------


def test_normal_session_exports_the_learner_and_the_visible_reply(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())

    stats = _exporter(tmp_path).export_all(conn)

    assert (stats.added, stats.updated, stats.skipped, stats.empty, stats.errors) == (
        1,
        0,
        0,
        0,
        0,
    )
    assert _messages(conn) == [
        (
            "user",
            "What does rsync --delete do? (synthetic)",
            None,
            "2026-12-08T21:18:44.405Z",
        ),
        (
            "assistant",
            "It removes files the source no longer has. (synthetic)",
            "claude-fable-5.2",
            "2026-12-08T21:19:00.000Z",
        ),
        (
            "user",
            "Also keep the backups, please. (synthetic, typed mid-turn)",
            None,
            "2026-12-08T21:20:30.000Z",
        ),
    ]


@pytest.mark.parametrize(
    "never_exported",
    [
        "HIDDEN REASONING",
        "SYSTEM PROMPT",
        "STEERING",
        "APPROVAL PROMPT",
        "written by Kiro",
        "re-injected by Kiro",
    ],
)
def test_hidden_and_kiro_written_text_is_never_stored(
    tmp_path, migrated_db, never_exported
):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    _exporter(tmp_path).export_all(conn)

    stored = [row[1] for row in _messages(conn)]
    stored += [row["body"] for row in _evidence(conn)]
    assert not any(never_exported in text for text in stored)


def test_a_reply_takes_its_own_turns_model_not_the_sessions(tmp_path, migrated_db):
    conn, _ = migrated_db
    transcript = [
        _learner("user-0001", "first question (synthetic)", "2026-12-08T10:00:00.000Z"),
        _reasoning(
            "r1",
            "turn-1",
            "thinking",
            "qdev::claude-opus-5.5",
            "2026-12-08T10:00:01.000Z",
        ),
        _say("s1", "turn-1", "first answer (synthetic)", "2026-12-08T10:00:02.000Z"),
        _learner(
            "user-0002", "second question (synthetic)", "2026-12-08T10:01:00.000Z"
        ),
        _reasoning(
            "r2",
            "turn-2",
            "thinking",
            "qdev::claude-fable-5.2",
            "2026-12-08T10:01:01.000Z",
        ),
        _say("s2", "turn-2", "second answer (synthetic)", "2026-12-08T10:01:02.000Z"),
        _say(
            "s3",
            "turn-3",
            "a reply with no reasoning record (synthetic)",
            "2026-12-08T10:02:00.000Z",
        ),
    ]
    _write_session(tmp_path, transcript, modelId="claude-fable-5.2")

    _exporter(tmp_path).export_all(conn)

    models = [(role, model) for role, _, model, _ in _messages(conn)]
    assert models == [
        ("user", None),
        ("assistant", "claude-opus-5.5"),
        ("user", None),
        ("assistant", "claude-fable-5.2"),
        ("assistant", None),
    ]


def test_session_row_carries_workspace_title_times_and_parent(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(
        tmp_path,
        _normal_transcript(),
        title="Subagent · general-task-execution",
        parentSessionId="sess_parent",
        createdReason="subagent",
    )

    _exporter(tmp_path).export_all(conn)

    row = conn.execute(
        "SELECT source, project_path, created_at, updated_at FROM sessions WHERE id = ?",
        (SESSION_ID,),
    ).fetchone()
    assert tuple(row) == (
        "kiro_cli",
        "/tmp/example-project",
        "2026-12-08T21:14:48.275Z",
        "2026-12-08T22:28:31.627Z",
    )
    metadata = _metadata(conn)
    assert metadata["kiro_session"] is True
    assert metadata["kiro_session_title"] == "Subagent · general-task-execution"
    assert metadata["kiro_session_agent_mode"] == "vibe"
    assert metadata["kiro_session_parent_id"] == "sess_parent"
    assert metadata["kiro_session_created_reason"] == "subagent"


# ---------------------------------------------------------------------------
# What is skipped, empty or an error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "meta",
    [
        pytest.param({"agentMode": "kirocrew"}, id="kirocrew-agent-mode"),
        pytest.param({"agentMode": "kirocrew-lite"}, id="kirocrew-lite-agent-mode"),
        pytest.param(
            {
                "agentMode": "Default",
                "workspacePaths": ["<home>/.kiro/crew/workspace/x"],
            },
            id="workspace-under-kiro-crew",
        ),
        pytest.param(
            {
                "agentMode": "Default",
                "workspacePaths": ["/elsewhere/kirocrew-workspace/cron_2735483c"],
            },
            id="default-mode-in-a-kirocrew-workspace",
        ),
    ],
)
def test_kirocrew_sessions_are_skipped(tmp_path, migrated_db, monkeypatch, meta):
    conn, _ = migrated_db
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if "workspacePaths" in meta:
        meta = {
            **meta,
            "workspacePaths": [
                meta["workspacePaths"][0].replace("<home>", str(tmp_path / "home"))
            ],
        }
    _write_session(tmp_path / "store", _normal_transcript(), **meta)

    stats = _exporter(tmp_path / "store").export_all(conn)

    assert (stats.added, stats.skipped) == (0, 1)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("transcript", "raw_lines"),
    [
        pytest.param(None, None, id="no-messages-jsonl"),
        pytest.param([], None, id="zero-byte-messages-jsonl"),
        pytest.param(
            [
                _line(
                    "meta-1",
                    "2026-12-08T10:00:00.000Z",
                    type="session_metadata",
                    key="contextUsage",
                    value={},
                )
            ],
            None,
            id="markers-only",
        ),
    ],
)
def test_a_session_with_no_conversation_is_empty(
    tmp_path, migrated_db, transcript, raw_lines
):
    conn, _ = migrated_db
    _write_session(tmp_path, transcript, raw_lines=raw_lines)

    stats = _exporter(tmp_path).export_all(conn)

    assert (stats.added, stats.empty, stats.errors) == (0, 1, 0)


def test_an_unreadable_session_json_is_an_error_for_that_session_only(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    broken = _write_session(tmp_path, _normal_transcript(), session="sess_broken")
    (broken / "session.json").write_text('{"id": "sess_broken", "title": "trunc')
    _write_session(tmp_path, _normal_transcript())

    stats = _exporter(tmp_path).export_all(conn)

    assert (stats.added, stats.errors) == (1, 1)
    assert _messages(conn)


def test_unreadable_lines_are_skipped_and_counted_not_fatal(tmp_path, migrated_db):
    """Real stores hold NUL-filled lines mid-transcript and truncated lines;
    failing the whole session would lose it for good."""
    conn, _ = migrated_db
    records = _normal_transcript()
    sdir = _write_session(tmp_path, records[:3])
    with (sdir / "messages.jsonl").open("ab") as handle:
        handle.write(b"\x00" * 216 + b"\n")
        handle.write(b'{"id":"aa3b3877-1bec-422c-b0\n')
        handle.write(b'"a JSON string, not an object"\n')
        for record in records[3:]:
            handle.write(json.dumps(record).encode() + b"\n")
        handle.write(b'{"id": "half-written-last-line", "payl')

    stats = _exporter(tmp_path).export_all(conn)

    assert (stats.added, stats.errors) == (1, 0)
    assert [role for role, *_ in _messages(conn)] == ["user", "assistant", "user"]
    assert _metadata(conn)["kiro_session_unreadable_lines"] == 4


def test_unknown_record_and_operation_types_are_counted(tmp_path, migrated_db):
    conn, _ = migrated_db
    transcript = _normal_transcript() + [
        _line(
            "future-1", "2026-12-08T22:00:00.000Z", type="future_record", content="x"
        ),
        _line(
            "future-2",
            "2026-12-08T22:00:01.000Z",
            type="assistant",
            content="FUTURE OPERATION TEXT",
            operationType="Plan",
            turnId="turn-9",
        ),
    ]
    _write_session(tmp_path, transcript)

    stats = _exporter(tmp_path).export_all(conn)

    assert stats.added == 1
    metadata = _metadata(conn)
    assert metadata["kiro_session_unknown_record_types"] == {"future_record": 1}
    assert metadata["kiro_session_unknown_operation_types"] == {"Plan": 1}
    assert not any("FUTURE OPERATION TEXT" in m[1] for m in _messages(conn))


def test_a_project_merely_named_like_kirocrew_is_still_exported(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(
        tmp_path, _normal_transcript(), workspacePaths=["/tmp/kirocrew-workspace-notes"]
    )

    assert _exporter(tmp_path).export_all(conn).added == 1


def test_the_directory_store_under_the_same_root_is_not_read_as_a_workspace(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript(), workspace="cli")

    stats = _exporter(tmp_path).export_all(conn)

    assert (stats.added, stats.empty, stats.errors, stats.skipped) == (0, 0, 0, 0)


# ---------------------------------------------------------------------------
# Native evidence
# ---------------------------------------------------------------------------


def test_native_evidence_pairs_a_tool_result_with_its_tool_name(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    _exporter(tmp_path).export_all(conn)

    rows = _evidence(conn)
    assert rows
    assert {r["harness"] for r in rows} == {"kiro_cli"}
    assert {r["parser_version"] for r in rows} == {"kiro-native-v1"}
    call = next(r for r in rows if r["native_kind"] == "tool_call")
    result = next(r for r in rows if r["native_kind"] == "tool_result")
    assert (call["call_id"], call["origin"]) == ("toolu_fixture_0001", "unknown")
    assert (result["call_id"], result["origin"], result["target"]) == (
        "toolu_fixture_0001",
        "tool_result",
        "execute_bash",
    )
    assert result["body"] == "TOOL OUTPUT (synthetic)"
    kinds = sorted(
        r["native_kind"] for r in rows if r["origin"] == "conversation_message"
    )
    assert kinds == ["message:assistant", "message:user", "message:user"]


# ---------------------------------------------------------------------------
# Incremental behaviour
# ---------------------------------------------------------------------------


def test_second_run_is_skipped_without_reading_either_file(
    tmp_path, migrated_db, monkeypatch
):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    exporter = _exporter(tmp_path)
    assert exporter.export_all(conn).added == 1

    real_read_text, real_read_bytes = Path.read_text, Path.read_bytes

    def guard(real):
        def read(self, *args, **kwargs):
            if tmp_path in self.parents:
                raise AssertionError(f"re-read {self} on an unchanged second run")
            return real(self, *args, **kwargs)

        return read

    monkeypatch.setattr(Path, "read_text", guard(real_read_text))
    monkeypatch.setattr(Path, "read_bytes", guard(real_read_bytes))
    stats = exporter.export_all(conn)

    assert (stats.skipped, stats.added, stats.updated) == (1, 0, 0)


def test_an_appended_turn_updates_the_session_and_keeps_its_prefix(
    tmp_path, migrated_db
):
    conn, _ = migrated_db
    sdir = _write_session(tmp_path, _normal_transcript())
    exporter = _exporter(tmp_path)
    assert exporter.export_all(conn).added == 1
    first_ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY seq", (SESSION_ID,)
        )
    ]

    with (sdir / "messages.jsonl").open("a") as handle:
        for record in (
            _learner(
                "user-0002",
                "And without --delete? (synthetic)",
                "2026-12-08T22:00:00.000Z",
            ),
            _say(
                "s2",
                "turn-0002",
                "Then they stay. (synthetic)",
                "2026-12-08T22:00:05.000Z",
            ),
        ):
            handle.write(json.dumps(record) + "\n")

    stats = exporter.export_all(conn)

    assert stats.updated == 1
    ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY seq", (SESSION_ID,)
        )
    ]
    assert ids[: len(first_ids)] == first_ids
    assert [m[1] for m in _messages(conn)][-2:] == [
        "And without --delete? (synthetic)",
        "Then they stay. (synthetic)",
    ]
    assert exporter.export_all(conn).skipped == 1


def test_the_store_is_left_byte_identical(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    files = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files}

    _exporter(tmp_path).export_all(conn)

    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files} == before


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


def test_default_sessions_root_is_the_isolated_one():
    """``_isolated_kiro_exporter_paths`` (conftest) must apply before this
    constructor reads the module default, so no test reads real chats."""
    import agent_session_tools.exporters.kiro as kiro_mod

    exporter = KiroCliExporter()
    assert exporter.sessions_root == kiro_mod.KIRO_SESSIONS_ROOT
    assert not exporter.sessions_root.exists()


def test_is_available_with_only_the_workspace_store(tmp_path):
    assert _exporter(tmp_path / "absent").is_available() is False
    _write_session(tmp_path / "store", _normal_transcript())
    assert _exporter(tmp_path / "store").is_available() is True


# ---------------------------------------------------------------------------
# One named session (the stop hook's path)
# ---------------------------------------------------------------------------

OTHER = "sess_22222222-2222-4222-8222-222222222222"


def test_a_named_session_is_exported_and_no_other(tmp_path, migrated_db, monkeypatch):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    other = _write_session(
        tmp_path, _normal_transcript(), workspace="w2", session=OTHER
    )
    real_read_text, real_read_bytes = Path.read_text, Path.read_bytes

    def guard(real):
        def read(self, *args, **kwargs):
            if other in self.parents or self.parent == other:
                raise AssertionError(f"read {self}, which was not named")
            return real(self, *args, **kwargs)

        return read

    monkeypatch.setattr(Path, "read_text", guard(real_read_text))
    monkeypatch.setattr(Path, "read_bytes", guard(real_read_bytes))

    stats = _exporter(tmp_path).export_sessions(conn, [SESSION])

    assert (stats.added, stats.empty, stats.errors) == (1, 0, 0)
    assert [r[0] for r in conn.execute("SELECT id FROM sessions")] == [SESSION_ID]
    assert len(_messages(conn)) == 3


def test_a_named_session_is_exported_as_the_full_scan_would(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())
    exporter = _exporter(tmp_path)
    exporter.export_sessions(conn, [SESSION])
    targeted = _messages(conn)

    stats = exporter.export_all(conn)

    assert (stats.skipped, stats.added, stats.updated) == (1, 0, 0)
    assert _messages(conn) == targeted


@pytest.mark.parametrize(
    "bad",
    ["../../etc", "sess_x", "kiro_" + SESSION, SESSION + "/..", "", SESSION.upper()],
)
def test_anything_but_a_session_id_is_refused(tmp_path, migrated_db, bad):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())

    with pytest.raises(ValueError, match="Not a Kiro session id"):
        _exporter(tmp_path).export_sessions(conn, [SESSION, bad])

    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_a_session_not_in_the_store_is_empty(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript())

    stats = _exporter(tmp_path).export_sessions(conn, [OTHER, SESSION])

    assert (stats.added, stats.empty, stats.errors) == (1, 1, 0)


def test_a_named_kirocrew_session_is_still_skipped(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript(), agentMode="kirocrew")

    stats = _exporter(tmp_path).export_sessions(conn, [SESSION])

    assert (stats.added, stats.skipped) == (0, 1)


def test_a_session_folder_in_the_directory_store_is_never_named(tmp_path, migrated_db):
    conn, _ = migrated_db
    _write_session(tmp_path, _normal_transcript(), workspace="cli")

    stats = _exporter(tmp_path).export_sessions(conn, [SESSION])

    assert (stats.added, stats.empty) == (0, 1)


# ---------------------------------------------------------------------------
# The full scan remembers KiroCrew skips
# ---------------------------------------------------------------------------


def _crew_session(root: Path, number: int) -> Path:
    return _write_session(
        root,
        _normal_transcript(),
        session=f"sess_{number:08d}-0000-4000-8000-000000000000",
        agentMode="kirocrew",
    )


def _count_reads(monkeypatch, under: Path) -> list[Path]:
    seen: list[Path] = []
    real = Path.read_text

    def read(self, *args, **kwargs):
        if under in self.parents:
            seen.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    return seen


def test_a_kirocrew_session_is_not_reopened_on_the_next_scan(
    tmp_path, migrated_db, monkeypatch
):
    conn, _ = migrated_db
    store = tmp_path / "store"
    crew = [_crew_session(store, n) for n in range(3)]
    exporter = _exporter(store)
    assert exporter.export_all(conn).skipped == 3

    reads = _count_reads(monkeypatch, store)
    stats = exporter.export_all(conn)

    assert stats.skipped == 3
    assert reads == []
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    assert len(crew) == 3


def test_a_changed_kirocrew_session_is_decided_again(
    tmp_path, migrated_db, monkeypatch
):
    conn, _ = migrated_db
    store = tmp_path / "store"
    sdir = _crew_session(store, 1)
    exporter = _exporter(store)
    exporter.export_all(conn)

    meta = json.loads((sdir / "session.json").read_text())
    meta.update(agentMode="vibe", title="Now an ordinary chat, renamed")
    (sdir / "session.json").write_text(json.dumps(meta))
    stats = exporter.export_all(conn)

    assert (stats.added, stats.skipped) == (1, 0)


def test_full_ignores_the_memory(tmp_path, migrated_db, monkeypatch):
    conn, _ = migrated_db
    store = tmp_path / "store"
    _crew_session(store, 1)
    exporter = _exporter(store)
    exporter.export_all(conn)

    reads = _count_reads(monkeypatch, store)
    exporter.export_all(conn, incremental=False)

    assert [p.name for p in reads] == ["session.json"]


@pytest.mark.parametrize(
    "content", ["{not json", '{"version": "an older rule", "skipped": {}}', "[]"]
)
def test_an_unusable_memory_file_costs_only_a_slower_run(
    tmp_path, migrated_db, monkeypatch, content
):
    conn, db_path = migrated_db
    store = tmp_path / "store"
    _crew_session(store, 1)
    Path(str(db_path) + ".kiro-crew-skips.json").write_text(content)

    stats = _exporter(store).export_all(conn)

    assert (stats.skipped, stats.errors) == (1, 0)
    saved = json.loads(Path(str(db_path) + ".kiro-crew-skips.json").read_text())
    assert saved["version"] == "kiro-crew-skip-v1"
    assert len(saved["skipped"]) == 1


def test_a_deleted_session_drops_out_of_the_memory(tmp_path, migrated_db):
    conn, db_path = migrated_db
    store = tmp_path / "store"
    gone = _crew_session(store, 1)
    _crew_session(store, 2)
    exporter = _exporter(store)
    exporter.export_all(conn)

    for child in gone.iterdir():
        child.unlink()
    gone.rmdir()
    exporter.export_all(conn)

    saved = json.loads(Path(str(db_path) + ".kiro-crew-skips.json").read_text())
    assert list(saved["skipped"]) == [
        str(
            store
            / WORKSPACE
            / f"sess_{2:08d}-0000-4000-8000-000000000000"
            / "session.json"
        )
    ]


def test_a_targeted_export_leaves_the_memory_alone(tmp_path, migrated_db):
    conn, db_path = migrated_db
    _write_session(tmp_path, _normal_transcript(), agentMode="kirocrew")

    _exporter(tmp_path).export_sessions(conn, [SESSION])

    assert not Path(str(db_path) + ".kiro-crew-skips.json").exists()
