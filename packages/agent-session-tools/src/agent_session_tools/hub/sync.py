"""PostgreSQL 17 + pgvector hub-and-spoke synchronization operations.

Every command acts only on sessions whose scope the hub may carry, and on rows
that reach such a session: see ``hub/scope.py`` for the rule.
"""

from __future__ import annotations

import logging
import socket
import sqlite3
import struct
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_session_tools.config_loader import (
    get_db_path,
    get_retention_days,
    load_config,
)
from agent_session_tools.context.store import _hash, _json, _now
from agent_session_tools.exporters.native import DEFAULT_MAX_TOOL_EVIDENCE_BYTES
from agent_session_tools.local_maintenance import rekey_evidence_row
from agent_session_tools.migrations import migrate
from agent_session_tools.tiering import _table_exists

from . import scope as scoping
from .schema import HUB_SCHEMA_VERSION, init_hub_schema

logger = logging.getLogger(__name__)


@dataclass
class HubPushStats:
    """Counts from pushing a SQLite spoke to the PostgreSQL hub."""

    node_id: str = ""
    sessions_pushed: int = 0
    messages_pushed: int = 0
    evidence_pushed: int = 0
    evidence_capped: int = 0
    embeddings_pushed: int = 0
    learner_rows_pushed: int = 0
    context_rows_pushed: int = 0
    #: Rows left out because no key leads from them to a session.
    withheld_unscoped: int = 0
    #: In-scope sessions unchanged since the last push that the hub does not
    #: hold; ``full=True`` sends them.
    sessions_missing_on_hub: int = 0
    #: Why nothing was sent; ``None`` when the push ran.
    skipped_reason: str | None = None


@dataclass
class HubPullStats:
    """Counts from pulling a working set from the PostgreSQL hub."""

    node_id: str = ""
    cutoff: str | None = None
    sessions_pulled: int = 0
    messages_pulled: int = 0
    evidence_pulled: int = 0
    learner_rows_pulled: int = 0
    context_rows_pulled: int = 0
    skipped_tombstoned: int = 0
    #: Hub sessions left alone because they exist here outside the allowed scopes.
    skipped_local_scope: int = 0
    #: Why nothing was read; ``None`` when the pull ran.
    skipped_reason: str | None = None


@dataclass
class HubPruneStats:
    """Result of pruning old un-cited sessions in the PostgreSQL hub."""

    days: int = 365
    cutoff: str = ""
    candidates: int = 0
    sessions_deleted: int = 0
    messages_deleted: int = 0
    dry_run: bool = True
    #: Why nothing was considered; ``None`` when the prune ran.
    skipped_reason: str | None = None


@dataclass
class HubStatus:
    """Summary of PostgreSQL hub storage, row counts, and spoke state."""

    schema_version: int = 0
    db_size_bytes: int = 0
    db_size_mb: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    top_tables: list[dict[str, Any]] = field(default_factory=list)
    nodes: list[dict[str, Any]] = field(default_factory=list)
    #: Why the hub was not read; ``None`` when it was.
    skipped_reason: str | None = None


class HubSearchHits(list[dict[str, Any]]):
    """Search hits; ``skipped_reason`` says why the hub was not searched."""

    skipped_reason: str | None = None


def _default_node_id() -> str:
    return socket.gethostname().split(".")[0] or "unknown-node"


def _require_transport(hub_url: str) -> Any:
    """Refuse a missing URL, a missing driver or an unencrypted remote hub.

    Opens no connection. Returns the psycopg module. The scoped commands call
    it first, so a hub URL that must not be used is reported even when nothing
    is in scope.
    """
    if not hub_url or not hub_url.strip():
        raise ValueError(
            "No hub URL configured. Set STUDYLOOP_HUB_URL, pass --hub-url, "
            "or set database.hub_url in config.yaml."
        )
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - verified dynamically
        raise RuntimeError(
            "PostgreSQL hub sync requires psycopg. "
            "Install with: uv pip install 'agent-session-tools[hub]'"
        ) from exc
    from .transport import check_hub_transport

    check_hub_transport(hub_url)
    return psycopg


def _connect_pg(
    hub_url: str, *, connect_timeout: int = 10, autocommit: bool = False
) -> Any:
    """Connect to PostgreSQL hub using psycopg v3 with a clear dependency hint."""
    return _require_transport(hub_url).connect(
        hub_url, connect_timeout=connect_timeout, autocommit=autocommit
    )


def _clean_text(value: Any) -> Any:
    """Strip NUL bytes that SQLite tolerates in TEXT but PostgreSQL rejects."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    return value


def _clean_row(values: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(_clean_text(v) for v in values)


def _sqlite_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _opt_col(cols: set[str], name: str) -> str:
    return name if name in cols else f"NULL AS {name}"


def _sync_key_for(table: str, row: Mapping[str, Any]) -> str:
    """Return existing ``sync_key`` or derive a deterministic hash from natural fields."""
    existing = row.get("sync_key")
    if existing:
        return str(existing)
    natural_fields: dict[str, tuple[str, ...]] = {
        "scrub_log": (
            "session_id",
            "message_id",
            "entity_type",
            "placeholder",
            "scrubbed_at",
        ),
        "teach_back_scores": (
            "concept",
            "topic",
            "session_id",
            "review_type",
            "question_angle",
            "created_at",
        ),
        "parked_topics": ("question", "source", "owner_key", "parked_at"),
        "study_notes": (
            "study_session_id",
            "session_id",
            "title",
            "origin",
            "created_by",
            "created_at",
        ),
    }
    cols = natural_fields[table]
    payload = {c: _clean_text(row.get(c)) for c in cols}
    return _hash(_json(payload))


def _chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _pg_exec_batches(
    pg: Any,
    sql: str,
    rows: list[tuple[Any, ...]],
    *,
    batch_size: int = 500,
    commit_every: int = 10,
) -> int:
    if not rows:
        return 0
    written = 0
    with pg.cursor() as cur:
        for batch_ix, batch in enumerate(_chunked(rows, batch_size), start=1):
            cur.executemany(sql, batch)
            written += len(batch)
            if batch_ix % commit_every == 0:
                pg.commit()
    pg.commit()
    return written


@contextmanager
def _temp_id_table(conn: sqlite3.Connection, ids: set[str]):
    """Stage session IDs into a SQLite temp table for fast join filtering."""
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS _hub_target_sessions (id TEXT PRIMARY KEY)"
    )
    conn.execute("DELETE FROM _hub_target_sessions")
    if ids:
        conn.executemany(
            "INSERT OR IGNORE INTO _hub_target_sessions VALUES (?)",
            [(sid,) for sid in ids],
        )
    try:
        yield "_hub_target_sessions"
    finally:
        conn.execute("DROP TABLE IF EXISTS _hub_target_sessions")


def hub_init(hub_url: str, *, connect_timeout: int = 10) -> int:
    """Create or upgrade PostgreSQL 17 + pgvector hub schema idempotently."""
    with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
        init_hub_schema(pg)
        with pg.cursor() as cur:
            cur.execute("SELECT schema_version FROM hub_meta WHERE id = 1")
            row = cur.fetchone()
            return int(row[0]) if row else HUB_SCHEMA_VERSION


def _hub_identity(hub_url: str) -> str:
    """What ``local_hub_sync_state.hub_url`` stores: a digest, never the URL."""
    return f"sha256:{_hash(hub_url)[:16]}"


def _last_push_at(conn: sqlite3.Connection, hub_url: str) -> str | None:
    """The watermark of the last push to this hub; none for another hub."""
    if not _table_exists(conn, "local_hub_sync_state"):
        return None
    row = conn.execute(
        "SELECT last_push_at, hub_url FROM local_hub_sync_state WHERE id = 1"
    ).fetchone()
    if not row or not row[0] or row[1] != _hub_identity(hub_url):
        return None
    return str(row[0])


def _update_sqlite_hub_state(
    conn: sqlite3.Connection,
    hub_url: str,
    node_id: str,
    *,
    push_at: str | None = None,
    pull_at: str | None = None,
) -> None:
    if not _table_exists(conn, "local_hub_sync_state"):
        return
    redacted_url = _hub_identity(hub_url)
    now = _now()
    with conn:
        conn.execute(
            """
            INSERT INTO local_hub_sync_state (
                id, hub_url, node_id, last_push_at, last_pull_at, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                hub_url = excluded.hub_url,
                node_id = excluded.node_id,
                -- A watermark is kept only while the hub stays the same one.
                last_push_at = COALESCE(excluded.last_push_at, CASE
                    WHEN local_hub_sync_state.hub_url = excluded.hub_url
                    THEN local_hub_sync_state.last_push_at END),
                last_pull_at = COALESCE(excluded.last_pull_at, CASE
                    WHEN local_hub_sync_state.hub_url = excluded.hub_url
                    THEN local_hub_sync_state.last_pull_at END),
                updated_at = excluded.updated_at
            """,
            (redacted_url, node_id, push_at, pull_at, now),
        )


def _fetch_id_set(conn: sqlite3.Connection, table: str, col: str = "id") -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {
        str(r[0])
        for r in conn.execute(f"SELECT {col} FROM {table}")
        if r[0] is not None
    }


def _null_if_missing(val: Any, valid: set[str]) -> Any:
    if val is None:
        return None
    return val if str(val) in valid else None


#: The hub table that holds the object a ``context_retirements`` row names.
_RETIREMENT_TABLES = {
    "session": "sessions",
    "evidence": "context_evidence",
    "assertion": "context_assertions",
    "relation": "context_relations",
    "observation": "context_observations",
    "record": "context_record_owners",
}
#: The local allowed selection that holds the same kind of object.
_RETIREMENT_SELECTIONS = {
    "session": "sessions",
    "evidence": "evidence",
    "assertion": "assertions",
    "relation": "relations",
    "observation": "observations",
    "record": "owners",
}


def _hub_held_ids(
    pg: Any,
    table: str,
    ids: Iterable[str],
    hub_scope: scoping.HubScope | None = None,
) -> set[str]:
    """Which of ``ids`` the hub holds in ``table``.

    With ``hub_scope`` (sessions only) the answer is limited to sessions the hub
    holds inside the scope predicate.
    """
    where, params = "", []
    if hub_scope is not None:
        predicate, params = scoping.pg_session_predicate(hub_scope, "o.id")
        where = " AND " + predicate
    held: set[str] = set()
    with pg.cursor() as cur:
        for batch in _chunked(sorted(ids), 5000):
            cur.execute(
                f"SELECT o.id FROM {table} o WHERE o.id = ANY(%s){where}",
                (batch, *params),
            )
            held.update(str(r[0]) for r in cur.fetchall())
    return held


def _hub_session_states(
    pg: Any, ids: Iterable[str], hub_scope: scoping.HubScope
) -> dict[str, tuple[Any, Any, Any]]:
    """``(content_hash, import_fingerprint, updated_at)`` of each of ``ids`` the
    hub holds inside the scope predicate."""
    predicate, params = scoping.pg_session_predicate(hub_scope, "o.id")
    states: dict[str, tuple[Any, Any, Any]] = {}
    with pg.cursor() as cur:
        for batch in _chunked(sorted(ids), 5000):
            cur.execute(
                "SELECT o.id, o.content_hash, o.import_fingerprint, o.updated_at "
                f"FROM sessions o WHERE o.id = ANY(%s) AND {predicate}",
                (batch, *params),
            )
            states.update({str(r[0]): (r[1], r[2], r[3]) for r in cur.fetchall()})
    return states


def _hub_copy_is_stale(local: tuple[Any, Any, Any], hub: tuple[Any, Any, Any]) -> bool:
    """Whether the hub's copy of a session differs from a local one that is not older.

    A session revised or re-imported without a newer timestamp is behind the
    push watermark for good; comparing the two copies finds it. A hub copy with
    a later ``updated_at`` came from another machine and is left alone.
    """
    local_updated, hub_updated = local[2] or "", hub[2] or ""
    if local_updated < hub_updated:
        return False
    differs = any(
        mine is not None and mine != theirs
        for mine, theirs in zip(local[:2], hub[:2], strict=True)
    )
    return differs or local_updated > hub_updated


def _pg_rows_for_ids(
    cur: Any, sql: str, ids: Iterable[str], *, before: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    """Run ``sql`` (whose last parameter is an id array) over ``ids`` in batches."""
    rows: list[tuple[Any, ...]] = []
    for batch in _chunked(sorted(ids), 5000):
        cur.execute(sql, (*before, batch))
        rows.extend(cur.fetchall())
    return rows


def _reaches_session(
    row: Mapping[str, Any], session_ids: set[str], study_session_ids: set[str]
) -> bool:
    """A parked topic or study note travels with its session.

    One that names no session travels with its study session instead.
    """
    if row.get("session_id") is not None:
        return row["session_id"] in session_ids
    return row.get("study_session_id") in study_session_ids


def _count_unscoped(conn: sqlite3.Connection) -> int:
    """Rows from which no key leads to a session; the hub never carries them."""
    no_anchor = (
        "session_id IS NULL AND (study_session_id IS NULL OR study_session_id IN "
        "(SELECT id FROM study_sessions WHERE session_id IS NULL))"
    )
    total = 0
    for table, where in (
        ("knowledge_bridges", "1"),
        ("practice_attempts", "1"),
        ("card_reviews", "1"),
        ("review_sessions", "1"),
        ("study_progress", "source_session_id IS NULL"),
        ("study_sessions", "session_id IS NULL"),
        ("teach_back_scores", "session_id IS NULL"),
        ("scrub_log", "session_id IS NULL"),
        ("parked_topics", no_anchor),
        ("study_notes", no_anchor),
        (
            "concepts",
            "id NOT IN (SELECT concept_id FROM message_concepts) AND id NOT IN ("
            "SELECT concept_id FROM study_progress WHERE concept_id IS NOT NULL "
            "AND source_session_id IS NOT NULL)",
        ),
        (
            "context_observations",
            "id NOT IN (SELECT observation_id FROM context_observation_session_owners) "
            "AND id NOT IN (SELECT observation_id FROM context_observation_sources)",
        ),
        ("context_record_owners", "session_id IS NULL"),
    ):
        if _table_exists(conn, table):
            total += conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}"
            ).fetchone()[0]
    return total


def hub_push(
    db_path: Path | None,
    hub_url: str,
    *,
    node_id: str | None = None,
    full: bool = False,
    max_tool_bytes: int = DEFAULT_MAX_TOOL_EVIDENCE_BYTES,
    include_embeddings: bool = False,
    batch_size: int = 500,
    connect_timeout: int = 10,
) -> HubPushStats:
    """Push in-scope sessions and the rows that reach them to the PostgreSQL hub.

    Only sessions of an allowed scope are sent, with their messages, evidence,
    context memory and learner rows (``hub/scope.py``). When nothing can be in
    scope the hub is not contacted and ``skipped_reason`` says why. The database
    must be at the current schema: the scope selection reads tables an older
    schema does not have. The local database is only read, apart from the
    one-row push state.

    An incremental push sends sessions at or after the watermark of the last
    push to this hub (the time that push started), and sessions the hub holds
    in a different, not newer, state. The first push to a hub is a full one.
    Learner rows with ``updated_at`` replace the hub's values only when they
    are not older.
    """
    _require_transport(hub_url)
    cfg = load_config()
    effective_node = node_id or _default_node_id()
    stats = HubPushStats(node_id=effective_node)
    hub_scope = scoping.resolve(cfg)
    if hub_scope.reason:
        stats.skipped_reason = hub_scope.reason
        return stats

    resolved_db = Path(db_path) if db_path is not None else get_db_path(cfg)
    if not resolved_db.exists():
        raise FileNotFoundError(f"Database not found: {resolved_db}")

    conn = sqlite3.connect(resolved_db, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        # The scope selection reads through the context store, which requires it.
        conn.execute("PRAGMA foreign_keys=ON")
        # The watermark is the time before the selection, not the time the
        # push ends: a session written while the push runs is at or after it.
        push_started = _now()
        # The selection opens a read transaction: every body below is read from
        # the snapshot the allowed ids were chosen in.
        hub_scope = scoping.select_local(conn, hub_scope)
        if hub_scope.reason:
            stats.skipped_reason = hub_scope.reason
            return stats
        last_push = None if full else _last_push_at(conn, hub_url)

        allowed_sids = scoping.allowed_ids(conn, "sessions")
        if full or not last_push:
            target_sids = set(allowed_sids)
        else:
            target_sids = allowed_sids & {
                str(r[0])
                for r in conn.execute(
                    "SELECT id FROM sessions "
                    "WHERE COALESCE(updated_at, created_at) >= ? "
                    "OR (updated_at IS NULL AND created_at IS NULL)",
                    (last_push,),
                )
            }
        stats.withheld_unscoped = _count_unscoped(conn)
        allowed_scope_names = {allowed.value for allowed in hub_scope.allowed}

        with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
            init_hub_schema(pg)

            if target_sids != allowed_sids:
                # An incremental push sends only changed sessions. A dependent
                # row may name any session that will be on the hub afterwards:
                # a changed one, or an unchanged one the hub already holds.
                unchanged = allowed_sids - target_sids
                hub_states = _hub_session_states(pg, unchanged, hub_scope)
                on_hub = set(hub_states)
                stats.sessions_missing_on_hub = len(unchanged - on_hub)
                # A session behind the watermark whose hub copy differs is
                # sent again (revised or re-imported with an older timestamp).
                sess_cols = _sqlite_cols(conn, "sessions")
                with _temp_id_table(conn, on_hub):
                    target_sids |= {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT s.id, "
                            f"{_opt_col(sess_cols, 'content_hash')}, "
                            f"{_opt_col(sess_cols, 'import_fingerprint')}, s.updated_at "
                            "FROM sessions s JOIN _hub_target_sessions t ON t.id = s.id"
                        )
                        if _hub_copy_is_stale((r[1], r[2], r[3]), hub_states[str(r[0])])
                    }
                with _temp_id_table(conn, target_sids | on_hub) as keep:
                    conn.execute(
                        "DELETE FROM hub_allowed_sessions "
                        f"WHERE id NOT IN (SELECT id FROM {keep})"
                    )
                scoping.close_over_sessions(conn)

            # Everything below is filtered by these sets: a row is sent only
            # when the session it reaches is in ``all_session_ids``.
            all_session_ids = scoping.allowed_ids(conn, "sessions")
            all_message_ids = scoping.allowed_ids(conn, "messages")
            all_evidence_ids = scoping.allowed_ids(conn, "evidence")
            all_assertion_ids = scoping.allowed_ids(conn, "assertions")
            all_relation_ids = scoping.allowed_ids(conn, "relations")
            all_observation_ids = scoping.allowed_ids(conn, "observations")
            all_record_ids = scoping.allowed_ids(conn, "owners")
            all_project_ids = set(hub_scope.project_ids) & _fetch_id_set(
                conn, "context_projects"
            )
            all_study_session_ids = {
                str(r[0])
                for r in conn.execute(
                    "SELECT id FROM study_sessions "
                    "WHERE session_id IN (SELECT id FROM hub_allowed_sessions)"
                )
            }
            # A concept travels when a carried message or progress row names it.
            all_concept_ids = {
                str(r[0])
                for r in conn.execute(
                    "SELECT concept_id FROM message_concepts "
                    "WHERE message_id IN (SELECT id FROM hub_allowed_messages) "
                    "UNION SELECT concept_id FROM study_progress "
                    "WHERE concept_id IS NOT NULL AND source_session_id IN "
                    "(SELECT id FROM hub_allowed_sessions)"
                )
            }
            carried_concept_names = {
                r["name"]
                for r in conn.execute("SELECT id, name FROM concepts")
                if r["id"] in all_concept_ids
            }

            # 1. sessions (anchored rows pushed too even on incremental if needed)
            if target_sids:
                sess_cols = _sqlite_cols(conn, "sessions")
                sess_type_expr = (
                    "s.session_type"
                    if "session_type" in sess_cols
                    else "'work' AS session_type"
                )
                select_sess = (
                    "SELECT s.id, s.source, s.project_path, s.git_branch, s.created_at, "
                    "s.updated_at, s.metadata, "
                    f"{'s.content_hash' if 'content_hash' in sess_cols else 'NULL AS content_hash'}, "
                    f"{'s.import_fingerprint' if 'import_fingerprint' in sess_cols else 'NULL AS import_fingerprint'}, "
                    f"{sess_type_expr} "
                    "FROM sessions s JOIN _hub_target_sessions t ON t.id = s.id"
                )
                with _temp_id_table(conn, target_sids):
                    sess_rows = [
                        _clean_row(
                            (
                                r["id"],
                                r["source"],
                                r["project_path"],
                                r["git_branch"],
                                r["created_at"],
                                r["updated_at"],
                                r["metadata"],
                                r["content_hash"],
                                r["import_fingerprint"],
                                r["session_type"] or "work",
                                effective_node,
                            )
                        )
                        for r in conn.execute(select_sess)
                    ]
                stats.sessions_pushed = _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO sessions (
                        id, source, project_path, git_branch, created_at, updated_at,
                        metadata, content_hash, import_fingerprint, session_type, source_node
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        source = EXCLUDED.source,
                        project_path = COALESCE(EXCLUDED.project_path, sessions.project_path),
                        git_branch = COALESCE(EXCLUDED.git_branch, sessions.git_branch),
                        created_at = COALESCE(sessions.created_at, EXCLUDED.created_at),
                        updated_at = GREATEST(COALESCE(sessions.updated_at, ''), COALESCE(EXCLUDED.updated_at, '')),
                        metadata = COALESCE(EXCLUDED.metadata, sessions.metadata),
                        content_hash = COALESCE(EXCLUDED.content_hash, sessions.content_hash),
                        import_fingerprint = COALESCE(EXCLUDED.import_fingerprint, sessions.import_fingerprint),
                        session_type = COALESCE(EXCLUDED.session_type, sessions.session_type),
                        source_node = COALESCE(sessions.source_node, EXCLUDED.source_node)
                    """,
                    sess_rows,
                    batch_size=batch_size,
                )

                # 2. messages (stream in batches to avoid huge memory use on 350k+ rows)
                msg_cols = _sqlite_cols(conn, "messages")
                select_msg = (
                    "SELECT m.id, m.session_id, m.parent_id, m.role, m.content, m.model, "
                    "m.timestamp, m.metadata, "
                    f"{'m.content_hash' if 'content_hash' in msg_cols else 'NULL AS content_hash'}, "
                    f"{'m.seq' if 'seq' in msg_cols else 'NULL AS seq'} "
                    "FROM messages m JOIN _hub_target_sessions t ON t.id = m.session_id"
                )
                msg_sql = """
                    INSERT INTO messages (
                        id, session_id, parent_id, role, content, model,
                        timestamp, metadata, content_hash, seq
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        parent_id = COALESCE(EXCLUDED.parent_id, messages.parent_id),
                        role = EXCLUDED.role,
                        content = COALESCE(EXCLUDED.content, messages.content),
                        model = COALESCE(EXCLUDED.model, messages.model),
                        timestamp = COALESCE(EXCLUDED.timestamp, messages.timestamp),
                        metadata = COALESCE(EXCLUDED.metadata, messages.metadata),
                        content_hash = COALESCE(EXCLUDED.content_hash, messages.content_hash),
                        seq = COALESCE(EXCLUDED.seq, messages.seq)
                """
                with _temp_id_table(conn, target_sids):
                    cur = conn.execute(select_msg)
                    with pg.cursor() as pg_cur:
                        batches_done = 0
                        while True:
                            chunk = cur.fetchmany(batch_size)
                            if not chunk:
                                break
                            payload = [
                                _clean_row(
                                    (
                                        r["id"],
                                        r["session_id"],
                                        r["parent_id"],
                                        r["role"],
                                        r["content"],
                                        r["model"],
                                        r["timestamp"],
                                        r["metadata"],
                                        r["content_hash"],
                                        r["seq"],
                                    )
                                )
                                for r in chunk
                            ]
                            pg_cur.executemany(msg_sql, payload)
                            stats.messages_pushed += len(payload)
                            batches_done += 1
                            if batches_done % 10 == 0:
                                pg.commit()
                    pg.commit()

                # 3. session child tables
                if _table_exists(conn, "file_references"):
                    with _temp_id_table(conn, target_sids):
                        fref_rows = [
                            _clean_row(
                                (
                                    r["session_id"],
                                    r["message_id"],
                                    r["file_path"],
                                    r["tool_name"],
                                    r["timestamp"],
                                )
                            )
                            for r in conn.execute(
                                "SELECT f.session_id, f.message_id, f.file_path, f.tool_name, f.timestamp "
                                "FROM file_references f JOIN _hub_target_sessions t ON t.id = f.session_id"
                            )
                            if r["message_id"] in all_message_ids
                        ]
                    _pg_exec_batches(
                        pg,
                        """
                        INSERT INTO file_references (session_id, message_id, file_path, tool_name, timestamp)
                        VALUES (%s,%s,%s,%s,%s)
                        ON CONFLICT (message_id, file_path, tool_name) DO UPDATE SET
                            timestamp = COALESCE(EXCLUDED.timestamp, file_references.timestamp)
                        """,
                        fref_rows,
                        batch_size=batch_size,
                    )

                if _table_exists(conn, "session_notes"):
                    with _temp_id_table(conn, target_sids):
                        sn_rows = [
                            _clean_row((r["session_id"], r["notes"], r["updated_at"]))
                            for r in conn.execute(
                                "SELECT n.session_id, n.notes, n.updated_at "
                                "FROM session_notes n JOIN _hub_target_sessions t ON t.id = n.session_id"
                            )
                        ]
                    stats.learner_rows_pushed += _pg_exec_batches(
                        pg,
                        """
                        INSERT INTO session_notes (session_id, notes, updated_at)
                        VALUES (%s,%s,%s)
                        ON CONFLICT (session_id) DO UPDATE SET
                            notes = EXCLUDED.notes,
                            updated_at = COALESCE(EXCLUDED.updated_at, session_notes.updated_at)
                        WHERE COALESCE(EXCLUDED.updated_at, '') >= COALESCE(session_notes.updated_at, '')
                        """,
                        sn_rows,
                        batch_size=batch_size,
                    )

                if _table_exists(conn, "session_tags"):
                    st_cols = _sqlite_cols(conn, "session_tags")
                    with _temp_id_table(conn, target_sids):
                        st_rows = [
                            _clean_row((r["session_id"], r["tag"], r["created_at"]))
                            for r in conn.execute(
                                f"SELECT st.session_id, st.tag, "
                                f"{'st.created_at' if 'created_at' in st_cols else 'NULL AS created_at'} "
                                "FROM session_tags st JOIN _hub_target_sessions t ON t.id = st.session_id"
                            )
                        ]
                    stats.learner_rows_pushed += _pg_exec_batches(
                        pg,
                        """
                        INSERT INTO session_tags (session_id, tag, created_at)
                        VALUES (%s,%s,%s)
                        ON CONFLICT (session_id, tag) DO NOTHING
                        """,
                        st_rows,
                        batch_size=batch_size,
                    )

                if _table_exists(conn, "session_learning_metadata"):
                    with _temp_id_table(conn, target_sids):
                        slm_rows = [
                            _clean_row(
                                (
                                    r["session_id"],
                                    r["topics"],
                                    r["concepts_practiced"],
                                    r["skill_gaps"],
                                    r["assessment_score"],
                                    r["notes"],
                                    r["created_at"],
                                    r["updated_at"],
                                )
                            )
                            for r in conn.execute(
                                "SELECT m.session_id, m.topics, m.concepts_practiced, m.skill_gaps, "
                                "m.assessment_score, m.notes, m.created_at, m.updated_at "
                                "FROM session_learning_metadata m JOIN _hub_target_sessions t ON t.id = m.session_id"
                            )
                        ]
                    stats.learner_rows_pushed += _pg_exec_batches(
                        pg,
                        """
                        INSERT INTO session_learning_metadata (
                            session_id, topics, concepts_practiced, skill_gaps,
                            assessment_score, notes, created_at, updated_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (session_id) DO UPDATE SET
                            topics = COALESCE(EXCLUDED.topics, session_learning_metadata.topics),
                            concepts_practiced = COALESCE(EXCLUDED.concepts_practiced, session_learning_metadata.concepts_practiced),
                            skill_gaps = COALESCE(EXCLUDED.skill_gaps, session_learning_metadata.skill_gaps),
                            assessment_score = COALESCE(EXCLUDED.assessment_score, session_learning_metadata.assessment_score),
                            notes = COALESCE(EXCLUDED.notes, session_learning_metadata.notes),
                            updated_at = COALESCE(EXCLUDED.updated_at, session_learning_metadata.updated_at)
                        WHERE COALESCE(EXCLUDED.updated_at, '') >= COALESCE(session_learning_metadata.updated_at, '')
                        """,
                        slm_rows,
                        batch_size=batch_size,
                    )

                if include_embeddings and _table_exists(conn, "message_embeddings"):
                    emb_sql = """
                        INSERT INTO message_embeddings (
                            message_id, chunk_ix, model, dim, content_sha256,
                            truncated, embedding, created_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s::halfvec,%s)
                        ON CONFLICT (message_id, chunk_ix) DO NOTHING
                    """
                    with _temp_id_table(conn, target_sids):
                        cur = conn.execute(
                            "SELECT e.message_id, e.chunk_ix, e.model, e.dim, "
                            "e.content_sha256, e.truncated, e.embedding, e.created_at "
                            "FROM message_embeddings e "
                            "JOIN messages m ON m.id = e.message_id "
                            "JOIN _hub_target_sessions t ON t.id = m.session_id"
                        )
                        with pg.cursor() as pg_cur:
                            batches_done = 0
                            while True:
                                chunk = cur.fetchmany(batch_size)
                                if not chunk:
                                    break
                                payload = []
                                for r in chunk:
                                    blob = bytes(r["embedding"])
                                    dim = int(r["dim"])
                                    if len(blob) != dim * 4:
                                        continue
                                    vec = struct.unpack(f"<{dim}f", blob)
                                    vec_lit = (
                                        "[" + ",".join(f"{v:.6g}" for v in vec) + "]"
                                    )
                                    payload.append(
                                        _clean_row(
                                            (
                                                r["message_id"],
                                                r["chunk_ix"],
                                                r["model"],
                                                dim,
                                                r["content_sha256"],
                                                r["truncated"],
                                                vec_lit,
                                                r["created_at"],
                                            )
                                        )
                                    )
                                if payload:
                                    pg_cur.executemany(emb_sql, payload)
                                    stats.embeddings_pushed += len(payload)
                                    batches_done += 1
                                    if batches_done % 10 == 0:
                                        pg.commit()
                        pg.commit()

            # 4. Concept graph & global learner tables
            if _table_exists(conn, "concepts"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["name"],
                            r["domain"],
                            r["description"],
                            r["created_at"],
                            r["updated_at"],
                        )
                    )
                    for r in conn.execute(
                        "SELECT id, name, domain, description, created_at, updated_at FROM concepts"
                    )
                    if r["id"] in all_concept_ids
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO concepts (id, name, domain, description, created_at, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        description = COALESCE(EXCLUDED.description, concepts.description),
                        updated_at = COALESCE(EXCLUDED.updated_at, concepts.updated_at)
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "concept_aliases"):
                ca_cols = _sqlite_cols(conn, "concept_aliases")
                rows = [
                    _clean_row((r["alias"], r["concept_id"], r["updated_at"]))
                    for r in conn.execute(
                        f"SELECT alias, concept_id, {'updated_at' if 'updated_at' in ca_cols else 'NULL AS updated_at'} "
                        "FROM concept_aliases"
                    )
                    if r["concept_id"] in all_concept_ids
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO concept_aliases (alias, concept_id, updated_at) VALUES (%s,%s,%s) ON CONFLICT (alias, concept_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "concept_relations"):
                cr_cols = _sqlite_cols(conn, "concept_relations")
                rows = [
                    _clean_row(
                        (
                            r["source_concept_id"],
                            r["target_concept_id"],
                            r["relation_type"],
                            r["confidence"],
                            r["evidence_session_id"],
                            r["evidence_message_id"],
                            r["created_by"],
                            r["created_at"],
                            r["updated_at"],
                        )
                    )
                    for r in conn.execute(
                        "SELECT source_concept_id, target_concept_id, relation_type, confidence, "
                        "evidence_session_id, evidence_message_id, created_by, created_at, "
                        f"{'updated_at' if 'updated_at' in cr_cols else 'NULL AS updated_at'} "
                        "FROM concept_relations"
                    )
                    if r["source_concept_id"] in all_concept_ids
                    and r["target_concept_id"] in all_concept_ids
                    # A relation derived from a session that is not carried
                    # stays here, even when both of its concepts travel.
                    and (
                        r["evidence_session_id"] is None
                        or r["evidence_session_id"] in all_session_ids
                    )
                    and (
                        r["evidence_message_id"] is None
                        or r["evidence_message_id"] in all_message_ids
                    )
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO concept_relations (
                        source_concept_id, target_concept_id, relation_type, confidence,
                        evidence_session_id, evidence_message_id, created_by, created_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (source_concept_id, target_concept_id, relation_type) DO UPDATE SET
                        confidence = GREATEST(COALESCE(concept_relations.confidence, 0), COALESCE(EXCLUDED.confidence, 0)),
                        updated_at = COALESCE(EXCLUDED.updated_at, concept_relations.updated_at)
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "concept_dependencies"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["topic"],
                            r["source_concept"],
                            r["target_concept"],
                            r["relation_type"],
                            r["evidence"],
                            r["source_type"],
                            r["confidence"],
                            r["created_at"],
                            r["updated_at"],
                        )
                    )
                    for r in conn.execute(
                        "SELECT id, topic, source_concept, target_concept, relation_type, "
                        "evidence, source_type, confidence, created_at, updated_at FROM concept_dependencies"
                    )
                    if r["source_concept"] in carried_concept_names
                    and r["target_concept"] in carried_concept_names
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO concept_dependencies (
                        id, topic, source_concept, target_concept, relation_type,
                        evidence, source_type, confidence, created_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (topic, source_concept, target_concept, relation_type) DO UPDATE SET
                        confidence = GREATEST(concept_dependencies.confidence, EXCLUDED.confidence),
                        evidence = COALESCE(EXCLUDED.evidence, concept_dependencies.evidence),
                        updated_at = GREATEST(concept_dependencies.updated_at, EXCLUDED.updated_at)
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "message_concepts") and target_sids:
                mc_cols = _sqlite_cols(conn, "message_concepts")
                with _temp_id_table(conn, target_sids):
                    rows = [
                        _clean_row(
                            (
                                r["message_id"],
                                r["concept_id"],
                                r["confidence"],
                                r["updated_at"],
                            )
                        )
                        for r in conn.execute(
                            f"SELECT mc.message_id, mc.concept_id, mc.confidence, "
                            f"{'mc.updated_at' if 'updated_at' in mc_cols else 'NULL AS updated_at'} "
                            "FROM message_concepts mc "
                            "JOIN messages m ON m.id = mc.message_id "
                            "JOIN _hub_target_sessions t ON t.id = m.session_id"
                        )
                        if r["concept_id"] in all_concept_ids
                    ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO message_concepts (message_id, concept_id, confidence, updated_at)
                    VALUES (%s,%s,%s,%s)
                    ON CONFLICT (message_id, concept_id) DO NOTHING
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "study_progress"):
                sp_cols = _sqlite_cols(conn, "study_progress")
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["topic"],
                            r["concept"],
                            r["confidence"],
                            r["first_seen"],
                            r["last_seen"],
                            r["session_count"],
                            r["notes"],
                            r["created_at"],
                            r["updated_at"],
                            r["last_teachback_score"],
                            r["angles_used"],
                            r["mastery_signals"],
                            _null_if_missing(r["concept_id"], all_concept_ids),
                            r["source_course"],
                            r["source_section"],
                            r["source_publisher"],
                            r["created_by"] or "agent",
                            _null_if_missing(r["source_session_id"], all_session_ids),
                        )
                    )
                    for r in conn.execute(
                        "SELECT id, topic, concept, confidence, first_seen, last_seen, "
                        f"session_count, notes, created_at, updated_at, "
                        f"{_opt_col(sp_cols, 'last_teachback_score')}, {_opt_col(sp_cols, 'angles_used')}, "
                        f"{_opt_col(sp_cols, 'mastery_signals')}, {_opt_col(sp_cols, 'concept_id')}, "
                        f"{_opt_col(sp_cols, 'source_course')}, {_opt_col(sp_cols, 'source_section')}, "
                        f"{_opt_col(sp_cols, 'source_publisher')}, {_opt_col(sp_cols, 'created_by')}, "
                        f"{_opt_col(sp_cols, 'source_session_id')} "
                        "FROM study_progress"
                    )
                    if r["source_session_id"] in all_session_ids
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO study_progress (
                        id, topic, concept, confidence, first_seen, last_seen, session_count,
                        notes, created_at, updated_at, last_teachback_score, angles_used,
                        mastery_signals, concept_id, source_course, source_section,
                        source_publisher, created_by, source_session_id
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        confidence = CASE WHEN EXCLUDED.updated_at >= study_progress.updated_at
                            THEN EXCLUDED.confidence ELSE study_progress.confidence END,
                        last_seen = GREATEST(study_progress.last_seen, EXCLUDED.last_seen),
                        session_count = GREATEST(study_progress.session_count, EXCLUDED.session_count),
                        notes = CASE WHEN EXCLUDED.updated_at >= study_progress.updated_at
                            THEN COALESCE(EXCLUDED.notes, study_progress.notes)
                            ELSE study_progress.notes END,
                        updated_at = GREATEST(study_progress.updated_at, EXCLUDED.updated_at),
                        last_teachback_score = CASE WHEN EXCLUDED.updated_at >= study_progress.updated_at
                            THEN COALESCE(EXCLUDED.last_teachback_score, study_progress.last_teachback_score)
                            ELSE study_progress.last_teachback_score END,
                        angles_used = CASE WHEN EXCLUDED.updated_at >= study_progress.updated_at
                            THEN COALESCE(EXCLUDED.angles_used, study_progress.angles_used)
                            ELSE study_progress.angles_used END,
                        mastery_signals = CASE WHEN EXCLUDED.updated_at >= study_progress.updated_at
                            THEN COALESCE(EXCLUDED.mastery_signals, study_progress.mastery_signals)
                            ELSE study_progress.mastery_signals END
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "study_sessions"):
                ss_cols = _sqlite_cols(conn, "study_sessions")
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            _null_if_missing(r["session_id"], all_session_ids),
                            r["topic"],
                            r["energy_level"],
                            r["started_at"],
                            r["ended_at"],
                            r["duration_minutes"],
                            r["pomodoro_cycles"],
                            r["notes"],
                            r["created_at"],
                            r["persona_hash"],
                            r["win_count"],
                            r["struggle_count"],
                            r["topic_slug"],
                            r["updated_at"],
                        )
                    )
                    for r in conn.execute(
                        "SELECT id, session_id, topic, energy_level, started_at, ended_at, "
                        "duration_minutes, pomodoro_cycles, notes, created_at, "
                        f"{_opt_col(ss_cols, 'persona_hash')}, {_opt_col(ss_cols, 'win_count')}, "
                        f"{_opt_col(ss_cols, 'struggle_count')}, {_opt_col(ss_cols, 'topic_slug')}, "
                        f"{_opt_col(ss_cols, 'updated_at')} FROM study_sessions"
                    )
                    if r["session_id"] in all_session_ids
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO study_sessions (
                        id, session_id, topic, energy_level, started_at, ended_at,
                        duration_minutes, pomodoro_cycles, notes, created_at,
                        persona_hash, win_count, struggle_count, topic_slug, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        ended_at = COALESCE(EXCLUDED.ended_at, study_sessions.ended_at),
                        duration_minutes = COALESCE(EXCLUDED.duration_minutes, study_sessions.duration_minutes),
                        notes = COALESCE(EXCLUDED.notes, study_sessions.notes),
                        updated_at = COALESCE(EXCLUDED.updated_at, study_sessions.updated_at)
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "teach_back_scores"):
                rows = [
                    _clean_row(
                        (
                            _sync_key_for("teach_back_scores", dict(r)),
                            r["concept"],
                            r["topic"],
                            _null_if_missing(r["session_id"], all_session_ids),
                            r["score_accuracy"],
                            r["score_own_words"],
                            r["score_structure"],
                            r["score_depth"],
                            r["score_transfer"],
                            r["review_type"],
                            r["question_angle"],
                            r["notes"],
                            r["created_at"],
                            r["updated_at"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM teach_back_scores")
                    if r["session_id"] in all_session_ids
                ]
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO teach_back_scores (
                        sync_key, concept, topic, session_id, score_accuracy,
                        score_own_words, score_structure, score_depth, score_transfer,
                        review_type, question_angle, notes, created_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (sync_key) DO NOTHING
                    """,
                    rows,
                    batch_size=batch_size,
                )

            # knowledge_bridges, practice_attempts, card_reviews and
            # review_sessions name no session: they are never sent
            # (counted in ``withheld_unscoped``).

            if _table_exists(conn, "parked_topics"):
                rows = []
                for r in conn.execute("SELECT * FROM parked_topics"):
                    d = dict(r)
                    if not _reaches_session(d, all_session_ids, all_study_session_ids):
                        continue
                    rows.append(
                        _clean_row(
                            (
                                _sync_key_for("parked_topics", d),
                                _null_if_missing(
                                    d.get("study_session_id"), all_study_session_ids
                                ),
                                _null_if_missing(d.get("session_id"), all_session_ids),
                                d.get("topic_tag"),
                                d["question"],
                                d.get("context"),
                                d.get("status", "pending"),
                                d.get("scheduled_for"),
                                d.get("resolved_at"),
                                d["parked_at"],
                                d.get("created_by"),
                                d.get("source", "parked"),
                                d.get("tech_area"),
                                d.get("priority"),
                                d.get("park_count", 1),
                                d.get("updated_at"),
                                d.get("notes"),
                                d.get("board_column"),
                                d.get("board_order"),
                                d.get("owner_key", "legacy"),
                            )
                        )
                    )
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO parked_topics (
                        sync_key, study_session_id, session_id, topic_tag, question,
                        context, status, scheduled_for, resolved_at, parked_at,
                        created_by, source, tech_area, priority, park_count, updated_at,
                        notes, board_column, board_order, owner_key
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (sync_key) DO UPDATE SET
                        status = CASE WHEN COALESCE(EXCLUDED.updated_at, '') >= COALESCE(parked_topics.updated_at, '')
                            THEN EXCLUDED.status ELSE parked_topics.status END,
                        resolved_at = CASE WHEN COALESCE(EXCLUDED.updated_at, '') >= COALESCE(parked_topics.updated_at, '')
                            THEN COALESCE(EXCLUDED.resolved_at, parked_topics.resolved_at)
                            ELSE parked_topics.resolved_at END,
                        park_count = GREATEST(parked_topics.park_count, EXCLUDED.park_count),
                        updated_at = CASE WHEN COALESCE(EXCLUDED.updated_at, '') >= COALESCE(parked_topics.updated_at, '')
                            THEN COALESCE(EXCLUDED.updated_at, parked_topics.updated_at)
                            ELSE parked_topics.updated_at END,
                        notes = CASE WHEN COALESCE(EXCLUDED.updated_at, '') >= COALESCE(parked_topics.updated_at, '')
                            THEN COALESCE(EXCLUDED.notes, parked_topics.notes)
                            ELSE parked_topics.notes END
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "study_notes"):
                rows = []
                for r in conn.execute("SELECT * FROM study_notes"):
                    d = dict(r)
                    if not _reaches_session(d, all_session_ids, all_study_session_ids):
                        continue
                    rows.append(
                        _clean_row(
                            (
                                _sync_key_for("study_notes", d),
                                _null_if_missing(
                                    d.get("study_session_id"), all_study_session_ids
                                ),
                                _null_if_missing(d.get("session_id"), all_session_ids),
                                d["title"],
                                d.get("body", ""),
                                d.get("topic"),
                                d.get("kind", "note"),
                                d.get("confidence"),
                                d.get("origin", "body-double"),
                                d.get("status", "active"),
                                d.get("created_by", "web"),
                                d["created_at"],
                                d.get("updated_at"),
                            )
                        )
                    )
                stats.learner_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO study_notes (
                        sync_key, study_session_id, session_id, title, body, topic,
                        kind, confidence, origin, status, created_by, created_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (sync_key) DO UPDATE SET
                        body = EXCLUDED.body,
                        status = EXCLUDED.status,
                        updated_at = COALESCE(EXCLUDED.updated_at, study_notes.updated_at)
                    WHERE COALESCE(EXCLUDED.updated_at, '') >= COALESCE(study_notes.updated_at, '')
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "scrub_log"):
                rows = []
                for r in conn.execute("SELECT * FROM scrub_log"):
                    d = dict(r)
                    if d.get("session_id") not in all_session_ids:
                        continue
                    rows.append(
                        _clean_row(
                            (
                                _sync_key_for("scrub_log", d),
                                _null_if_missing(d.get("session_id"), all_session_ids),
                                _null_if_missing(d.get("message_id"), all_message_ids),
                                d["entity_type"],
                                d["placeholder"],
                                d.get("scrubbed_at"),
                                d.get("updated_at"),
                            )
                        )
                    )
                _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO scrub_log (
                        sync_key, session_id, message_id, entity_type,
                        placeholder, scrubbed_at, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (sync_key) DO NOTHING
                    """,
                    rows,
                    batch_size=batch_size,
                )

            # 5. Context / provenance / observation tables
            if _table_exists(conn, "context_projects"):
                rows = [
                    _clean_row((r["id"], r["scope"], r["policy_id"], r["updated_at"]))
                    for r in conn.execute(
                        "SELECT id, scope, policy_id, updated_at FROM context_projects"
                    )
                    if r["id"] in all_project_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO context_projects (id, scope, policy_id, updated_at)
                    VALUES (%s,%s,%s,%s)
                    ON CONFLICT (id) DO UPDATE SET
                        scope = EXCLUDED.scope,
                        policy_id = EXCLUDED.policy_id,
                        updated_at = GREATEST(context_projects.updated_at, EXCLUDED.updated_at)
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_session_projects") and target_sids:
                with _temp_id_table(conn, target_sids):
                    rows = [
                        _clean_row(
                            (r["session_id"], r["project_id"], r["assignment_kind"])
                        )
                        for r in conn.execute(
                            "SELECT p.session_id, p.project_id, p.assignment_kind "
                            "FROM context_session_projects p JOIN _hub_target_sessions t ON t.id = p.session_id"
                        )
                        if r["project_id"] in all_project_ids
                    ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO context_session_projects (session_id, project_id, assignment_kind)
                    VALUES (%s,%s,%s)
                    ON CONFLICT (session_id) DO UPDATE SET
                        project_id = EXCLUDED.project_id,
                        assignment_kind = EXCLUDED.assignment_kind
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_board_columns"):
                rows = [
                    _clean_row((r["scope"], r["key"], r["name"], r["position"]))
                    for r in conn.execute(
                        "SELECT scope, key, name, position FROM context_board_columns"
                    )
                    if r["scope"] in allowed_scope_names
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO context_board_columns (scope, key, name, position)
                    VALUES (%s,%s,%s,%s)
                    ON CONFLICT (scope, key) DO UPDATE SET
                        name = EXCLUDED.name,
                        position = EXCLUDED.position
                    """,
                    rows,
                    batch_size=batch_size,
                )

            # Protected evidence IDs cannot be trimmed
            protected_ev_ids: set[str] = set()
            if _table_exists(conn, "context_citations"):
                protected_ev_ids.update(
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT evidence_id FROM context_citations"
                    )
                )
            if _table_exists(conn, "context_observation_sources"):
                protected_ev_ids.update(
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT evidence_id FROM context_observation_sources"
                    )
                )

            rekey_map: dict[str, str] = {}
            pushed_ev_ids: set[str] = set(all_evidence_ids)
            ev_sql = """
                INSERT INTO context_evidence (
                    id, source_key, session_id, harness, native_kind, native_locator,
                    parser_version, machine_id, recorded_at, first_captured_at,
                    body, body_sha256, origin, call_id, target, revision, exit_code
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO NOTHING
            """
            if _table_exists(conn, "context_evidence") and target_sids:
                with _temp_id_table(conn, target_sids):
                    cur = conn.execute(
                        "SELECT e.* FROM context_evidence e "
                        "JOIN _hub_target_sessions t ON t.id = e.session_id"
                    )
                    with pg.cursor() as pg_cur:
                        batches_done = 0
                        while True:
                            chunk = cur.fetchmany(batch_size)
                            if not chunk:
                                break
                            payload = []
                            for r in chunk:
                                ev_id = r["id"]
                                if ev_id not in all_evidence_ids:
                                    continue
                                body = r["body"]
                                sha = r["body_sha256"]
                                if max_tool_bytes > 0 and ev_id not in protected_ev_ids:
                                    rekeyed = rekey_evidence_row(r, max_tool_bytes)
                                    if rekeyed is not None:
                                        new_id, body, sha = rekeyed
                                        rekey_map[ev_id] = new_id
                                        ev_id = new_id
                                        pushed_ev_ids.add(new_id)
                                        stats.evidence_capped += 1
                                payload.append(
                                    _clean_row(
                                        (
                                            ev_id,
                                            r["source_key"],
                                            r["session_id"],
                                            r["harness"],
                                            r["native_kind"],
                                            r["native_locator"],
                                            r["parser_version"],
                                            r["machine_id"],
                                            r["recorded_at"],
                                            r["first_captured_at"],
                                            body,
                                            sha,
                                            r["origin"],
                                            r["call_id"],
                                            r["target"],
                                            r["revision"],
                                            r["exit_code"],
                                        )
                                    )
                                )
                            if not payload:
                                continue
                            pg_cur.executemany(ev_sql, payload)
                            stats.evidence_pushed += len(payload)
                            batches_done += 1
                            if batches_done % 10 == 0:
                                pg.commit()
                    pg.commit()

            # Evidence of a session that is not re-sent, which a carried
            # citation or observation source names. The hub may lack the row
            # (it holds a capped copy under another id, or the evidence was
            # captured without a newer session timestamp) and would refuse the
            # citation on its foreign key. Cited and observed evidence is
            # never capped, so the row goes as it is.
            if (
                _table_exists(conn, "context_evidence")
                and target_sids != all_session_ids
            ):
                named = sorted(protected_ev_ids & all_evidence_ids)
                rows = []
                with _temp_id_table(conn, target_sids):
                    for batch in _chunked(named, 500):
                        marks = ",".join("?" * len(batch))
                        rows.extend(
                            _clean_row(tuple(r))
                            for r in conn.execute(
                                "SELECT e.id, e.source_key, e.session_id, e.harness, "
                                "e.native_kind, e.native_locator, e.parser_version, "
                                "e.machine_id, e.recorded_at, e.first_captured_at, e.body, "
                                "e.body_sha256, e.origin, e.call_id, e.target, e.revision, "
                                f"e.exit_code FROM context_evidence e WHERE e.id IN ({marks}) "
                                "AND e.session_id NOT IN (SELECT id FROM _hub_target_sessions)",
                                batch,
                            )
                        )
                stats.evidence_pushed += _pg_exec_batches(
                    pg, ev_sql, rows, batch_size=batch_size
                )

            if _table_exists(conn, "context_native_message_sources") and target_sids:
                nms_sql = """
                    INSERT INTO context_native_message_sources (
                        message_id, evidence_id, rendered_body_sha256
                    ) VALUES (%s,%s,%s)
                    ON CONFLICT (message_id, evidence_id) DO NOTHING
                """
                with _temp_id_table(conn, target_sids):
                    cur = conn.execute(
                        "SELECT n.message_id, n.evidence_id, n.rendered_body_sha256 "
                        "FROM context_native_message_sources n "
                        "JOIN messages m ON m.id = n.message_id "
                        "JOIN _hub_target_sessions t ON t.id = m.session_id"
                    )
                    with pg.cursor() as pg_cur:
                        batches_done = 0
                        while True:
                            chunk = cur.fetchmany(batch_size)
                            if not chunk:
                                break
                            payload = []
                            for r in chunk:
                                mapped_ev = rekey_map.get(
                                    r["evidence_id"], r["evidence_id"]
                                )
                                if mapped_ev in pushed_ev_ids:
                                    payload.append(
                                        _clean_row(
                                            (
                                                r["message_id"],
                                                mapped_ev,
                                                r["rendered_body_sha256"],
                                            )
                                        )
                                    )
                            if payload:
                                pg_cur.executemany(nms_sql, payload)
                                stats.context_rows_pushed += len(payload)
                                batches_done += 1
                                if batches_done % 10 == 0:
                                    pg.commit()
                    pg.commit()

            if _table_exists(conn, "context_assertions"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["statement"],
                            r["proposed_state"],
                            r["proposed_target"],
                            r["generator"],
                            r["created_at"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_assertions")
                    if r["id"] in all_assertion_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_assertions (id, statement, proposed_state, proposed_target, generator, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_citations"):
                rows = [
                    _clean_row(
                        (
                            r["assertion_id"],
                            r["evidence_id"],
                            r["start_offset"],
                            r["end_offset"],
                            r["quote"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_citations")
                    if r["assertion_id"] in all_assertion_ids
                    and r["evidence_id"] in pushed_ev_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_citations (assertion_id, evidence_id, start_offset, end_offset, quote) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (assertion_id, evidence_id, start_offset, end_offset) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_relations"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["from_assertion"],
                            r["to_assertion"],
                            r["relation"],
                            r["proposer"],
                            r["created_at"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_relations")
                    if r["id"] in all_relation_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_relations (id, from_assertion, to_assertion, relation, proposer, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_observations"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["kind"],
                            r["subject"],
                            r["payload"],
                            r["producer"],
                            r["authority"],
                            r["recorded_at"],
                            r["binding_sha256"],
                            r["subject_sha256"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_observations")
                    if r["id"] in all_observation_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    """
                    INSERT INTO context_observations (
                        id, kind, subject, payload, producer, authority,
                        recorded_at, binding_sha256, subject_sha256
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_observation_sources"):
                rows = [
                    _clean_row((r["observation_id"], r["evidence_id"]))
                    for r in conn.execute("SELECT * FROM context_observation_sources")
                    if r["observation_id"] in all_observation_ids
                    and r["evidence_id"] in pushed_ev_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_observation_sources (observation_id, evidence_id) "
                    "VALUES (%s,%s) ON CONFLICT (observation_id, evidence_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_observation_owners"):
                rows = [
                    _clean_row((r["observation_id"], r["project_id"], r["fixed_scope"]))
                    for r in conn.execute("SELECT * FROM context_observation_owners")
                    if r["observation_id"] in all_observation_ids
                    # The owner label is sent only when it is itself in scope.
                    and (r["project_id"] is None or r["project_id"] in all_project_ids)
                    and (
                        r["fixed_scope"] is None
                        or r["fixed_scope"] in allowed_scope_names
                    )
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_observation_owners (observation_id, project_id, fixed_scope) "
                    "VALUES (%s,%s,%s) ON CONFLICT (observation_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_observation_session_owners"):
                rows = [
                    _clean_row((r["observation_id"], r["session_id"]))
                    for r in conn.execute(
                        "SELECT * FROM context_observation_session_owners"
                    )
                    if r["observation_id"] in all_observation_ids
                    and r["session_id"] in all_session_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_observation_session_owners (observation_id, session_id) "
                    "VALUES (%s,%s) ON CONFLICT (observation_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_observation_supersedes"):
                rows = [
                    _clean_row((r["observation_id"], r["previous_id"]))
                    for r in conn.execute(
                        "SELECT * FROM context_observation_supersedes"
                    )
                    if r["observation_id"] in all_observation_ids
                    and r["previous_id"] in all_observation_ids
                ]
                _pg_exec_batches(
                    pg,
                    "INSERT INTO context_observation_supersedes (observation_id, previous_id) "
                    "VALUES (%s,%s) ON CONFLICT (observation_id, previous_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_review_targets"):
                rows = [
                    _clean_row(
                        (
                            r["observation_id"],
                            _null_if_missing(r["assertion_id"], all_assertion_ids),
                            _null_if_missing(r["relation_id"], all_relation_ids),
                            r["target_sha256"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_review_targets")
                    if r["observation_id"] in all_observation_ids
                ]
                _pg_exec_batches(
                    pg,
                    "INSERT INTO context_review_targets (observation_id, assertion_id, relation_id, target_sha256) "
                    "VALUES (%s,%s,%s,%s) ON CONFLICT (observation_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_record_owners"):
                rows = [
                    _clean_row(
                        (
                            r["id"],
                            r["table_name"],
                            r["row_id"],
                            _null_if_missing(r["session_id"], all_session_ids),
                            _null_if_missing(r["project_id"], all_project_ids),
                            r["scope"],
                            r["created_at"],
                        )
                    )
                    for r in conn.execute("SELECT * FROM context_record_owners")
                    if r["id"] in all_record_ids
                ]
                stats.context_rows_pushed += _pg_exec_batches(
                    pg,
                    "INSERT INTO context_record_owners (id, table_name, row_id, session_id, project_id, scope, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_record_study_links"):
                rows = [
                    _clean_row((r["record_id"], r["study_session_id"]))
                    for r in conn.execute("SELECT * FROM context_record_study_links")
                    if r["record_id"] in all_record_ids
                    and r["study_session_id"] in all_study_session_ids
                ]
                _pg_exec_batches(
                    pg,
                    "INSERT INTO context_record_study_links (record_id, study_session_id) "
                    "VALUES (%s,%s) ON CONFLICT (record_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            if _table_exists(conn, "context_record_observations"):
                rows = [
                    _clean_row((r["record_id"], r["observation_id"]))
                    for r in conn.execute("SELECT * FROM context_record_observations")
                    if r["record_id"] in all_record_ids
                    and r["observation_id"] in all_observation_ids
                ]
                _pg_exec_batches(
                    pg,
                    "INSERT INTO context_record_observations (record_id, observation_id) "
                    "VALUES (%s,%s) ON CONFLICT (record_id, observation_id) DO NOTHING",
                    rows,
                    batch_size=batch_size,
                )

            # Deletion records. A tombstone or retirement is sent only for an
            # object the hub already holds (a session: holds inside the scope),
            # so it never announces an object the hub was not allowed to carry.
            control: list[tuple[str, tuple[str, ...], str, list[tuple[Any, ...]]]] = []
            if _table_exists(conn, "context_tombstones"):
                cols = ("session_id", "deletion_id", "deleted_at")
                found = [
                    tuple(r)
                    for r in conn.execute(
                        f"SELECT {', '.join(cols)} FROM context_tombstones"
                    )
                ]
                held = _hub_held_ids(pg, "sessions", {r[0] for r in found}, hub_scope)
                control.append(
                    (
                        "context_tombstones",
                        cols,
                        "session_id",
                        [r for r in found if r[0] in held],
                    )
                )
            if _table_exists(conn, "context_retirements"):
                cols = ("kind", "object_id", "retired_at")
                found = [
                    tuple(r)
                    for r in conn.execute(
                        f"SELECT {', '.join(cols)} FROM context_retirements"
                    )
                ]
                kept: list[tuple[Any, ...]] = []
                for kind, hub_table in _RETIREMENT_TABLES.items():
                    of_kind = [r for r in found if r[0] == kind]
                    held = _hub_held_ids(
                        pg,
                        hub_table,
                        {r[1] for r in of_kind},
                        hub_scope if kind == "session" else None,
                    )
                    kept.extend(r for r in of_kind if r[1] in held)
                control.append(("context_retirements", cols, "kind, object_id", kept))
            if _table_exists(conn, "context_annotation_retirements"):
                cols = ("session_id", "kind")
                control.append(
                    (
                        "context_annotation_retirements",
                        cols,
                        "session_id, kind",
                        [
                            tuple(r)
                            for r in conn.execute(
                                "SELECT session_id, kind FROM context_annotation_retirements"
                            )
                            if r["session_id"] in all_session_ids
                        ],
                    )
                )
            if _table_exists(conn, "context_observation_tombstones"):
                cols = ("observation_id", "deleted_at")
                found = [
                    tuple(r)
                    for r in conn.execute(
                        "SELECT observation_id, deleted_at FROM context_observation_tombstones"
                    )
                ]
                held = _hub_held_ids(pg, "context_observations", {r[0] for r in found})
                control.append(
                    (
                        "context_observation_tombstones",
                        cols,
                        "observation_id",
                        [r for r in found if r[0] in held],
                    )
                )
            if _table_exists(conn, "context_observation_retired_subjects"):
                # A retired subject travels with a carried observation of that subject.
                carried_subjects = {
                    r["subject_sha256"]
                    for r in conn.execute(
                        "SELECT id, subject_sha256 FROM context_observations"
                    )
                    if r["id"] in all_observation_ids
                }
                control.append(
                    (
                        "context_observation_retired_subjects",
                        ("subject_sha256",),
                        "subject_sha256",
                        [
                            tuple(r)
                            for r in conn.execute(
                                "SELECT subject_sha256 FROM context_observation_retired_subjects"
                            )
                            if r["subject_sha256"] in carried_subjects
                        ],
                    )
                )
            for tbl_name, cols, pk, found in control:
                placeholders = ",".join(["%s"] * len(cols))
                _pg_exec_batches(
                    pg,
                    f"INSERT INTO {tbl_name} ({', '.join(cols)}) VALUES ({placeholders}) "
                    f"ON CONFLICT ({pk}) DO NOTHING",
                    [_clean_row(r) for r in found],
                    batch_size=batch_size,
                )

            # Update spoke registry on the hub
            ret_days = get_retention_days(cfg)
            if _table_exists(conn, "local_retention_state"):
                r_row = conn.execute(
                    "SELECT retention_days FROM local_retention_state WHERE id = 1"
                ).fetchone()
                if r_row and r_row[0]:
                    ret_days = int(r_row[0])

            with pg.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO hub_nodes (
                        node_id, hostname, retention_days, last_push_at, sessions_pushed, updated_at
                    ) VALUES (%s, %s, %s, now(), %s, now())
                    ON CONFLICT (node_id) DO UPDATE SET
                        hostname = EXCLUDED.hostname,
                        retention_days = COALESCE(EXCLUDED.retention_days, hub_nodes.retention_days),
                        last_push_at = now(),
                        sessions_pushed = hub_nodes.sessions_pushed + EXCLUDED.sessions_pushed,
                        updated_at = now()
                    """,
                    (
                        effective_node,
                        socket.gethostname(),
                        ret_days,
                        stats.sessions_pushed,
                    ),
                )
            pg.commit()

        # End the read transaction before the one-row state write.
        conn.commit()
        _update_sqlite_hub_state(conn, hub_url, effective_node, push_at=push_started)
    finally:
        conn.close()

    return stats


def _not_retired_on_hub(kind: str, column: str) -> str:
    """SQL for a hub query: leave out an object the hub records as retired.

    The hub keeps the row of a retired object. A spoke that held the object
    learns of the retirement; one that never held it must not receive the row.
    """
    assert kind in _RETIREMENT_TABLES
    return (
        "AND NOT EXISTS (SELECT 1 FROM context_retirements gone "
        f"WHERE gone.kind = '{kind}' AND gone.object_id = {column})"
    )


def _effective_pull_cutoff(
    conn: sqlite3.Connection,
    *,
    days: int | None,
    full: bool,
    cfg: dict[str, Any],
) -> str | None:
    if full:
        return None
    pruned_before: str | None = None
    if _table_exists(conn, "local_retention_state"):
        row = conn.execute(
            "SELECT retention_days, pruned_before FROM local_retention_state WHERE id = 1"
        ).fetchone()
        if row:
            if days is None and row["retention_days"]:
                days = int(row["retention_days"])
            pruned_before = row["pruned_before"]
    if days is None:
        days = get_retention_days(cfg)
    cutoff = (
        (datetime.now(UTC) - timedelta(days=days)).isoformat()
        if days is not None
        else None
    )
    if pruned_before and cutoff:
        return max(cutoff, pruned_before)
    return cutoff or pruned_before


def hub_pull(
    db_path: Path | None,
    hub_url: str,
    *,
    node_id: str | None = None,
    days: int | None = None,
    full: bool = False,
    batch_size: int = 500,
    connect_timeout: int = 10,
) -> HubPullStats:
    """Pull in-scope working-set sessions and the rows that reach them into SQLite.

    A hub session is read only when the hub holds it inside the scope
    (``hub/scope.py``), and never when it exists here outside the allowed
    scopes. Dependent rows are read only for the sessions pulled in this run.
    The hub's project table is not imported: a project and its scope are
    defined by the local policy alone.

    A message held here keeps its body (it may have been scrubbed since the
    hub received it), learner rows with ``updated_at`` take the hub's values
    only when those are not older, and an object the hub records as retired is
    not imported.
    """
    _require_transport(hub_url)
    cfg = load_config()
    resolved_db = Path(db_path) if db_path is not None else get_db_path(cfg)
    effective_node = node_id or _default_node_id()
    stats = HubPullStats(node_id=effective_node)
    hub_scope = scoping.resolve(cfg)
    if hub_scope.reason:
        stats.skipped_reason = hub_scope.reason
        return stats

    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    need_init = not resolved_db.exists() or resolved_db.stat().st_size == 0
    if not need_init:
        probe = sqlite3.connect(resolved_db, timeout=30.0)
        try:
            need_init = not _table_exists(probe, "sessions")
        finally:
            probe.close()
    if need_init:
        from agent_session_tools.export_sessions import init_db

        conn = init_db(str(resolved_db))
    else:
        conn = sqlite3.connect(resolved_db, timeout=30.0)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        migrate(conn)
    conn.row_factory = sqlite3.Row
    try:
        # The scope selection reads through the context store, which requires it.
        conn.execute("PRAGMA foreign_keys=ON")
        hub_scope = scoping.select_local(conn, hub_scope)
        if hub_scope.reason:
            stats.skipped_reason = hub_scope.reason
            return stats
        # What this database holds inside the allowed scopes. Deletion records
        # are read for these objects only, and a hub session that exists here
        # outside them is left alone.
        local_allowed = {
            name: scoping.allowed_ids(conn, name) for name in scoping.SELECTIONS
        }
        local_outside = _fetch_id_set(conn, "sessions") - local_allowed["sessions"]
        # End the read transaction: the writes below start their own.
        conn.commit()

        cutoff = _effective_pull_cutoff(conn, days=days, full=full, cfg=cfg)
        stats.cutoff = cutoff

        local_tombstones = {
            r[0] for r in conn.execute("SELECT session_id FROM context_tombstones")
        }
        # A retired identity cannot be inserted again (schema 41 refuses it).
        retired: dict[str, set[str]] = {kind: set() for kind in _RETIREMENT_TABLES}
        for kind, object_id in conn.execute(
            "SELECT kind, object_id FROM context_retirements"
        ):
            retired.setdefault(kind, set()).add(object_id)
        forgotten_observations = {
            r[0]
            for r in conn.execute(
                "SELECT observation_id FROM context_observation_tombstones"
            )
        }
        predicate, predicate_params = scoping.pg_session_predicate(hub_scope, "s.id")

        with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
            with pg.cursor() as cur:
                # 1. Tombstones of sessions held here inside the allowed scopes
                pg_tombstones = _pg_rows_for_ids(
                    cur,
                    "SELECT session_id, deletion_id, deleted_at FROM context_tombstones "
                    "WHERE session_id = ANY(%s)",
                    local_allowed["sessions"],
                )
                for sid, _del_id, _del_at in pg_tombstones:
                    local_tombstones.add(sid)

                # Determine target sessions from Postgres. Anchors are in-scope
                # sessions that learner rows or citations name: they are pulled
                # whatever their age.
                anchor_sids: set[str] = set()
                for q in (
                    "SELECT DISTINCT source_session_id FROM study_progress WHERE source_session_id IS NOT NULL",
                    "SELECT DISTINCT session_id FROM study_sessions WHERE session_id IS NOT NULL",
                    "SELECT DISTINCT session_id FROM teach_back_scores WHERE session_id IS NOT NULL",
                    "SELECT DISTINCT session_id FROM parked_topics WHERE session_id IS NOT NULL",
                    "SELECT DISTINCT session_id FROM study_notes WHERE session_id IS NOT NULL",
                    "SELECT DISTINCT session_id FROM context_observation_session_owners",
                    "SELECT DISTINCT session_id FROM context_record_owners WHERE session_id IS NOT NULL",
                    "SELECT DISTINCT e.session_id FROM context_evidence e "
                    "WHERE EXISTS (SELECT 1 FROM context_citations c WHERE c.evidence_id = e.id) "
                    "OR EXISTS (SELECT 1 FROM context_observation_sources o WHERE o.evidence_id = e.id)",
                ):
                    cur.execute(
                        f"SELECT anchor.sid FROM ({q}) AS anchor(sid) "
                        f"JOIN sessions s ON s.id = anchor.sid WHERE {predicate}",
                        predicate_params,
                    )
                    anchor_sids.update(r[0] for r in cur.fetchall() if r[0])

                select_sessions = (
                    "SELECT s.id, s.source, s.project_path, s.git_branch, s.created_at, "
                    "s.updated_at, s.metadata, s.content_hash, s.import_fingerprint, "
                    f"s.session_type FROM sessions s WHERE {predicate}"
                )
                if cutoff is None:
                    cur.execute(select_sessions, predicate_params)
                else:
                    cur.execute(
                        select_sessions
                        + " AND (COALESCE(s.updated_at, s.created_at) >= %s "
                        "OR (s.updated_at IS NULL AND s.created_at IS NULL) "
                        "OR s.id = ANY(%s))",
                        (*predicate_params, cutoff, list(anchor_sids) or [""]),
                    )
                all_pg_sessions = cur.fetchall()

            target_sessions = []
            for row in all_pg_sessions:
                if row[0] in local_tombstones:
                    stats.skipped_tombstoned += 1
                    continue
                if row[0] in local_outside:
                    stats.skipped_local_scope += 1
                    continue
                target_sessions.append(row)
            target_sids = [r[0] for r in target_sessions]

            # Apply in SQLite using ON CONFLICT DO UPDATE (never INSERT OR REPLACE)
            with conn:
                if pg_tombstones:
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_tombstones (session_id, deletion_id, deleted_at) VALUES (?,?,?)",
                        pg_tombstones,
                    )

                if target_sessions:
                    for batch in _chunked(target_sessions, batch_size):
                        conn.executemany(
                            """
                            INSERT INTO sessions (
                                id, source, project_path, git_branch, created_at, updated_at,
                                metadata, content_hash, import_fingerprint, session_type
                            ) VALUES (?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(id) DO UPDATE SET
                                project_path = COALESCE(excluded.project_path, sessions.project_path),
                                git_branch = COALESCE(excluded.git_branch, sessions.git_branch),
                                created_at = COALESCE(sessions.created_at, excluded.created_at),
                                updated_at = CASE
                                    WHEN COALESCE(excluded.updated_at, '') >= COALESCE(sessions.updated_at, '')
                                    THEN excluded.updated_at ELSE sessions.updated_at END,
                                metadata = COALESCE(excluded.metadata, sessions.metadata),
                                content_hash = COALESCE(excluded.content_hash, sessions.content_hash),
                                import_fingerprint = COALESCE(excluded.import_fingerprint, sessions.import_fingerprint),
                                session_type = COALESCE(excluded.session_type, sessions.session_type)
                            """,
                            batch,
                        )
                    stats.sessions_pulled = len(target_sessions)

                # Messages & session child tables for target_sids
                with pg.cursor() as cur:
                    for sid_batch in _chunked(target_sids, 500):
                        cur.execute(
                            "SELECT id, session_id, parent_id, role, content, model, "
                            "timestamp, metadata, content_hash, seq "
                            "FROM messages WHERE session_id = ANY(%s)",
                            (sid_batch,),
                        )
                        while True:
                            chunk = cur.fetchmany(batch_size)
                            if not chunk:
                                break
                            conn.executemany(
                                """
                                INSERT INTO messages (
                                    id, session_id, parent_id, role, content, model,
                                    timestamp, metadata, content_hash, seq
                                ) VALUES (?,?,?,?,?,?,?,?,?,?)
                                -- A message held here keeps its own body: it
                                -- may have been scrubbed after the hub got it.
                                -- The hub only fills what is missing here, and
                                -- only for a message of the same session.
                                ON CONFLICT(id) DO UPDATE SET
                                    parent_id = COALESCE(messages.parent_id, excluded.parent_id),
                                    content = COALESCE(messages.content, excluded.content),
                                    model = COALESCE(messages.model, excluded.model),
                                    timestamp = COALESCE(messages.timestamp, excluded.timestamp),
                                    metadata = COALESCE(messages.metadata, excluded.metadata),
                                    content_hash = COALESCE(messages.content_hash, excluded.content_hash),
                                    seq = COALESCE(messages.seq, excluded.seq)
                                WHERE messages.session_id = excluded.session_id
                                """,
                                chunk,
                            )
                            stats.messages_pulled += len(chunk)

                        cur.execute(
                            "SELECT f.session_id, f.message_id, f.file_path, f.tool_name, f.timestamp "
                            "FROM file_references f JOIN messages m ON m.id = f.message_id "
                            "WHERE f.session_id = ANY(%s) AND m.session_id = f.session_id",
                            (sid_batch,),
                        )
                        frefs = cur.fetchall()
                        if frefs:
                            conn.executemany(
                                """
                                INSERT INTO file_references (session_id, message_id, file_path, tool_name, timestamp)
                                VALUES (?,?,?,?,?)
                                ON CONFLICT(message_id, file_path, tool_name) DO UPDATE SET
                                    timestamp = COALESCE(excluded.timestamp, file_references.timestamp)
                                """,
                                frefs,
                            )

                        cur.execute(
                            "SELECT session_id, notes, updated_at FROM session_notes WHERE session_id = ANY(%s)",
                            (sid_batch,),
                        )
                        snotes = cur.fetchall()
                        if snotes:
                            conn.executemany(
                                """
                                INSERT INTO session_notes (session_id, notes, updated_at)
                                VALUES (?,?,?)
                                ON CONFLICT(session_id) DO UPDATE SET
                                    notes = excluded.notes,
                                    updated_at = COALESCE(excluded.updated_at, session_notes.updated_at)
                                WHERE COALESCE(excluded.updated_at, '') >= COALESCE(session_notes.updated_at, '')
                                """,
                                snotes,
                            )
                            stats.learner_rows_pulled += len(snotes)

                        cur.execute(
                            "SELECT session_id, tag, created_at FROM session_tags WHERE session_id = ANY(%s)",
                            (sid_batch,),
                        )
                        stags = cur.fetchall()
                        if stags:
                            conn.executemany(
                                "INSERT OR IGNORE INTO session_tags (session_id, tag, created_at) VALUES (?,?,?)",
                                stags,
                            )
                            stats.learner_rows_pulled += len(stags)

                        cur.execute(
                            "SELECT session_id, topics, concepts_practiced, skill_gaps, "
                            "assessment_score, notes, created_at, updated_at "
                            "FROM session_learning_metadata WHERE session_id = ANY(%s)",
                            (sid_batch,),
                        )
                        slms = cur.fetchall()
                        if slms:
                            conn.executemany(
                                """
                                INSERT INTO session_learning_metadata (
                                    session_id, topics, concepts_practiced, skill_gaps,
                                    assessment_score, notes, created_at, updated_at
                                ) VALUES (?,?,?,?,?,?,?,?)
                                ON CONFLICT(session_id) DO UPDATE SET
                                    topics = COALESCE(excluded.topics, session_learning_metadata.topics),
                                    concepts_practiced = COALESCE(excluded.concepts_practiced, session_learning_metadata.concepts_practiced),
                                    skill_gaps = COALESCE(excluded.skill_gaps, session_learning_metadata.skill_gaps),
                                    assessment_score = COALESCE(excluded.assessment_score, session_learning_metadata.assessment_score),
                                    notes = COALESCE(excluded.notes, session_learning_metadata.notes),
                                    updated_at = COALESCE(excluded.updated_at, session_learning_metadata.updated_at)
                                WHERE COALESCE(excluded.updated_at, '') >= COALESCE(session_learning_metadata.updated_at, '')
                                """,
                                slms,
                            )
                            stats.learner_rows_pulled += len(slms)

                        if _table_exists(conn, "context_evidence"):
                            cur.execute(
                                "SELECT id, source_key, session_id, harness, native_kind, native_locator, "
                                "parser_version, machine_id, recorded_at, first_captured_at, "
                                "body, body_sha256, origin, call_id, target, revision, exit_code "
                                "FROM context_evidence e WHERE session_id = ANY(%s) "
                                + _not_retired_on_hub("evidence", "e.id"),
                                (sid_batch,),
                            )
                            while True:
                                chunk = cur.fetchmany(batch_size)
                                if not chunk:
                                    break
                                chunk = [
                                    r for r in chunk if r[0] not in retired["evidence"]
                                ]
                                conn.executemany(
                                    "INSERT OR IGNORE INTO context_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    chunk,
                                )
                                stats.evidence_pulled += len(chunk)

                        if _table_exists(conn, "context_native_message_sources"):
                            cur.execute(
                                "SELECT n.message_id, n.evidence_id, n.rendered_body_sha256 "
                                "FROM context_native_message_sources n "
                                "JOIN messages m ON m.id = n.message_id "
                                "JOIN context_evidence e ON e.id = n.evidence_id "
                                "WHERE m.session_id = ANY(%s) AND e.session_id = m.session_id "
                                + _not_retired_on_hub("evidence", "e.id"),
                                (sid_batch,),
                            )
                            nms = [
                                r
                                for r in cur.fetchall()
                                if r[1] not in retired["evidence"]
                            ]
                            if nms:
                                conn.executemany(
                                    "INSERT OR IGNORE INTO context_native_message_sources VALUES (?,?,?)",
                                    nms,
                                )
                                stats.context_rows_pulled += len(nms)

                # Concepts & learner rows that reach a session pulled above
                concept_id_map: dict[str, str] = {}
                concept_names: set[str] = set()
                with pg.cursor() as cur:
                    if _table_exists(conn, "concepts"):
                        cur.execute(
                            "SELECT c.id, c.name, c.domain, c.description, c.created_at, c.updated_at "
                            "FROM concepts c WHERE EXISTS ("
                            "SELECT 1 FROM message_concepts mc JOIN messages m ON m.id = mc.message_id "
                            "WHERE mc.concept_id = c.id AND m.session_id = ANY(%s)) "
                            "OR EXISTS (SELECT 1 FROM study_progress sp "
                            "WHERE sp.concept_id = c.id AND sp.source_session_id = ANY(%s))",
                            (target_sids, target_sids),
                        )
                        for cid, name, domain, desc, cat, uat in cur.fetchall():
                            concept_names.add(name)
                            existing = conn.execute(
                                "SELECT id FROM concepts WHERE id = ? OR (name = ? AND domain = ?)",
                                (cid, name, domain),
                            ).fetchone()
                            if existing:
                                local_cid = str(existing[0])
                                concept_id_map[cid] = local_cid
                                conn.execute(
                                    "UPDATE concepts SET description = COALESCE(?, description), "
                                    "updated_at = COALESCE(?, updated_at) WHERE id = ?",
                                    (desc, uat, local_cid),
                                )
                            else:
                                concept_id_map[cid] = cid
                                conn.execute(
                                    "INSERT INTO concepts (id, name, domain, description, created_at, updated_at) "
                                    "VALUES (?,?,?,?,?,?)",
                                    (cid, name, domain, desc, cat, uat),
                                )
                            stats.learner_rows_pulled += 1

                    if _table_exists(conn, "concept_aliases"):
                        cur.execute(
                            "SELECT alias, concept_id, updated_at FROM concept_aliases "
                            "WHERE concept_id = ANY(%s)",
                            (list(concept_id_map),),
                        )
                        aliases = [
                            (a, concept_id_map.get(c, c), u)
                            for a, c, u in cur.fetchall()
                        ]
                        conn.executemany(
                            "INSERT OR IGNORE INTO concept_aliases (alias, concept_id, updated_at) VALUES (?,?,?)",
                            aliases,
                        )
                        stats.learner_rows_pulled += len(aliases)

                    if _table_exists(conn, "concept_relations"):
                        cur.execute(
                            "SELECT source_concept_id, target_concept_id, relation_type, confidence, "
                            "evidence_session_id, evidence_message_id, created_by, created_at, updated_at "
                            "FROM concept_relations "
                            "WHERE source_concept_id = ANY(%s) AND target_concept_id = ANY(%s)",
                            (list(concept_id_map), list(concept_id_map)),
                        )
                        local_sids = _fetch_id_set(conn, "sessions")
                        local_mids = _fetch_id_set(conn, "messages")
                        for (
                            sc,
                            tc,
                            rt,
                            conf,
                            esid,
                            emid,
                            cb,
                            cat,
                            uat,
                        ) in cur.fetchall():
                            sc_local = concept_id_map.get(sc, sc)
                            tc_local = concept_id_map.get(tc, tc)
                            conn.execute(
                                """
                                INSERT INTO concept_relations (
                                    source_concept_id, target_concept_id, relation_type, confidence,
                                    evidence_session_id, evidence_message_id, created_by, created_at, updated_at
                                ) VALUES (?,?,?,?,?,?,?,?,?)
                                ON CONFLICT(source_concept_id, target_concept_id, relation_type) DO UPDATE SET
                                    confidence = MAX(COALESCE(concept_relations.confidence, 0), COALESCE(excluded.confidence, 0)),
                                    updated_at = COALESCE(excluded.updated_at, concept_relations.updated_at)
                                """,
                                (
                                    sc_local,
                                    tc_local,
                                    rt,
                                    conf,
                                    esid if esid in local_sids else None,
                                    emid if emid in local_mids else None,
                                    cb,
                                    cat,
                                    uat,
                                ),
                            )
                            stats.learner_rows_pulled += 1

                    if _table_exists(conn, "concept_dependencies"):
                        cur.execute(
                            "SELECT id, topic, source_concept, target_concept, relation_type, "
                            "evidence, source_type, confidence, created_at, updated_at FROM concept_dependencies "
                            "WHERE source_concept = ANY(%s) AND target_concept = ANY(%s)",
                            (sorted(concept_names), sorted(concept_names)),
                        )
                        for r in cur.fetchall():
                            existing = conn.execute(
                                "SELECT id FROM concept_dependencies WHERE id = ? OR "
                                "(topic = ? AND source_concept = ? AND target_concept = ? AND relation_type = ?)",
                                (r[0], r[1], r[2], r[3], r[4]),
                            ).fetchone()
                            if existing:
                                conn.execute(
                                    "UPDATE concept_dependencies SET confidence = MAX(confidence, ?), "
                                    "evidence = COALESCE(?, evidence), updated_at = MAX(updated_at, ?) WHERE id = ?",
                                    (r[7], r[5], r[9], existing[0]),
                                )
                            else:
                                conn.execute(
                                    "INSERT INTO concept_dependencies VALUES (?,?,?,?,?,?,?,?,?,?)",
                                    r,
                                )
                            stats.learner_rows_pulled += 1

                    local_sids = _fetch_id_set(conn, "sessions")
                    if _table_exists(conn, "study_progress"):
                        cur.execute(
                            "SELECT id, topic, concept, confidence, first_seen, last_seen, session_count, "
                            "notes, created_at, updated_at, last_teachback_score, angles_used, mastery_signals, "
                            "concept_id, source_course, source_section, source_publisher, created_by, source_session_id "
                            "FROM study_progress WHERE source_session_id = ANY(%s)",
                            (target_sids,),
                        )
                        for r in cur.fetchall():
                            row_list = list(r)
                            if row_list[13]:
                                row_list[13] = concept_id_map.get(
                                    row_list[13], row_list[13]
                                )
                            if row_list[18] and row_list[18] not in local_sids:
                                row_list[18] = None
                            conn.execute(
                                """
                                INSERT INTO study_progress (
                                    id, topic, concept, confidence, first_seen, last_seen, session_count,
                                    notes, created_at, updated_at, last_teachback_score, angles_used,
                                    mastery_signals, concept_id, source_course, source_section,
                                    source_publisher, created_by, source_session_id
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                ON CONFLICT(id) DO UPDATE SET
                                    confidence = CASE WHEN excluded.updated_at >= study_progress.updated_at
                                        THEN excluded.confidence ELSE study_progress.confidence END,
                                    last_seen = MAX(study_progress.last_seen, excluded.last_seen),
                                    session_count = MAX(study_progress.session_count, excluded.session_count),
                                    notes = CASE WHEN excluded.updated_at >= study_progress.updated_at
                                        THEN COALESCE(excluded.notes, study_progress.notes)
                                        ELSE study_progress.notes END,
                                    updated_at = MAX(study_progress.updated_at, excluded.updated_at)
                                """,
                                row_list,
                            )
                            stats.learner_rows_pulled += 1

                    if _table_exists(conn, "study_sessions"):
                        cur.execute(
                            "SELECT id, session_id, topic, energy_level, started_at, ended_at, "
                            "duration_minutes, pomodoro_cycles, notes, created_at, persona_hash, "
                            "win_count, struggle_count, topic_slug, updated_at FROM study_sessions "
                            "WHERE session_id = ANY(%s)",
                            (target_sids,),
                        )
                        for r in cur.fetchall():
                            row_list = list(r)
                            if row_list[1] and row_list[1] not in local_sids:
                                row_list[1] = None
                            conn.execute(
                                """
                                INSERT INTO study_sessions (
                                    id, session_id, topic, energy_level, started_at, ended_at,
                                    duration_minutes, pomodoro_cycles, notes, created_at,
                                    persona_hash, win_count, struggle_count, topic_slug, updated_at
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                ON CONFLICT(id) DO UPDATE SET
                                    ended_at = COALESCE(excluded.ended_at, study_sessions.ended_at),
                                    duration_minutes = COALESCE(excluded.duration_minutes, study_sessions.duration_minutes),
                                    notes = COALESCE(excluded.notes, study_sessions.notes),
                                    updated_at = COALESCE(excluded.updated_at, study_sessions.updated_at)
                                """,
                                row_list,
                            )
                            stats.learner_rows_pulled += 1

                    if _table_exists(conn, "teach_back_scores"):
                        cur.execute(
                            "SELECT sync_key, concept, topic, session_id, score_accuracy, "
                            "score_own_words, score_structure, score_depth, score_transfer, "
                            "review_type, question_angle, notes, created_at, updated_at "
                            "FROM teach_back_scores WHERE session_id = ANY(%s)",
                            (target_sids,),
                        )
                        for r in cur.fetchall():
                            row_list = list(r)
                            if row_list[3] and row_list[3] not in local_sids:
                                row_list[3] = None
                            existing = conn.execute(
                                "SELECT id FROM teach_back_scores WHERE sync_key = ?",
                                (row_list[0],),
                            ).fetchone()
                            if not existing:
                                conn.execute(
                                    """
                                    INSERT INTO teach_back_scores (
                                        sync_key, concept, topic, session_id, score_accuracy,
                                        score_own_words, score_structure, score_depth, score_transfer,
                                        review_type, question_angle, notes, created_at, updated_at
                                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                    """,
                                    row_list,
                                )
                                stats.learner_rows_pulled += 1

                    # A parked topic or study note travels with its session, or
                    # with its study session when it names no session.
                    reaches_session = (
                        " WHERE session_id = ANY(%s) OR (session_id IS NULL AND "
                        "study_session_id IN (SELECT id FROM study_sessions "
                        "WHERE session_id = ANY(%s)))"
                    )
                    local_study_sids = _fetch_id_set(conn, "study_sessions")
                    pulled_sid_set = set(target_sids)
                    if _table_exists(conn, "parked_topics"):
                        cur.execute(
                            "SELECT sync_key, study_session_id, session_id, topic_tag, question, "
                            "context, status, scheduled_for, resolved_at, parked_at, created_by, "
                            "source, tech_area, priority, park_count, updated_at, notes, "
                            "board_column, board_order, owner_key FROM parked_topics"
                            + reaches_session,
                            (target_sids, target_sids),
                        )
                        for r in cur.fetchall():
                            d_vals = list(r)
                            if d_vals[1] and d_vals[1] not in local_study_sids:
                                d_vals[1] = None
                            if d_vals[2] and d_vals[2] not in local_sids:
                                d_vals[2] = None
                            # (id, updated_at, park_count) of the local row
                            existing = conn.execute(
                                "SELECT id, updated_at, park_count FROM parked_topics "
                                "WHERE sync_key = ?",
                                (d_vals[0],),
                            ).fetchone()
                            if not existing and d_vals[6] == "pending":
                                # The same pending question parked here under
                                # another key; the table allows one per owner.
                                # Only a topic of a pulled session, or of no
                                # session, may be taken for the hub's. One that
                                # belongs to a session outside the allowed
                                # scopes is left alone, and the hub's topic is
                                # not imported beside it.
                                same_question = conn.execute(
                                    "SELECT p.id, p.updated_at, p.park_count, "
                                    "COALESCE(p.session_id, ss.session_id) "
                                    "FROM parked_topics p LEFT JOIN study_sessions ss "
                                    "ON ss.id = p.study_session_id "
                                    "WHERE p.question = ? AND p.source = ? "
                                    "AND p.owner_key = ? AND p.status = 'pending'",
                                    (d_vals[4], d_vals[11], d_vals[19]),
                                ).fetchone()
                                if same_question is not None:
                                    if (
                                        same_question[3] is not None
                                        and same_question[3] not in pulled_sid_set
                                    ):
                                        continue
                                    existing = same_question
                            if existing:
                                # The hub's values are taken when its copy is
                                # not older; park_count only grows. A row that
                                # would not change is not written at all (an
                                # update stamps updated_at with the time now).
                                if (d_vals[15] or "") >= (existing[1] or ""):
                                    conn.execute(
                                        "UPDATE parked_topics SET status = ?, resolved_at = COALESCE(?, resolved_at), "
                                        "park_count = MAX(park_count, ?), updated_at = COALESCE(?, updated_at), "
                                        "notes = COALESCE(?, notes) WHERE id = ?",
                                        (
                                            d_vals[6],
                                            d_vals[8],
                                            d_vals[14],
                                            d_vals[15],
                                            d_vals[16],
                                            existing[0],
                                        ),
                                    )
                                elif (d_vals[14] or 0) > (existing[2] or 0):
                                    conn.execute(
                                        "UPDATE parked_topics SET park_count = ? WHERE id = ?",
                                        (d_vals[14], existing[0]),
                                    )
                            else:
                                conn.execute(
                                    """
                                    INSERT INTO parked_topics (
                                        sync_key, study_session_id, session_id, topic_tag, question,
                                        context, status, scheduled_for, resolved_at, parked_at, created_by,
                                        source, tech_area, priority, park_count, updated_at, notes,
                                        board_column, board_order, owner_key
                                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                    """,
                                    d_vals,
                                )
                            stats.learner_rows_pulled += 1

                    if _table_exists(conn, "study_notes"):
                        cur.execute(
                            "SELECT study_session_id, session_id, title, body, topic, kind, "
                            "confidence, origin, status, created_by, created_at, updated_at "
                            "FROM study_notes" + reaches_session,
                            (target_sids, target_sids),
                        )
                        for r in cur.fetchall():
                            vals = list(r)
                            if vals[0] and vals[0] not in local_study_sids:
                                vals[0] = None
                            if vals[1] and vals[1] not in local_sids:
                                vals[1] = None
                            existing = conn.execute(
                                "SELECT id FROM study_notes "
                                "WHERE title = ? AND origin = ? AND created_by = ? AND created_at = ?",
                                (vals[2], vals[7], vals[9], vals[10]),
                            ).fetchone()
                            if existing:
                                conn.execute(
                                    "UPDATE study_notes SET body = ?, status = ?, "
                                    "updated_at = COALESCE(?, updated_at) WHERE id = ? "
                                    "AND COALESCE(?, '') >= COALESCE(updated_at, '')",
                                    (vals[3], vals[8], vals[11], existing[0], vals[11]),
                                )
                            else:
                                conn.execute(
                                    """
                                    INSERT INTO study_notes (
                                        study_session_id, session_id, title, body, topic, kind,
                                        confidence, origin, status, created_by, created_at, updated_at
                                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                                    """,
                                    vals,
                                )
                            stats.learner_rows_pulled += 1

                    # Context rows that reach a session pulled above. Content-addressed
                    # rows are immutable: INSERT OR IGNORE.
                    allowed_scope_names = [scope.value for scope in hub_scope.allowed]
                    allowed_projects = sorted(
                        set(hub_scope.project_ids)
                        & _fetch_id_set(conn, "context_projects")
                    )
                    local_ev = _fetch_id_set(conn, "context_evidence")

                    cur.execute(
                        "SELECT scope, key, name, position FROM context_board_columns "
                        "WHERE scope = ANY(%s)",
                        (allowed_scope_names,),
                    )
                    rows = cur.fetchall()
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_board_columns VALUES (?,?,?,?)",
                        rows,
                    )
                    stats.context_rows_pulled += len(rows)

                    # An assertion: cited, and every cited evidence is of a pulled session.
                    cur.execute(
                        """
                        SELECT a.id, a.statement, a.proposed_state, a.proposed_target,
                               a.generator, a.created_at
                        FROM context_assertions a
                        WHERE EXISTS (
                            SELECT 1 FROM context_citations c WHERE c.assertion_id = a.id)
                          AND NOT EXISTS (
                            SELECT 1 FROM context_citations c
                            JOIN context_evidence e ON e.id = c.evidence_id
                            WHERE c.assertion_id = a.id AND NOT (e.session_id = ANY(%s)))
                        """
                        + _not_retired_on_hub("assertion", "a.id"),
                        (target_sids,),
                    )
                    rows = [
                        r for r in cur.fetchall() if r[0] not in retired["assertion"]
                    ]
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_assertions VALUES (?,?,?,?,?,?)",
                        rows,
                    )
                    stats.context_rows_pulled += len(rows)
                    pulled_assertions = [r[0] for r in rows]

                    cur.execute(
                        "SELECT assertion_id, evidence_id, start_offset, end_offset, quote "
                        "FROM context_citations WHERE assertion_id = ANY(%s)",
                        (pulled_assertions,),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_citations VALUES (?,?,?,?,?)",
                        [r for r in cur.fetchall() if r[1] in local_ev],
                    )

                    cur.execute(
                        "SELECT id, from_assertion, to_assertion, relation, proposer, created_at "
                        "FROM context_relations rel "
                        "WHERE from_assertion = ANY(%s) AND to_assertion = ANY(%s) "
                        + _not_retired_on_hub("relation", "rel.id"),
                        (pulled_assertions, pulled_assertions),
                    )
                    rows = [
                        r for r in cur.fetchall() if r[0] not in retired["relation"]
                    ]
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_relations VALUES (?,?,?,?,?,?)",
                        rows,
                    )
                    pulled_relations = [r[0] for r in rows]

                    # An observation reaches a pulled session through its session
                    # owner, or through its source evidence when every source is
                    # of a pulled session. A review also needs its target.
                    cur.execute(
                        """
                        SELECT o.id, o.kind, o.subject, o.payload, o.producer, o.authority,
                               o.recorded_at, o.binding_sha256, o.subject_sha256
                        FROM context_observations o
                        WHERE (
                            EXISTS (
                              SELECT 1 FROM context_observation_session_owners so
                              WHERE so.observation_id = o.id AND so.session_id = ANY(%s))
                            OR (
                              EXISTS (
                                SELECT 1 FROM context_observation_sources src
                                WHERE src.observation_id = o.id)
                              AND NOT EXISTS (
                                SELECT 1 FROM context_observation_sources src
                                JOIN context_evidence e ON e.id = src.evidence_id
                                WHERE src.observation_id = o.id
                                  AND NOT (e.session_id = ANY(%s)))))
                          AND NOT EXISTS (
                            SELECT 1 FROM context_review_targets t
                            WHERE t.observation_id = o.id
                              AND ((t.assertion_id IS NOT NULL
                                    AND NOT (t.assertion_id = ANY(%s)))
                                OR (t.relation_id IS NOT NULL
                                    AND NOT (t.relation_id = ANY(%s)))))
                          AND NOT EXISTS (
                            SELECT 1 FROM context_observation_tombstones gone
                            WHERE gone.observation_id = o.id)
                        """,
                        (target_sids, target_sids, pulled_assertions, pulled_relations),
                    )
                    rows = [
                        r
                        for r in cur.fetchall()
                        if r[0] not in retired["observation"]
                        and r[0] not in forgotten_observations
                    ]
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observations VALUES (?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    stats.context_rows_pulled += len(rows)
                    pulled_observations = [r[0] for r in rows]

                    cur.execute(
                        "SELECT session_id, kind FROM context_annotation_retirements "
                        "WHERE session_id = ANY(%s)",
                        (target_sids,),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_annotation_retirements VALUES (?,?)",
                        cur.fetchall(),
                    )
                    cur.execute(
                        "SELECT subject_sha256 FROM context_observation_retired_subjects "
                        "WHERE subject_sha256 IN (SELECT subject_sha256 "
                        "FROM context_observations WHERE id = ANY(%s))",
                        (pulled_observations,),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observation_retired_subjects VALUES (?)",
                        cur.fetchall(),
                    )

                    # Deletion records, only for objects held here inside the
                    # allowed scopes before this pull.
                    for kind, selection in _RETIREMENT_SELECTIONS.items():
                        conn.executemany(
                            "INSERT OR IGNORE INTO context_retirements VALUES (?,?,?)",
                            _pg_rows_for_ids(
                                cur,
                                "SELECT kind, object_id, retired_at FROM context_retirements "
                                "WHERE kind = %s AND object_id = ANY(%s)",
                                local_allowed[selection],
                                before=(kind,),
                            ),
                        )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observation_tombstones VALUES (?,?)",
                        _pg_rows_for_ids(
                            cur,
                            "SELECT observation_id, deleted_at FROM context_observation_tombstones "
                            "WHERE observation_id = ANY(%s)",
                            local_allowed["observations"],
                        ),
                    )

                    # The hub's project table is never imported. An assignment
                    # to a project this machine's policy allows is kept as
                    # explicit, so a later local root-policy apply cannot erase it.
                    if target_sids and allowed_projects:
                        cur.execute(
                            "SELECT session_id, project_id FROM context_session_projects "
                            "WHERE session_id = ANY(%s) AND project_id = ANY(%s)",
                            (target_sids, allowed_projects),
                        )
                        conn.executemany(
                            "INSERT OR IGNORE INTO context_session_projects VALUES (?,?,'explicit')",
                            cur.fetchall(),
                        )

                    cur.execute(
                        "SELECT observation_id, session_id FROM context_observation_session_owners "
                        "WHERE observation_id = ANY(%s) AND session_id = ANY(%s)",
                        (pulled_observations, target_sids),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observation_session_owners VALUES (?,?)",
                        cur.fetchall(),
                    )
                    cur.execute(
                        "SELECT observation_id, evidence_id FROM context_observation_sources "
                        "WHERE observation_id = ANY(%s)",
                        (pulled_observations,),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observation_sources VALUES (?,?)",
                        [r for r in cur.fetchall() if r[1] in local_ev],
                    )
                    cur.execute(
                        "SELECT observation_id, project_id, fixed_scope FROM context_observation_owners "
                        "WHERE observation_id = ANY(%s)",
                        (pulled_observations,),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_observation_owners VALUES (?,?,?)",
                        [
                            r
                            for r in cur.fetchall()
                            # Exactly one owner label, and it is in scope here.
                            if (r[1] in allowed_projects and r[2] is None)
                            or (r[1] is None and r[2] in allowed_scope_names)
                        ],
                    )

                    # Owner records only for study sessions: their ids are text
                    # shared across machines. The other learner tables have
                    # integer row ids that mean a different row on each machine.
                    cur.execute(
                        "SELECT id, table_name, row_id, session_id, created_at "
                        "FROM context_record_owners own "
                        "WHERE table_name = 'study_sessions' AND session_id = ANY(%s) "
                        + _not_retired_on_hub("record", "own.id"),
                        (target_sids,),
                    )
                    rows = [
                        (r[0], r[1], r[2], r[3], None, None, r[4])
                        for r in cur.fetchall()
                        if r[2] in local_study_sids and r[0] not in retired["record"]
                    ]
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_record_owners VALUES (?,?,?,?,?,?,?)",
                        rows,
                    )
                    cur.execute(
                        "SELECT record_id, observation_id FROM context_record_observations "
                        "WHERE record_id = ANY(%s) AND observation_id = ANY(%s)",
                        ([r[0] for r in rows], pulled_observations),
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO context_record_observations VALUES (?,?)",
                        cur.fetchall(),
                    )

            # Update hub_nodes.last_pull_at
            with pg.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO hub_nodes (node_id, hostname, last_pull_at, updated_at)
                    VALUES (%s, %s, now(), now())
                    ON CONFLICT (node_id) DO UPDATE SET
                        hostname = EXCLUDED.hostname,
                        last_pull_at = now(),
                        updated_at = now()
                    """,
                    (effective_node, socket.gethostname()),
                )
            pg.commit()

        _update_sqlite_hub_state(conn, hub_url, effective_node, pull_at=_now())
    finally:
        conn.close()

    return stats


def hub_prune(
    hub_url: str,
    *,
    days: int = 365,
    dry_run: bool = True,
    include_cited: bool = False,
    connect_timeout: int = 10,
    db_path: Path | None = None,
) -> HubPruneStats:
    """Prune old un-cited sessions the hub holds inside the scope.

    ``db_path`` is the local database whose applied scope policy vouches for
    the project ids that filter the hub (default: the configured database).
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    stats = HubPruneStats(days=days, cutoff=cutoff, dry_run=dry_run)
    _require_transport(hub_url)
    hub_scope, reason = _hub_only_scope(db_path)
    if reason:
        stats.skipped_reason = reason
        return stats
    predicate, predicate_params = scoping.pg_session_predicate(hub_scope, "s.id")

    with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
        with pg.cursor() as cur:
            protected_sql = """
                SELECT DISTINCT session_id FROM study_sessions WHERE session_id IS NOT NULL
                UNION
                SELECT DISTINCT session_id FROM teach_back_scores WHERE session_id IS NOT NULL
                UNION
                SELECT DISTINCT session_id FROM parked_topics WHERE session_id IS NOT NULL
                UNION
                SELECT DISTINCT session_id FROM study_notes WHERE session_id IS NOT NULL
                UNION
                SELECT DISTINCT session_id FROM context_observation_session_owners
                UNION
                SELECT DISTINCT session_id FROM context_record_owners WHERE session_id IS NOT NULL
            """
            if not include_cited:
                protected_sql += """
                    UNION
                    SELECT DISTINCT e.session_id FROM context_evidence e
                    WHERE EXISTS (SELECT 1 FROM context_citations c WHERE c.evidence_id = e.id)
                       OR EXISTS (SELECT 1 FROM context_observation_sources o WHERE o.evidence_id = e.id)
                """
            cur.execute(
                f"""
                SELECT s.id
                FROM sessions s
                WHERE COALESCE(s.updated_at, s.created_at) IS NOT NULL
                  AND COALESCE(s.updated_at, s.created_at) < %s
                  AND s.id NOT IN ({protected_sql})
                  AND {predicate}
                """,
                (cutoff, *predicate_params),
            )
            candidate_ids = [r[0] for r in cur.fetchall()]
            stats.candidates = len(candidate_ids)

            if dry_run or not candidate_ids:
                return stats

            cur.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ANY(%s)",
                (candidate_ids,),
            )
            stats.messages_deleted = int(cur.fetchone()[0])

            for batch in _chunked(candidate_ids, 500):
                cur.execute("DELETE FROM sessions WHERE id = ANY(%s)", (batch,))
                stats.sessions_deleted += cur.rowcount
        pg.commit()

    if not dry_run and stats.sessions_deleted > 0:
        with _connect_pg(
            hub_url, connect_timeout=connect_timeout, autocommit=True
        ) as pg_vac:
            with pg_vac.cursor() as cur:
                cur.execute("VACUUM (ANALYZE)")

    return stats


#: Row counts of the hub, each limited to rows that reach an in-scope session.
#: ``{p}`` is the scope predicate on ``s.id``.
_STATUS_COUNTS = {
    "sessions": "SELECT COUNT(*) FROM sessions s WHERE {p}",
    "messages": (
        "SELECT COUNT(*) FROM messages m JOIN sessions s ON s.id = m.session_id WHERE {p}"
    ),
    "context_evidence": (
        "SELECT COUNT(*) FROM context_evidence e "
        "JOIN sessions s ON s.id = e.session_id WHERE {p}"
    ),
    "message_embeddings": (
        "SELECT COUNT(*) FROM message_embeddings me "
        "JOIN messages m ON m.id = me.message_id "
        "JOIN sessions s ON s.id = m.session_id WHERE {p}"
    ),
    "concepts": (
        "SELECT COUNT(*) FROM concepts c WHERE EXISTS ("
        "SELECT 1 FROM message_concepts mc JOIN messages m ON m.id = mc.message_id "
        "JOIN sessions s ON s.id = m.session_id WHERE mc.concept_id = c.id AND {p}) "
        "OR EXISTS (SELECT 1 FROM study_progress sp "
        "JOIN sessions s ON s.id = sp.source_session_id "
        "WHERE sp.concept_id = c.id AND {p})"
    ),
    "study_progress": (
        "SELECT COUNT(*) FROM study_progress sp "
        "JOIN sessions s ON s.id = sp.source_session_id WHERE {p}"
    ),
    "study_sessions": (
        "SELECT COUNT(*) FROM study_sessions ss "
        "JOIN sessions s ON s.id = ss.session_id WHERE {p}"
    ),
    "parked_topics": (
        "SELECT COUNT(*) FROM parked_topics pt WHERE EXISTS ("
        "SELECT 1 FROM sessions s WHERE s.id = COALESCE(pt.session_id, ("
        "SELECT ss.session_id FROM study_sessions ss "
        "WHERE ss.id = pt.study_session_id)) AND {p})"
    ),
}


def _hub_only_scope(db_path: Path | None) -> tuple[scoping.HubScope, str | None]:
    """The hub scope for a command that touches only the hub, and why not to run."""
    cfg = load_config()
    hub_scope = scoping.resolve(cfg)
    resolved_db = Path(db_path) if db_path is not None else get_db_path(cfg)
    return hub_scope, scoping.unapplied_reason(resolved_db, hub_scope)


def hub_status(
    hub_url: str, *, connect_timeout: int = 10, db_path: Path | None = None
) -> HubStatus:
    """Return hub size, in-scope row counts, table sizes and the spoke registry.

    The counts cover only rows that reach an in-scope session. Database and
    table sizes are whole-server figures; no row count of a whole table is
    returned. ``db_path``: see ``hub_prune``.
    """
    status = HubStatus()
    _require_transport(hub_url)
    hub_scope, reason = _hub_only_scope(db_path)
    if reason:
        status.skipped_reason = reason
        return status
    predicate, predicate_params = scoping.pg_session_predicate(hub_scope, "s.id")
    with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
        with pg.cursor() as cur:
            cur.execute("SELECT schema_version FROM hub_meta WHERE id = 1")
            meta = cur.fetchone()
            status.schema_version = int(meta[0]) if meta else 0

            cur.execute("SELECT pg_database_size(current_database())")
            size_bytes = int(cur.fetchone()[0])
            status.db_size_bytes = size_bytes
            status.db_size_mb = size_bytes / 1024 / 1024

            for tbl, count_sql in _STATUS_COUNTS.items():
                cur.execute(
                    count_sql.replace("{p}", predicate),
                    predicate_params * count_sql.count("{p}"),
                )
                status.counts[tbl] = int(cur.fetchone()[0])

            cur.execute(
                """
                SELECT relname,
                       pg_total_relation_size(relid) AS total_bytes
                FROM pg_stat_user_tables
                ORDER BY total_bytes DESC
                LIMIT 10
                """
            )
            status.top_tables = [
                {"table": r[0], "size_mb": round(int(r[1]) / 1024 / 1024, 2)}
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT node_id, hostname, retention_days, last_push_at, last_pull_at, sessions_pushed
                FROM hub_nodes
                ORDER BY node_id
                """
            )
            status.nodes = [
                {
                    "node_id": r[0],
                    "hostname": r[1],
                    "retention_days": r[2],
                    "last_push_at": r[3].isoformat() if r[3] else None,
                    "last_pull_at": r[4].isoformat() if r[4] else None,
                    "sessions_pushed": int(r[5]),
                }
                for r in cur.fetchall()
            ]
    return status


def hub_search(
    hub_url: str,
    query: str,
    *,
    limit: int = 20,
    project: str | None = None,
    source: str | None = None,
    connect_timeout: int = 10,
    db_path: Path | None = None,
) -> HubSearchHits:
    """Full-text search across the in-scope history the hub holds.

    ``db_path``: see ``hub_prune``. When nothing can be in scope the hub is not
    contacted and the empty result carries ``skipped_reason``.
    """
    hits = HubSearchHits()
    if not query.strip():
        return hits
    _require_transport(hub_url)
    hub_scope, reason = _hub_only_scope(db_path)
    if reason:
        hits.skipped_reason = reason
        return hits
    predicate, predicate_params = scoping.pg_session_predicate(hub_scope, "s.id")
    clauses = ["m.search_vec @@ q", predicate]
    params: list[Any] = [query, *predicate_params]
    if project:
        clauses.append("s.project_path ILIKE %s")
        params.append(f"%{project}%")
    if source:
        clauses.append("s.source = %s")
        params.append(source)
    params.append(limit)
    where_sql = " AND ".join(clauses)

    with _connect_pg(hub_url, connect_timeout=connect_timeout) as pg:
        with pg.cursor() as cur:
            cur.execute(
                f"""
                SELECT m.session_id,
                       m.id AS message_id,
                       s.source,
                       s.project_path,
                       m.role,
                       m.timestamp,
                       ts_rank(m.search_vec, q) AS rank,
                       ts_headline('english', LEFT(COALESCE(m.content, ''), 4000), q, 'MaxFragments=2, MaxWords=25') AS snippet
                FROM messages m
                JOIN sessions s ON s.id = m.session_id,
                     websearch_to_tsquery('english', %s) q
                WHERE {where_sql}
                ORDER BY rank DESC, m.timestamp DESC NULLS LAST
                LIMIT %s
                """,
                params,
            )
            hits.extend(
                {
                    "session_id": r[0],
                    "message_id": r[1],
                    "source": r[2],
                    "project_path": r[3],
                    "role": r[4],
                    "timestamp": r[5],
                    "rank": float(r[6]),
                    "snippet": r[7],
                }
                for r in cur.fetchall()
            )
    return hits
