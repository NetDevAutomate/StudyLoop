#!/usr/bin/env python3
"""Sync sessions.db between machines.

Streams SQL deltas over SSH instead of copying entire database files.
Missing conversation fields are merged without deleting evidence-bearing rows.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.table import Table

from agent_session_tools.config_loader import (
    DEFAULT_REMOTE_DB,
    get_backup_dir,
    get_config_file,
    get_db_path,
    get_endpoints,
    get_hub_url,
    get_log_path,
    get_max_tool_evidence_bytes,
    load_config,
)
from agent_session_tools.replication import legacy as legacy_guard

if TYPE_CHECKING:
    from agent_session_tools.hub import HubPushStats

# Tables to sync (order matters — sessions before messages for FK)
# Session-scoped tables: filtered by session_id during delta sync
SYNC_TABLES = [
    "sessions",
    "messages",
    "session_notes",
    "session_tags",
    "session_learning_metadata",
    "file_references",
]

# Global tables: synced in full (small metadata, no session_id column)
GLOBAL_SYNC_TABLES = [
    "study_progress",
    "study_sessions",
    "teach_back_scores",
    "knowledge_bridges",
    "concepts",
    "concept_aliases",
    "concept_relations",
    "message_concepts",
    "parked_topics",
    "scrub_log",
]

TABLE_SYNC_COLUMNS = {
    "sessions": [
        "id",
        "source",
        "project_path",
        "git_branch",
        "created_at",
        "updated_at",
        "metadata",
    ],
    "messages": [
        "id",
        "session_id",
        "parent_id",
        "role",
        "content",
        "model",
        "timestamp",
        "metadata",
    ],
    "session_notes": ["session_id", "notes", "updated_at"],
    "session_tags": ["session_id", "tag"],
    "session_learning_metadata": [
        "session_id",
        "topics",
        "concepts_practiced",
        "skill_gaps",
        "assessment_score",
        "notes",
        "created_at",
        "updated_at",
    ],
    "file_references": [
        "id",
        "session_id",
        "message_id",
        "file_path",
        "tool_name",
        "timestamp",
    ],
    "study_progress": [
        "id",
        "topic",
        "concept",
        "confidence",
        "first_seen",
        "last_seen",
        "session_count",
        "notes",
        "created_at",
        "updated_at",
        "last_teachback_score",
        "angles_used",
        "mastery_signals",
        "concept_id",
    ],
    "study_sessions": [
        "id",
        "session_id",
        "topic",
        "energy_level",
        "started_at",
        "ended_at",
        "duration_minutes",
        "pomodoro_cycles",
        "notes",
        "created_at",
        "persona_hash",
        "win_count",
        "struggle_count",
        "topic_slug",
        "updated_at",
    ],
    # R-19e: no "id" -- INTEGER PRIMARY KEY AUTOINCREMENT is a per-machine
    # counter, not a cross-machine identity (arbitration A5). "sync_key" is
    # the stable, migration-backfilled conflict target instead.
    "teach_back_scores": [
        "sync_key",
        "concept",
        "topic",
        "session_id",
        "score_accuracy",
        "score_own_words",
        "score_structure",
        "score_depth",
        "score_transfer",
        "review_type",
        "question_angle",
        "notes",
        "created_at",
        "updated_at",
    ],
    # R-19e: see teach_back_scores' comment above -- same reasoning.
    "knowledge_bridges": [
        "sync_key",
        "source_concept",
        "source_domain",
        "target_concept",
        "target_domain",
        "structural_mapping",
        "quality",
        "times_used",
        "times_helpful",
        "created_by",
        "created_at",
        "updated_at",
    ],
    "concepts": ["id", "name", "domain", "description", "created_at", "updated_at"],
    "concept_aliases": ["alias", "concept_id", "updated_at"],
    # R-19e: no "id" either -- but concept_relations already has a real
    # natural key (UNIQUE(source_concept_id, target_concept_id,
    # relation_type), migrations.py migrate_v12), so no sync_key column is
    # needed here; the fix is just using that constraint as the conflict
    # target (GLOBAL_TABLE_PRIMARY_KEYS below) instead of the autoincrement id.
    "concept_relations": [
        "source_concept_id",
        "target_concept_id",
        "relation_type",
        "confidence",
        "evidence_session_id",
        "evidence_message_id",
        "created_by",
        "created_at",
        "updated_at",
    ],
    "message_concepts": ["message_id", "concept_id", "confidence", "updated_at"],
    # R-19e: see teach_back_scores' comment above -- same reasoning.
    "parked_topics": [
        "sync_key",
        "study_session_id",
        "session_id",
        "topic_tag",
        "question",
        "context",
        "status",
        "scheduled_for",
        "resolved_at",
        "parked_at",
        "created_by",
        "source",
        "tech_area",
        "priority",
        "updated_at",
    ],
    # R-19e: see teach_back_scores' comment above -- same reasoning.
    "scrub_log": [
        "sync_key",
        "session_id",
        "message_id",
        "entity_type",
        "placeholder",
        "scrubbed_at",
        "updated_at",
    ],
}

# Primary/conflict key columns per GLOBAL_SYNC_TABLES row, used to build the
# recency-gated upsert in `_build_global_upsert_select_sql` (R-19 / D1). These
# match each table's `CREATE TABLE` in migrations.py exactly -- SQLite's
# `ON CONFLICT(...)` target must name a unique index or the table's own
# PRIMARY KEY/UNIQUE constraint.
GLOBAL_TABLE_PRIMARY_KEYS: dict[str, list[str]] = {
    "study_progress": ["id"],
    "study_sessions": ["id"],
    # R-19e (arbitration A5): these four were "id" (INTEGER PRIMARY KEY
    # AUTOINCREMENT, a per-machine counter, not a cross-machine identity --
    # two machines' row #1s collide silently). Now a migration-backfilled,
    # trigger-maintained sync_key column (migrations.py migrate_v30).
    "teach_back_scores": ["sync_key"],
    "knowledge_bridges": ["sync_key"],
    "concepts": ["id"],
    "concept_aliases": ["alias", "concept_id"],
    # R-19e: also "id" before -- concept_relations already had a real
    # natural key (UNIQUE(source_concept_id, target_concept_id,
    # relation_type), migrate_v12), so it needs no new column, just this
    # conflict-target change.
    "concept_relations": ["source_concept_id", "target_concept_id", "relation_type"],
    "message_concepts": ["message_id", "concept_id"],
    "parked_topics": ["sync_key"],
    "scrub_log": ["sync_key"],
}

# Module-level logger — does NOT configure the root logger (no basicConfig here).
# Logging is set up in the app callback below, which only runs when this module
# is used as a CLI tool.  Library callers (tests, MCP server, etc.) are
# unaffected.
logger = logging.getLogger(__name__)

# Lazy config / path cache — populated on first use so that importing this
# module at the top of another file has no file-system side effects.
_config: dict | None = None


def _get_config() -> dict:
    global _config
    if _config is None:
        _config = load_config()
    return _config


def _get_db_path() -> Path:
    return get_db_path(_get_config())


# Create Typer app
app = typer.Typer(
    name="session-sync",
    help="Sync sessions.db between machines.",
    add_completion=True,
    rich_markup_mode="rich",
)

console = Console()


@app.callback()
def _setup_logging() -> None:
    """Configure logging when running as a CLI tool (not when imported as a library)."""
    cfg = _get_config()
    log_path = get_log_path(cfg)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, cfg["logging"]["level"]),
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.FileHandler(log_path), logging.StreamHandler()],
    )


# Session ID validation — prevent SQL injection via crafted IDs from remote DBs
_SAFE_SESSION_ID = re.compile(r"^[a-zA-Z0-9_.-]+$")


def _validate_session_ids(session_ids: set[str]) -> set[str]:
    """Validate session IDs contain only safe characters."""
    for sid in session_ids:
        if not _SAFE_SESSION_ID.match(sid):
            raise ValueError(f"Invalid session ID (unsafe characters): {sid!r}")
    return session_ids


# SSH multiplexing options — reuse connections to avoid port exhaustion
# Use user-private directory instead of /tmp to prevent TOCTOU attacks
_SSH_MUX_DIR = (
    Path(os.environ.get("XDG_RUNTIME_DIR", str(Path.home() / ".cache")))
    / "session-sync-ssh"
)
_SSH_MUX_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=2",
    "-o",
    "ControlMaster=auto",
    "-o",
    f"ControlPath={_SSH_MUX_DIR}/%r@%h:%p",
    "-o",
    "ControlPersist=30",
]


def _ensure_mux_dir() -> None:
    _SSH_MUX_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)


def _resolve_remote(remote: str, tier: str = "hot") -> tuple[str, str]:
    """Resolve a remote target to (user@host, db_path).

    Accepts any of:
    - An endpoint name from config (e.g. "macmini")
    - ``user@host`` or ``user@host:`` — the DB is always at
      ``~/.config/studyloop/sessions.db`` on a peer, so the path is optional
    - ``user@host:/path/to/db`` for a non-standard location

    A bare word with neither ``@`` nor ``:`` is rejected: it is almost always
    a mistyped endpoint name, and treating it as an ssh host would only fail
    later with a less useful message.

    ``tier`` selects which remote DB an endpoint entry points at: "hot"
    uses ``sessions_db``, "full" uses ``full_db``. The default path applies
    to the hot tier only; the full tier has no conventional location.
    """
    # Check if it's a configured endpoint name
    endpoints = get_endpoints(_get_config())
    if remote in endpoints:
        ep = endpoints[remote]
        username = ep["username"]
        if tier == "full":
            path = ep.get("full_path", "")
            if not path:
                raise typer.BadParameter(
                    f"Endpoint '{remote}' has no 'full_db' configured — add it "
                    "to the host entry in config.yaml to sync the full tier."
                )
        else:
            path = ep["path"]
        _ensure_mux_dir()
        # Try primary IP, fall back to secondary. "Reachable" means the probe
        # exited 0: a host that is down fails fast with ssh exit 255 (inside
        # ConnectTimeout) rather than hanging, so a timeout alone cannot be the
        # test -- it never fired, and the fallback never ran.
        for ip_key in ("primary_ip", "secondary_ip"):
            ip = ep.get("ip_address", {}).get(ip_key)
            if not ip:
                continue
            host = f"{username}@{ip}"
            try:
                probe = subprocess.run(
                    ["ssh", "-o", "ConnectTimeout=3", *_SSH_MUX_OPTS, host, "true"],
                    capture_output=True,
                    timeout=5,
                )
            except (subprocess.TimeoutExpired, OSError):
                console.print(f"[dim]{ip_key} ({ip}) unreachable, trying next...[/dim]")
                continue
            if probe.returncode != 0:
                reason = probe.stderr.decode(errors="replace").strip().splitlines()
                detail = f": {reason[-1]}" if reason else ""
                console.print(
                    f"[dim]{ip_key} ({ip}) unreachable (ssh exit {probe.returncode}"
                    f"{detail}), trying next...[/dim]"
                )
                continue
            console.print(
                f"[dim]Resolved endpoint '{remote}' ({tier}) → {host}:{path}[/dim]"
            )
            return host, path
        raise typer.BadParameter(f"Endpoint '{remote}': all IPs unreachable")

    # Fall back to user@host[:path]
    if ":" in remote:
        host, db_path = remote.split(":", 1)
    elif "@" in remote:
        host, db_path = remote, ""
    else:
        raise typer.BadParameter(
            f"'{remote}' is not a configured endpoint or valid remote "
            "(user@host or user@host:/path)"
        )
    if not db_path:
        if tier == "full":
            raise typer.BadParameter(
                f"'{remote}' has no path and the full tier has no default location — "
                "use user@host:/path or an endpoint with 'full_db' configured."
            )
        db_path = DEFAULT_REMOTE_DB
    return host, db_path


def _local_db_for_tier(tier: str, db_override: Path | None) -> Path:
    """Resolve the local DB for a tier ('hot' -> sessions.db, 'full' -> record)."""
    if db_override:
        return db_override
    if tier == "full":
        from agent_session_tools.tiering import get_full_db_path

        full = get_full_db_path(_get_config())
        if full is None:
            raise typer.BadParameter(
                "database.full_db_path is not configured — cannot sync the "
                "full tier on this machine."
            )
        return full
    return _get_db_path()


def _pruned_session_ids(exclude_ids: set[str]) -> set[str]:
    """Of ``exclude_ids``, return those present in the local full DB.

    Used by hot-tier pulls: a session the remote has but the local hot DB
    lacks is NOT new if the local full DB holds it — it was pruned locally
    and must not be resurrected. Returns an empty set when tiering is
    disabled or the full DB is unreachable (pull then behaves as before).
    """
    if not exclude_ids:
        return set()
    try:
        from agent_session_tools.tiering import get_full_db_path

        full = get_full_db_path(_get_config())
        if full is None or not full.exists():
            return set()
        conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True)
        try:
            known = {r[0] for r in conn.execute("SELECT id FROM sessions").fetchall()}
        finally:
            conn.close()
        return exclude_ids & known
    except sqlite3.Error:
        return set()


def _quote_remote_path(path: str) -> str:
    """Quote a path for remote shell execution, expanding ~/."""
    if path.startswith("~/"):
        return f'"$HOME/{path[2:]}"'
    return shlex.quote(path)


def _remote_path_for_scp(path: str) -> str:
    """Form of ``path`` to use after ``host:`` in an scp destination.

    scp resolves a relative remote path against the remote home in both the
    legacy and SFTP protocols, whereas a literal ``~`` depends on the server
    supporting path expansion. ``~/x`` therefore becomes ``x``.
    """
    if path.startswith("~/"):
        return path[2:]
    return path


class RemoteProbeError(RuntimeError):
    """The remote database's state could not be determined.

    Raised by ``_remote_db_exists`` instead of returning False, because the
    callers that act on False create or replace the remote file. "Could not
    tell" must never be read as "nothing there".
    """


# Exit codes the probe script reserves so the caller can tell outcomes apart.
# Anything else is UNKNOWN: 1 = sqlite3 refused the file (malformed, locked,
# wrong schema), 127 = the remote shell found no such command, 255 = ssh
# itself failed. None of those may be read as "absent".
_PROBE_ABSENT = 3
_PROBE_NO_SQLITE3 = 4


def _remote_db_exists(host: str, db_path: str) -> bool:
    """Return True if a usable DB is at ``db_path`` on ``host``, False if nothing is.

    False means exactly "no file, directory, or link at that path". Every
    other failure raises ``RemoteProbeError`` with the remote's stderr: the
    ``sqlite3`` CLI missing from the non-interactive ssh PATH, an ssh
    failure, or a file that exists but sqlite3 cannot read.

    The checks run in order of what the user must fix first: a remote
    without sqlite3 cannot take a delta sync even after a seed, so that is
    reported before anything is transferred.
    """
    _ensure_mux_dir()
    remote_path = _quote_remote_path(db_path)
    query = shlex.quote("SELECT COUNT(*) FROM sessions LIMIT 1")
    # sqlite3 creates a missing file on open, so it runs only after test -e.
    script = (
        f"command -v sqlite3 >/dev/null 2>&1 || exit {_PROBE_NO_SQLITE3}; "
        f"test -e {remote_path} || exit {_PROBE_ABSENT}; "
        f"sqlite3 {remote_path} {query} >/dev/null"
    )
    result = subprocess.run(
        ["ssh", *_SSH_MUX_OPTS, host, script],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return True
    if result.returncode == _PROBE_ABSENT:
        return False

    stderr = result.stderr.strip() or "(no stderr)"
    if result.returncode == _PROBE_NO_SQLITE3:
        raise RemoteProbeError(
            f"sqlite3 CLI not found on {host} (non-interactive ssh PATH). "
            "Install it there first: Debian/Ubuntu `apt install sqlite3`, "
            "NixOS `pkgs.sqlite`, macOS ships it."
        )
    if result.returncode == 255:
        raise RemoteProbeError(f"ssh to {host} failed: {stderr}")
    if result.returncode == 1:
        raise RemoteProbeError(
            f"{host}:{db_path} exists but sqlite3 could not read it: {stderr}"
        )
    raise RemoteProbeError(
        f"could not verify {host}:{db_path} (exit {result.returncode}): {stderr}"
    )


def _snapshot_db(source: Path, destination: Path) -> None:
    """Write a consistent copy of ``source`` to ``destination``.

    Uses the SQLite backup API, so commits still sitting in the source's WAL
    are included and a writer mid-transaction cannot tear the copy — both of
    which a byte-for-byte copy of the main file gets wrong.
    """
    src = sqlite3.connect(source)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _seed_remote_db(host: str, remote_db: str, local_db: Path) -> bool:
    """Seed ``remote_db`` on ``host`` from a snapshot of ``local_db``.

    The destination is never written in place. The snapshot lands at a
    sibling staging name and is renamed with ``mv -n`` only after the copy
    completed, so an interrupted transfer, or a file that appeared at the
    destination meanwhile, cannot leave a truncated database there.
    Creates the remote directory if needed.
    """
    legacy_guard.check_path(local_db, whole_file=True)
    _ensure_mux_dir()
    remote_dir = _quote_remote_path(str(Path(remote_db).parent))
    subprocess.run(
        ["ssh", *_SSH_MUX_OPTS, host, f"mkdir -p {remote_dir}"],
        capture_output=True,
    )

    # Sibling path: same filesystem, so the final rename is atomic.
    staging = f"{remote_db}.seeding.{os.getpid()}"
    staging_q = _quote_remote_path(staging)
    remote_q = _quote_remote_path(remote_db)

    # SQLite online backup includes committed WAL pages without copying a live DB.
    with tempfile.TemporaryDirectory(prefix="session-sync-seed-") as tmp:
        snapshot = Path(tmp) / "sessions.db"
        # The seed is a whole copy of the 0600 record, and scp creates the
        # remote copy with this file's mode (F-AST-14). Left to
        # sqlite3.connect it is created under the umask (0644 under 022), so
        # it is created here, owner-only and empty, before SQLite writes it.
        fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with sqlite3.connect(local_db) as source, sqlite3.connect(snapshot) as dest:
            source.backup(dest)
            legacy_guard.check_database(dest)
        legacy_guard.check_path(local_db, whole_file=True)
        copied = subprocess.run(
            [
                "scp",
                *_SSH_MUX_OPTS,
                str(snapshot),
                f"{host}:{_remote_path_for_scp(staging)}",
            ],
            capture_output=True,
            text=True,
        )
    if copied.returncode != 0:
        logger.error(f"Seed copy to {host}:{staging} failed: {copied.stderr.strip()}")
        subprocess.run(
            ["ssh", *_SSH_MUX_OPTS, host, f"rm -f {staging_q}"], capture_output=True
        )
        return False

    # mv -n never clobbers. If the destination appeared meanwhile the staging
    # file is left behind, which the trailing test turns into a failure
    # regardless of how this coreutils version reports a skipped move.
    moved = subprocess.run(
        [
            "ssh",
            *_SSH_MUX_OPTS,
            host,
            f"mv -n {staging_q} {remote_q} && test ! -e {staging_q}",
        ],
        capture_output=True,
        text=True,
    )
    if moved.returncode != 0:
        logger.error(
            f"Seed rename refused: {host}:{remote_db} already exists; "
            f"{moved.stderr.strip() or 'staging file left in place'}"
        )
        subprocess.run(
            ["ssh", *_SSH_MUX_OPTS, host, f"rm -f {staging_q}"], capture_output=True
        )
        return False
    return True


def _remote_sql(host: str, db_path: str, query: str) -> str:
    """Execute a SQL query on the remote DB via SSH and return stdout."""
    _ensure_mux_dir()
    remote_path = _quote_remote_path(db_path)
    result = subprocess.run(
        [
            "ssh",
            *_SSH_MUX_OPTS,
            host,
            f"sqlite3 {remote_path} {shlex.quote(query)}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Remote SQL failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _get_session_ids(
    db_path_or_host: Path | str, remote_db: str | None = None
) -> set[str]:
    """Get all session IDs from a local or remote DB."""
    if isinstance(db_path_or_host, Path):
        conn = sqlite3.connect(db_path_or_host)
        ids = {r[0] for r in conn.execute("SELECT id FROM sessions").fetchall()}
        conn.close()
        return ids
    # Remote
    assert remote_db is not None, "remote_db required for remote queries"
    raw = _remote_sql(db_path_or_host, remote_db, "SELECT id FROM sessions")
    return set(raw.splitlines()) if raw else set()


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _require_current_schema(target: Path | tuple[str, str]) -> None:
    """Reject incompatible databases before building or streaming a large dump.

    Native repair applies migrations behind its backup; sync never guesses
    missing columns or discards populated source fields to fit an old schema.
    """
    from agent_session_tools.migrations import CURRENT_VERSION

    if isinstance(target, Path):
        with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        location = "local machine"
        path = str(target)
    else:
        host, path = target
        raw = _remote_sql(host, path, "PRAGMA user_version")
        try:
            version = int(raw)
        except ValueError as exc:
            raise RuntimeError(
                "Cannot read remote database schema version; no sync attempted"
            ) from exc
        location = f"remote machine {host}"
    if version < CURRENT_VERSION:
        raise RuntimeError(
            f"Database schema v{version} on {location} is older than required v{CURRENT_VERSION}. "
            f"Run session-repair --apply --db {shlex.quote(path)} on that machine, then retry session-sync all. "
            "No conversation data has been transferred."
        )
    if version > CURRENT_VERSION:
        raise RuntimeError(
            f"Database schema v{version} on {location} is newer than this tool's v{CURRENT_VERSION}; "
            "upgrade agent-session-tools on both machines before syncing."
        )
    if not isinstance(target, Path):
        _check_legacy_remote(*target)


def _check_legacy_remote(host: str, db_path: str) -> set[str]:
    tables = set(
        _remote_sql(
            host, db_path, "SELECT name FROM sqlite_master WHERE type='table'"
        ).splitlines()
    )
    queries = list(legacy_guard.protected_queries(tables))
    if queries:
        query = (
            "SELECT CASE WHEN "
            + " OR ".join("EXISTS(" + q + ")" for q in queries)
            + " THEN 1 ELSE 0 END"
        )
        if _remote_sql(host, db_path, query) != "0":
            raise legacy_guard.LegacySyncRefused(legacy_guard.MESSAGE)
    return tables


def _build_insert_select_sql(
    table: str,
    *,
    id_filter: str | None = None,
    include_seq: bool = False,
) -> str:
    """Emit additive UPSERTs; never REPLACE rows carrying local evidence."""
    columns = list(TABLE_SYNC_COLUMNS[table])
    if table == "messages" and include_seq:
        columns.append("seq")
    quoted_columns = [_quote_identifier(column) for column in columns]
    literal_expr = " || ',' || ".join(f"quote({col})" for col in quoted_columns)
    where_clause = f" WHERE {id_filter}" if id_filter else ""
    if table in {"sessions", "messages"}:
        # Only fill absent fields. A different nonempty message is a conflict,
        # not a newer version merely because its session timestamp increased.
        assignments = []
        for col in columns:
            if col in {"id", "source", "session_id"}:
                continue
            value = f"COALESCE(NULLIF({table}.{col}, ''), excluded.{col})"
            if table == "messages" and col == "role":
                value = "CASE WHEN COALESCE(messages.content, '') = '' THEN excluded.role ELSE messages.role END"
            if table == "sessions" and col == "updated_at":
                value = "CASE WHEN julianday(excluded.updated_at) > COALESCE(julianday(sessions.updated_at), 0) THEN excluded.updated_at ELSE COALESCE(sessions.updated_at, excluded.updated_at) END"
            assignments.append(f"{col} = {value}")
        suffix = " ON CONFLICT(id) DO UPDATE SET " + ", ".join(assignments) + ";"
    else:
        # Preserve destination annotations and union new tags/references.
        suffix = " ON CONFLICT DO NOTHING;"
    if table == "messages":
        # Do not resurrect empty exporter artifacts absent at the destination.
        # Existing empty IDs remain available to their evidence references.
        # A source-only reference to an omitted row fails the transaction under
        # foreign_keys=ON, requiring explicit repair instead of silently loss.
        def literal(value: str) -> str:
            return "'" + value.replace("'", "''") + "'"

        prefix = f"INSERT INTO messages ({', '.join(quoted_columns)}) SELECT "
        condition = " WHERE trim(coalesce("
        between = ", '')) != '' OR EXISTS(SELECT 1 FROM messages WHERE id="
        return (
            f"SELECT {literal(prefix)} || {literal_expr} || {literal(condition)} "
            f"|| quote(content) || {literal(between)} || quote(id) "
            f"|| {literal(')' + suffix)} FROM messages{where_clause};"
        )
    suffix_literal = suffix.replace("'", "''")
    return (
        f"SELECT 'INSERT INTO {table} ({', '.join(quoted_columns)}) VALUES (' "
        f"|| {literal_expr} || '){suffix_literal}' FROM {table}{where_clause};"
    )


def _build_global_upsert_select_sql(table: str) -> str:
    """Build a SELECT emitting a recency-gated upsert for one global-sync table.

    Every row of a ``GLOBAL_SYNC_TABLES`` table is dumped with no per-row
    filter. Session-scoped rows use a separate conservative merge policy;
    global learning state instead retains its existing recency policy. Without a recency check, a stale machine's
    dump silently reverts a newer row the destination already has (a board
    move, a teach-back score, a progress update).

    So the gate has to travel with the row instead of living in a Python-side
    filter: emit ``INSERT ... ON CONFLICT(<pk>) DO UPDATE SET ... WHERE
    excluded.updated_at > COALESCE(<table>.updated_at, '')``. SQLite evaluates
    that WHERE clause on the destination, at apply time, against the
    destination's own current row -- so this is correct whether the
    generated SQL is streamed into a local file or piped into a remote
    ``sqlite3`` over SSH; no round-trip to read the destination first is
    needed. If the destination row is newer (or equal), the ON CONFLICT
    branch's WHERE is false, so SQLite neither inserts (conflict) nor
    updates (WHERE unmet) -- the destination row survives untouched.

    R-19b (M3 council, arbitration A1/A1'): a bare ``excluded.updated_at >
    <table>.updated_at`` is NULL-falsy -- SQL comparisons involving NULL
    evaluate to NULL, and a NULL WHERE result is treated as false. A
    destination row whose ``updated_at`` is NULL therefore could never be
    overwritten by *any* source row, however new, freezing it forever. The
    ``COALESCE(<table>.updated_at, <very old date>)`` on the destination side
    treats a NULL destination as "older than any real timestamp", so a dated
    source row now correctly wins. The source side is deliberately left
    bare: a NULL *source* `updated_at` (``excluded.updated_at > ...``) still
    evaluates to NULL/false and is skipped -- "no signal" from the incoming
    row should never win, only a destination with no signal should lose.
    Both halves of this decision are covered by `test_sync_r19.py`.

    R-19f (M3 council, arbitration X1): both sides are wrapped in SQLite's
    ``datetime()`` rather than compared as bare strings. Every current
    writer of a ``GLOBAL_SYNC_TABLES`` ``updated_at`` uses SQL
    ``datetime('now')``/``CURRENT_TIMESTAMP`` (both produce the same
    canonical ``YYYY-MM-DD HH:MM:SS`` form -- confirmed table-by-table in
    `evidence/M3/R-19f/00-dod.md`), so today's writes never actually hit a
    mismatch here. But real format heterogeneity for timestamps genuinely
    exists elsewhere in this codebase (the `sessions.updated_at` exporters:
    kiro/codex's UTC-aware ``isoformat()``, Claude's raw ``...Z`` passthrough,
    opencode's naive ``isoformat()``), and a bare string compare is silently
    wrong across formats that put a different character at the same
    position -- e.g. ``'...T00:00:01Z' > '...23:59:59'`` is true by pure
    lexical accident (``'T' > ' '`` in ASCII), even though 00:00:01 is hours
    *earlier* the same day. `datetime()` normalizes any SQLite-recognised
    time-string (space- or T-separated, Z-suffixed, +HH:MM-offset, with or
    without fractional seconds) to the same canonical form before comparing,
    so this gate is not silently wrong if a future writer -- or a foreign
    row synced in from an older/different format -- ever disagrees with
    today's uniform writers. ``datetime()`` of an empty string or NULL
    returns NULL, so the destination fallback uses ``'0001-01-01'`` (a real
    parseable "infinitely old" date), not ``''`` -- an empty-string fallback
    wrapped in ``datetime()`` would silently turn back into NULL and
    reopen the R-19b bug it's meant to prevent.
    """
    columns = TABLE_SYNC_COLUMNS[table]
    pk_columns = GLOBAL_TABLE_PRIMARY_KEYS[table]
    quoted_columns = [_quote_identifier(column) for column in columns]
    concept_columns = {
        "concepts": {"id"},
        "concept_aliases": {"concept_id"},
        "concept_relations": {"source_concept_id", "target_concept_id"},
        "message_concepts": {"concept_id"},
    }.get(table, set())

    def emitted_value(column: str) -> str:
        quoted = _quote_identifier(column)
        if column in concept_columns:
            return (
                "'(SELECT target_id FROM sync_concept_ids WHERE source_id=' || quote("
                + quoted
                + ") || ')'"
            )
        return f"quote({quoted})"

    literal_expr = " || ',' || ".join(emitted_value(column) for column in columns)
    update_columns = [c for c in columns if c not in pk_columns]
    set_clause = ", ".join(
        f"{_quote_identifier(c)} = excluded.{_quote_identifier(c)}"
        for c in update_columns
    )
    conflict_target = ", ".join(_quote_identifier(c) for c in pk_columns)
    updated_at_col = _quote_identifier("updated_at")
    # parked_topics has the sync UUID plus known natural uniqueness: modern
    # pending(question,source), or the legacy session/question/source tuple.
    # Catch that table's alternative constraints without changing its schema;
    # preserve destination id/sync_key and apply the same recency policy.
    conflict_clause = (
        "ON CONFLICT" if table == "parked_topics" else f"ON CONFLICT({conflict_target})"
    )
    return (
        f"SELECT 'INSERT INTO {table} "
        f"({', '.join(quoted_columns)}) VALUES (' || {literal_expr} || ') "
        f"{conflict_clause} DO UPDATE SET {set_clause} "
        f"WHERE datetime(excluded.{updated_at_col}) > "
        f"datetime(COALESCE({table}.{updated_at_col}, ''0001-01-01''));' "
        f"FROM {table};"
    )


def _build_concept_map_select_sql() -> str:
    """Emit transient source-ID mappings before inserting concepts/edges.

    A natural name/domain match keeps the destination concept ID, ensuring
    pre-existing references remain valid; incoming references use the map.
    """
    return """
    SELECT 'INSERT INTO sync_concept_ids(source_id,target_id,name,domain) VALUES ('
      || quote(id) || ', COALESCE((SELECT id FROM concepts WHERE name='
      || quote(name) || ' AND domain=' || quote(domain) || '), '
      || quote(id) || '), ' || quote(name) || ', ' || quote(domain) || ');'
    FROM concepts;
    """


def _parked_json_expression(columns: list[str]) -> str:
    pairs = []
    for column in sorted(columns):
        pairs.extend(["'" + column.replace("'", "''") + "'", _quote_identifier(column)])
    return "json_object(" + ", ".join(pairs) + ")"


def _build_parked_archive_select_sql(columns: list[str]) -> str:
    """Emit complete original source rows, including host-specific columns."""
    prefix = "INSERT OR IGNORE INTO sync_row_archive(table_name,row_json) VALUES ('parked_topics',"
    escaped = prefix.replace("'", "''")
    return f"SELECT '{escaped}' || quote({_parked_json_expression(columns)}) || ');' FROM parked_topics;"


def _remote_dump_queries(host: str, db_path: str, session_ids: set[str]) -> list[str]:
    tables = _check_legacy_remote(host, db_path)
    message_columns = set(
        _remote_sql(
            host, db_path, "SELECT name FROM pragma_table_info('messages')"
        ).splitlines()
    )
    parked_columns = (
        _remote_sql(
            host, db_path, "SELECT name FROM pragma_table_info('parked_topics')"
        ).splitlines()
        if "parked_topics" in tables
        else []
    )
    return [
        legacy_guard.transaction_guard(tables),
        *_build_dump_queries(
            session_ids,
            tables,
            include_seq="seq" in message_columns,
            parked_columns=parked_columns,
        ),
    ]


def _build_dump_queries(
    session_ids: set[str],
    available_tables: set[str] | None = None,
    *,
    include_seq: bool = False,
    parked_columns: list[str] | None = None,
) -> list[str]:
    """Build SQL queries that emit replayable INSERT statements."""

    def _has_table(table: str) -> bool:
        return available_tables is None or table in available_tables

    queries: list[str] = []
    if parked_columns and _has_table("parked_topics"):
        queries.append(_build_parked_archive_select_sql(parked_columns))
    if available_tables is not None and "sync_row_archive" in available_tables:
        queries.append(
            "SELECT 'INSERT OR IGNORE INTO sync_row_archive(table_name,row_json) VALUES (' || quote(table_name) || ',' || quote(row_json) || ');' FROM sync_row_archive;"
        )
    if session_ids:
        placeholders = ",".join(f"'{sid}'" for sid in session_ids)
        if _has_table("sessions"):
            queries.append(
                _build_insert_select_sql(
                    "sessions", id_filter=f"id IN ({placeholders})"
                )
            )
        for table in SYNC_TABLES:
            if table == "sessions" or not _has_table(table):
                continue
            queries.append(
                _build_insert_select_sql(
                    table,
                    id_filter=f"session_id IN ({placeholders})",
                    include_seq=include_seq,
                )
            )

    for table in GLOBAL_SYNC_TABLES:
        if not _has_table(table):
            continue
        if table == "concepts":
            queries.append(_build_concept_map_select_sql())
        queries.append(_build_global_upsert_select_sql(table))
    return queries


def _timestamp_key(value: str | None) -> tuple[int, object]:
    """Return a comparable key for sync timestamps across mixed formats."""
    if value is None:
        return (0, "")

    text = str(value).strip()
    if not text:
        return (0, "")

    if text.isdigit():
        raw = int(text)
        # Treat 13+ digit values as milliseconds since epoch
        if raw >= 10**12:
            raw = raw / 1000
        try:
            return (2, datetime.fromtimestamp(raw, tz=UTC))
        except (OverflowError, OSError, ValueError):
            return (1, text)

    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return (1, text)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return (2, dt)


def _get_sync_state(
    local_db: Path, host: str, remote_db: str, reconcile: bool = False
) -> tuple[set[str], set[str]]:
    """Calculate new + updated session IDs by comparing updated_at timestamps.

    Returns (new_ids, updated_ids).
    """
    # Get local sessions with timestamps
    conn = sqlite3.connect(local_db)
    local_sessions = {
        r[0]: r[1]
        for r in conn.execute("SELECT id, updated_at FROM sessions").fetchall()
    }
    conn.close()

    # Get remote sessions with timestamps (pipe-delimited)
    raw = _remote_sql(
        host, remote_db, "SELECT id || '|' || COALESCE(updated_at,'') FROM sessions"
    )
    remote_sessions = {}
    for line in raw.splitlines():
        if "|" in line:
            sid, ts = line.split("|", 1)
            remote_sessions[sid] = ts
        elif line:
            remote_sessions[line] = ""

    new_ids = set(local_sessions) - set(remote_sessions)
    updated_ids = set()
    for sid in set(local_sessions) & set(remote_sessions):
        local_ts = local_sessions[sid] or ""
        remote_ts = remote_sessions[sid] or ""
        if reconcile or _timestamp_key(local_ts) > _timestamp_key(remote_ts):
            updated_ids.add(sid)

    return new_ids, updated_ids


def _dump_delta_sql(db_path: Path, session_ids: set[str]) -> str:
    """Generate additive replayable SQL from a consistent source read snapshot.

    Includes the selected conversations, global learning metadata, and durable
    parked-topic snapshots; all values are quoted by SQLite itself.
    """
    if not session_ids:
        return ""

    legacy_guard.check_config(load_config())
    _validate_session_ids(session_ids)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN")
        legacy_guard.check_database(conn)
        available_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        lines: list[str] = []
        include_seq = any(
            row[1] == "seq" for row in conn.execute("PRAGMA table_info(messages)")
        )
        parked_columns = [
            row[1] for row in conn.execute("PRAGMA table_info(parked_topics)")
        ]
        for query in _build_dump_queries(
            session_ids,
            available_tables,
            include_seq=include_seq,
            parked_columns=parked_columns,
        ):
            lines.extend(row[0] for row in conn.execute(query).fetchall())
        legacy_guard.check_path(db_path)
        return "\n".join(lines) + ("\n" if lines else "")
    finally:
        conn.close()


# FTS repair appended to every import. Two reasons this must rebuild from
# the messages table rather than use FTS5's ('rebuild') command:
# 1. Legacy INSERT OR REPLACE statements fired insert triggers but NOT
#    delete triggers (SQLite's REPLACE skips them unless recursive_triggers
#    is on), so every updated session leaks orphaned FTS rows.
# 2. ('rebuild') rebuilds the inverted index from the FTS table's OWN
#    content store — it preserves those orphans. This exact mechanism once
#    grew a sessions DB to 45GB.
_LEGACY_FTS_REPAIR_SQL = (
    "DELETE FROM messages_fts;\n"
    "INSERT INTO messages_fts(rowid, content, session_id, role) "
    "SELECT rowid, content, session_id, role FROM messages "
    "WHERE content IS NOT NULL;\n"
)
_FTS_REPAIR_SQL = "INSERT INTO messages_fts(messages_fts) VALUES('rebuild');\n"


_SYNC_TRANSACTION_PREFIX = """
PRAGMA foreign_keys=ON;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS sync_row_archive(table_name TEXT NOT NULL, row_json TEXT NOT NULL, PRIMARY KEY(table_name,row_json)) WITHOUT ROWID;
CREATE TEMP TABLE sync_archive_before(n INTEGER);
INSERT INTO sync_archive_before SELECT count(*) FROM sync_row_archive;
CREATE TEMP TABLE sync_conflicts(message_id TEXT PRIMARY KEY);
CREATE TEMP TABLE sync_concept_ids(source_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, name TEXT, domain TEXT);
CREATE TEMP TRIGGER sync_concept_identity BEFORE INSERT ON sync_concept_ids
WHEN EXISTS(SELECT 1 FROM concepts WHERE id=NEW.target_id AND (name IS NOT NEW.name OR domain IS NOT NEW.domain))
BEGIN SELECT RAISE(ABORT, 'Concept identity conflict'); END;

CREATE TEMP TRIGGER sync_message_identity BEFORE INSERT ON main.messages
WHEN EXISTS(SELECT 1 FROM messages WHERE id=NEW.id AND session_id != NEW.session_id)
BEGIN SELECT RAISE(ABORT, 'Message identity conflict'); END;
CREATE TEMP TRIGGER sync_session_identity BEFORE INSERT ON main.sessions
WHEN EXISTS(SELECT 1 FROM sessions WHERE id=NEW.id AND source != NEW.source)
BEGIN SELECT RAISE(ABORT, 'Session identity conflict'); END;
CREATE TEMP TRIGGER sync_content_conflict BEFORE INSERT ON main.messages
WHEN EXISTS(SELECT 1 FROM messages WHERE id=NEW.id AND COALESCE(content,'') != ''
 AND COALESCE(NEW.content,'') != '' AND content != NEW.content)
BEGIN INSERT OR IGNORE INTO sync_conflicts VALUES(NEW.id); END;
"""


def _stream_sql_to_target(sql: str, target: Path | tuple[str, str]) -> bool:
    """Stream SQL into a local DB or remote DB over SSH.

    target is either a local Path or (host, db_path) tuple.
    """
    if not sql.strip():
        return True

    legacy_guard.check_config(load_config())
    external_fts = True
    if isinstance(target, Path):
        with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as conn:
            legacy_guard.check_database(conn)
            target_tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            parked_columns = [
                row[1] for row in conn.execute("PRAGMA table_info(parked_topics)")
            ]
            fts_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages_fts'"
            ).fetchone()
            external_fts = bool(
                fts_row
                and fts_row[0]
                and "content='messages'" in fts_row[0].replace('"', "'").lower()
            )
    else:
        target_tables = _check_legacy_remote(*target)
        parked_columns = _remote_sql(
            target[0], target[1], "SELECT name FROM pragma_table_info('parked_topics')"
        ).splitlines()
        fts_sql = _remote_sql(
            target[0],
            target[1],
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages_fts'",
        )
        external_fts = "content='messages'" in fts_sql.replace('"', "'").lower()
    archive_target = (
        (
            "INSERT OR IGNORE INTO sync_row_archive(table_name,row_json) SELECT 'parked_topics', "
            + _parked_json_expression(parked_columns)
            + " FROM parked_topics;\n"
        )
        if parked_columns
        else ""
    )
    fts_repair = _FTS_REPAIR_SQL if external_fts else _LEGACY_FTS_REPAIR_SQL
    sql = (
        _SYNC_TRANSACTION_PREFIX
        + legacy_guard.transaction_guard(target_tables)
        + archive_target
        + sql
        + "\n"
        + fts_repair
        + archive_target
        + "\nSELECT 'sync_conflicts|' || count(*) FROM sync_conflicts;\nSELECT 'sync_archived|' || ((SELECT count(*) FROM sync_row_archive)-(SELECT n FROM sync_archive_before));\nCOMMIT;\n"
    )

    if isinstance(target, Path):
        result = subprocess.run(
            ["sqlite3", "-bail", str(target)],
            input=sql,
            capture_output=True,
            text=True,
        )
    else:
        host, db_path = target
        result = subprocess.run(
            [
                "ssh",
                *_SSH_MUX_OPTS,
                "-C",
                host,
                f"sqlite3 -bail {_quote_remote_path(db_path)}",
            ],
            input=sql,
            capture_output=True,
            text=True,
        )

    if result.returncode != 0:
        logger.error(
            "SQL import failed; transaction rolled back: %s", result.stderr.strip()
        )
        return False
    for line in result.stdout.splitlines():
        if line.startswith("sync_archived|") and line.split("|", 1)[1] != "0":
            console.print(
                f"[dim]Preserved {line.split('|', 1)[1]} original metadata snapshots in sync_row_archive.[/dim]"
            )
        if line.startswith("sync_conflicts|") and line.split("|", 1)[1] != "0":
            console.print(
                f"[yellow]Retained destination content for {line.split('|', 1)[1]} divergent message(s); review with session-repair merge. No content was overwritten.[/yellow]"
            )
    return True


from agent_session_tools.maintenance import create_backup  # noqa: E402


# Remote backups older than the newest N per destination are rotated out on
# every call -- otherwise unbounded `.bak-<timestamp>` copies accumulate next
# to the remote DB forever (M3 council, arbitration A9). Mirrors
# `create_backup`'s local retention default (maintenance.py:database.backup_retention).
_REMOTE_BACKUP_RETENTION = 5


def _remote_backup(host: str, remote_db: str) -> str | None:
    """Back up the remote DB to a timestamped copy before writing to it.

    Mirrors `create_backup`'s naming (``<stem>.bak-<timestamp>`` next to the
    original) but runs the copy on the remote host over SSH, since the file
    is not locally reachable. R-19 / D1: `pull` already backs up the side
    that can lose data (`create_backup(local_db)`); `push` and the remote
    side of `sync` did not back up the *remote* -- the side their own writes
    can revert -- at all. Returns the remote backup path, or None if there is
    nothing to back up (remote DB absent) or the copy failed (logged, not
    raised here -- R-19d makes the *callers* decide whether a failed backup
    blocks the write; this function's only job is to attempt one and report
    whether it succeeded).

    R-19c (M3 council, arbitration A2): this used to be a plain `cp -p` of
    the remote file. In WAL mode, data committed but not yet checkpointed
    into the main `.db` file lives in the sibling `-wal` file -- a file copy
    of just the `.db` file silently misses it (verified directly: a row
    committed with no explicit checkpoint was present in a `.backup()` copy
    and absent from a `cp -p` of the same database at the same instant). The
    sqlite3 CLI's `.backup` dot-command is the same WAL-aware mechanism as
    Python's `sqlite3.Connection.backup()` (used by `maintenance.create_backup`
    for the equivalent local fix) -- it can run against the remote file over
    SSH without a live Python connection to it.
    """
    _ensure_mux_dir()
    remote_path = _quote_remote_path(remote_db)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{remote_db}.bak-{timestamp}"
    backup_sql = shlex.quote(f".backup '{backup_path}'")
    # Retention runs in the same SSH round-trip as the backup itself: list
    # this destination's own `.bak-*` copies newest-first, keep the newest
    # _REMOTE_BACKUP_RETENTION, delete the rest. The `while read` loop (not
    # `xargs`) is deliberate -- xargs's "don't run the command on empty
    # input" behaviour is a GNU extension (`-r`/`--no-run-if-empty`); BSD
    # xargs (macOS, most remote endpoints in practice) lacks the flag, and a
    # bare `xargs rm` on empty input still invokes `rm` with no arguments on
    # some platforms. A `while read` loop is a no-op on empty input on every
    # POSIX shell, with no flag to get wrong.
    rotate_cmd = (
        f"ls -t {remote_path}.bak-* 2>/dev/null | tail -n +{_REMOTE_BACKUP_RETENTION + 1} "
        '| while read -r f; do rm -f "$f"; done'
    )
    result = subprocess.run(
        [
            "ssh",
            *_SSH_MUX_OPTS,
            host,
            f"test -f {remote_path} && sqlite3 {remote_path} {backup_sql} && ({rotate_cmd})",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        logger.warning(
            "Remote backup skipped for %s:%s (%s)",
            host,
            remote_db,
            result.stderr.strip() or "remote DB not found",
        )
        return None
    logger.info("Remote backup created: %s:%s", host, backup_path)
    return backup_path


def _backup_destination(target: Path | tuple[str, str]) -> Path | str | None:
    """Back up whatever `_stream_sql_to_target` is about to write to.

    R-19 / D1: `pull` has always backed up its destination
    (`create_backup(local_db)`, above in `pull()`) before applying a dump --
    it is the side that can lose data. `push` and the remote side of `sync`
    write to the *other* machine and took no backup at all. This dispatches
    to the same local `create_backup` `pull` uses when `target` is a local
    Path, or to `_remote_backup` when it is a (host, remote_db) tuple, so
    every write path backs up its destination the same way.
    """
    if isinstance(target, Path):
        if not target.exists():
            return None
        return create_backup(target)
    host, remote_db = target
    return _remote_backup(host, remote_db)


def show_db_stats(db_path: Path, label: str = "Database") -> None:
    """Show database statistics."""
    if not db_path.exists():
        console.print(f"[red]Database not found: {db_path}[/red]")
        return

    conn = sqlite3.connect(db_path)
    sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    # Get sources breakdown
    sources = conn.execute(
        "SELECT source, COUNT(*) FROM sessions GROUP BY source ORDER BY COUNT(*) DESC"
    ).fetchall()

    conn.close()

    table = Table(title=f"{label}: {db_path.name}")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("Sessions", str(sessions))
    table.add_row("Messages", str(messages))
    table.add_row("Size", f"{db_path.stat().st_size / 1024 / 1024:.1f} MB")

    for source, count in sources[:5]:
        table.add_row(f"  {source or 'unknown'}", str(count))

    console.print(table)


_remote_argument = typer.Argument(
    help="Endpoint name, user@host (DB at ~/.config/studyloop/sessions.db), "
    "or user@host:/path"
)


_tier_option = typer.Option(
    "--tier",
    help="Which DB tier to sync: 'hot' (local sessions.db, default) or "
    "'full' (complete-history record; endpoint needs 'full_db' configured).",
)


_user_option = typer.Option(
    "--user",
    "-u",
    help="SSH user for a memory.sync peer (overrides the host inventory)",
)

_debug_option = typer.Option(
    "--debug",
    help="Check the memory.sync peer's key, host key and grants first, and "
    "show what failed (the same checks as `session-sync peer check`)",
)


# Matches replication.run_lock.DEFAULT_LOCK_TIMEOUT -- not imported at module
# scope to keep this module's own import light (replication.run_lock pulls in
# the replication package); _structured() imports the real module lazily.
_DEFAULT_LOCK_TIMEOUT = 900.0

_lock_timeout_option = typer.Option(
    "--lock-timeout",
    help=(
        "Seconds to wait for another structured sync run on this database "
        "(a memory.sync peer) before giving up"
    ),
)

# Matches replication.coordinator.DEFAULT_RETRIES -- not imported at module
# scope for the same reason as _DEFAULT_LOCK_TIMEOUT above.
_DEFAULT_RETRIES = 2

_retries_option = typer.Option(
    "--retries",
    help=(
        "Times to re-run the whole synchronize on a new connection after an "
        "optimistic refusal (a memory.sync peer); 0 disables"
    ),
)


@app.command()
def pull(
    remote: Annotated[str, _remote_argument],
    db: Annotated[
        Path | None, typer.Option("--db", "-d", help="Local database path")
    ] = None,
    no_backup: Annotated[bool, typer.Option("--no-backup", help="Skip backup")] = False,
    tier: Annotated[str, _tier_option] = "hot",
    reconcile: Annotated[
        bool,
        typer.Option(
            "--reconcile",
            help="Revisit shared sessions even when timestamps are unchanged",
        ),
    ] = False,
    user: Annotated[str | None, _user_option] = None,
    lock_timeout: Annotated[float, _lock_timeout_option] = _DEFAULT_LOCK_TIMEOUT,
    retries: Annotated[int, _retries_option] = _DEFAULT_RETRIES,
    debug: Annotated[bool, _debug_option] = False,
) -> None:
    """Pull new sessions from remote via SQL streaming."""
    if _structured(
        remote,
        db,
        tier,
        "pull",
        user=user,
        lock_timeout=lock_timeout,
        retries=retries,
        debug=debug,
    ):
        return
    local_db = _local_db_for_tier(tier, db)
    _check_legacy(remote, local_db)
    host, remote_db = _resolve_remote(remote, tier)

    console.print(f"[bold]Pulling from:[/bold] {remote}")
    console.print(f"[bold]Local DB:[/bold] {local_db}")
    console.print()

    if not local_db.exists():
        console.print(f"[red]❌ Local database not found: {local_db}[/red]")
        raise typer.Exit(1)

    _require_current_schema(local_db)

    if not no_backup and create_backup(local_db) is None:
        console.print(
            "[red]Could not back up local destination; refusing to import without a backup.[/red]"
        )
        raise typer.Exit(1)

    show_db_stats(local_db, "Local (before)")

    try:
        remote_has_db = _remote_db_exists(host, remote_db)
    except RemoteProbeError as exc:
        console.print(f"[red]❌ {exc}[/red]")
        raise typer.Exit(1) from exc
    if not remote_has_db:
        console.print("[yellow]⚠ Remote database not found — nothing to pull.[/yellow]")
        console.print(
            f"[dim]Use 'session-sync push {remote}' to seed the remote first.[/dim]"
        )
        return

    _require_current_schema((host, remote_db))

    # Calculate delta: what does remote have that's new or newer?
    console.print("\n[bold]Calculating delta...[/bold]")
    # Reverse: remote is "local" from the perspective of what to pull
    # We need remote's updated_at vs our updated_at
    # Reuse _get_sync_state but swap: get remote sessions newer than ours
    raw = _remote_sql(
        host, remote_db, "SELECT id || '|' || COALESCE(updated_at,'') FROM sessions"
    )
    remote_sessions = {}
    for line in raw.splitlines():
        if "|" in line:
            sid, ts = line.split("|", 1)
            remote_sessions[sid] = ts
        elif line:
            remote_sessions[line] = ""

    conn = sqlite3.connect(local_db)
    local_sessions = {
        r[0]: r[1] or ""
        for r in conn.execute("SELECT id, updated_at FROM sessions").fetchall()
    }
    conn.close()

    new_ids = set(remote_sessions) - set(local_sessions)
    if tier == "hot":
        # Prune-awareness: sessions we deliberately pruned live in the local
        # full DB — the remote having them does not make them "new".
        pruned = _pruned_session_ids(new_ids)
        if pruned:
            console.print(
                f"[dim]Skipping {len(pruned)} session(s) pruned locally "
                "(present in full DB).[/dim]"
            )
            new_ids -= pruned
    updated_ids = {
        sid
        for sid in set(remote_sessions) & set(local_sessions)
        if reconcile
        or _timestamp_key(remote_sessions[sid]) > _timestamp_key(local_sessions[sid])
    }
    all_ids = new_ids | updated_ids

    if not all_ids:
        console.print("[green]✅ Already up to date[/green]")
        return

    console.print(
        f"  New: [cyan]{len(new_ids)}[/cyan], Updated: [cyan]{len(updated_ids)}[/cyan]"
    )

    # Dump from remote
    _validate_session_ids(all_ids)
    commands = _remote_dump_queries(host, remote_db, all_ids)
    result = subprocess.run(
        [
            "ssh",
            *_SSH_MUX_OPTS,
            "-C",
            host,
            f"sqlite3 -bail {_quote_remote_path(remote_db)}",
        ],
        input="BEGIN;\n" + "\n".join(commands) + "\nCOMMIT;",
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Remote dump failed; no data imported: "
            + (
                result.stderr.splitlines()[0]
                if result.stderr
                else f"exit {result.returncode}"
            )
        )
    sql = result.stdout

    console.print("[bold]Importing...[/bold]")
    if not _stream_sql_to_target(sql, local_db):
        console.print("[red]❌ Failed to import[/red]")
        raise typer.Exit(1)

    console.print(
        f"\n[green]✅ Pulled {len(new_ids)} new, {len(updated_ids)} updated[/green]"
    )
    show_db_stats(local_db, "Local (after)")


@app.command()
def push(
    remote: Annotated[str, _remote_argument],
    db: Annotated[
        Path | None, typer.Option("--db", "-d", help="Local database path")
    ] = None,
    tier: Annotated[str, _tier_option] = "hot",
    reconcile: Annotated[
        bool,
        typer.Option(
            "--reconcile",
            help="Revisit shared sessions even when timestamps are unchanged",
        ),
    ] = False,
    user: Annotated[str | None, _user_option] = None,
    lock_timeout: Annotated[float, _lock_timeout_option] = _DEFAULT_LOCK_TIMEOUT,
    retries: Annotated[int, _retries_option] = _DEFAULT_RETRIES,
    debug: Annotated[bool, _debug_option] = False,
) -> None:
    """Push to a memory.sync peer (structured protocol) or a legacy remote."""
    if _structured(
        remote,
        db,
        tier,
        "push",
        user=user,
        lock_timeout=lock_timeout,
        retries=retries,
        debug=debug,
    ):
        return
    local_db = _local_db_for_tier(tier, db)
    _check_legacy(remote, local_db)
    host, remote_db = _resolve_remote(remote, tier)

    console.print(f"[bold]Pushing to:[/bold] {remote}")
    console.print(f"[bold]Local DB:[/bold] {local_db}")

    if not local_db.exists():
        console.print(f"[red]❌ Local database not found: {local_db}[/red]")
        raise typer.Exit(1)

    _require_current_schema(local_db)

    show_db_stats(local_db, "Local")

    # Seed only when the probe is certain nothing is at the remote path. An
    # unknown state (no sqlite3 there, ssh failure, unreadable file) aborts:
    # seeding on a guess is how a remote DB got overwritten on 2026-11-08.
    try:
        remote_has_db = _remote_db_exists(host, remote_db)
    except RemoteProbeError as exc:
        console.print(f"[red]❌ {exc}[/red]")
        console.print("[dim]Not seeding: the remote path was left untouched.[/dim]")
        raise typer.Exit(1) from exc
    if not remote_has_db:
        console.print(
            "\n[bold]Remote database not found — seeding with full copy...[/bold]"
        )
        if _seed_remote_db(host, remote_db, local_db):
            conn = sqlite3.connect(local_db)
            count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            conn.close()
            console.print(f"[green]✅ Seeded remote with {count} sessions[/green]")
        else:
            console.print("[red]❌ Failed to copy database to remote[/red]")
            raise typer.Exit(1)
        return

    _require_current_schema((host, remote_db))

    console.print("\n[bold]Calculating delta...[/bold]")
    new_ids, updated_ids = _get_sync_state(
        local_db, host, remote_db, reconcile=reconcile
    )
    all_ids = new_ids | updated_ids

    if not all_ids:
        console.print("[green]✅ Already up to date[/green]")
        return

    console.print(
        f"  New: [cyan]{len(new_ids)}[/cyan], Updated: [cyan]{len(updated_ids)}[/cyan]"
    )

    sql = _dump_delta_sql(local_db, all_ids)

    # Back up the remote before writing to it — R-19 / D1: `pull` has always
    # backed up its destination; `push` writes to the remote and, until now,
    # took no backup of the side it can revert.
    #
    # R-19d (M3 council, arbitration A3): a failed backup used to be silently
    # ignored (the return value was discarded) -- the write proceeded anyway.
    # The whole point of the backup is recoverability if the recency gate
    # somehow doesn't save the day, so a failed backup must abort the write,
    # not merely log a warning and continue.
    if _backup_destination((host, remote_db)) is None:
        console.print(
            f"[red]❌ Could not back up the remote destination "
            f"({host}:{remote_db}) — refusing to push without a backup[/red]"
        )
        raise typer.Exit(1)

    console.print("[bold]Streaming to remote...[/bold]")
    if _stream_sql_to_target(sql, (host, remote_db)):
        console.print(
            f"[green]✅ Pushed {len(new_ids)} new, {len(updated_ids)} updated[/green]"
        )
    else:
        console.print("[red]❌ Failed to push to remote[/red]")
        raise typer.Exit(1)


@app.command()
def sync(
    remote: Annotated[str, _remote_argument],
    db: Annotated[
        Path | None, typer.Option("--db", "-d", help="Local database path")
    ] = None,
    no_backup: Annotated[bool, typer.Option("--no-backup", help="Skip backup")] = False,
    tier: Annotated[str, _tier_option] = "hot",
    reconcile: Annotated[
        bool,
        typer.Option(
            "--reconcile",
            help="Revisit shared sessions even when timestamps are unchanged",
        ),
    ] = False,
    user: Annotated[str | None, _user_option] = None,
    lock_timeout: Annotated[float, _lock_timeout_option] = _DEFAULT_LOCK_TIMEOUT,
    retries: Annotated[int, _retries_option] = _DEFAULT_RETRIES,
    debug: Annotated[bool, _debug_option] = False,
) -> None:
    """Two-way sync: stream deltas in both directions.

    Missing conversation data is exchanged; conflicting nonempty messages
    are retained on each destination and reported for review. In the hot tier, sessions
    pruned locally (present in the local full DB) are not pulled back.
    Use --tier full to consolidate the complete-history records.
    """
    if _structured(
        remote,
        db,
        tier,
        "sync",
        user=user,
        lock_timeout=lock_timeout,
        retries=retries,
        debug=debug,
    ):
        return
    local_db = _local_db_for_tier(tier, db)
    _check_legacy(remote, local_db)
    host, remote_db = _resolve_remote(remote, tier)

    console.print(f"[bold]Syncing with:[/bold] {remote}")
    console.print(f"[bold]Local DB:[/bold] {local_db}")
    console.print()

    if not local_db.exists():
        console.print(f"[red]❌ Local database not found: {local_db}[/red]")
        raise typer.Exit(1)

    _require_current_schema(local_db)

    if not no_backup and create_backup(local_db) is None:
        console.print(
            "[red]Could not back up local destination; refusing to import without a backup.[/red]"
        )
        raise typer.Exit(1)

    _require_current_schema((host, remote_db))

    # Calculate deltas in both directions using one SSH call for remote state
    console.print("[bold]Calculating deltas...[/bold]")
    raw = _remote_sql(
        host, remote_db, "SELECT id || '|' || COALESCE(updated_at,'') FROM sessions"
    )
    remote_sessions = {}
    for line in raw.splitlines():
        if "|" in line:
            sid, ts = line.split("|", 1)
            remote_sessions[sid] = ts
        elif line:
            remote_sessions[line] = ""

    conn = sqlite3.connect(local_db)
    local_sessions = {
        r[0]: r[1] or ""
        for r in conn.execute("SELECT id, updated_at FROM sessions").fetchall()
    }
    conn.close()

    # Push: local new + local newer
    push_new = set(local_sessions) - set(remote_sessions)
    push_updated = {
        sid
        for sid in set(local_sessions) & set(remote_sessions)
        if reconcile
        or _timestamp_key(local_sessions[sid]) > _timestamp_key(remote_sessions[sid])
    }
    # Pull: remote new + remote newer (hot tier: minus locally-pruned)
    pull_new = set(remote_sessions) - set(local_sessions)
    if tier == "hot":
        pruned = _pruned_session_ids(pull_new)
        if pruned:
            console.print(
                f"[dim]Skipping {len(pruned)} session(s) pruned locally "
                "(present in full DB).[/dim]"
            )
            pull_new -= pruned
    pull_updated = {
        sid
        for sid in set(local_sessions) & set(remote_sessions)
        if reconcile
        or _timestamp_key(remote_sessions[sid]) > _timestamp_key(local_sessions[sid])
    }

    console.print(
        f"  To pull: [cyan]{len(pull_new)}[/cyan] new, [cyan]{len(pull_updated)}[/cyan] updated"
    )
    console.print(
        f"  To push: [cyan]{len(push_new)}[/cyan] new, [cyan]{len(push_updated)}[/cyan] updated"
    )

    # Step 1: Pull remote → local
    pull_ids = pull_new | pull_updated
    if pull_ids:
        console.print(f"\n[bold]Step 1: Pulling {len(pull_ids)} sessions...[/bold]")
        _validate_session_ids(pull_ids)
        commands = _remote_dump_queries(host, remote_db, pull_ids)

        result = subprocess.run(
            [
                "ssh",
                *_SSH_MUX_OPTS,
                "-C",
                host,
                f"sqlite3 -bail {_quote_remote_path(remote_db)}",
            ],
            input="BEGIN;\n" + "\n".join(commands) + "\nCOMMIT;",
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "Remote dump failed; no data imported: "
                + (
                    result.stderr.splitlines()[0]
                    if result.stderr
                    else f"exit {result.returncode}"
                )
            )
        sql = result.stdout
        if sql.strip() and not _stream_sql_to_target(sql, local_db):
            console.print("[red]❌ Failed to pull[/red]")
            raise typer.Exit(1)
        console.print(
            f"[green]✓ Pulled {len(pull_new)} new, {len(pull_updated)} updated[/green]"
        )
    else:
        console.print("\n[bold]Step 1:[/bold] Nothing to pull")

    # Step 2: Push local → remote
    push_ids = push_new | push_updated
    if push_ids:
        console.print(f"\n[bold]Step 2: Pushing {len(push_ids)} sessions...[/bold]")
        sql = _dump_delta_sql(local_db, push_ids)
        # Back up the remote before this step writes to it — R-19 / D1: the
        # local side is already backed up above (`create_backup(local_db)`,
        # gated on the same `no_backup` flag); the remote side of a two-way
        # sync gets the same protection pull has always given its own
        # destination.
        #
        # R-19d: a failed backup must abort this step's write, same as push.
        if (
            sql.strip()
            and not no_backup
            and _backup_destination((host, remote_db)) is None
        ):
            console.print(
                f"[red]❌ Could not back up the remote destination "
                f"({host}:{remote_db}) — refusing to push without a backup[/red]"
            )
            raise typer.Exit(1)
        if sql.strip() and not _stream_sql_to_target(sql, (host, remote_db)):
            console.print("[red]❌ Failed to push[/red]")
            raise typer.Exit(1)
        console.print(
            f"[green]✓ Pushed {len(push_new)} new, {len(push_updated)} updated[/green]"
        )
    else:
        console.print("\n[bold]Step 2:[/bold] Nothing to push")

    if not pull_ids and not push_ids:
        console.print("\n[green]✅ Already in sync[/green]")
    else:
        console.print("\n[green]✅ Sync complete![/green]")
    show_db_stats(local_db, "Final")


@app.command("all")
def sync_all(
    db: Annotated[
        Path | None, typer.Option("--db", "-d", help="Local database path")
    ] = None,
    tier: Annotated[str, _tier_option] = "hot",
    reconcile: Annotated[
        bool,
        typer.Option(
            "--reconcile/--incremental",
            help="Revisit unchanged sessions (default) or use timestamp deltas",
        ),
    ] = True,
) -> None:
    """Push to every configured peer first, then pull from every peer.

    Uses hosts (excluding this machine by hostname), or legacy endpoints.
    Failures are reported per operation; other peers are still attempted.
    """
    from .replication.coordinator import configured_peers

    structured = configured_peers()
    peers = structured if structured is not None else list(get_endpoints(_get_config()))
    if not peers:
        console.print(
            "[yellow]No remote sync targets configured. Add hosts to config.yaml.[/yellow]"
        )
        raise typer.Exit(1)
    failures = []
    for phase, operation in (("push", push), ("pull", pull)):
        for peer in peers:
            console.print(f"\n[bold]{phase.title()} {peer}[/bold]")
            try:
                operation(remote=peer, db=db, tier=tier, reconcile=reconcile)
            except Exception as exc:
                failures.append((phase, peer))
                console.print(
                    f"[red]{phase.title()} {peer} failed ({type(exc).__name__}): {exc}[/red]"
                )
    if failures:
        console.print(
            "[red]Failed operations: "
            + ", ".join(f"{phase} {peer}" for phase, peer in failures)
            + "[/red]"
        )
        raise typer.Exit(1)
    console.print(
        f"[green]Completed push then pull for {len(peers)} configured peer(s).[/green]"
    )


@app.command()
def status(
    db: Annotated[Path | None, typer.Option("--db", "-d", help="Database path")] = None,
    json_output: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Print only the structured-sync run-lock status, as JSON",
        ),
    ] = False,
) -> None:
    """Show local database status and sync info, including whether a structured sync run holds the lock.

    ``--json`` prints only the run-lock status (this command otherwise has no
    JSON contract): ``{"held": false}``, or ``{"held": true, "pid": ...,
    "argv": ..., "phase": ..., "pid_alive": ..., "elapsed": ...,
    "since_update": ...}``. Never blocks.
    """
    from .replication.run_lock import read_holder_status, resolve_db_path

    if json_output:
        console.print_json(data=read_holder_status(resolve_db_path(_get_config(), db)))
        return

    local_db = db or _get_db_path()

    if not local_db.exists():
        console.print(f"[red]❌ Database not found: {local_db}[/red]")
        raise typer.Exit(1)

    show_db_stats(local_db, "Local Database")

    # Show recent backups
    backup_dir = get_backup_dir(_get_config())
    if backup_dir.exists():
        backups = sorted(
            backup_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        if backups:
            console.print(f"\n[bold]Recent backups:[/bold] ({backup_dir})")
            for backup in backups[:5]:
                mtime = datetime.fromtimestamp(backup.stat().st_mtime)
                size_mb = backup.stat().st_size / 1024 / 1024
                console.print(
                    f"  {backup.name} ({size_mb:.1f} MB) - {mtime:%Y-%m-%d %H:%M}"
                )

    lock_status = read_holder_status(resolve_db_path(_get_config(), db))
    console.print("\n[bold]Structured sync run lock:[/bold]")
    if not lock_status["held"]:
        console.print("  No session-sync run holds the lock.")
    else:
        alive = lock_status.get("pid_alive")
        alive_text = "unknown" if alive is None else ("yes" if alive else "no (stale)")
        console.print(f"  Held by pid {lock_status['pid']} ({lock_status['argv']})")
        console.print(f"  alive: {alive_text}")
        console.print(f"  phase: {lock_status['phase']}")
        if lock_status["elapsed"] is not None:
            console.print(f"  elapsed: {lock_status['elapsed']:.1f}s")
        if lock_status["since_update"] is not None:
            console.print(f"  last update: {lock_status['since_update']:.1f}s ago")


@app.command()
def endpoints() -> None:
    """List configured sync endpoints."""
    from .replication.coordinator import configured_peers

    from .replication import inventory

    peers = configured_peers()
    if peers is not None:
        cfg = load_config()
        table = Table(title="Configured memory peers")
        for label in ("Peer", "Host", "User", "Allowed scopes"):
            table.add_column(label)
        for peer in peers:
            item = cfg["memory"]["sync"]["peers"][peer]
            transport = item.get("ssh", {})
            # No probe here: list both inventory addresses in try order.
            host = transport.get("host") or " → ".join(inventory.addresses(cfg, peer))
            table.add_row(
                peer,
                host or "not configured",
                transport.get("user")
                or inventory.username(cfg, peer)
                or "not configured",
                ", ".join(item.get("allowed_scopes", [])),
            )
        console.print(table)
        return
    eps = get_endpoints(_get_config())
    if not eps:
        console.print("[dim]No endpoints configured in config.yaml[/dim]")
        return

    table = Table(title="Sync Endpoints")
    table.add_column("Name", style="cyan")
    table.add_column("User", style="green")
    table.add_column("Primary IP")
    table.add_column("Secondary IP")
    table.add_column("Path", style="dim")

    for name, ep in eps.items():
        ips = ep.get("ip_address", {})
        table.add_row(
            name,
            ep.get("username", ""),
            ips.get("primary_ip", ""),
            ips.get("secondary_ip", ""),
            ep.get("path", ""),
        )

    console.print(table)


def _check_legacy(remote, local_db):
    """The legacy guard, with a memory.sync hint when a bare name was typed.

    A bare name owned by a legacy ``hosts``/``endpoints`` entry keeps its old
    route. The guard's fixed refusal talks about remote paths, which reads as
    nonsense to someone who typed a host name, so name the way forward.
    """
    try:
        legacy_guard.check_path(local_db)
    except legacy_guard.LegacySyncRefused as exc:
        if "@" in remote or ":" in remote:
            raise
        raise legacy_guard.LegacySyncRefused(
            f"{exc} '{remote}' is a legacy hosts/endpoints entry; to replicate "
            f"protected memory with it, add memory.sync.node_id, "
            f"memory.sync.hosts.{remote} and a memory.sync.peers.{remote} grant "
            f"to {get_config_file()}."
        ) from exc


def _structured(
    peer,
    db,
    tier,
    direction,
    *,
    user=None,
    lock_timeout=_DEFAULT_LOCK_TIMEOUT,
    retries=_DEFAULT_RETRIES,
    debug=False,
):
    from .replication import inventory
    from .replication.coordinator import configured_peers, run
    from .replication.policy import ReplicaError
    from .replication.progress import SyncProgressRenderer
    from .replication.run_lock import SyncRunLocked

    peers = configured_peers()
    if peers is None:
        if user is not None:
            raise ReplicaError(
                "--user applies only to memory.sync peers; put the user in user@host"
            )
        if debug:
            raise ReplicaError(
                "--debug checks a memory.sync peer, and memory.sync is not "
                f"configured in {get_config_file()}"
            )
        # A bare name (no user@ and no :path) can only mean a peer. Without
        # memory.sync it used to fall through to the legacy guard, whose
        # refusal blames a remote path the learner never typed. A name that a
        # legacy `hosts`/`endpoints` entry still owns keeps its old route.
        if (
            "@" not in peer
            and ":" not in peer
            and peer not in get_endpoints(_get_config())
        ):
            raise ReplicaError(
                f"'{peer}' is not a configured memory peer: memory.sync is not "
                f"configured in {get_config_file()}. A bare host name selects the "
                "structured replication protocol, which needs memory.sync.node_id "
                f"and a memory.sync.peers.{peer} grant. No legacy fallback is allowed."
            )
        return False
    if peer not in peers:
        if peer in inventory.hosts(load_config()):
            raise ReplicaError(
                f"'{peer}' is in memory.sync.hosts but has no memory.sync.peers.{peer} "
                "grant (allowed_scopes, ssh.identity_file, ssh.known_hosts). "
                f"Create it with: session-sync peer add {peer} --scope SCOPE"
            )
        raise ReplicaError(
            "Select a peer from memory.sync.peers; remote paths are not accepted"
        )
    if tier != "hot":
        raise ReplicaError(
            "Structured full-tier lifecycle is not integrated yet; no legacy fallback is permitted"
        )
    if debug and not _print_peer_report(peer, user=user, db=db, verbose=True):
        raise typer.Exit(1)
    with SyncProgressRenderer() as reporter:
        try:
            result = run(
                peer,
                direction=direction,
                db=db,
                user=user,
                lock_timeout=lock_timeout,
                retries=retries,
                reporter=reporter,
            )
        except SyncRunLocked as exc:
            # Caught here, not left to the global ReplicaError handler in main():
            # CliRunner-style invocation of `app` bypasses that handler, and the
            # export lock's own CLI (export_sessions.export) sets the precedent
            # of a clean message plus typer.Exit(1) at the call site.
            console.print(str(exc), style="red", markup=False)
            raise typer.Exit(1) from exc
    console.print_json(data=result)
    _report_refusals(result)
    if result["cleanup_pending"]:
        raise typer.Exit(2)
    return True


def _report_refusals(result):
    """Name the sessions a receiver left untouched; they need a hand decision.

    A refused session exists on both machines with information only one side
    holds (a genuine fork, or a copy this machine classified differently). The
    receiver reports a count; only when this machine was the receiver are the
    identities known here.
    """
    entries = [*result.get("transfers", []), *result.get("unchanged", [])]
    total = sum(e.get("refused_sessions", 0) for e in entries)
    if not total:
        return
    console.print(
        f"[yellow]{total} session(s) left untouched on both sides: each exists on both "
        "machines and the receiver's copy holds information the sender's lacks. A transfer "
        "in the other direction converges a copy the sender itself made; a session still "
        "listed after `session-sync sync` is a genuine fork to resolve by hand.[/yellow]"
    )
    for entry in entries:
        count = entry.get("refused_sessions", 0)
        if not count:
            continue
        console.print(f"  {entry['direction']} {entry['scope']}: {count} refused")
        for row in entry.get("refused", []):
            console.print(f"    {row['id']} ({row['reason']})")


@app.command("serve", hidden=True)
def serve_replica(peer: Annotated[str, typer.Option("--peer")]) -> None:
    """Locally pinned SSH forced-command endpoint."""
    from .replication.server import run

    run(peer)


@app.command("permission")
def replica_permission(
    peer: Annotated[str, typer.Argument(help="Configured memory peer")],
    scope: Annotated[
        str,
        typer.Option("--scope", help="Explicit personal, work or unclassified scope"),
    ],
    action: Annotated[str, typer.Option("--action", help="withdraw or regrant")],
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Queue an explicit permission change; session-sync delivers it to the peer."""
    from .replication.coordinator import queue_permission

    console.print_json(data=queue_permission(peer, scope, action, db=db))


@app.command("resolve")
def replica_resolve(
    peer: Annotated[
        str, typer.Argument(help="Configured memory peer whose copy is kept")
    ],
    keep: Annotated[
        str, typer.Option("--keep", help="Only 'peer': run this on the discarding side")
    ],
    ids: Annotated[
        list[str] | None,
        typer.Argument(help="Session ids the latest transfer with the peer refused"),
    ] = None,
    from_file: Annotated[
        Path | None,
        typer.Option(
            "--from-file",
            help="File with one id per line; # comments and blanks skipped",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force", help="Evict even if the copy has learner rows or a native file"
        ),
    ] = False,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Evict refused legacy forks locally so the peer's copy arrives on the next transfer."""
    from .replication import resolve
    from .replication.policy import ReplicaError

    merged = list(ids or [])
    if from_file is not None:
        merged.extend(resolve.read_ids(from_file))
    merged = list(dict.fromkeys(merged))
    _validate_session_ids(set(merged))
    if not merged:
        raise ReplicaError("resolve requires at least one session id")
    result = resolve.resolve(
        db or _get_db_path(), load_config(), peer, merged, keep=keep, force=force
    )
    console.print_json(data=result)


def _print_peer_report(peer, *, user=None, db=None, verbose=False):
    """Run the peer checks and print them; True when every check passed."""
    from .replication import diagnose

    report = diagnose.run(peer, user=user, db=db)
    console.print(f"Peer {peer}", markup=False, highlight=False)
    for check in report.checks:
        console.print(
            f"  {check.status:<4}  {check.name:<15} {check.detail}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        if check.fix:
            console.print(
                f"        fix: {check.fix}",
                markup=False,
                highlight=False,
                soft_wrap=True,
            )
    if report.ssh_log and (verbose and not report.ok):
        console.print("\nOpenSSH log (ssh -v):", markup=False)
        console.print(report.ssh_log.rstrip(), markup=False, highlight=False)
    return report.ok


peer_app = typer.Typer(
    help="Set up and check a memory.sync peer.", rich_markup_mode="rich"
)
app.add_typer(peer_app, name="peer")


@peer_app.command("add")
def peer_add(
    name: Annotated[str, typer.Argument(help="The peer's name (its node_id)")],
    scope: Annotated[
        list[str] | None,
        typer.Option(
            "--scope",
            help="What the peer may receive: personal, work or unclassified. "
            "Repeat for more than one. Required for a new grant.",
        ),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option("--host", help="The peer's address, when the inventory lacks it"),
    ] = None,
    user: Annotated[
        str | None, typer.Option("--user", "-u", help="SSH user on the peer")
    ] = None,
    port: Annotated[
        int | None, typer.Option("--port", help="SSH port on the peer (default 22)")
    ] = None,
    node_id: Annotated[
        str | None,
        typer.Option(
            "--node-id", help="This machine's name, when memory.sync.node_id is unset"
        ),
    ] = None,
    host_fingerprint: Annotated[
        str | None,
        typer.Option(
            "--fingerprint",
            help="The peer's host key fingerprint (SHA256:...), to pin it without a prompt",
        ),
    ] = None,
    remote: Annotated[
        bool,
        typer.Option(
            "--remote/--no-remote",
            help="Also set the peer's side up over your ordinary SSH login "
            "(default), or only print the command to run there",
        ),
    ] = True,
) -> None:
    """Create the grant, key and host-key pin for a peer, and set its side up.

    Safe to run again: it adds what is missing and changes nothing that is there.
    """
    from .replication import peering

    def confirm(printed):
        console.print(
            f"{name} presents host key {printed}, which is not in your SSH "
            "known_hosts.",
            markup=False,
            highlight=False,
        )
        return typer.confirm("Pin this key for replication?", default=False)

    result = peering.add(
        name,
        scopes=scope,
        host=host,
        user=user,
        port=port,
        node_id=node_id,
        expected_fingerprint=host_fingerprint,
        remote=remote,
        confirm=confirm,
    )

    def say(text):
        console.print(text, markup=False, highlight=False, soft_wrap=True)

    key, pin = result["key"], result["host_key"]
    say(
        f"Peer {name} ({result['address']}), scopes: {', '.join(result['allowed_scopes'])}"
    )
    say(
        f"  key        {key['path']} ({'created' if key['created'] else 'reused'}, {key['fingerprint']})"
    )
    say(
        f"  host key   {pin['status']} ({', '.join(pin['fingerprints'])}"
        + (f", trusted by {pin['trusted_by']}" if "trusted_by" in pin else "")
        + ")"
    )
    if result["config_changed"]:
        say(
            f"  config     {result['config']} updated (previous copy: {result['config_backup']})"
        )
        if result["config_rewritten"]:
            say(
                "             The file was rewritten whole; its comments are in the previous copy."
            )
    else:
        say(f"  config     {result['config']} already had the grant")
    outcome = result["remote"]
    if outcome is not None and outcome["ok"]:
        say(
            f"  {name}: authorized_keys {outcome['authorized_keys']['status']}, "
            f"config {'updated' if outcome['config_changed'] else 'unchanged'}, "
            f"project policy {outcome['policy']}"
        )
        for project, entry in outcome["projects_created"].items():
            roots = (
                ", ".join(entry["roots"])
                or "no roots: its own sessions stay unclassified until you add one"
            )
            say(f"  {name}: created project {project} ({entry['scope']}; {roots})")
    else:
        if outcome is not None:
            say(f"  {name}: not set up ({outcome['reason']})")
        say(f"Run this on {name}, then `session-sync peer check {name}` here:")
        say(f"  {result['accept_command']}")
        if outcome is not None:
            raise typer.Exit(1)
        return
    console.print()
    if not _print_peer_report(name, verbose=True):
        raise typer.Exit(1)


@peer_app.command("accept")
def peer_accept(
    node: Annotated[str, typer.Argument(help="The node_id of the machine to accept")],
    key: Annotated[
        str, typer.Option("--key", help="That machine's replica public key")
    ],
    node_id: Annotated[
        str, typer.Option("--node-id", help="The name that machine uses for this one")
    ],
    scope: Annotated[
        list[str], typer.Option("--scope", help="Scopes to grant; repeat for more")
    ],
    project: Annotated[
        list[str] | None,
        typer.Option("--project", help="ID=SCOPE of a project both sides share"),
    ] = None,
    root: Annotated[
        list[str] | None,
        typer.Option(
            "--root", help="ID=PATH: a root for a project created here, if it exists"
        ),
    ] = None,
) -> None:
    """Accept a peer on this machine: grant, projects and its forced-command key.

    `session-sync peer add` on the other machine runs this for you, or prints it.
    """
    from .replication import peering

    result = peering.accept(
        node, node_id=node_id, key=key, scopes=scope, projects=project, roots=root
    )
    typer.echo(json.dumps(result))


@peer_app.command("check")
def peer_check(
    name: Annotated[str, typer.Argument(help="Configured memory peer to check")],
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose", "-v", help="Show OpenSSH's own log when a check fails"
        ),
    ] = False,
    user: Annotated[
        str | None, typer.Option("--user", "-u", help="SSH user on the peer")
    ] = None,
    db: Annotated[Path | None, typer.Option("--db")] = None,
) -> None:
    """Check a peer link by link and name the first one that is broken.

    Sends one content-free hello; no session data is read or written.
    """
    if not _print_peer_report(name, user=user, db=db, verbose=verbose):
        raise typer.Exit(1)


OLDER_PEER = "peer runs an older StudyLoop; reinstall it with ./scripts/install.sh --tools-only first"


def _connect_remote(config, peer, user):
    """The replica connection to ``peer``; tests swap in an in-process endpoint."""
    from .replication import ssh

    return ssh.connect(config, peer, user=user)


@app.command("forks")
def replica_forks(
    peer: Annotated[str, typer.Argument(help="Configured memory peer to compare with")],
    output: Annotated[
        Path | None,
        typer.Option(
            "--output", help="Decision sheet path (default forks-PEER.md here)"
        ),
    ] = None,
    db: Annotated[Path | None, typer.Option("--db")] = None,
    user: Annotated[
        str | None, typer.Option("--user", help="SSH user on the peer")
    ] = None,
) -> None:
    """Write a decision sheet for the sessions both sides refuse to merge.

    Reads the peer's copy through the read-only fork_digest operation: hashes,
    roles, timestamps and a 60-character excerpt travel, never message bodies.
    """
    from contextlib import closing

    from .replication import forks, resolve
    from .replication.endpoint import Endpoint
    from .replication.policy import ReplicaError, open_read

    config = load_config()
    with closing(Endpoint(peer, db=db)) as local:
        local.check()
        local_name = local.policy.node
        with closing(open_read(local.path)) as conn:
            ids = resolve.refused_session_ids(conn, peer)
            if not ids:
                console.print(
                    f"no refused sessions recorded for {peer}; run session-sync sync {peer} first"
                )
                return
            refused_as = forks.refused_directions(conn, peer)
            local_digest = forks.digest(conn, ids)
        with closing(_connect_remote(config, peer, user)) as remote:
            remote.before_send = local.before_remote_send
            local_hello, remote_hello = (
                local.call("hello", {}),
                remote.call("hello", {}),
            )
            local.call("bind", {"remote": remote_hello})
            remote.call("bind", {"remote": local_hello})
            peer_digest: dict = {}
            # Chunked so one answer stays inside the wire's frame bound.
            for start in range(0, len(ids), forks.DIGEST_CHUNK):
                chunk = ids[start : start + forks.DIGEST_CHUNK]
                try:
                    answer = remote.call("fork_digest", {"ids": chunk})
                except ReplicaError as exc:
                    message = str(exc)
                    if (
                        "Unsupported replica operation" in message
                        or "refused fork_digest" in message
                    ):
                        raise ReplicaError(f"{message}: {OLDER_PEER}") from exc
                    raise
                peer_digest.update(forks.validate_digest(answer))
    rows = forks.classify(
        local_digest, peer_digest, local_name, peer, refused_as=refused_as
    )
    paths = forks.write(rows, output or Path(f"forks-{peer}.md"), local_name, peer)
    labels = {"peer": 0, "local": 0, "manual": 0}
    for row in rows:
        labels[row["recommend"]] += 1
    console.print_json(
        data={
            "peer": peer,
            "local": local_name,
            "refused_sessions": len(rows),
            "recommend": {
                f"keep {peer}": labels["peer"],
                f"keep {local_name}": labels["local"],
                "manual": labels["manual"],
            },
            "sheet": str(paths["sheet"]),
            "resolve_local": str(paths["resolve_local"]),
            "resolve_peer": str(paths["resolve_peer"]),
        }
    )


hub_app = typer.Typer(
    help="Sync with an optional PostgreSQL 17 + pgvector hub.",
    rich_markup_mode="rich",
)
app.add_typer(hub_app, name="hub")


def _resolve_hub_url(hub_url: str | None) -> str:
    url = (hub_url or "").strip() or get_hub_url(load_config())
    if not url:
        console.print(
            "[red]No hub URL configured. Pass --hub-url, set STUDYLOOP_HUB_URL, "
            "or set database.hub_url in config.yaml.[/red]"
        )
        raise typer.Exit(1)
    return url


def _exit_on_hub_refusal[**P, R](command: Callable[P, R]) -> Callable[P, R]:
    """Print a refused transport or scope setting as one line, not a traceback."""

    @functools.wraps(command)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        from .hub.scope import HubScopeConfigError
        from .hub.transport import HubTransportRefused

        try:
            return command(*args, **kwargs)
        except (HubTransportRefused, HubScopeConfigError) as exc:
            console.print(f"[red]{exc}[/red]", markup=True, highlight=False)
            raise typer.Exit(1) from None

    return wrapper


def _exit_if_nothing_in_scope(reason: str | None) -> None:
    """Say why a hub command did nothing, and exit 1: it was not carried out."""
    if reason:
        console.print(
            f"Nothing sent to or read from the hub. {reason}",
            style="yellow",
            markup=False,
            highlight=False,
        )
        raise typer.Exit(1)


@hub_app.command("init")
@_exit_on_hub_refusal
def hub_init_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
) -> None:
    """Initialize PostgreSQL 17 + pgvector hub extensions, tables, and indexes."""
    from .hub import hub_init

    url = _resolve_hub_url(hub_url)
    version = hub_init(url)
    console.print(f"[green]Hub schema initialized (v{version}).[/green]")


def _print_push_notes(stats: HubPushStats) -> None:
    if stats.sessions_missing_on_hub:
        console.print(
            f"[yellow]{stats.sessions_missing_on_hub} in-scope sessions are unchanged "
            "since the last push and not on the hub; "
            "`session-sync hub push --full` sends them.[/yellow]"
        )
    if stats.withheld_unscoped:
        console.print(
            f"{stats.withheld_unscoped} rows that belong to no session stay local."
        )


@hub_app.command("push")
@_exit_on_hub_refusal
def hub_push_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="Source SQLite database")
    ] = None,
    full: Annotated[
        bool,
        typer.Option(
            "--full/--incremental", help="Push all rows instead of incremental changes"
        ),
    ] = False,
    node_id: Annotated[
        str | None,
        typer.Option("--node-id", help="Override spoke node_id (default: hostname)"),
    ] = None,
    max_tool_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-tool-bytes", help="Cap un-cited tool evidence bodies above N bytes"
        ),
    ] = None,
    include_embeddings: Annotated[
        bool,
        typer.Option(
            "--include-embeddings/--no-embeddings", help="Also push message embeddings"
        ),
    ] = False,
) -> None:
    """Push sessions, context memory, and learner state to the PostgreSQL hub."""
    from .hub import hub_push

    cfg = load_config()
    url = _resolve_hub_url(hub_url)
    cap = (
        max_tool_bytes
        if max_tool_bytes is not None
        else get_max_tool_evidence_bytes(cfg)
    )
    stats = hub_push(
        db,
        url,
        node_id=node_id,
        full=full,
        max_tool_bytes=cap,
        include_embeddings=include_embeddings,
    )
    _exit_if_nothing_in_scope(stats.skipped_reason)
    console.print(
        f"[green]Pushed from {stats.node_id}:[/green] "
        f"{stats.sessions_pushed} sessions, {stats.messages_pushed} messages, "
        f"{stats.evidence_pushed} evidence ({stats.evidence_capped} capped), "
        f"{stats.learner_rows_pushed} learner rows."
    )
    _print_push_notes(stats)


@hub_app.command("pull")
@_exit_on_hub_refusal
def hub_pull_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="Target SQLite database")
    ] = None,
    days: Annotated[
        int | None,
        typer.Option(
            "--days",
            help="Pull sessions updated within N days (respects retention floor)",
        ),
    ] = None,
    full: Annotated[
        bool,
        typer.Option(
            "--full", help="Pull full hub history (ignores local retention cutoff)"
        ),
    ] = False,
    node_id: Annotated[
        str | None,
        typer.Option("--node-id", help="Override spoke node_id (default: hostname)"),
    ] = None,
) -> None:
    """Pull working-set sessions and global learner state from the PostgreSQL hub."""
    from .hub import hub_pull

    url = _resolve_hub_url(hub_url)
    stats = hub_pull(db, url, node_id=node_id, days=days, full=full)
    _exit_if_nothing_in_scope(stats.skipped_reason)
    console.print(
        f"[green]Pulled for {stats.node_id}:[/green] "
        f"{stats.sessions_pulled} sessions, {stats.messages_pulled} messages, "
        f"{stats.evidence_pulled} evidence, {stats.learner_rows_pulled} learner rows"
        + (
            f" ({stats.skipped_tombstoned} tombstoned skipped)"
            if stats.skipped_tombstoned
            else ""
        )
        + (
            f" ({stats.skipped_local_scope} held here outside the hub's scopes, left alone)"
            if stats.skipped_local_scope
            else ""
        )
        + "."
    )


@hub_app.command("sync")
@_exit_on_hub_refusal
def hub_sync_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="Local SQLite database")
    ] = None,
    days: Annotated[
        int | None,
        typer.Option("--days", help="Working-set window in days for pull"),
    ] = None,
    full: Annotated[
        bool,
        typer.Option("--full/--incremental", help="Push/pull full history"),
    ] = False,
    node_id: Annotated[
        str | None,
        typer.Option("--node-id", help="Override spoke node_id (default: hostname)"),
    ] = None,
    max_tool_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-tool-bytes", help="Cap un-cited tool evidence bodies above N bytes"
        ),
    ] = None,
    include_embeddings: Annotated[
        bool,
        typer.Option(
            "--include-embeddings/--no-embeddings", help="Also push message embeddings"
        ),
    ] = False,
) -> None:
    """Bidirectional hub sync: push local changes, then pull the working set."""
    from .hub import hub_pull, hub_push

    cfg = load_config()
    url = _resolve_hub_url(hub_url)
    cap = (
        max_tool_bytes
        if max_tool_bytes is not None
        else get_max_tool_evidence_bytes(cfg)
    )
    pushed = hub_push(
        db,
        url,
        node_id=node_id,
        full=full,
        max_tool_bytes=cap,
        include_embeddings=include_embeddings,
    )
    _exit_if_nothing_in_scope(pushed.skipped_reason)
    pulled = hub_pull(db, url, node_id=node_id, days=days, full=full)
    _exit_if_nothing_in_scope(pulled.skipped_reason)
    console.print(
        f"[green]Hub sync ({pushed.node_id}):[/green] "
        f"pushed {pushed.sessions_pushed}s/{pushed.messages_pushed}m; "
        f"pulled {pulled.sessions_pulled}s/{pulled.messages_pulled}m."
    )
    _print_push_notes(pushed)


@hub_app.command("status")
@_exit_on_hub_refusal
def hub_status_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON status")
    ] = False,
) -> None:
    """Show hub size, in-scope row counts, and spoke sync timestamps."""
    from .hub import hub_status

    url = _resolve_hub_url(hub_url)
    st = hub_status(url)
    _exit_if_nothing_in_scope(st.skipped_reason)
    if json_output:
        console.print_json(
            data={
                "schema_version": st.schema_version,
                "db_size_bytes": st.db_size_bytes,
                "db_size_mb": round(st.db_size_mb, 2),
                "counts": st.counts,
                "top_tables": st.top_tables,
                "nodes": st.nodes,
            }
        )
        return

    console.print(
        f"[bold]PostgreSQL Hub (schema v{st.schema_version})[/bold] — {st.db_size_mb:.1f} MB"
    )
    for k, v in st.counts.items():
        console.print(f"  {k}: {v:,}")
    if st.nodes:
        table = Table(title="Registered Spokes")
        table.add_column("Node")
        table.add_column("Hostname")
        table.add_column("Retention")
        table.add_column("Pushed")
        table.add_column("Last Push")
        table.add_column("Last Pull")
        for n in st.nodes:
            table.add_row(
                str(n["node_id"]),
                str(n["hostname"] or ""),
                str(n["retention_days"] or "-"),
                str(n["sessions_pushed"]),
                str(n["last_push_at"] or "-"),
                str(n["last_pull_at"] or "-"),
            )
        console.print(table)


@hub_app.command("prune")
@_exit_on_hub_refusal
def hub_prune_cmd(
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    days: Annotated[
        int, typer.Option("--days", help="Prune sessions older than N days")
    ] = 365,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run/--no-dry-run", help="Preview without deleting (default: dry-run)"
        ),
    ] = True,
    include_cited: Annotated[
        bool,
        typer.Option(
            "--include-cited", help="Also prune sessions with citations/observations"
        ),
    ] = False,
) -> None:
    """Prune old un-cited in-scope sessions from the PostgreSQL hub."""
    from .hub import hub_prune

    url = _resolve_hub_url(hub_url)
    stats = hub_prune(url, days=days, dry_run=dry_run, include_cited=include_cited)
    _exit_if_nothing_in_scope(stats.skipped_reason)
    if dry_run:
        console.print(
            f"[yellow]DRY RUN:[/yellow] {stats.candidates} sessions eligible for prune "
            f"(older than {days}d, before {stats.cutoff}). Re-run with --no-dry-run to apply."
        )
    else:
        console.print(
            f"[green]Pruned {stats.sessions_deleted} sessions "
            f"({stats.messages_deleted} messages) from hub.[/green]"
        )


@hub_app.command("search")
@_exit_on_hub_refusal
def hub_search_cmd(
    query: Annotated[str, typer.Argument(help="Full-text search query")],
    hub_url: Annotated[
        str | None,
        typer.Option(
            "--hub-url", help="PostgreSQL connection URL (or STUDYLOOP_HUB_URL)"
        ),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max results")] = 20,
    project: Annotated[
        str | None, typer.Option("--project", help="Filter by project path substring")
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="Filter by source harness")
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Emit JSON search hits")
    ] = False,
) -> None:
    """Search the in-scope session history stored in the PostgreSQL hub."""
    from .hub import hub_search

    url = _resolve_hub_url(hub_url)
    hits = hub_search(url, query, limit=limit, project=project, source=source)
    _exit_if_nothing_in_scope(hits.skipped_reason)
    if json_output:
        console.print_json(data=hits)
        return
    if not hits:
        console.print("No hub matches found.")
        return
    for hit in hits:
        console.print(
            f"[bold]{hit['session_id']}[/bold] [{hit['source']}] "
            f"{hit['timestamp'] or ''} ({hit['project_path'] or '-'})"
        )
        console.print(f"  {hit['snippet']}")


def main() -> None:
    """Entry point for session-sync CLI."""
    from .replication.policy import ReplicaError
    from .context.scope import ScopeError

    try:
        app()
    except (legacy_guard.LegacySyncRefused, ReplicaError, ScopeError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
