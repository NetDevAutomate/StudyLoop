"""Kiro CLI session exporter.

kiro-cli has kept its sessions in three, unrelated, on-disk stores:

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

3. (the workspace store) One directory per session, grouped by workspace:
   ``~/.kiro/sessions/<workspace id>/sess_<uuid>/`` holding ``session.json``
   (title, ``workspacePaths``, ``agentMode``, ``createdAt``/``lastModifiedAt``)
   and ``messages.jsonl``. It ran beside store (2) for months and is the only
   one kiro-cli 3.8.2 and 3.9.0 still write; ids never overlap (``sess_<uuid>``
   here, a bare ``<uuid>`` there). Each ``messages.jsonl`` line is
   ``{"id": ..., "timestamp": <ISO-8601>, "payload": {"type": ..., ...}}``:

   - ``user``: ``content`` is the text. It is the learner's own words unless
     ``_meta.kiro`` carries ``notification`` (a job or workflow notice Kiro
     wrote) or ``syntheticUserMessageReason`` (Kiro re-injecting a notice or a
     steering message, whose original is already its own record). Only the
     learner's records become user messages.
   - ``assistant``: ``operationType`` ``"Say"`` is the visible reply;
     ``"Reasoning"`` is hidden model reasoning and is never exported. A reply's
     model is the ``reasoningModelId`` of the latest ``Reasoning`` record in the
     same ``turnId`` (the model can change between turns, so ``session.json``'s
     ``modelId`` cannot be trusted for older turns), or unknown.
   - ``tool_call`` / ``tool_result``: tool evidence, never conversation text.
   - everything else (``session_start``, which holds the system prompt and
     steering documents; ``session_metadata``; approval prompts; turn and usage
     markers) is not read.

   Unlike store (2), an unreadable line here is skipped and counted, not fatal:
   real stores hold NUL-filled or truncated lines in the middle of transcripts
   of more than a thousand good records (a crash or power loss), and failing
   the session would lose it for good. A half-written last line is skipped the
   same way, and the next run re-reads the session because the file changed.

   The KiroCrew rule of store (2) applies here to ``agentMode`` and the first
   ``workspacePaths`` entry, plus one more signal: a workspace path with a
   ``kirocrew-workspace`` component (KiroCrew's default root is
   ``~/workplace/kirocrew-workspace``). KiroCrew's cron and dashboard sessions
   there often run under ``agentMode`` ``"Default"``; one machine held 4,642 of
   them. A sub-agent's session (``parentSessionId`` set) is its own session;
   the parent id is kept in its metadata.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import uuid
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from ..context.capture import capture_run
from ..utils import file_fingerprint
from .base import ExportStats, flush_batch
from .native import (
    NativeCollector,
    kiro_entry,
    kiro_session_message,
    kiro_session_record,
    kiro_store_record,
)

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

#: The workspace store's root (see module docstring, (3)). ``KIRO_STORE_DIR``
#: is one of its children and is never read as a workspace. Overridable per
#: instance for tests.
KIRO_SESSIONS_ROOT = Path.home() / ".kiro" / "sessions"

#: Bump when the workspace-store parser changes so an unchanged session is
#: re-read.
_SESSION_PARSER_VERSION = "kiro-session-v1"

#: ``payload.type`` values seen in real workspace-store transcripts. Anything
#: else is counted in the session's metadata, not raised.
_KNOWN_SESSION_RECORD_TYPES = frozenset(
    {
        "ContextualHookInvoked",
        "agent_note",
        "assistant",
        "interaction_resolved",
        "pending_interaction",
        "session_event",
        "session_metadata",
        "session_start",
        "steering_inclusion",
        "sub_agent_complete",
        "sub_agent_start",
        "tool_call",
        "tool_result",
        "turn_end",
        "turn_start",
        "usage_summary",
        "user",
    }
)
_KNOWN_SESSION_OPERATION_TYPES = frozenset({"Say", "Reasoning"})

#: A workspace-store session id, exactly as Kiro passes it to a hook. Checked
#: before it is joined to a path, so it can never name anything outside the store.
_SESSION_ID = re.compile(
    r"sess_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)

#: Bump when the KiroCrew rule changes, so every remembered skip is decided again.
_SKIP_CACHE_VERSION = "kiro-crew-skip-v1"


class _CrewSkips:
    """Which store metadata files were last decided to be KiroCrew's.

    KiroCrew sessions are never stored, so the database's own fingerprint
    cannot short-cut them, and the full scan used to re-read and parse every
    one of their metadata files on every run (43,695 of them on one machine,
    6.8 s of a 21 s run). This remembers ``path -> mtime:size`` of each file
    that was skipped as KiroCrew's, in a JSON file beside the database. An
    unchanged file is skipped again without being opened; a changed one is
    decided afresh. Only a full scan rewrites the file, keeping just the paths
    it saw, so a deleted session drops out. Losing or corrupting the file
    costs one slower run and nothing else.
    """

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.before: dict[str, str] = {}
        self.after: dict[str, str] = {}
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if (
            isinstance(data, dict)
            and data.get("version") == _SKIP_CACHE_VERSION
            and isinstance(data.get("skipped"), dict)
        ):
            self.before = {
                key: value
                for key, value in data["skipped"].items()
                if isinstance(key, str) and isinstance(value, str)
            }

    def known(self, meta_path: Path, fingerprint: str) -> bool:
        key = str(meta_path)
        if self.before.get(key) == fingerprint:
            self.after[key] = fingerprint
            return True
        return False

    def remember(self, meta_path: Path, fingerprint: str) -> None:
        self.after[str(meta_path)] = fingerprint

    def save(self) -> None:
        if self.path is None or self.after == self.before:
            return
        body = json.dumps({"version": _SKIP_CACHE_VERSION, "skipped": self.after})
        temporary = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        try:
            temporary.write_text(body, encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.warning("Could not save %s: %s", self.path, exc)
            temporary.unlink(missing_ok=True)


def _skip_cache_path(conn: sqlite3.Connection) -> Path | None:
    """``<database>.kiro-crew-skips.json``, or ``None`` for an in-memory database."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            database = Path(row[2])
            return database.with_name(database.name + ".kiro-crew-skips.json")
    return None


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


def _read_session_transcript(path: Path) -> tuple[list[tuple[int, dict]], int]:
    """``([(line number, record), ...], unreadable line count)`` for one
    workspace-store ``messages.jsonl``.

    A line that is not UTF-8, not JSON, or not an object with an object
    ``payload`` is counted and skipped (module docstring, (3)). Line numbers
    are physical, 1-based, so a record's locator does not move when an earlier
    line is unreadable.
    """
    records: list[tuple[int, dict]] = []
    unreadable = 0
    for line_number, raw in enumerate(path.read_bytes().split(b"\n"), start=1):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            unreadable += 1
            continue
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            unreadable += 1
            continue
        records.append((line_number, record))
    return records, unreadable


def _session_model(value: object) -> str | None:
    """A ``reasoningModelId`` without its routing prefix (``qdev::<model>``),
    so it reads like ``session.json``'s own ``modelId``; or ``None``."""
    if not isinstance(value, str) or not value:
        return None
    return value.rsplit("::", 1)[-1] or None


def _is_kirocrew_workspace(path: str | None) -> bool:
    """True when a workspace-store session ran in a KiroCrew workspace
    (module docstring, (3)); the path is never resolved or read."""
    return bool(path) and "kirocrew-workspace" in Path(path).parts


def _first_workspace_path(metadata: dict) -> str | None:
    paths = metadata.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
        return paths[0]
    return None


class KiroCliExporter:
    """Exporter for Kiro CLI sessions, from any on-disk store (see module docstring)."""

    source_name = "kiro_cli"

    def __init__(
        self, sessions_dir: Path | None = None, sessions_root: Path | None = None
    ) -> None:
        #: The directory store's root; injectable for tests, otherwise
        #: ``KIRO_STORE_DIR`` (read at call time, so a test that monkeypatches
        #: the module attribute before constructing still takes effect).
        self.sessions_dir = sessions_dir or KIRO_STORE_DIR
        #: The workspace store's root, injectable the same way.
        self.sessions_root = sessions_root or KIRO_SESSIONS_ROOT
        #: The full scan's KiroCrew skip memory; ``None`` outside a full scan.
        self._crew_skips: _CrewSkips | None = None

    def is_available(self) -> bool:
        """True when any on-disk store exists."""
        return (
            KIRO_DB.exists()
            or self.sessions_dir.is_dir()
            or self.sessions_root.is_dir()
        )

    @capture_run("kiro-native-v1")
    def export_all(
        self, conn: sqlite3.Connection, incremental: bool = True, batch_size: int = 50
    ) -> ExportStats:
        """Export all sessions with batching."""
        if not self.is_available():
            return ExportStats()

        stats = ExportStats()
        # ``--full`` re-reads everything, so it starts from an empty memory.
        skips = _CrewSkips(_skip_cache_path(conn))
        if not incremental:
            skips.before = {}
        self._crew_skips = skips
        try:
            if KIRO_DB.exists():
                self._export_sqlite_store(conn, incremental, batch_size, stats)
            if self.sessions_dir.is_dir():
                self._export_directory_sessions(conn, incremental, stats)
            if self.sessions_root.is_dir():
                self._export_workspace_sessions(conn, incremental, stats)
        finally:
            self._crew_skips = None
        skips.save()
        return stats

    @capture_run("kiro-native-v1")
    def export_sessions(
        self, conn: sqlite3.Connection, session_ids: list[str], incremental: bool = True
    ) -> ExportStats:
        """Export only the named workspace-store sessions (``sess_<uuid>``).

        For a stop hook: Kiro names the chat that just replied, and reading that
        one folder replaces a scan of every session on the machine. An id that
        is not a session id is refused; one that is not in the store is counted
        in ``stats.empty`` and logged, and the scheduled full export still finds
        it if it appears later. The same rules as the full scan apply, so a
        KiroCrew session named here is still skipped.
        """
        stats = ExportStats()
        for session_id in session_ids:
            if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
                raise ValueError(f"Not a Kiro session id: {session_id!r}")
        if not self.sessions_root.is_dir():
            stats.empty += len(session_ids)
            return stats
        wanted = set(session_ids)
        found: dict[str, Path] = {}
        with os.scandir(self.sessions_root) as workspaces:
            for workspace in workspaces:
                if not wanted - found.keys():
                    break
                if workspace.name == self.sessions_dir.name and (
                    Path(workspace.path) == self.sessions_dir
                ):
                    continue
                for session_id in wanted - found.keys():
                    meta_path = Path(workspace.path) / session_id / "session.json"
                    if meta_path.is_file():
                        found[session_id] = meta_path
        for session_id in session_ids:
            meta_path = found.get(session_id)
            if meta_path is None:
                stats.empty += 1
                logger.warning(
                    "No Kiro session %s under %s", session_id, self.sessions_root
                )
                continue
            try:
                self._export_one_workspace_session(conn, meta_path, incremental, stats)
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
                    "Unable to import kiro-cli workspace session %s: %s",
                    meta_path.parent,
                    exc,
                )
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

        skips = self._crew_skips
        meta_fingerprint = file_fingerprint(meta_path)
        if skips is not None and skips.known(meta_path, meta_fingerprint):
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
            if skips is not None:
                skips.remember(meta_path, meta_fingerprint)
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

    def _export_workspace_sessions(
        self, conn: sqlite3.Connection, incremental: bool, stats: ExportStats
    ) -> None:
        """Export every ``<workspace>/sess_*/`` session of the workspace store
        (module docstring, (3)). The directory store is a child of the same
        root and is never read as a workspace.
        """
        for meta_path in sorted(self.sessions_root.glob("*/sess_*/session.json")):
            if not meta_path.is_file():
                continue
            if meta_path.parent.parent == self.sessions_dir:
                continue
            try:
                self._export_one_workspace_session(conn, meta_path, incremental, stats)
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
                    "Unable to import kiro-cli workspace session %s: %s",
                    meta_path.parent,
                    exc,
                )

    def _export_one_workspace_session(
        self,
        conn: sqlite3.Connection,
        meta_path: Path,
        incremental: bool,
        stats: ExportStats,
    ) -> None:
        session_id = f"kiro_{meta_path.parent.name}"
        transcript_path = meta_path.with_name("messages.jsonl")

        # A session Kiro created but never wrote a turn to has no transcript.
        if not transcript_path.exists():
            stats.empty += 1
            return

        def fingerprint() -> str:
            return (
                _SESSION_PARSER_VERSION
                + ":"
                + file_fingerprint(meta_path)
                + ":"
                + file_fingerprint(transcript_path)
            )

        # Two ``stat()`` calls and one DB read decide an unchanged session;
        # neither file's content is read for it.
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
        if (
            incremental
            and existing
            and existing_meta.get("kiro_session_fingerprint") == before
        ):
            stats.skipped += 1
            return

        skips = self._crew_skips
        meta_fingerprint = file_fingerprint(meta_path)
        if skips is not None and skips.known(meta_path, meta_fingerprint):
            stats.skipped += 1
            return

        metadata = _read_store_metadata(meta_path)
        if metadata is None:
            stats.errors += 1
            return

        agent_mode = metadata.get("agentMode")
        agent_mode = agent_mode if isinstance(agent_mode, str) else None
        workspace = _first_workspace_path(metadata)
        if _is_kirocrew_overlap(agent_mode, workspace) or _is_kirocrew_workspace(
            workspace
        ):
            if skips is not None:
                skips.remember(meta_path, meta_fingerprint)
            stats.skipped += 1
            return

        records, unreadable_lines = _read_session_transcript(transcript_path)
        if not records:
            stats.empty += 1
            return

        # The harness's one canonical native parser version, as for the other
        # two stores; ``_SESSION_PARSER_VERSION`` is only this reader's cache key.
        native = NativeCollector(
            session_id,
            self.source_name,
            str(transcript_path.resolve()),
            "kiro-native-v1",
        )
        messages: list[dict] = []
        unknown_record_types: Counter[str] = Counter()
        unknown_operation_types: Counter[str] = Counter()
        record_ids: Counter[str] = Counter()
        tool_names: dict[str, str] = {}
        turn_models: dict[str, str] = {}
        seq = 0
        for line_number, record in records:
            payload = record["payload"]
            record_type = payload.get("type")
            if record_type not in _KNOWN_SESSION_RECORD_TYPES:
                unknown_record_types[str(record_type)] += 1
                continue

            turn_id = payload.get("turnId")
            if record_type == "assistant":
                operation = payload.get("operationType")
                if operation not in _KNOWN_SESSION_OPERATION_TYPES:
                    unknown_operation_types[str(operation)] += 1
                model = _session_model(payload.get("reasoningModelId"))
                if operation == "Reasoning" and model and isinstance(turn_id, str):
                    turn_models[turn_id] = model

            native_start = len(native.sources)
            kiro_session_record(native, record, line_number, tool_names)

            extracted = kiro_session_message(payload)
            if extracted is None:
                continue
            role, text = extracted
            record_id = record.get("id")
            if not isinstance(record_id, str) or not record_id:
                # No stable id to key this message on; never invent one that
                # could collide across re-imports.
                continue
            record_ids[record_id] += 1
            # Never seen on a conversation record of a real store, where only
            # approval prompts repeat an id. The file is append-only, so the
            # occurrence number is as stable as the id.
            message_key = (
                record_id
                if record_ids[record_id] == 1
                else f"{record_id}#{record_ids[record_id]}"
            )

            seq += 1
            messages.append(
                {
                    "id": f"{session_id}:{message_key}",
                    "native_sources": [
                        source
                        for source in native.sources[native_start:]
                        if source.native_kind.startswith("message:" + role)
                    ],
                    "session_id": session_id,
                    "role": role,
                    "content": text,
                    "model": turn_models.get(turn_id)
                    if role == "assistant" and isinstance(turn_id, str)
                    else None,
                    "timestamp": _iso_or_none(record.get("timestamp")),
                    "metadata": json.dumps({"kiro_session_record_id": record_id}),
                    "seq": seq,
                }
            )

        if not messages and not native.sources:
            stats.empty += 1
            return

        def text_or_none(key: str) -> str | None:
            value = metadata.get(key)
            return value if isinstance(value, str) and value else None

        session_metadata = {
            **existing_meta,
            "kiro_session": True,
            "kiro_session_fingerprint": before,
            "kiro_session_path": str(transcript_path),
            "kiro_session_title": text_or_none("title"),
            "kiro_session_agent_mode": agent_mode,
            "kiro_session_parent_id": text_or_none("parentSessionId"),
            "kiro_session_created_reason": text_or_none("createdReason"),
            "kiro_session_unreadable_lines": unreadable_lines,
            "kiro_session_unknown_record_types": dict(unknown_record_types),
            "kiro_session_unknown_operation_types": dict(unknown_operation_types),
        }
        session_data = {
            "id": session_id,
            "native_sources": native.sources,
            "source": self.source_name,
            "project_path": workspace,
            "created_at": _iso_or_none(metadata.get("createdAt")),
            "updated_at": _iso_or_none(metadata.get("lastModifiedAt")),
            "status": "updated" if existing else "added",
            "metadata": json.dumps(session_metadata),
            "replace_messages": True,
        }

        if fingerprint() != before:
            raise ValueError("Source changed while being read; retry export")

        flush_batch(conn, [session_data], messages, stats, source=self.source_name)
