"""Standalone local database pruning and compaction without requiring a tier mirror."""

from __future__ import annotations

import logging
import shutil
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_session_tools.config_loader import (
    get_db_path,
    get_max_tool_evidence_bytes,
    load_config,
)
from agent_session_tools.context.lifecycle import (
    eviction,
    purge_sessions_batch,
)
from agent_session_tools.context.store import _hash, _json, _now
from agent_session_tools.exporters.native import cap_tool_body
from agent_session_tools.migrations import CURRENT_VERSION, migrate
from agent_session_tools.tiering import (
    _anchored_session_ids,
    _table_exists,
    fts_integrity,
    repair_fts,
)

logger = logging.getLogger(__name__)

_SESSION_AGE_SQL = (
    "COALESCE(s.updated_at, s.created_at, "
    "(SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id))"
)


@dataclass
class LocalPruneStats:
    """Result of standalone local session pruning."""

    candidates: int = 0
    skipped_undated: int = 0
    skipped_anchored: int = 0
    skipped_cited: int = 0
    sessions_deleted: int = 0
    messages_deleted: int = 0
    embeddings_deleted: int = 0
    origins_deleted: int = 0
    reclaimed_mb: float = 0.0
    pruned_before: str = ""
    dry_run: bool = False
    #: Set by a dry run on a database below the current schema, which a dry
    #: run reads as it is and does not migrate.
    schema_note: str = ""


@dataclass
class SlimStats:
    """Result of slimming and compacting a session database."""

    source_mb: float = 0.0
    dest_mb: float = 0.0
    evidence_trimmed: int = 0
    evidence_bytes_saved: int = 0
    row_bases_deleted: int = 0
    basis_sets_deleted: int = 0
    origins_deleted: int = 0
    embeddings_dropped: int = 0
    dry_run: bool = False


@contextmanager
def compaction_mode(conn: sqlite3.Connection):
    """Open the compaction window inside the caller's write transaction.

    Until the block ends, lifecycle mode is ``compact`` (re-keying evidence does
    not record a retirement) and the three guards migration 51 exempts allow
    their deletes: row bases, basis sets and retention origins.

    The window is a row in ``local_compaction_window`` that violates a deferred
    foreign key, so SQLite refuses ``COMMIT`` while it is open and a failure or
    a crash rolls it back. That only holds with foreign keys enforced, so a
    connection with ``PRAGMA foreign_keys`` off is refused.
    """
    if not conn.in_transaction:
        raise RuntimeError("Compaction mode requires an existing write transaction")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 51:
        raise RuntimeError("Compaction mode requires schema v51 or later")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError(
            "Compaction mode requires PRAGMA foreign_keys=ON on this connection: "
            "the deferred key on local_compaction_window is what stops a "
            "compaction from being committed with its guards off"
        )
    row = conn.execute("SELECT mode FROM context_lifecycle_mode WHERE id=1").fetchone()
    if row is None or row[0] != "ordinary":
        raise RuntimeError("A lifecycle operation is already active")
    try:
        conn.execute("UPDATE context_lifecycle_mode SET mode='compact' WHERE id=1")
        conn.execute("INSERT INTO local_compaction_window(id) VALUES (1)")
        yield
    finally:
        if conn.in_transaction:
            # The window row goes last: while it exists COMMIT is refused, so a
            # failed mode reset cannot be committed as 'compact'.
            conn.execute("UPDATE context_lifecycle_mode SET mode='ordinary' WHERE id=1")
            conn.execute("DELETE FROM local_compaction_window")


def _cited_or_observed_session_ids(conn: sqlite3.Connection) -> set[str]:
    """Sessions referenced by any assertion citation or observation source."""
    cited: set[str] = set()
    if _table_exists(conn, "context_evidence") and _table_exists(
        conn, "context_citations"
    ):
        cited.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT e.session_id FROM context_evidence e "
                "WHERE EXISTS (SELECT 1 FROM context_citations c WHERE c.evidence_id = e.id)"
            )
        )
    if _table_exists(conn, "context_evidence") and _table_exists(
        conn, "context_observation_sources"
    ):
        cited.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT e.session_id FROM context_evidence e "
                "WHERE EXISTS (SELECT 1 FROM context_observation_sources o WHERE o.evidence_id = e.id)"
            )
        )
    return cited


def _reconcile_sidecar_quietly(conn: sqlite3.Connection, db_path: Path) -> None:
    """Prune deleted message vectors from ``<stem>.vec.db`` when present."""
    from agent_session_tools.embedding_store import sidecar_path

    sidecar = sidecar_path(db_path)
    if not sidecar.exists():
        return
    try:
        from agent_session_tools.embedding_store import reconcile

        reconcile(conn)
    except Exception as exc:
        logger.debug("Skipping vector sidecar reconcile on %s: %s", sidecar, exc)


def _remove_vec_sidecar(db_path: Path) -> None:
    """Remove ``<stem>.vec.db`` and its SQLite companion files if present."""
    from agent_session_tools.embedding_store import sidecar_path

    sidecar = sidecar_path(db_path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = sidecar.with_name(sidecar.name + suffix)
        if candidate.exists() and not candidate.is_symlink():
            candidate.unlink()


def _delete_retention_origins_for_keys(
    conn: sqlite3.Connection,
    table_keys: list[tuple[str, list[str]]],
) -> int:
    """Delete ``context_retention_origins`` rows for specific deleted primary keys."""
    if not _table_exists(conn, "context_retention_origins"):
        return 0
    total = 0
    with compaction_mode(conn):
        for table_name, ids in table_keys:
            if not ids:
                continue
            for idx in range(0, len(ids), 500):
                batch = ids[idx : idx + 500]
                key_hashes = [_hash(_json({"id": row_id})) for row_id in batch]
                placeholders = ",".join("?" * len(key_hashes))
                cur = conn.execute(
                    f"DELETE FROM context_retention_origins "
                    f"WHERE table_name=? AND key_sha256 IN ({placeholders})",
                    (table_name, *key_hashes),
                )
                total += cur.rowcount
    return total


def _reclaim_space(conn: sqlite3.Connection, *, vacuum: bool) -> None:
    """Reclaim free pages using incremental_vacuum when enabled, else VACUUM."""
    if not vacuum:
        return
    auto_vac = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
    if auto_vac == 2:
        conn.execute("PRAGMA incremental_vacuum")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    else:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")


def _prune_candidates(
    conn: sqlite3.Connection,
    cutoff: str,
    keep_session_ids: set[str] | None,
    include_cited: bool,
    stats: LocalPruneStats,
) -> list[str]:
    """Sessions older than ``cutoff`` that nothing protects; fills the skip counts."""
    stats.skipped_undated = conn.execute(
        f"SELECT COUNT(*) FROM sessions s WHERE {_SESSION_AGE_SQL} IS NULL"
    ).fetchone()[0]

    candidate_ids = [
        r["id"]
        for r in conn.execute(
            f"SELECT s.id FROM sessions s WHERE {_SESSION_AGE_SQL} < ?",
            (cutoff,),
        )
    ]
    if keep_session_ids:
        candidate_ids = [c for c in candidate_ids if c not in keep_session_ids]

    anchored = _anchored_session_ids(conn) & set(candidate_ids)
    if anchored:
        candidate_ids = [c for c in candidate_ids if c not in anchored]
        stats.skipped_anchored = len(anchored)

    if not include_cited:
        cited = _cited_or_observed_session_ids(conn) & set(candidate_ids)
        if cited:
            candidate_ids = [c for c in candidate_ids if c not in cited]
            stats.skipped_cited = len(cited)

    stats.candidates = len(candidate_ids)
    return candidate_ids


def prune_local(
    days: int = 30,
    *,
    db: Path | None = None,
    dry_run: bool = True,
    vacuum: bool = True,
    include_cited: bool = False,
    drop_embeddings: bool = False,
    keep_session_ids: set[str] | None = None,
    config: dict[str, Any] | None = None,
) -> LocalPruneStats:
    """Prune sessions older than ``days`` locally without requiring a full tier DB.

    Protects undated sessions, learner-anchored sessions, and (by default)
    sessions cited by assertions or observations. Records the cutoff in
    ``local_retention_state`` so exporters and hub pulls do not re-import
    pruned history, without writing global ``context_tombstones``.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    cfg = config or load_config()
    db_path = Path(db) if db is not None else get_db_path(cfg)
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    size_before = db_path.stat().st_size
    stats = LocalPruneStats(dry_run=dry_run, pruned_before=cutoff)

    if dry_run:
        # A preview reads the database as it is: it neither migrates nor writes.
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < CURRENT_VERSION:
                stats.schema_note = (
                    f"The database is at schema {version}; the real run migrates "
                    f"it to schema {CURRENT_VERSION} first. This preview did not."
                )
            candidate_ids = _prune_candidates(
                conn, cutoff, keep_session_ids, include_cited, stats
            )
            for idx in range(0, len(candidate_ids), 500):
                batch = candidate_ids[idx : idx + 500]
                ph = ",".join("?" * len(batch))
                stats.messages_deleted += conn.execute(
                    f"SELECT COUNT(*) FROM messages WHERE session_id IN ({ph})",
                    batch,
                ).fetchone()[0]
            if drop_embeddings and _table_exists(conn, "message_embeddings"):
                stats.embeddings_deleted = conn.execute(
                    "SELECT COUNT(*) FROM message_embeddings"
                ).fetchone()[0]
        finally:
            conn.close()
        return stats

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        migrate(conn)

        deleted_messages: list[str] = []
        # One write transaction from selection to the retention floor: no
        # export can touch a candidate between its selection and its purge,
        # and a failure leaves no deleted session without the floor that
        # stops its re-import.
        conn.execute("BEGIN IMMEDIATE")
        try:
            candidate_ids = _prune_candidates(
                conn, cutoff, keep_session_ids, include_cited, stats
            )
            if candidate_ids:
                msg_map: dict[str, list[str]] = {}
                ev_map: dict[str, list[str]] = {}
                has_ev = _table_exists(conn, "context_evidence")
                for idx in range(0, len(candidate_ids), 500):
                    batch = candidate_ids[idx : idx + 500]
                    ph = ",".join("?" * len(batch))
                    for sid, mid in conn.execute(
                        f"SELECT session_id, id FROM messages WHERE session_id IN ({ph})",
                        batch,
                    ):
                        msg_map.setdefault(sid, []).append(mid)
                    if has_ev:
                        for sid, eid in conn.execute(
                            f"SELECT session_id, id FROM context_evidence WHERE session_id IN ({ph})",
                            batch,
                        ):
                            ev_map.setdefault(sid, []).append(eid)

                with eviction(conn):
                    deleted_sessions, skipped_dep = purge_sessions_batch(
                        conn, candidate_ids, permanent=False
                    )
                stats.skipped_anchored += len(skipped_dep)
                stats.sessions_deleted = len(deleted_sessions)
                deleted_evidence: list[str] = []
                for sid in deleted_sessions:
                    m_ids = msg_map.get(sid, ())
                    deleted_messages.extend(m_ids)
                    deleted_evidence.extend(ev_map.get(sid, ()))
                    stats.messages_deleted += len(m_ids)

                if deleted_sessions or deleted_messages or deleted_evidence:
                    stats.origins_deleted = _delete_retention_origins_for_keys(
                        conn,
                        [
                            ("sessions", deleted_sessions),
                            ("messages", deleted_messages),
                            ("context_evidence", deleted_evidence),
                        ],
                    )

            if drop_embeddings and _table_exists(conn, "message_embeddings"):
                stats.embeddings_deleted = conn.execute(
                    "DELETE FROM message_embeddings"
                ).rowcount

            conn.execute(
                """
                INSERT INTO local_retention_state(id, retention_days, pruned_before, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    retention_days = excluded.retention_days,
                    pruned_before = excluded.pruned_before,
                    updated_at = excluded.updated_at
                """,
                (days, cutoff, _now()),
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

        if drop_embeddings:
            _remove_vec_sidecar(db_path)
        elif deleted_messages:
            _reconcile_sidecar_quietly(conn, db_path)

        _reclaim_space(conn, vacuum=vacuum)
    finally:
        conn.close()

    stats.reclaimed_mb = (size_before - db_path.stat().st_size) / 1024 / 1024
    return stats


def rekey_evidence_row(
    row: Mapping[str, Any], max_tool_bytes: int
) -> tuple[str, str, str] | None:
    """Return ``(new_id, new_body, new_body_sha256)`` if tool body needs capping."""
    if max_tool_bytes <= 0 or row["origin"] == "conversation_message":
        return None
    old_body = row["body"]
    new_body = cap_tool_body(old_body, max_tool_bytes)
    if new_body == old_body:
        return None
    new_sha = _hash(new_body)
    payload = {
        "source_key": row["source_key"],
        "session_id": row["session_id"],
        "harness": row["harness"],
        "native_kind": row["native_kind"],
        "native_locator": row["native_locator"],
        "parser_version": row["parser_version"],
        "machine_id": row["machine_id"],
        "recorded_at": row["recorded_at"],
        "body": new_body,
        "body_sha256": new_sha,
        "origin": row["origin"],
        "call_id": row["call_id"],
        "target": row["target"],
        "revision": row["revision"],
        "exit_code": row["exit_code"],
    }
    return _hash(_json(payload)), new_body, new_sha


def _evidence_trim_candidate_ids_sql() -> str:
    return (
        "SELECT id FROM context_evidence e "
        "WHERE e.origin != 'conversation_message' "
        "AND length(CAST(e.body AS BLOB)) > ? "
        "AND NOT EXISTS (SELECT 1 FROM context_citations c WHERE c.evidence_id = e.id) "
        "AND NOT EXISTS (SELECT 1 FROM context_observation_sources o WHERE o.evidence_id = e.id)"
    )


def _trim_oversized_evidence(
    conn: sqlite3.Connection, max_tool_bytes: int, *, batch_size: int = 500
) -> tuple[int, int]:
    """Re-key oversized un-cited non-conversation ``context_evidence`` rows."""
    if max_tool_bytes <= 0 or not _table_exists(conn, "context_evidence"):
        return 0, 0
    trimmed = 0
    bytes_saved = 0
    candidate_ids = [
        r[0]
        for r in conn.execute(
            _evidence_trim_candidate_ids_sql(), (max_tool_bytes,)
        ).fetchall()
    ]
    if not candidate_ids:
        return 0, 0
    has_links = _table_exists(conn, "context_native_message_sources")
    for idx in range(0, len(candidate_ids), batch_size):
        batch = candidate_ids[idx : idx + batch_size]
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(
            "SELECT id, source_key, session_id, harness, native_kind, native_locator, "
            "parser_version, machine_id, recorded_at, first_captured_at, body, "
            "body_sha256, origin, call_id, target, revision, exit_code "
            f"FROM context_evidence WHERE id IN ({placeholders})",
            batch,
        ).fetchall()
        for row in rows:
            rekeyed = rekey_evidence_row(row, max_tool_bytes)
            if rekeyed is None:
                continue
            new_id, new_body, new_sha = rekeyed
            old_id = row["id"]
            old_body = row["body"]
            links: list[tuple[str, str]] = []
            if has_links:
                links = [
                    (r[0], r[1])
                    for r in conn.execute(
                        "SELECT message_id, rendered_body_sha256 "
                        "FROM context_native_message_sources WHERE evidence_id=?",
                        (old_id,),
                    )
                ]
            conn.execute("DELETE FROM context_evidence WHERE id = ?", (old_id,))
            conn.execute(
                """
                INSERT OR IGNORE INTO context_evidence(
                    id, source_key, session_id, harness, native_kind, native_locator,
                    parser_version, machine_id, recorded_at, first_captured_at, body,
                    body_sha256, origin, call_id, target, revision, exit_code
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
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
            if links:
                conn.executemany(
                    "INSERT OR IGNORE INTO context_native_message_sources VALUES (?,?,?)",
                    [(msg_id, new_id, rendered_sha) for msg_id, rendered_sha in links],
                )
            trimmed += 1
            bytes_saved += len(old_body.encode("utf-8")) - len(new_body.encode("utf-8"))
    return trimmed, bytes_saved


def _compact_replication_ledgers(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Prune superseded replica basis sets and dead/duplicate retention origins."""
    row_bases_deleted = 0
    basis_sets_deleted = 0
    origins_deleted = 0

    if _table_exists(conn, "context_replica_basis_sets") and _table_exists(
        conn, "context_replica_row_bases"
    ):
        keep_pairs = {
            (r[0], r[1])
            for r in conn.execute(
                """
                SELECT b.offer_id, b.direction
                FROM context_replica_basis_sets b
                JOIN context_replica_offers o
                  ON o.id = b.offer_id AND o.direction = b.direction
                WHERE b.sequence IN (
                    SELECT MAX(b2.sequence)
                    FROM context_replica_basis_sets b2
                    JOIN context_replica_offers o2
                      ON o2.id = b2.offer_id AND o2.direction = b2.direction
                    WHERE o2.receipt_json IS NOT NULL
                      AND ((o2.direction='out' AND o2.status='acknowledged')
                           OR (o2.direction='in' AND o2.status='applied'))
                    GROUP BY o2.peer, o2.scope
                )
                OR o.status IN ('prepared', 'accepted')
                """
            )
        }
        all_sets = [
            (r[0], r[1])
            for r in conn.execute(
                "SELECT offer_id, direction FROM context_replica_basis_sets"
            )
        ]
        stale_sets = [pair for pair in all_sets if pair not in keep_pairs]
        for offer_id, direction in stale_sets:
            row_bases_deleted += conn.execute(
                "DELETE FROM context_replica_row_bases WHERE offer_id=? AND direction=?",
                (offer_id, direction),
            ).rowcount
            basis_sets_deleted += conn.execute(
                "DELETE FROM context_replica_basis_sets WHERE offer_id=? AND direction=?",
                (offer_id, direction),
            ).rowcount

    if _table_exists(conn, "context_retention_origins"):
        before_count = conn.execute(
            "SELECT COUNT(*) FROM context_retention_origins"
        ).fetchone()[0]
        if before_count > 0:
            conn.execute(
                "CREATE TEMP TABLE _live_origin_keys ("
                "table_name TEXT NOT NULL, key_sha256 TEXT NOT NULL, "
                "PRIMARY KEY (table_name, key_sha256)) WITHOUT ROWID"
            )
            for tbl in ("sessions", "messages", "context_evidence"):
                if not _table_exists(conn, tbl):
                    continue
                cur = conn.execute(f"SELECT id FROM {tbl}")
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    conn.executemany(
                        "INSERT OR IGNORE INTO _live_origin_keys VALUES (?,?)",
                        [(tbl, _hash(_json({"id": r[0]}))) for r in batch],
                    )
            # Keep at most one receipt_id per (table_name, key_sha256, row_sha256, origin, contributor)
            # and drop rows belonging to deleted sessions/messages/evidence.
            # The kept row is a whole row: with a single MAX() SQLite takes the
            # bare column recorded_at from the row that holds the maximum.
            conn.execute(
                """
                CREATE TEMP TABLE _keep_origins AS
                SELECT o.table_name, o.key_sha256, o.row_sha256, o.origin,
                       o.contributor, MAX(o.receipt_id) AS receipt_id,
                       o.recorded_at AS recorded_at
                FROM context_retention_origins o
                WHERE (
                    o.table_name NOT IN ('sessions', 'messages', 'context_evidence')
                    OR EXISTS (
                        SELECT 1 FROM _live_origin_keys k
                        WHERE k.table_name = o.table_name AND k.key_sha256 = o.key_sha256
                    )
                )
                GROUP BY o.table_name, o.key_sha256, o.row_sha256, o.origin, o.contributor
                """
            )
            after_count = conn.execute("SELECT COUNT(*) FROM _keep_origins").fetchone()[
                0
            ]
            if after_count < before_count:
                conn.execute("DELETE FROM context_retention_origins")
                conn.execute(
                    "INSERT INTO context_retention_origins "
                    "SELECT table_name, key_sha256, row_sha256, origin, contributor, receipt_id, recorded_at "
                    "FROM _keep_origins"
                )
                origins_deleted = before_count - after_count
            conn.execute("DROP TABLE IF EXISTS _keep_origins")
            conn.execute("DROP TABLE IF EXISTS _live_origin_keys")

    return row_bases_deleted, basis_sets_deleted, origins_deleted


def _database_in_use(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _vacuum_in_place_incremental(db_path: Path) -> None:
    """Compact the database in place and leave it at ``auto_vacuum=INCREMENTAL``.

    ``VACUUM`` runs under SQLite's own locking and the file keeps its inode, so
    a process that has the database open goes on reading and writing the same
    file, and a database another process is writing to is refused, not replaced.
    In WAL mode ``VACUUM`` may change ``auto_vacuum``.
    """
    stat_info = db_path.stat()
    free_bytes = shutil.disk_usage(db_path.parent).free
    if free_bytes < stat_info.st_size * 1.1:
        raise OSError(
            f"Insufficient free disk space in {db_path.parent} to compact "
            f"{stat_info.st_size / 1024 / 1024:.1f} MB safely"
        )

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA auto_vacuum = 2")
        try:
            conn.execute("VACUUM")
        except sqlite3.OperationalError as exc:
            if not _database_in_use(exc):
                raise
            raise RuntimeError(
                f"{db_path} is in use by another process, so it was not "
                "compacted. The trimmed rows are saved. Stop the other session "
                "tools and run slim again to reclaim the space."
            ) from exc
        if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            raise RuntimeError(
                f"{db_path} was compacted but auto_vacuum is not INCREMENTAL"
            )
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(
                f"Compacted database failed integrity_check: {integrity}"
            )
        # A reader that still holds a snapshot keeps the log from truncating;
        # the next checkpoint finishes it.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def slim_database(
    *,
    db: Path | None = None,
    max_tool_bytes: int | None = None,
    compact_ledgers: bool = True,
    drop_embeddings: bool = False,
    dry_run: bool = True,
    config: dict[str, Any] | None = None,
) -> SlimStats:
    """Migrate to the current schema, trim oversized tool bodies, compact ledgers, and reclaim space.

    ``max_tool_bytes`` defaults to ``database.max_tool_evidence_bytes``, the cap
    the exporters and the hub push use; 0 trims nothing.
    """
    cfg = config or load_config()
    if max_tool_bytes is None:
        max_tool_bytes = get_max_tool_evidence_bytes(cfg)
    db_path = Path(db) if db is not None else get_db_path(cfg)
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    source_mb = db_path.stat().st_size / 1024 / 1024
    stats = SlimStats(source_mb=source_mb, dest_mb=source_mb, dry_run=dry_run)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        if dry_run:
            if _table_exists(conn, "context_evidence") and max_tool_bytes > 0:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(length(CAST(body AS BLOB)) - ?), 0) "
                    "FROM context_evidence e "
                    "WHERE e.origin != 'conversation_message' "
                    "AND length(CAST(e.body AS BLOB)) > ? "
                    "AND NOT EXISTS (SELECT 1 FROM context_citations c WHERE c.evidence_id = e.id) "
                    "AND NOT EXISTS (SELECT 1 FROM context_observation_sources o WHERE o.evidence_id = e.id)",
                    (max_tool_bytes, max_tool_bytes),
                ).fetchone()
                stats.evidence_trimmed = row[0]
                stats.evidence_bytes_saved = max(0, row[1])
            if compact_ledgers and _table_exists(conn, "context_replica_basis_sets"):
                stale_bases = [
                    (r[0], r[1])
                    for r in conn.execute(
                        """
                        SELECT b.offer_id, b.direction
                        FROM context_replica_basis_sets b
                        JOIN context_replica_offers o
                          ON o.id = b.offer_id AND o.direction = b.direction
                        WHERE b.sequence NOT IN (
                            SELECT MAX(b2.sequence)
                            FROM context_replica_basis_sets b2
                            JOIN context_replica_offers o2
                              ON o2.id = b2.offer_id AND o2.direction = b2.direction
                            WHERE o2.receipt_json IS NOT NULL
                              AND ((o2.direction='out' AND o2.status='acknowledged')
                                   OR (o2.direction='in' AND o2.status='applied'))
                            GROUP BY o2.peer, o2.scope
                        )
                        AND o.status NOT IN ('prepared', 'accepted')
                        """
                    )
                ]
                stats.basis_sets_deleted = len(stale_bases)
                for offer_id, direction in stale_bases:
                    stats.row_bases_deleted += conn.execute(
                        "SELECT COUNT(*) FROM context_replica_row_bases "
                        "WHERE offer_id=? AND direction=?",
                        (offer_id, direction),
                    ).fetchone()[0]
            if drop_embeddings and _table_exists(conn, "message_embeddings"):
                stats.embeddings_dropped = conn.execute(
                    "SELECT COUNT(*) FROM message_embeddings"
                ).fetchone()[0]
            return stats

        migrate(conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if not _database_in_use(exc):
                raise
            raise RuntimeError(
                f"{db_path} is in use by another process; nothing was changed. "
                "Stop the other session tools and run slim again."
            ) from exc
        try:
            with compaction_mode(conn):
                stats.evidence_trimmed, stats.evidence_bytes_saved = (
                    _trim_oversized_evidence(conn, max_tool_bytes)
                )
                if compact_ledgers:
                    (
                        stats.row_bases_deleted,
                        stats.basis_sets_deleted,
                        stats.origins_deleted,
                    ) = _compact_replication_ledgers(conn)
                if drop_embeddings and _table_exists(conn, "message_embeddings"):
                    stats.embeddings_dropped = conn.execute(
                        "DELETE FROM message_embeddings"
                    ).rowcount
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

        # Rebuild FTS cleanly (messages_fts external-content + conversation-only evidence FTS)
        repair_fts(conn)
        if not fts_integrity(conn).healthy:
            raise RuntimeError("FTS integrity check failed after slim rebuild")
    finally:
        conn.close()

    if drop_embeddings:
        _remove_vec_sidecar(db_path)

    _vacuum_in_place_incremental(db_path)
    stats.dest_mb = db_path.stat().st_size / 1024 / 1024
    return stats
