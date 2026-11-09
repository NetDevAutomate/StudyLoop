"""KiroCrew transcript exporter: ``~/.kiro/crew/sessions/*.jsonl`` into the sessions DB."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_session_tools.exporters import EXPORTERS
from agent_session_tools.exporters.kirocrew import (
    KiroCrewExporter,
    default_sessions_dir,
)

METADATA = {
    "_type": "metadata",
    "created_at": "2026-10-24T09:24:03.711629+01:00",
    "updated_at": "2026-10-24T14:25:39.083293+00:00",
    "title": "Modular video source processing",
    "agent": "Default",
    "model": "claude-fable-5.1",
    "project": "/Users/learner/code/audio_to_plaud",
    "origin": "user",
}


def _row(
    role: str, content: str, ts: str, mid: str | None = None, **meta: object
) -> dict:
    record = {
        "role": role,
        "content": content,
        "ts": ts,
        "source_thread": "dashboard",
        "source_user": "dashboard",
        "meta": dict(meta),
    }
    if mid:
        record["meta"]["mid"] = mid
    return record


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _rows(conn, session_id: str) -> list:
    return conn.execute(
        "SELECT id, role, content, model, timestamp, seq, metadata FROM messages "
        "WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()


@pytest.fixture
def sessions_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "crew" / "sessions"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def transcript(sessions_dir: Path) -> Path:
    path = sessions_dir / "dashboard_chat-25-1792830243.jsonl"
    _write_jsonl(
        path,
        [
            METADATA,
            _row(
                "user",
                "Please investigate the video source",
                "2026-10-24T08:32:00+00:00",
                "m-u1",
                human=True,
                sendId="s1",
            ),
            _row(
                "assistant",
                "I'll start by checking the project directory.",
                "2026-10-24T08:32:08+00:00",
                "m-a1",
            ),
            _row(
                "tool",
                "🔧 Reading listing audio_to_plaud",
                "2026-10-24T08:32:08.07+00:00",
                "m-t1",
                tool_name="read",
                output="...",
            ),
            _row(
                "assistant", "Here is what exists.", "2026-10-24T08:32:20+00:00", "m-a2"
            ),
        ],
    )
    (sessions_dir / "dashboard_chat-25-1792830243.jsonl.lock").write_text("")
    return path


class TestLocation:
    def test_default_dir_is_the_kiro_crew_data_home(self, monkeypatch) -> None:
        monkeypatch.delenv("KIROCREW_HOME", raising=False)
        assert default_sessions_dir() == Path.home() / ".kiro" / "crew" / "sessions"

    def test_kirocrew_home_override_is_honoured(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "elsewhere"))
        assert KiroCrewExporter().sessions_dir == tmp_path / "elsewhere" / "sessions"

    def test_blank_override_falls_back_to_default(self, monkeypatch) -> None:
        monkeypatch.setenv("KIROCREW_HOME", "  ")
        assert default_sessions_dir() == Path.home() / ".kiro" / "crew" / "sessions"

    def test_is_available_requires_the_directory(self, tmp_path: Path) -> None:
        assert not KiroCrewExporter(tmp_path / "missing").is_available()
        assert KiroCrewExporter(tmp_path).is_available()

    def test_unavailable_dir_exports_nothing(self, tmp_path: Path, migrated_db) -> None:
        conn, _ = migrated_db
        stats = KiroCrewExporter(tmp_path / "missing").export_all(conn)
        assert (stats.added, stats.errors, stats.empty) == (0, 0, 0)


class TestHappyPath:
    def test_registered_as_an_export_only_source(self) -> None:
        assert isinstance(EXPORTERS["kirocrew"], KiroCrewExporter)
        assert EXPORTERS["kirocrew"].source_name == "kirocrew"

    def test_imports_user_and_assistant_rows_only(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (
            stats.added,
            stats.updated,
            stats.skipped,
            stats.empty,
            stats.errors,
        ) == (1, 0, 0, 0, 0)

        session = conn.execute(
            "SELECT id, source, project_path, created_at, updated_at, import_fingerprint, metadata "
            "FROM sessions"
        ).fetchone()
        assert session["id"] == "kirocrew_dashboard_chat-25-1792830243"
        assert session["source"] == "kirocrew"
        assert session["project_path"] == "/Users/learner/code/audio_to_plaud"
        assert session["created_at"] == METADATA["created_at"]
        assert session["updated_at"] == METADATA["updated_at"]
        assert session["import_fingerprint"].startswith("kirocrew-v1:")
        metadata = json.loads(session["metadata"])
        assert metadata["title"] == METADATA["title"]
        assert metadata["tool_rows"] == 1
        assert metadata["archive_segments"] == 0
        assert metadata["transcript"] == str(transcript)

        rows = _rows(conn, session["id"])
        assert [(r["role"], r["content"]) for r in rows] == [
            ("user", "Please investigate the video source"),
            ("assistant", "I'll start by checking the project directory."),
            ("assistant", "Here is what exists."),
        ]
        assert [r["seq"] for r in rows] == [1, 2, 3]
        # Durable KiroCrew row ids are kept, namespaced by session.
        assert [r["id"] for r in rows] == [
            f"{session['id']}:m-u1",
            f"{session['id']}:m-a1",
            f"{session['id']}:m-a2",
        ]
        assert rows[0]["timestamp"] == "2026-10-24T08:32:00+00:00"
        # The session's model applies to assistant rows only.
        assert [r["model"] for r in rows] == [
            None,
            "claude-fable-5.1",
            "claude-fable-5.1",
        ]
        assert json.loads(rows[0]["metadata"]) == {"line": 2, "human": True}
        assert json.loads(rows[1]["metadata"]) == {"line": 3}

    def test_lock_sidecars_and_hidden_dirs_are_not_transcripts(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        (sessions_dir / ".index").mkdir()
        (sessions_dir / ".index" / "session_index.db").write_text("not jsonl")
        (sessions_dir / ".hidden.jsonl").write_text("{not json\n")
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (stats.added, stats.errors) == (1, 0)
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1

    def test_rows_without_a_mid_get_stable_ids(self, sessions_dir, migrated_db) -> None:
        conn, _ = migrated_db
        path = sessions_dir / "dashboard_chat-1-1.jsonl"
        _write_jsonl(
            path, [METADATA, _row("user", "hello", "2026-10-24T08:32:00+00:00")]
        )
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        first = [r["id"] for r in _rows(conn, "kirocrew_dashboard_chat-1-1")]
        exporter.export_all(conn, incremental=False)
        assert [r["id"] for r in _rows(conn, "kirocrew_dashboard_chat-1-1")] == first
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 1

    def test_redelivered_row_with_the_same_mid_is_stored_once(
        self, sessions_dir, migrated_db
    ) -> None:
        conn, _ = migrated_db
        path = sessions_dir / "dashboard_chat-2-1.jsonl"
        row = _row("assistant", "answer", "2026-10-24T08:32:08+00:00", "m-dup")
        _write_jsonl(path, [METADATA, row, row])
        KiroCrewExporter(sessions_dir).export_all(conn)
        assert len(_rows(conn, "kirocrew_dashboard_chat-2-1")) == 1

    def test_updated_at_falls_back_to_the_last_row_timestamp(
        self, sessions_dir, migrated_db
    ) -> None:
        conn, _ = migrated_db
        metadata = {k: v for k, v in METADATA.items() if k != "updated_at"}
        _write_jsonl(
            sessions_dir / "dashboard_chat-3-1.jsonl",
            [
                metadata,
                _row("user", "q", "2026-10-24T08:32:00+00:00"),
                _row("tool", "x", "2026-10-24T09:00:00+00:00"),
            ],
        )
        KiroCrewExporter(sessions_dir).export_all(conn)
        assert (
            conn.execute("SELECT updated_at FROM sessions").fetchone()[0]
            == "2026-10-24T09:00:00+00:00"
        )


class TestArchiveSegments:
    def test_compacted_segments_are_merged_before_the_live_rows(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        stem = transcript.stem
        _write_jsonl(
            sessions_dir / "archive" / f"{stem}__20260910-154854.jsonl",
            [
                {
                    "_type": "archive",
                    "reason": "compact",
                    "archived_at": "2026-09-10T15:48:54",
                    "count": 2,
                },
                _row("user", "first question", "2026-09-10T10:00:00+00:00", "m-old-u"),
                _row(
                    "assistant", "first answer", "2026-09-10T10:00:05+00:00", "m-old-a"
                ),
            ],
        )
        _write_jsonl(
            sessions_dir / "archive" / f"{stem}__20260920-160058.jsonl",
            [
                {
                    "_type": "archive",
                    "reason": "compact",
                    "archived_at": "2026-09-20T16:00:58",
                    "count": 1,
                },
                _row("user", "second question", "2026-09-20T15:00:00+00:00", "m-mid-u"),
            ],
        )
        # A segment of another stem must not be merged into this session.
        _write_jsonl(
            sessions_dir / "archive" / "dashboard_chat-9-9__20260901-000000.jsonl",
            [
                {"_type": "archive"},
                _row("user", "someone else's turn", "2026-09-01T00:00:00+00:00", "m-x"),
            ],
        )
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (stats.added, stats.errors) == (1, 0)

        rows = _rows(conn, f"kirocrew_{stem}")
        assert [r["content"] for r in rows] == [
            "first question",
            "first answer",
            "second question",
            "Please investigate the video source",
            "I'll start by checking the project directory.",
            "Here is what exists.",
        ]
        assert json.loads(rows[0]["metadata"]) == {
            "line": 2,
            "segment": f"{stem}__20260910-154854.jsonl",
        }
        assert (
            json.loads(conn.execute("SELECT metadata FROM sessions").fetchone()[0])[
                "archive_segments"
            ]
            == 2
        )

    def test_a_new_segment_changes_the_fingerprint(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        _write_jsonl(
            sessions_dir / "archive" / f"{transcript.stem}__20260910-154854.jsonl",
            [
                {"_type": "archive"},
                _row("user", "older", "2026-09-10T10:00:00+00:00", "m-o"),
            ],
        )
        stats = exporter.export_all(conn)
        assert (stats.updated, stats.skipped) == (1, 0)
        assert [r["content"] for r in _rows(conn, f"kirocrew_{transcript.stem}")][
            0
        ] == "older"


class TestEmptyAndErrors:
    def test_metadata_only_cron_stub_is_empty_and_not_stored(
        self, sessions_dir, migrated_db
    ) -> None:
        conn, _ = migrated_db
        _write_jsonl(
            sessions_dir / "cron_03181d5f_00079ecc.jsonl",
            [
                {
                    "_type": "metadata",
                    "created_at": "2026-10-30T16:25:37+00:00",
                    "last_consolidated": 0,
                }
            ],
        )
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (stats.empty, stats.added, stats.errors) == (1, 0, 0)
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0

    def test_tool_only_transcript_is_empty(self, sessions_dir, migrated_db) -> None:
        conn, _ = migrated_db
        _write_jsonl(
            sessions_dir / "dashboard_chat-4-1.jsonl",
            [
                METADATA,
                _row("tool", "🔧 ran a tool", "2026-10-24T08:32:08+00:00", "m-t"),
            ],
        )
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (stats.empty, stats.added) == (1, 0)

    def test_malformed_line_counts_as_an_error_and_keeps_the_last_good_import(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write('{"role": "assistant", "content": "half-writ')
        os.utime(transcript, (time.time() + 5, time.time() + 5))
        stats = exporter.export_all(conn)
        assert (stats.errors, stats.updated) == (1, 0)
        assert len(_rows(conn, f"kirocrew_{transcript.stem}")) == 3

    def test_one_bad_transcript_does_not_stop_the_others(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        (sessions_dir / "dashboard_chat-0-0.jsonl").write_text(
            "{not json}\n", encoding="utf-8"
        )
        stats = KiroCrewExporter(sessions_dir).export_all(conn)
        assert (stats.added, stats.errors) == (1, 1)

    def test_non_message_roles_and_blank_content_are_skipped(
        self, sessions_dir, migrated_db
    ) -> None:
        conn, _ = migrated_db
        _write_jsonl(
            sessions_dir / "dashboard_chat-5-1.jsonl",
            [
                METADATA,
                _row("system", "hidden", "2026-10-24T08:00:00+00:00", "m-s"),
                _row("user", "   ", "2026-10-24T08:00:01+00:00", "m-blank"),
                {
                    "role": "user",
                    "content": ["not", "a", "string"],
                    "ts": "2026-10-24T08:00:02+00:00",
                },
                _row("user", "real", "2026-10-24T08:00:03+00:00", "m-real"),
            ],
        )
        KiroCrewExporter(sessions_dir).export_all(conn)
        assert [r["content"] for r in _rows(conn, "kirocrew_dashboard_chat-5-1")] == [
            "real"
        ]


class TestIncremental:
    def test_unchanged_transcript_is_skipped(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        stats = exporter.export_all(conn)
        assert (stats.skipped, stats.added, stats.updated) == (1, 0, 0)

    def test_changed_transcript_is_updated(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    _row("user", "follow-up", "2026-10-24T09:00:00+00:00", "m-u2")
                )
                + "\n"
            )
        os.utime(transcript, (time.time() + 5, time.time() + 5))
        stats = exporter.export_all(conn)
        assert (stats.updated, stats.added, stats.skipped) == (1, 0, 0)
        rows = _rows(conn, f"kirocrew_{transcript.stem}")
        assert rows[-1]["content"] == "follow-up"
        assert rows[-1]["seq"] == 4

    def test_full_export_re_imports_without_duplicating(
        self, sessions_dir, transcript, migrated_db
    ) -> None:
        conn, _ = migrated_db
        exporter = KiroCrewExporter(sessions_dir)
        exporter.export_all(conn)
        stats = exporter.export_all(conn, incremental=False)
        assert (stats.updated, stats.skipped) == (1, 0)
        assert len(_rows(conn, f"kirocrew_{transcript.stem}")) == 3
