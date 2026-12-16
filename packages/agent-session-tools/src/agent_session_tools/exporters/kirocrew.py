"""KiroCrew session exporter.

KiroCrew (the ``kirocrew`` personal agent, built on kiro-cli) keeps one JSONL
transcript per session under ``$KIROCREW_HOME/sessions`` (default
``~/.kiro/crew/sessions``):

- line 1 is a metadata record: ``{"_type": "metadata", "created_at": ...,
  "updated_at": ..., "title": ..., "model": ..., "project": <cwd>, ...}``
- every later line is one turn: ``{"role": "user" | "assistant" | "tool",
  "content": "...", "ts": <ISO-8601>, "source_thread": ..., "source_user": ...,
  "meta": {"mid": "m-<16 hex>", "human": true, ...}}``

Compaction moves the oldest turns of a live transcript into
``sessions/archive/<stem>__<YYYYMMDD-HHMMSS>.jsonl`` (first line
``{"_type": "archive", ...}``) and keeps the metadata line plus the recent
turns in place. This exporter puts a stem's archive segments back in front of
its live rows, so the stored session is the whole conversation in order.

Only ``user`` and ``assistant`` rows become messages. ``tool`` rows (an
invocation's label and its output) are tool activity, not conversation, and
are left out as the other exporters leave tool results out of their message
rows; their count is kept in the session metadata. There is no native-evidence
capture yet, as for OpenCode and pi.

A transcript holding only its metadata line (every cron stub) counts as
``empty`` and is not stored. KiroCrew drives kiro-cli over ACP, so a
conversation here may also exist in kiro-cli's own store; the two keep distinct
sources and session ids.

The ``.lock`` sidecars, the ``.index``/``.page-index``/``.intents`` directories
and ``archive/`` itself are not transcripts and are not read as such.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from pathlib import Path

from ..utils import file_fingerprint
from .base import ExportStats, commit_batch

logger = logging.getLogger(__name__)

#: Bump when the parser changes so unchanged transcripts are re-imported.
PARSER_VERSION = "kirocrew-v1"
ARCHIVE_DIR = "archive"
_MESSAGE_ROLES = frozenset({"user", "assistant"})


def default_sessions_dir() -> Path:
    """``$KIROCREW_HOME/sessions``, or ``~/.kiro/crew/sessions``.

    ``KIROCREW_HOME`` is KiroCrew's own override for its data home; the default
    is the directory it uses when the variable is unset.
    """
    override = os.environ.get("KIROCREW_HOME", "").strip()
    home = Path(override).expanduser() if override else Path.home() / ".kiro" / "crew"
    return home / "sessions"


def _read_transcript(path: Path) -> tuple[dict, list[tuple[int, dict]]]:
    """Return ``(metadata, [(line_number, row), ...])`` for one JSONL file.

    The metadata record is the ``_type: metadata`` line (``{}`` when absent).
    Any other ``_type`` record (an archive header) is dropped. A line that is
    not JSON raises ``ValueError`` so the caller treats the whole transcript as
    unreadable: a half-written line must not replace the last good import.
    """
    metadata: dict = {}
    rows: list[tuple[int, dict]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            continue
        if "_type" in record:
            if record.get("_type") == "metadata" and not metadata:
                metadata = record
            continue
        rows.append((number, record))
    return metadata, rows


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


class KiroCrewExporter:
    """Exporter for KiroCrew session transcripts."""

    source_name = "kirocrew"

    def __init__(self, sessions_dir: Path | None = None) -> None:
        self.sessions_dir = sessions_dir or default_sessions_dir()

    def is_available(self) -> bool:
        return self.sessions_dir.is_dir()

    def export_all(
        self, conn: sqlite3.Connection, incremental: bool = True, batch_size: int = 50
    ) -> ExportStats:
        stats = ExportStats()
        if not self.is_available():
            return stats
        archive_dir = self.sessions_dir / ARCHIVE_DIR
        for transcript in sorted(self.sessions_dir.glob("*.jsonl")):
            if transcript.name.startswith(".") or not transcript.is_file():
                continue
            try:
                self._export_transcript(
                    conn, transcript, archive_dir, incremental, stats
                )
            except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
                conn.rollback()
                stats.errors += 1
                logger.warning("Unable to import KiroCrew transcript %s", transcript)
        return stats

    def _export_transcript(
        self,
        conn: sqlite3.Connection,
        transcript: Path,
        archive_dir: Path,
        incremental: bool,
        stats: ExportStats,
    ) -> None:
        stem = transcript.stem
        session_id = f"kirocrew_{stem}"
        # Oldest turns are compacted first, so segments ordered by their
        # timestamp suffix, followed by the live file, is conversation order.
        segments = (
            sorted(archive_dir.glob(f"{stem}__*.jsonl")) if archive_dir.is_dir() else []
        )
        sources = [*segments, transcript]

        def fingerprint() -> str:
            return PARSER_VERSION + ":" + ";".join(file_fingerprint(p) for p in sources)

        before = fingerprint()
        existing = conn.execute(
            "SELECT import_fingerprint FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if incremental and existing and existing[0] == before:
            stats.skipped += 1
            return

        metadata, rows = _read_transcript(transcript)
        archived: list[tuple[str, int, dict]] = []
        for segment in segments:
            _, segment_rows = _read_transcript(segment)
            archived.extend((segment.name, number, row) for number, row in segment_rows)
        ordered = [*archived, *((transcript.name, number, row) for number, row in rows)]
        if fingerprint() != before:
            raise ValueError("Source changed while being read; retry export")

        if not ordered:
            stats.empty += 1
            return

        model = _text(metadata.get("model"))
        messages: list[dict] = []
        seen_ids: set[str] = set()
        tool_rows = 0
        last_ts: str | None = None
        for file_name, number, row in ordered:
            role = row.get("role")
            ts = _text(row.get("ts"))
            if ts:
                last_ts = ts
            if role == "tool":
                tool_rows += 1
                continue
            if role not in _MESSAGE_ROLES:
                continue
            content = row.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            raw_meta = row.get("meta")
            meta: dict = raw_meta if isinstance(raw_meta, dict) else {}
            seq = len(messages) + 1
            mid = _text(meta.get("mid"))
            message_id = (
                f"{session_id}:{mid}"
                if mid
                else str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, f"{session_id}:{seq}:{role}:{content}"
                    )
                )
            )
            if message_id in seen_ids:
                # A redelivered row carries the row id it duplicates.
                continue
            seen_ids.add(message_id)
            message_meta: dict[str, object] = {"line": number}
            if file_name != transcript.name:
                message_meta["segment"] = file_name
            if meta.get("human") is True:
                message_meta["human"] = True
            messages.append(
                {
                    "id": message_id,
                    "session_id": session_id,
                    "role": role,
                    "content": content,
                    "model": model if role == "assistant" else None,
                    "timestamp": ts,
                    "seq": seq,
                    "metadata": json.dumps(message_meta),
                }
            )

        if not messages:
            stats.empty += 1
            return

        session = {
            "id": session_id,
            "source": self.source_name,
            "project_path": _text(metadata.get("project")),
            "git_branch": None,
            "created_at": _text(metadata.get("created_at")),
            "updated_at": _text(metadata.get("updated_at")) or last_ts,
            "import_fingerprint": before,
            "metadata": json.dumps(
                {
                    "transcript": str(transcript),
                    "title": _text(metadata.get("title")),
                    "agent": _text(metadata.get("agent")),
                    "origin": _text(metadata.get("origin")),
                    "archive_segments": len(segments),
                    "tool_rows": tool_rows,
                }
            ),
            "status": "updated" if existing else "added",
            # Compaction and archive merges may drop or move rows: keep already
            # captured prose; only empty rows are reconciled away (see base).
            "replace_messages": True,
        }
        commit_batch(conn, [session], messages, stats)
