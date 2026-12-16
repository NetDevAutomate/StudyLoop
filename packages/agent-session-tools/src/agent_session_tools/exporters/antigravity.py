"""Antigravity CLI / Desktop session exporter.

Google's Antigravity CLI (binary ``agy``) and Antigravity Desktop write one
directory per conversation under ``<root>/brain/<conversation_id>/``:

    <root>/brain/<id>/.system_generated/logs/transcript.jsonl

Each line is one *step* dict::

    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
     "status": "DONE", "created_at": "<ISO8601>", "content": "..."}
    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
     "status": "DONE", "created_at": "<ISO8601>", "model": "...",
     "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
     "content": "..."}

**``transcript.jsonl`` vs ``transcript_full.jsonl``**: a sibling file,
``transcript_full.jsonl``, also exists. A one-time read-only diff against the
real store (28 conversations, every one that had both files) found the two
byte-identical except for ``tool_calls[].args`` values: ``transcript.jsonl``
stores every arg as a JSON string (``"5000"``, ``"true"``, a quoted path),
``transcript_full.jsonl`` keeps the original types (int, bool, unquoted
path). The ``content``, ``role``-determining ``source``/``type``, ``model``
and token-count fields this exporter reads were identical in every case.
This exporter reads ``transcript.jsonl``: it never reads ``tool_calls`` (no
tool-call data is imported in this cut), so the one documented difference
between the two files is irrelevant to anything this exporter stores, and
``transcript.jsonl`` is the smaller, documented-primary file of the pair.

**Role mapping** (``schema.sql``'s ``messages.role`` only ever admits
``'user'``, ``'assistant'``, ``'tool_use'``, ``'tool_result'`` — there is no
``'system'`` role anywhere in this product):

| source         | type               | -> role     | content                              |
|----------------|--------------------|-------------|---------------------------------------|
| ``USER_EXPLICIT`` | ``USER_INPUT``  | ``user``    | text inside ``<USER_REQUEST>...</USER_REQUEST>`` only |
| ``MODEL``      | ``PLANNER_RESPONSE`` | ``assistant`` | verbatim; model/token counts -> message metadata |
| any            | ``SYSTEM_MESSAGE`` | *(excluded)* | not stored; counted in session metadata |
| any            | ``GENERIC``        | *(excluded)* | not stored; counted in session metadata |
| any            | anything else      | *(excluded, logged)* | counted as an unknown type, never merged into a known role |

**Content cleaning**: a ``USER_INPUT`` step's ``content`` wraps the learner's
actual prompt in ``<USER_REQUEST>...</USER_REQUEST>``, typically followed by
one or more sibling blocks the product adds (``<ADDITIONAL_METADATA>``,
``<USER_SETTINGS_CHANGE>``, and potentially others not yet observed). The
extraction rule is "pull out the ``<USER_REQUEST>`` span, discard everything
else by construction" rather than "strip the N named trailing blocks by
name" -- a third wrapper tag (``<USER_SETTINGS_CHANGE>``) was already found
in real data that no prior design anticipated, and a future product update
could add a fourth. Naming each sibling tag would silently leak an
undiscovered one straight into a learner's stored message.

The regex is non-greedy (``.*?``) between the first ``<USER_REQUEST>`` and
``</USER_REQUEST>``, but a plain non-greedy match would wrongly stop at the
FIRST literal ``</USER_REQUEST>`` substring, whether that occurs inside the
learner's own pasted text (truncating their words) or, just as easily, inside
a LATER sibling block's own body (e.g. an ``<ADDITIONAL_METADATA>`` block
that happens to echo or quote a literal ``<USER_REQUEST>...</USER_REQUEST>``
pair) -- in that second case a plain non-greedy match stops too early and a
plain greedy match (the previous design) extends too far, leaking the
sibling block's own content into the learner's stored message. Neither
"always stop at the first occurrence" nor "always stop at the last" is safe
on its own.

Instead, a candidate closing tag is only accepted when it is immediately
followed (after optional whitespace) by either another top-level, ALL-CAPS
wrapper tag or the end of the string -- i.e. the position where the product
itself would start the next block or end the content. That correctly
threads both needles: a literal ``</USER_REQUEST>`` embedded in the
learner's own prompt is *not* followed by a tag-or-EOF boundary, so it is
skipped and the match keeps extending to the real, final closing tag; a
literal pair leaked inside a sibling block's body is also not immediately
followed by a boundary (more of that block's own prose follows), so it is
skipped too, while the REAL closing tag -- always immediately followed by
the next sibling tag or EOF -- is what actually gets matched.
``test_exporter_antigravity.py`` has dedicated cases for both shapes.

A ``USER_INPUT`` step with no ``<USER_REQUEST>`` wrapper at all (observed
nowhere in real data, but not ruled out) is a deliberate decision, not an
oversight: the content is kept verbatim rather than discarded. A learner's
own words must never be dropped because the product omitted an envelope
this exporter expected; "no wrapper" degrading to "no message" would be a
silent data loss bug, and "no wrapper" degrading to "errors out" would turn
one such step into a whole unimportable conversation.

**Metadata** (``project_path``, ``title``, ``updated_at``): looked up from
``conversation_summaries.db`` (SQLite, opened read-only via a ``mode=ro``
URI connection -- this exporter never writes to or checkpoints that
database). ``project_path`` comes from the row's ``workspace_uris`` column,
a JSON-array-as-TEXT holding a single ``file://`` URI; see
:func:`_project_path_from_workspace_uris_json` for the full degrade chain
(empty string, ``[]``, invalid JSON, a non-``file://`` URI, and a
percent-encoded path are all handled -- the known quirk of an
``agy -i`` conversation leaving ``workspace_uris`` as ``""`` is one instance
of the general rule, not a special case).

A missing/locked database or a missing row falls through to the weaker
secondary cache, ``cache/conversation_metadata.json``
(``{"conversations": {"<id>": {"summary": {"Title": ..., "WorkspaceURIs":
[...]}, "last_modified_time": ...}}}``) -- observed, during live probing, to
sometimes go stale without refreshing, so it is read only as a fallback,
never relied on for freshness. Failing both, every one of
``project_path``/``title``/``updated_at`` is ``None``: a metadata lookup
failure never blocks importing the conversation's messages.

**Incremental strategy**: a single fingerprint column
(``sessions.import_fingerprint``), ``"<parser-version>:<file mtime:size>:
<metadata digest>"``. The metadata digest -- a short hash of the resolved
``(project_path, title, updated_at, parent_conversation_id)`` tuple -- is
folded in deliberately: a title or workspace edit in
``conversation_summaries.db`` with the transcript file untouched must still
be picked up on the next export, not skipped because the transcript file's
mtime:size didn't move. The file-fingerprint half is re-verified immediately
before commit (read the whole file, recompute, compare); a mismatch raises
so a transcript that changed mid-read is retried whole on the next run
rather than partially imported.

**Sub-conversations**: ``conversation_summaries.db.parent_conversation_id``
is non-empty for a child/battle-mode run. That id is recorded in the child's
own session metadata; the child still imports as its own independent
session (no precedent anywhere in this codebase for silently merging rows
from two sessions into one).

**Desktop**: Google's documented on-disk layout for Antigravity Desktop is
the same ``brain/<id>/.system_generated/logs/transcript.jsonl`` shape as the
CLI, and this module is written and fixture-tested against that shape --
but it has **not** been run against a real Desktop install (none is
available on the development machine). Desktop is known to sometimes leave
a conversation's transcript empty (a reported persistence bug); this
exporter counts that as ``stats.empty``, the same outcome a genuinely empty
CLI transcript gets, since the two are indistinguishable from the file
alone. Desktop's ``conversations/*.pb`` files are not read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..utils import file_fingerprint
from .base import ExportStats, commit_batch

logger = logging.getLogger(__name__)

#: Bump when the parser changes so unchanged transcripts are re-imported.
PARSER_VERSION = "antigravity-v1"

#: Non-greedy DOTALL match, but only accepts a ``</USER_REQUEST>`` that is
#: immediately followed (after optional whitespace) by either another
#: top-level, ALL-CAPS wrapper tag (``<ADDITIONAL_METADATA>``,
#: ``<USER_SETTINGS_CHANGE>``, or any future one) or the end of the string.
#: See the module docstring's "Content cleaning" section: this correctly
#: resolves both known shapes --
#:   (a) the learner's own prompt contains a literal ``</USER_REQUEST>``
#:       with nothing else following it: the only closing tag satisfying the
#:       lookahead is the real, final one, so the match still extends all
#:       the way to it;
#:   (b) a LATER sibling block's own body happens to contain a literal
#:       ``<USER_REQUEST>...</USER_REQUEST>`` pair (e.g. an
#:       ``<ADDITIONAL_METADATA>`` block echoing earlier conversation text):
#:       the real closing tag is immediately followed by that sibling
#:       block's opening tag, so the non-greedy search stops there and never
#:       extends into the sibling block's body.
_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>(.*?)</USER_REQUEST>(?=\s*(?:<[A-Z_]+>|\Z))", re.DOTALL
)

#: The two (source, type) pairs this product's schema admits as a stored
#: message role. Everything else is excluded by type below.
_ROLE_BY_STEP: dict[tuple[str, str], str] = {
    ("USER_EXPLICIT", "USER_INPUT"): "user",
    ("MODEL", "PLANNER_RESPONSE"): "assistant",
}


def _extract_user_request(content: object) -> str:
    """Pull the learner's own text out of a ``USER_INPUT`` step's content.

    Returns the text inside the first ``<USER_REQUEST>...</USER_REQUEST>``
    span (whitespace-trimmed). When no wrapper is present at all, the raw
    content is kept verbatim -- see the module docstring.
    """
    text = content if isinstance(content, str) else ""
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def _project_path_from_uri(uri: object) -> str | None:
    """Decode one ``file://`` URI to a filesystem path, or ``None``.

    Rejects any non-``file://`` scheme and percent-decodes the path (a
    workspace path containing spaces or other reserved characters is
    percent-encoded in the URI). A malformed URI (e.g. an unbalanced
    IPv6-literal-looking authority such as ``"https://["``) makes
    ``urlparse`` itself raise ``ValueError`` -- caught here so a metadata
    lookup degrades to ``None`` instead of aborting the whole import (the
    module docstring's "a metadata lookup failure never blocks importing
    the conversation's messages").
    """
    if not isinstance(uri, str) or not uri:
        return None
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    if parsed.scheme != "file":
        return None
    return unquote(parsed.path) or None


def _project_path_from_workspace_uris_json(value: object) -> str | None:
    """Decode the DB's ``workspace_uris`` column (JSON-array-as-TEXT).

    Degrades to ``None`` for every malformed shape this column has been
    observed or could reasonably take: an empty string (the known
    ``agy -i`` quirk), ``"[]"``, invalid JSON, a JSON value that isn't a
    non-empty array, or a first entry that isn't a ``file://`` URI.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, list) or not parsed:
        return None
    return _project_path_from_uri(parsed[0])


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _summary_row(db_path: Path, conversation_id: str) -> sqlite3.Row | None:
    """Look up one row from ``conversation_summaries.db``, read-only.

    Returns ``None`` on every failure -- missing file, locked/busy database,
    missing row -- so the caller falls through to the secondary cache. A
    metadata lookup must never raise and never block an import.
    """
    if not db_path.is_file():
        return None
    try:
        # mode=ro: never write, never checkpoint the WAL. timeout=0: fail
        # fast on a busy lock instead of blocking the whole export on
        # another process's write.
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0
        )
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT title, workspace_uris, last_modified_time, "
            "parent_conversation_id, app_data_dir "
            "FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _metadata_from_cache(
    cache_path: Path, conversation_id: str
) -> tuple[str | None, str | None, str | None]:
    """Return ``(project_path, title, updated_at)`` from the secondary cache.

    ``cache/conversation_metadata.json`` is ``{"conversations": {"<id>":
    {"summary": {"Title": ..., "WorkspaceURIs": [...]}, "last_modified_time":
    ...}}}``. Observed during live probing to go stale without refreshing
    across an entire session, so this is read only as a fallback, never for
    freshness. Any missing/malformed shape degrades to ``(None, None, None)``.
    """
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError covers both json.JSONDecodeError (a subclass) and
        # UnicodeDecodeError (also a ValueError subclass, raised by
        # read_text when the cache file is not valid UTF-8) -- neither may
        # block an import, per the degrade chain above.
        return None, None, None
    conversations = data.get("conversations") if isinstance(data, dict) else None
    if not isinstance(conversations, dict):
        return None, None, None
    entry = conversations.get(conversation_id)
    if not isinstance(entry, dict):
        return None, None, None
    summary = entry.get("summary")
    if not isinstance(summary, dict):
        return None, None, None
    uris = summary.get("WorkspaceURIs")
    project_path = (
        _project_path_from_uri(uris[0]) if isinstance(uris, list) and uris else None
    )
    title = _text_or_none(summary.get("Title"))
    updated_at = _text_or_none(entry.get("last_modified_time"))
    return project_path, title, updated_at


def _resolve_metadata(
    summaries_db: Path, cache_path: Path, conversation_id: str
) -> dict[str, str | None]:
    """Resolve project_path/title/updated_at/parent_conversation_id/app_data_dir.

    A found row (even with some null/empty columns) is trusted as-is; the
    fallback to the secondary cache only fires for a missing/locked database
    or a missing row, per the module docstring's degrade chain.
    """
    row = _summary_row(summaries_db, conversation_id)
    if row is not None:
        return {
            "project_path": _project_path_from_workspace_uris_json(
                row["workspace_uris"]
            ),
            "title": _text_or_none(row["title"]),
            "updated_at": _text_or_none(row["last_modified_time"]),
            "parent_conversation_id": _text_or_none(row["parent_conversation_id"]),
            "app_data_dir": _text_or_none(row["app_data_dir"]),
        }
    project_path, title, updated_at = _metadata_from_cache(cache_path, conversation_id)
    return {
        "project_path": project_path,
        "title": title,
        "updated_at": updated_at,
        "parent_conversation_id": None,
        "app_data_dir": None,
    }


def _metadata_digest(metadata: dict[str, str | None]) -> str:
    """Short, order-independent hash of the resolved metadata tuple.

    Folded into the import fingerprint so a metadata-only change (a title or
    workspace edit in ``conversation_summaries.db``, with the transcript
    file untouched) is still picked up on the next export.
    """
    encoded = json.dumps(metadata, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


class AntigravityExporter:
    """Exporter for Antigravity CLI / Desktop session transcripts.

    Registered twice in ``exporters/__init__.py`` -- once per store root --
    with distinct ``source_name``s so the same conversation UUID appearing
    in both stores can never collide (session ids are namespaced by source,
    not just by conversation id; see the module docstring's cross-source
    note and ``final-rulings.md`` R2).
    """

    def __init__(self, source_name: str, root: Path) -> None:
        self._source_name = source_name
        self._root = root

    @property
    def source_name(self) -> str:
        """Unique identifier stored in the ``sessions.source`` column."""
        return self._source_name

    def is_available(self) -> bool:
        """True only when ``<root>/brain`` exists.

        On a machine without the Desktop app (or without ``agy`` ever run),
        this source is silently skipped rather than erroring.
        """
        return (self._root / "brain").is_dir()

    def export_all(
        self, conn: sqlite3.Connection, incremental: bool = True, batch_size: int = 50
    ) -> ExportStats:
        """Export every ``brain/*/.../transcript.jsonl`` conversation.

        One conversation is committed at a time (``batch_size`` is accepted
        for protocol conformance but unused -- each conversation is its own
        small unit of work, the same choice ``KiroCrewExporter`` makes).
        """
        stats = ExportStats()
        if not self.is_available():
            return stats

        summaries_db = self._root / "conversation_summaries.db"
        cache_path = self._root / "cache" / "conversation_metadata.json"

        for transcript in sorted(
            self._root.glob("brain/*/.system_generated/logs/transcript.jsonl")
        ):
            conversation_id = transcript.parents[2].name
            try:
                self._export_conversation(
                    conn,
                    transcript,
                    conversation_id,
                    summaries_db,
                    cache_path,
                    incremental,
                    stats,
                )
            except (OSError, ValueError, TypeError, sqlite3.Error):
                conn.rollback()
                stats.errors += 1
                logger.warning("Unable to import Antigravity transcript %s", transcript)
        return stats

    def _export_conversation(
        self,
        conn: sqlite3.Connection,
        transcript: Path,
        conversation_id: str,
        summaries_db: Path,
        cache_path: Path,
        incremental: bool,
        stats: ExportStats,
    ) -> None:
        session_id = f"{self._source_name}_{conversation_id}"

        if not transcript.is_file() or transcript.stat().st_size == 0:
            stats.empty += 1
            return

        metadata = _resolve_metadata(summaries_db, cache_path, conversation_id)
        digest = _metadata_digest(metadata)

        def file_fp() -> str:
            return file_fingerprint(transcript)

        before = file_fp()
        fingerprint = f"{PARSER_VERSION}:{before}:{digest}"

        existing = conn.execute(
            "SELECT import_fingerprint FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if incremental and existing and existing[0] == fingerprint:
            stats.skipped += 1
            return

        # Read and parse the whole file before writing anything. A line
        # that fails to parse makes the whole conversation unreadable for
        # this run (raised below, caught by the caller's per-conversation
        # except) rather than silently skipped -- a half-written line must
        # not truncate a conversation and still get committed.
        # ``str.splitlines()`` also breaks on form feed, vertical tab, NEL
        # (U+0085), line/paragraph separator and friends -- all valid,
        # unescaped inside a JSON string. JSONL defines one record per
        # ``\n``-delimited line only, so split on literal ``\n`` instead;
        # splitting the whole file this way also naturally handles CRLF
        # (the trailing ``\r`` is inert JSON whitespace that json.loads
        # ignores).
        lines = [
            line
            for line in transcript.read_text(encoding="utf-8").split("\n")
            if line.strip()
        ]
        if not lines:
            stats.empty += 1
            return
        steps = [json.loads(line) for line in lines]

        if file_fp() != before:
            raise ValueError("Source changed while being read; retry export")

        messages: list[dict] = []
        system_message_count = 0
        generic_count = 0
        unknown_type_count = 0
        first_created_at: str | None = None
        last_created_at: str | None = None

        for step in steps:
            if not isinstance(step, dict):
                unknown_type_count += 1
                continue
            step_index = step.get("step_index")
            # Coerced to plain ``str`` (never None) so the (source, type)
            # lookup below always matches ``_ROLE_BY_STEP``'s key type; a
            # missing/non-string field becomes "", which matches no real
            # role and correctly falls through to the unknown-type branch.
            step_source = _text_or_none(step.get("source")) or ""
            step_type = _text_or_none(step.get("type")) or ""
            created_at = _text_or_none(step.get("created_at"))
            if created_at:
                # min()/max() over every parsed timestamp, not first-seen/
                # last-seen by file position: a transcript is append-only,
                # but that says nothing about every line already being in
                # ascending step_index/time order, and a reversed pair here
                # would otherwise store created_at AFTER updated_at.
                if first_created_at is None or created_at < first_created_at:
                    first_created_at = created_at
                if last_created_at is None or created_at > last_created_at:
                    last_created_at = created_at

            role = _ROLE_BY_STEP.get((step_source, step_type))
            if role is None:
                if step_type == "SYSTEM_MESSAGE":
                    system_message_count += 1
                elif step_type == "GENERIC":
                    generic_count += 1
                else:
                    unknown_type_count += 1
                    logger.debug(
                        "Antigravity step with unrecognised (source, type): %r",
                        (step_source, step_type),
                    )
                continue

            if role == "user":
                content = _extract_user_request(step.get("content"))
            else:
                content = step.get("content")
                content = content if isinstance(content, str) else ""

            message_metadata: dict[str, object] = {"step_index": step_index}
            if role == "assistant":
                for key in (
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                ):
                    if key in step:
                        message_metadata[key] = step[key]

            # The message id (and ordering ``seq``) is derived from this
            # message's own position among the role-mapped messages kept so
            # far -- never from the untrusted ``step_index`` field. Two
            # steps sharing a missing or duplicate ``step_index`` (a crash
            # recovery, a retry renumbering, or simply an omitted field) must
            # never collide on id and silently clobber one another via the
            # DB's ON CONFLICT upsert; see codex.py/grok.py for the same
            # enumerate()-based convention. ``step_index`` itself is kept in
            # this message's own metadata for traceability.
            position = len(messages)
            messages.append(
                {
                    "id": f"{session_id}-{position + 1}",
                    "session_id": session_id,
                    "role": role,
                    "content": content,
                    "model": step.get("model") if role == "assistant" else None,
                    "timestamp": created_at,
                    "seq": position,
                    "metadata": json.dumps(message_metadata),
                }
            )

        if not messages:
            stats.empty += 1
            return

        session = {
            "id": session_id,
            "source": self._source_name,
            "project_path": metadata["project_path"],
            "git_branch": None,
            "created_at": first_created_at,
            "updated_at": metadata["updated_at"] or last_created_at,
            "import_fingerprint": fingerprint,
            "metadata": json.dumps(
                {
                    "transcript_path": str(transcript),
                    "title": metadata["title"],
                    "app_data_dir": metadata["app_data_dir"],
                    "parent_conversation_id": metadata["parent_conversation_id"],
                    "system_message_count": system_message_count,
                    "generic_count": generic_count,
                    "unknown_type_count": unknown_type_count,
                }
            ),
            "status": "updated" if existing else "added",
            # Earlier steps never disappear from an append-only transcript,
            # but replace_messages keeps this exporter consistent with every
            # other JSONL-backed one if that ever changes.
            "replace_messages": True,
        }
        commit_batch(conn, [session], messages, stats)
