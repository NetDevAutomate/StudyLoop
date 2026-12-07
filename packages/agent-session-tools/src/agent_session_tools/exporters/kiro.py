"""Kiro CLI session exporter.

kiro-cli has kept its sessions in two, unrelated, on-disk stores:

1. A SQLite database with two table generations:
   - ``conversations`` (v1): columns (key TEXT, value TEXT)
   - ``conversations_v2`` (v2): columns (key TEXT, conversation_id TEXT,
     value TEXT, created_at INTEGER, updated_at INTEGER)

   Both tables store the same JSON blob in ``value``. History entries use a
   nested structure — each item has ``user``, ``assistant``, and
   ``request_metadata`` keys (NOT a flat ``role``/``content`` layout).

   User text lives at ``msg["user"]["content"]["Prompt"]["prompt"]``.
   Assistant prose uses ``ToolUse.content`` or ``Response.content``.
   Both dict-shaped history entries and older turn-pair lists are supported.
   A conversation continued after its directory was renamed is exported from
   the newest ``conversations_v2`` key, and ``project_path`` follows that key.

2. (kiro-cli 3.x, issue #49) One ``<uuid>.json`` metadata file plus one
   ``<uuid>.jsonl`` transcript per session under ``~/.kiro/sessions/cli/``.
   kiro-cli stopped writing to the sqlite tables above in favour of this
   store; both are read here under the same ``kiro_cli`` source so history
   captured before and after that change lands in the same place. The
   ``.jsonl`` is a sequence of ``{"version": "v1", "kind": ..., "data": {...}}``
   records: ``kind`` is ``"Prompt"`` (user text), ``"AssistantMessage"``
   (``content`` items of kind ``text``/``thinking``/``toolUse`` -- only
   ``text`` becomes a message; ``thinking`` is hidden reasoning and is never
   exported), or ``"ToolResults"`` (a ``results`` map keyed by ``toolUseId``
   giving the matching tool's name/args and its ``Success``/``Error``
   outcome; produces no prose message). Sidecars next to a session --
   ``<uuid>.lock`` (a possibly-stale PID, not a liveness signal),
   ``<uuid>.history`` (plain readline text), a bare ``<uuid>/`` directory, and
   the store's own ``.index/`` -- are never read.

   KiroCrew (``exporters.kirocrew``, source ``kirocrew``) drives kiro-cli, so
   a large share of this store's sessions are KiroCrew's own automation,
   already exported under ``source=kirocrew`` from its own
   ``~/.kiro/crew/sessions``. A directory-store session whose ``agent_name``
   starts with ``"kirocrew"`` or whose ``cwd`` is under ``~/.kiro/crew/`` is
   skipped here (counted in ``stats.skipped``) to avoid importing it twice.

   If the very same conversation id exists in both stores (never observed on
   a real store; the two stores use unrelated id schemes), the sqlite row
   wins and the directory-store entry is skipped: the sqlite side's ``history``
   is a complete snapshot read in one shot, while merging it with the
   directory store's independent ``message_id`` scheme would risk corrupting
   message identity for a case that has no known real occurrence.
"""

import hashlib
import json
import logging
import sqlite3
import uuid
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from ..context.capture import capture_run
from ..utils import file_fingerprint
from .base import ExportStats, flush_batch
from .native import NativeCollector, kiro_entry, kiro_store_record

logger = logging.getLogger(__name__)

# Kiro CLI database location (the sqlite store; see module docstring, (1))
KIRO_DB = Path.home() / "Library/Application Support/kiro-cli/data.sqlite3"

#: The directory store (see module docstring, (2)). Overridable per instance
#: for tests; this module-level default is what a bare ``KiroCliExporter()``
#: uses.
KIRO_STORE_DIR = Path.home() / ".kiro" / "sessions" / "cli"

#: Bump when the directory-store parser changes so an unchanged session is
#: re-read. Independent of the sqlite store's own inline fingerprint below.
_STORE_PARSER_VERSION = "kiro-store-v1"

#: Record-kind / content-item-kind values the directory-store reader
#: understands. Anything else is ignored, not raised (module docstring, (2)).
_KNOWN_RECORD_KINDS = frozenset({"Prompt", "AssistantMessage", "ToolResults"})
_KNOWN_CONTENT_KINDS = {
    "Prompt": frozenset({"text"}),
    "AssistantMessage": frozenset({"text", "thinking", "toolUse"}),
    "ToolResults": frozenset({"toolResult"}),
}


def _extract_turn(turn: dict) -> tuple[str, str] | None:
    """Extract one (role, text) from a single kiro turn dict, or None.

    Handles the on-disk list-entry turn shapes:
    - user turn:      ``{"content": {"Prompt": {"prompt": "..."}}}``
    - assistant turn: ``{"ToolUse": {"content": "..."}}`` or
                      ``{"Response": {"content": "..."}}``
    Tool-result / cancelled turns carry no prose and yield None.
    """
    content = turn.get("content")
    if isinstance(content, dict):
        prompt = content.get("Prompt")
        if (
            isinstance(prompt, dict)
            and isinstance(prompt.get("prompt"), str)
            and prompt["prompt"]
        ):
            return ("user", prompt["prompt"])
    for key in ("ToolUse", "Response"):
        block = turn.get(key)
        if (
            isinstance(block, dict)
            and isinstance(block.get("content"), str)
            and block["content"]
        ):
            return ("assistant", block["content"])
    return None


def _extract_text(msg: object) -> list[tuple[str, str, str | None]]:
    """Extract (role, text, timestamp_iso) tuples from a Kiro history entry.

    Kiro entries come in two shapes: the real on-disk format is a *list* of
    turn dicts (``[user_turn, assistant_turn, ...]``); an older/normalised
    dict form uses top-level ``user``/``assistant`` keys. Both are handled;
    anything else yields no text.
    """
    results: list[tuple[str, str, str | None]] = []

    if isinstance(msg, list):
        # Real on-disk format: a sequence of turn dicts.
        for turn in msg:
            if isinstance(turn, dict):
                extracted = _extract_turn(turn)
                if extracted:
                    results.append((extracted[0], extracted[1], None))
        return results

    if not isinstance(msg, dict):
        return results

    # Both generations use the same tagged assistant variants.
    for role in ("user", "assistant"):
        turn = msg.get(role)
        if not isinstance(turn, dict):
            continue
        extracted = _extract_turn(turn)
        if extracted:
            results.append((extracted[0], extracted[1], None))
        elif (
            role == "assistant"
            and isinstance(turn.get("content"), str)
            and turn["content"]
        ):
            results.append(("assistant", turn["content"], None))

    # Preserve actual request/response timing; list entries have no metadata.
    meta = msg.get("request_metadata")
    if not isinstance(meta, dict):
        meta = {}
    request_ts = _epoch_ms_to_iso(meta.get("request_start_timestamp_ms"))
    response_ts = _epoch_ms_to_iso(meta.get("stream_end_timestamp_ms"))
    user = msg.get("user")
    user_ts = user.get("timestamp") if isinstance(user, dict) else None
    if isinstance(user_ts, str):
        try:
            datetime.fromisoformat(user_ts)
        except ValueError:
            user_ts = None
    else:
        user_ts = None
    results = [
        (
            role,
            text,
            (user_ts or request_ts) if role == "user" else response_ts,
        )
        for role, text, _ in results
    ]

    return results


def _epoch_ms_to_iso(ms: int | None) -> str | None:
    """Convert epoch-milliseconds to ISO 8601, or None."""
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _epoch_s_to_iso(seconds: object) -> str | None:
    """Convert epoch-SECONDS to ISO 8601, or None.

    The directory store's ``data.meta.timestamp`` (a ``Prompt`` record) is
    epoch seconds, unlike the sqlite store's millisecond fields above. Kept as
    its own helper rather than folded into :func:`_epoch_ms_to_iso` so a unit
    mistake cannot silently read one store's timestamps 1000x wrong.
    """
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _iso_or_none(value: object) -> str | None:
    """The directory store's own ISO-8601 string, kept verbatim, or None.

    Unlike the epoch helpers above, these fields (``created_at``,
    ``updated_at``, a turn's ``end_timestamp``) already arrive as text; this
    only validates the shape and never reformats it.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def _is_kirocrew_overlap(agent_name: object, cwd: object) -> bool:
    """True when a directory-store session is KiroCrew's own automation.

    KiroCrew already exports its conversations as ``source=kirocrew`` from
    its own ``~/.kiro/crew/sessions`` store (see :mod:`.kirocrew`); importing
    the same conversation again here, just because kiro-cli (which KiroCrew
    drives) also wrote a copy of it to its own session store, would duplicate
    it under a second source.
    """
    if isinstance(agent_name, str) and agent_name.startswith("kirocrew"):
        return True
    if isinstance(cwd, str) and cwd:
        try:
            resolved = Path(cwd).expanduser()
        except (OSError, RuntimeError):
            return False
        crew_root = Path.home() / ".kiro" / "crew"
        return resolved == crew_root or crew_root in resolved.parents
    return False


def _read_store_metadata(path: Path) -> dict | None:
    """Parse one directory-store session's ``<uuid>.json``, or ``None``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _turn_end_timestamps(metadata: dict) -> dict[str, str]:
    """``message_id`` -> that turn's ``end_timestamp``, from
    ``session_state.conversation_metadata.user_turn_metadatas``."""
    session_state = metadata.get("session_state")
    conversation_metadata = (
        session_state.get("conversation_metadata")
        if isinstance(session_state, dict)
        else None
    )
    turns = (
        conversation_metadata.get("user_turn_metadatas")
        if isinstance(conversation_metadata, dict)
        else None
    )
    mapping: dict[str, str] = {}
    if not isinstance(turns, list):
        return mapping
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        end_timestamp = _iso_or_none(turn.get("end_timestamp"))
        message_ids = turn.get("message_ids")
        if end_timestamp and isinstance(message_ids, list):
            for message_id in message_ids:
                if isinstance(message_id, str):
                    mapping.setdefault(message_id, end_timestamp)
    return mapping


def _read_store_transcript(path: Path) -> list[dict]:
    """Every record of one directory-store ``<uuid>.jsonl``, in line order.

    Raises ``ValueError`` (``json.JSONDecodeError`` is a subclass) on any
    unparseable line, any non-object record, or a ``version`` other than
    ``"v1"`` -- per KiroCrewExporter's own ``_read_transcript`` precedent, a
    half-written line (or a transcript shape this reader has never seen) must
    never replace the last good import; the caller counts the whole session
    as an error for this run rather than guessing at a partial read.
    """
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("Transcript record is not a JSON object")
        version = record.get("version")
        if version != "v1":
            raise ValueError(f"Unsupported transcript record version: {version!r}")
        records.append(record)
    return records


def _store_message_from_record(record: dict) -> tuple[str, str, str | None] | None:
    """One ``(role, text, model)`` for a ``Prompt`` or text-bearing
    ``AssistantMessage`` record, or ``None`` for everything else
    (``ToolResults``, a ``thinking``/``toolUse``-only ``AssistantMessage``).

    Multiple ``text`` blocks in one ``AssistantMessage`` are joined, in
    order, into a single message -- matching how the legacy sqlite reader
    above folds one turn into one message.
    """
    kind = record.get("kind")
    data = record.get("data")
    if not isinstance(data, dict):
        return None
    content = data.get("content")
    if not isinstance(content, list):
        return None
    if kind == "Prompt":
        parts = [
            item["data"]
            for item in content
            if isinstance(item, dict)
            and item.get("kind") == "text"
            and isinstance(item.get("data"), str)
            and item["data"]
        ]
        return ("user", "\n".join(parts), None) if parts else None
    if kind == "AssistantMessage":
        parts: list[str] = []
        model: str | None = None
        for item in content:
            if not isinstance(item, dict) or item.get("kind") != "text":
                continue
            block = item.get("data")
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
                if model is None and isinstance(block.get("modelId"), str):
                    model = block["modelId"]
        return ("assistant", "\n".join(parts), model) if parts else None
    return None


def _unknown_kind_counts(
    record: dict,
) -> tuple[str | None, list[str]]:
    """``(unknown_record_kind, [unknown_content_item_kind, ...])`` for one
    directory-store transcript record; either half may be empty/None.

    Content items are only checked when the record's own ``kind`` is
    recognised: an unrecognised record's content shape is unknown too, so
    there is nothing meaningful to validate inside it (its ``kind`` alone is
    reported).
    """
    kind = record.get("kind")
    if kind not in _KNOWN_RECORD_KINDS:
        return str(kind), []
    known_content = _KNOWN_CONTENT_KINDS[kind]
    unknown_content: list[str] = []
    data = record.get("data")
    content = data.get("content") if isinstance(data, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("kind") not in known_content:
                unknown_content.append(str(item.get("kind")))
    return None, unknown_content


class KiroCliExporter:
    """Exporter for Kiro CLI sessions, from either on-disk store (see module docstring)."""

    source_name = "kiro_cli"

    def __init__(self, sessions_dir: Path | None = None) -> None:
        #: The directory store's root; injectable for tests, otherwise
        #: ``KIRO_STORE_DIR`` (read at call time, so a test that monkeypatches
        #: the module attribute before constructing still takes effect).
        self.sessions_dir = sessions_dir or KIRO_STORE_DIR

    def is_available(self) -> bool:
        """True when either on-disk store exists."""
        return KIRO_DB.exists() or self.sessions_dir.is_dir()

    @capture_run("kiro-native-v1")
    def export_all(
        self, conn: sqlite3.Connection, incremental: bool = True, batch_size: int = 50
    ) -> ExportStats:
        """Export all sessions with batching."""
        if not self.is_available():
            return ExportStats()

        stats = ExportStats()
        if KIRO_DB.exists():
            self._export_sqlite_store(conn, incremental, batch_size, stats)
        if self.sessions_dir.is_dir():
            self._export_directory_sessions(conn, incremental, stats)
        return stats

    def _export_sqlite_store(
        self,
        conn: sqlite3.Connection,
        incremental: bool,
        batch_size: int,
        stats: ExportStats,
    ) -> None:
        """Export every conversation from the legacy sqlite store (unchanged
        since before #49; see module docstring, (1))."""
        batch: list[dict] = []
        batch_messages: list[dict] = []

        with sqlite3.connect(
            f"{KIRO_DB.resolve().as_uri()}?mode=ro", uri=True
        ) as kiro_conn:
            kiro_conn.row_factory = sqlite3.Row

            # Prefer conversations_v2, fall back to v1
            tables = [
                r[0]
                for r in kiro_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('conversations_v2','conversations')"
                ).fetchall()
            ]
            # v1 can contain conversations absent from v2. Prefer v2 only
            # for duplicate conversation IDs, rather than ignoring all v1.
            # Within v2 a conversation continued after its directory was
            # renamed has one row per key; the newest (greatest updated_at)
            # row wins, so the first-seen set below keeps the full history.
            seen: set[str] = set()
            queries = {
                "conversations_v2": (
                    "SELECT * FROM conversations_v2 "
                    "ORDER BY updated_at DESC, length(value) DESC, key"
                ),
                "conversations": "SELECT * FROM conversations",
            }
            rows = (
                (table == "conversations_v2", row)
                for table in ("conversations_v2", "conversations")
                if table in tables
                for row in kiro_conn.execute(queries[table])
            )
            for use_v2, row in rows:
                project_path = row["key"]

                # v2 has conversation_id as a column; v1 only in JSON
                conv_id_col = row["conversation_id"] if use_v2 else None

                try:
                    data = json.loads(row["value"])
                except (json.JSONDecodeError, TypeError):
                    stats.errors += 1
                    continue

                if not isinstance(data, dict):
                    stats.errors += 1
                    continue
                conv_id = conv_id_col or data.get("conversation_id")
                if not isinstance(conv_id, str) or not conv_id:
                    # Older records without an ID must remain stable across runs.
                    conv_id = str(
                        uuid.uuid5(uuid.NAMESPACE_URL, f"kiro:{project_path}")
                    )
                if conv_id in seen:
                    continue
                seen.add(conv_id)
                session_id = f"kiro_{conv_id}"

                # Timestamps from v2 columns (epoch ms)
                created_at = _epoch_ms_to_iso(row["created_at"]) if use_v2 else None
                updated_at = _epoch_ms_to_iso(row["updated_at"]) if use_v2 else None

                # Parser version invalidates previous incomplete imports even
                # when the upstream timestamp has not changed (or v1 has none).
                fingerprint = (
                    "kiro-v5:" + hashlib.sha256(row["value"].encode()).hexdigest()
                )
                existing = conn.execute(
                    "SELECT updated_at, metadata FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                try:
                    metadata = (
                        json.loads(existing["metadata"] or "{}") if existing else {}
                    )
                except (json.JSONDecodeError, TypeError):
                    metadata = {}
                if not isinstance(metadata, dict):
                    metadata = {}
                if (
                    existing
                    and incremental
                    and existing["updated_at"] == updated_at
                    and metadata.get("kiro_import_fingerprint") == fingerprint
                ):
                    stats.skipped += 1
                    continue
                status = "updated" if existing else "added"

                # Extract messages from conversation history
                history = data.get("history", [])
                if not isinstance(history, list):
                    stats.errors += 1
                    continue
                if not history:
                    stats.empty += 1
                    continue

                # Retain IDs for unchanged evidence, including repeated text.
                previous_ids: dict[tuple[str, str], deque[str]] = defaultdict(deque)
                positioned_ids: dict[tuple[int, str, str], str] = {}
                # Rows without a kiro_source_position came from an older
                # exporter or the legacy SQL sync. One is a twin only when a
                # positioned row already holds its role and content and a
                # positioned row holds its seq (the legacy sync numbered its
                # copies a few seqs lower); a row whose text no positioned row
                # holds is prose that compaction shifted, and is kept.
                positioned_seqs: set[int] = set()
                positioned_texts: set[tuple[str, str]] = set()
                unpositioned_rows: list[tuple[int, tuple[str, str], str]] = []
                for old in conn.execute(
                    "SELECT id, role, content, metadata, seq FROM messages WHERE session_id = ? ORDER BY seq, id",
                    (session_id,),
                ):
                    previous_ids[(old["role"], old["content"])].append(old["id"])
                    try:
                        message_metadata = json.loads(old["metadata"] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        message_metadata = {}
                    position = (
                        message_metadata.get("kiro_source_position")
                        if isinstance(message_metadata, dict)
                        else None
                    )
                    stamped = isinstance(position, int) and not isinstance(
                        position, bool
                    )
                    # The isinstance repeat narrows ``position`` for pyright.
                    if stamped and isinstance(position, int):
                        positioned_ids.setdefault(
                            (position, old["role"], old["content"]), old["id"]
                        )
                    if not isinstance(old["seq"], int):
                        continue
                    text_key = (old["role"], old["content"])
                    if stamped:
                        positioned_seqs.add(old["seq"])
                        positioned_texts.add(text_key)
                    else:
                        unpositioned_rows.append((old["seq"], text_key, old["id"]))
                reserved_ids = set(positioned_ids.values())
                used_ids: set[str] = set()
                messages = []
                native = NativeCollector(
                    session_id,
                    self.source_name,
                    str(KIRO_DB.resolve())
                    + "/"
                    + ("conversations_v2" if use_v2 else "conversations")
                    + "/"
                    + conv_id,
                    "kiro-native-v1",
                )
                seq = 0
                for entry_index, entry in enumerate(history):
                    native_start = len(native.sources)
                    kiro_entry(native, entry, entry_index)
                    # Entries are list-shaped (real format) or dict (legacy);
                    # _extract_text handles both. Skip other scalar junk.
                    if not isinstance(entry, (list, dict)):
                        continue
                    request_meta = (
                        entry.get("request_metadata")
                        if isinstance(entry, dict)
                        else None
                    )
                    model = (
                        request_meta.get("model_id")
                        if isinstance(request_meta, dict)
                        else None
                    )
                    if not isinstance(model, str):
                        model = None
                    for role, text, timestamp in _extract_text(entry):
                        seq += 1
                        ids = previous_ids[(role, text)]
                        message_id = positioned_ids.get((seq, role, text))
                        if message_id is None:
                            while ids and (
                                ids[0] in used_ids or ids[0] in reserved_ids
                            ):
                                ids.popleft()
                            message_id = (
                                ids.popleft()
                                if ids
                                else str(
                                    uuid.uuid5(
                                        uuid.NAMESPACE_URL,
                                        f"{session_id}:{seq}:{role}:{text}",
                                    )
                                )
                            )
                        used_ids.add(message_id)
                        messages.append(
                            {
                                "id": message_id,
                                "native_sources": [
                                    source
                                    for source in native.sources[native_start:]
                                    if source.native_kind.startswith("message:" + role)
                                ],
                                "session_id": session_id,
                                "role": role,
                                "content": text,
                                "model": model if role == "assistant" else None,
                                "timestamp": timestamp,
                                "metadata": json.dumps({"kiro_source_position": seq}),
                                "seq": seq,
                            }
                        )

                if messages or native.sources:
                    superseded = [
                        message_id
                        for row_seq, text_key, message_id in unpositioned_rows
                        if row_seq in positioned_seqs
                        and text_key in positioned_texts
                        and message_id not in used_ids
                    ]
                    session_data = {
                        "id": session_id,
                        "native_sources": native.sources,
                        "source": "kiro_cli",
                        "project_path": project_path,
                        "created_at": created_at,
                        "updated_at": updated_at,
                        "status": status,
                        "metadata": json.dumps(
                            {
                                **metadata,
                                "kiro_import_fingerprint": fingerprint,
                                "source_path": str(KIRO_DB),
                                "kiro_transcript_entries": len(
                                    data.get("transcript", [])
                                )
                                if isinstance(data.get("transcript"), list)
                                else 0,
                                "kiro_has_summary": bool(data.get("latest_summary")),
                                "kiro_pending_message": bool(data.get("next_message")),
                            }
                        ),
                        "replace_messages": True,
                        "superseded_message_ids": superseded,
                    }
                    batch.append(session_data)
                    batch_messages.extend(messages)
                    if len(batch) >= batch_size:
                        flush_batch(
                            conn, batch, batch_messages, stats, source=self.source_name
                        )
                        batch = []
                        batch_messages = []
                else:
                    # History exists but has no supported conversation or native
                    # records. Supported tool-only histories are captured above.
                    stats.empty += 1

        # Commit final batch
        flush_batch(conn, batch, batch_messages, stats, source=self.source_name)

    def _export_directory_sessions(
        self, conn: sqlite3.Connection, incremental: bool, stats: ExportStats
    ) -> None:
        """Export every ``<uuid>.json``/``<uuid>.jsonl`` pair in the directory
        store (module docstring, (2)). ``glob("*.json")`` on the store's own
        directory already excludes every sidecar: ``.lock``/``.history`` do
        not end in ``.json``, a bare ``<uuid>/`` is a directory not a file,
        and nested stores (``.index/index.json``) are not direct children.
        """
        for meta_path in sorted(self.sessions_dir.glob("*.json")):
            if not meta_path.is_file():
                continue
            try:
                self._export_one_store_session(conn, meta_path, incremental, stats)
            except (
                OSError,
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
                sqlite3.Error,
            ) as exc:
                conn.rollback()
                stats.errors += 1
                logger.warning(
                    "Unable to import kiro-cli session store entry %s: %s",
                    meta_path,
                    exc,
                )

    def _export_one_store_session(
        self,
        conn: sqlite3.Connection,
        meta_path: Path,
        incremental: bool,
        stats: ExportStats,
    ) -> None:
        session_id = f"kiro_{meta_path.stem}"
        jsonl_path = meta_path.with_suffix(".jsonl")

        # A ``.json`` with no sibling ``.jsonl`` at all is empty -- decided
        # without reading either file's content.
        if not jsonl_path.exists():
            stats.empty += 1
            return

        def fingerprint() -> str:
            return (
                _STORE_PARSER_VERSION
                + ":"
                + file_fingerprint(meta_path)
                + ":"
                + file_fingerprint(jsonl_path)
            )

        # Fingerprint is two ``stat()`` calls; compared against the stored
        # session's own metadata (a DB read, not a file read) before either
        # file's content is parsed, so an unchanged session costs no read.
        before = fingerprint()
        existing = conn.execute(
            "SELECT metadata FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        try:
            existing_meta = json.loads(existing["metadata"] or "{}") if existing else {}
        except (TypeError, json.JSONDecodeError):
            existing_meta = {}
        if not isinstance(existing_meta, dict):
            existing_meta = {}

        # Decision: the sqlite store wins a same-id collision (see module
        # docstring, (2)); never overwrite it from the directory store, on
        # every run regardless of ``incremental``.
        if existing_meta.get("source_path") == str(KIRO_DB):
            stats.skipped += 1
            return

        if (
            incremental
            and existing
            and existing_meta.get("kiro_store_fingerprint") == before
        ):
            stats.skipped += 1
            return

        metadata = _read_store_metadata(meta_path)
        if metadata is None:
            stats.errors += 1
            return

        session_state = metadata.get("session_state")
        agent_name = (
            session_state.get("agent_name") if isinstance(session_state, dict) else None
        )
        agent_name = agent_name if isinstance(agent_name, str) else None
        cwd = metadata.get("cwd")
        cwd = cwd if isinstance(cwd, str) else None

        if _is_kirocrew_overlap(agent_name, cwd):
            stats.skipped += 1
            return

        records = _read_store_transcript(jsonl_path)
        if not records:
            stats.empty += 1
            return

        # Evidence rows use the harness's one canonical native parser version
        # ("kiro-native-v1", shared with the sqlite store above and with
        # ``context.capture.NATIVE_PARSERS``/``@capture_run`` below), so
        # ``capture_health`` correlates both stores' evidence as one harness
        # rather than treating every directory-store session as still
        # needing a native backfill. ``_STORE_PARSER_VERSION`` is a separate,
        # exporter-internal cache key (decision: fingerprint, below) and must
        # not leak into this field.
        native = NativeCollector(
            session_id,
            self.source_name,
            str(jsonl_path.resolve()),
            "kiro-native-v1",
        )
        turn_ends = _turn_end_timestamps(metadata)
        messages: list[dict] = []
        unknown_record_kinds: Counter[str] = Counter()
        unknown_content_kinds: Counter[str] = Counter()
        seq = 0
        for line_number, record in enumerate(records, start=1):
            native_start = len(native.sources)
            kiro_store_record(native, record, line_number)

            unknown_record, unknown_content = _unknown_kind_counts(record)
            if unknown_record is not None:
                unknown_record_kinds[unknown_record] += 1
            for item_kind in unknown_content:
                unknown_content_kinds[item_kind] += 1

            extracted = _store_message_from_record(record)
            if extracted is None:
                continue
            role, text, model = extracted
            data = record["data"]
            message_id_native = data.get("message_id")
            if not isinstance(message_id_native, str) or not message_id_native:
                # No stable id to key this message on; never invent one that
                # could collide across re-imports.
                continue

            seq += 1
            if role == "user":
                meta = data.get("meta")
                timestamp = _epoch_s_to_iso(
                    meta.get("timestamp") if isinstance(meta, dict) else None
                )
            else:
                timestamp = turn_ends.get(message_id_native)

            messages.append(
                {
                    "id": f"{session_id}:{message_id_native}",
                    "native_sources": [
                        source
                        for source in native.sources[native_start:]
                        if source.native_kind.startswith("message:" + role)
                    ],
                    "session_id": session_id,
                    "role": role,
                    "content": text,
                    "model": model if role == "assistant" else None,
                    "timestamp": timestamp,
                    "metadata": json.dumps(
                        {"kiro_store_message_id": message_id_native}
                    ),
                    "seq": seq,
                }
            )

        if not messages and not native.sources:
            stats.empty += 1
            return

        title = metadata.get("title")
        session_created_reason = metadata.get("session_created_reason")
        session_metadata = {
            **existing_meta,
            "kiro_store": True,
            "kiro_store_fingerprint": before,
            "kiro_store_path": str(jsonl_path),
            "kiro_store_title": title if isinstance(title, str) else None,
            "kiro_store_agent_name": agent_name,
            "kiro_store_created_reason": session_created_reason
            if isinstance(session_created_reason, str)
            else None,
            "kiro_store_unknown_record_kinds": dict(unknown_record_kinds),
            "kiro_store_unknown_content_kinds": dict(unknown_content_kinds),
        }
        session_data = {
            "id": session_id,
            "native_sources": native.sources,
            "source": self.source_name,
            "project_path": cwd,
            "created_at": _iso_or_none(metadata.get("created_at")),
            "updated_at": _iso_or_none(metadata.get("updated_at")),
            "status": "updated" if existing else "added",
            "metadata": json.dumps(session_metadata),
            "replace_messages": True,
        }

        if fingerprint() != before:
            raise ValueError("Source changed while being read; retry export")

        flush_batch(conn, [session_data], messages, stats, source=self.source_name)
