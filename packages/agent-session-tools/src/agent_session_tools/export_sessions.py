#!/usr/bin/env python3
"""Export sessions from AI coding CLI tools to unified SQLite database.

Supported sources:
- Antigravity CLI (~/.gemini/antigravity-cli/; preview tier)
- Antigravity Desktop (~/.gemini/antigravity/; export-only, not a harness --
  built to Google's documented layout but not run against a real install)
- Claude Code (~/.claude/projects/)
- Codex (~/.codex/sessions/)
- Kiro CLI (~/Library/Application Support/kiro-cli/)
- KiroCrew (~/.kiro/crew/sessions/, or $KIROCREW_HOME/sessions/; export-only, not a harness)
- OpenCode (~/.local/share/opencode/storage/)
- pi coding agent (~/.pi/agent/sessions/)
- grok: Grok Build (~/.grok/sessions/, searched recursively for chat_history.jsonl, or $GROK_HOME/sessions/)
"""

import errno
import importlib
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no advisory file locks
    fcntl = None

from agent_session_tools.config_loader import (
    get_db_path,
    get_hub_url,
    get_max_tool_evidence_bytes,
    get_obsidian_config,
    get_semantic_config,
    load_config,
)
from agent_session_tools.exporters import (
    EXPORTERS,
    ExportStats,
    get_exporter,
)
from agent_session_tools.exporters.kiro import KiroCliExporter
from agent_session_tools.migrations import migrate
from agent_session_tools import obsidian_writer

# Create Typer app with completion support
app = typer.Typer(
    name="session-export",
    help="Export AI coding assistant sessions to SQLite database.",
    add_completion=True,
    rich_markup_mode="rich",
)

# Try to import Rich progress bars
try:
    from rich.progress import (
        BarColumn,
        Progress,
        SpinnerColumn,
        TextColumn,
        TimeRemainingColumn,
    )

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

# Load configuration
config = load_config()

# Source directories
CLAUDE_DIR = Path.home() / ".claude"
KIRO_DB = Path.home() / "Library/Application Support/kiro-cli/data.sqlite3"
SCHEMA_FILE = Path(__file__).parent / "schema.sql"
DEFAULT_DB = get_db_path(config)

#: Seconds an export waits for another writer before giving up. One exporter
#: pass (capture plus the bounded embed step) fits well inside it; matches
#: ``session-maint embed --lock-timeout``.
DEFAULT_LOCK_TIMEOUT = 120.0


class ExportLocked(RuntimeError):
    """Another session-export still held the database's lock file at the deadline."""

    def __init__(self, holder: str, lock_path: Path, timeout: float) -> None:
        super().__init__(f"{holder} still holds {lock_path} after {timeout:g}s")
        self.holder = holder
        self.lock_path = lock_path
        self.timeout = timeout


def export_lock_path(db_path: Path) -> Path:
    """The advisory lock file for one database: ``sessions.db.lock`` beside it."""
    return db_path.with_name(db_path.name + ".lock")


def _describe_holder(fd: int) -> str:
    """Name the exporter holding the lock from what it wrote: ``session-export --claude-only (pid N)``."""
    try:
        text = os.pread(fd, 512, 0).decode("utf-8", "replace").strip()
    except OSError:
        text = ""
    pid, _, argv = text.partition(" ")
    if not pid.isdigit():
        return "another session-export"
    return f"{argv or 'session-export'} (pid {pid})"


@contextmanager
def export_lock(db_path: Path, timeout: float) -> Iterator[None]:
    """Hold the database's lock file for a whole export run.

    Three exporters can start at once on one machine: the Claude Code / Codex /
    Kiro stop hooks fire after every turn, the launchd sweep runs on a timer,
    and a session-end mandate runs ``session-export --kiro-only`` by hand. SQLite
    only serialises them statement by statement, and its busy wait cannot say
    who the other writer is. ``flock`` serialises whole runs instead: the
    kernel releases it when the holder exits, however it exits, so there is
    no stale lock to age out, and the holder's pid and arguments are written
    into the file so a waiter can name it.

    Waits up to ``timeout`` seconds, announcing once whom it waits for, then
    raises :class:`ExportLocked`. A filesystem without ``flock`` (some network
    mounts) degrades to SQLite's own busy wait with one warning line.
    """
    if fcntl is None:
        yield
        return
    lock_path = export_lock_path(db_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        announced = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    print(
                        f"warning: no advisory lock on {lock_path.parent} "
                        f"({exc.strerror}); relying on SQLite's busy wait"
                    )
                    break
                if time.monotonic() >= deadline:
                    raise ExportLocked(
                        _describe_holder(fd), lock_path, timeout
                    ) from None
                if not announced:
                    print(
                        f"⏳ waiting for {_describe_holder(fd)} to finish "
                        f"(up to {timeout:g}s)...",
                        flush=True,
                    )
                    announced = True
                time.sleep(0.2)
        argv = " ".join([Path(sys.argv[0]).name or "session-export", *sys.argv[1:]])
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()} {argv}\n".encode(), 0)
        yield
    finally:
        # Closing the descriptor releases the flock. The file stays: unlinking
        # it would let a newcomer lock a fresh inode while a waiter still
        # spins on the old one.
        os.close(fd)


def _reconcile_legacy_base_tables(conn: sqlite3.Connection) -> None:
    """Add columns the current schema expects to tables that predate them.

    ``schema.sql`` creates tables with IF NOT EXISTS, so a legacy database's
    tables are kept as-is — but the script's CREATE INDEX statements (and
    several migrations') then reference columns the legacy shape never had
    (e.g. ``sessions.project_path``, ``study_sessions.topic``), and one
    failing statement aborts the whole bootstrap. Historically that failure
    was tolerated (logged, lazy bootstraps carried on); the context-memory
    read paths now genuinely need the full schema, so the legacy shape must
    converge instead.

    Builds the pristine final shape (schema.sql + every migration) in memory,
    diffs each pre-existing live table against it, and ADDs the missing
    columns — nullable, with the schema's default when it is a constant
    (SQLite cannot add a column with a non-constant default, nor
    retroactively enforce NOT NULL/PRIMARY KEY on a populated table).
    Tables the bootstrap will create from scratch are skipped. Existing rows
    are never touched.

    This runs BEFORE ``migrate()``, and its ALTERs auto-commit, so a pending
    migration meets a table that already carries the column it is about to
    add. Every migration that ``ALTER TABLE ... ADD COLUMN`` on a table an
    earlier version created must therefore check the column is absent first;
    ``test_init_db_legacy`` replays a database stopped at every version to
    enforce it. An unguarded one fails with ``duplicate column name``, the
    sequence rolls back, these ALTERs survive the rollback, and the database
    is stuck below the current version until the migration is guarded.
    """
    pristine = sqlite3.connect(":memory:")
    try:
        with open(SCHEMA_FILE) as f:
            pristine.executescript(f.read())
        migrate(pristine)
        tables = [
            row[0]
            for row in pristine.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        for table in tables:
            live = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            if not live:
                continue  # not in the legacy DB; the bootstrap creates it whole
            for _, name, ctype, _, default, pk in pristine.execute(
                f'PRAGMA table_info("{table}")'
            ).fetchall():
                if name in live or pk:
                    continue
                ddl = f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ctype}'
                if default is not None and "(" not in str(default):
                    ddl += f" DEFAULT {default}"
                conn.execute(ddl)
    finally:
        pristine.close()


def init_db(db_path: str, lock_timeout: float = 5.0) -> sqlite3.Connection:
    """Initialize database with schema and run migrations.

    ``lock_timeout`` is how long any statement waits for another writer
    (SQLite's busy wait). The 5 s default is sqlite3's own and suits the
    one-off bootstraps (web server, tiering); an export passes the longer
    ``--lock-timeout`` because it shares the file with the stop hooks.
    """
    import os

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path.resolve().as_uri(), uri=True, timeout=lock_timeout)
    conn.row_factory = sqlite3.Row

    # Restrict permissions — session data may contain sensitive conversations
    os.chmod(path, 0o600)

    # Enable WAL mode for better concurrent access
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(lock_timeout * 1000)}")
    conn.execute("PRAGMA foreign_keys=ON")

    # Bring any legacy-shaped base tables up to what schema.sql references
    _reconcile_legacy_base_tables(conn)

    # Apply base schema
    with open(SCHEMA_FILE) as f:
        conn.executescript(f.read())

    # Run any pending migrations
    applied = migrate(conn)
    if applied:
        print(f"Applied {len(applied)} database migration(s)")

    return conn


def create_progress_bar() -> Progress | None:
    """Create a Rich progress bar if available."""
    if not RICH_AVAILABLE:
        return None

    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        "[progress.percentage]{task.percentage:>3.0f}%",
        TimeRemainingColumn(),
        console=None,  # Use default console
    )


# Valid source choices for CLI
SOURCE_CHOICES = [
    "antigravity",
    "antigravity_desktop",
    "claude",
    "codex",
    "grok",
    "kiro",
    "kirocrew",
    "opencode",
    "pi",
]


def _maybe_auto_embed(conn: sqlite3.Connection) -> None:
    """Top up the semantic index after a successful export — bounded, never blocking.

    Design D-7: ``session-export`` is what a SessionEnd hook runs, so this step
    must never download a 90 MB model and must never hold a session close open on
    inference. Two guards do that:

    * ``availability()`` is asked first and never downloads — when the model or
      the ``sqlite-vec`` extension is not already local, this prints the one line
      naming ``session-maint embed`` and returns. The export still exits 0.
    * ``embed()`` is given ``semantic_search.auto_embed_budget_seconds`` (20s by
      default) and stops when it is spent; whatever is left stays in the backlog
      (``missing``) for the next run or an explicit ``session-maint embed``.

    ``embedding_store`` is imported lazily, inside the function: importing it at
    module scope would pull sentence-transformers into every ``session-export``
    process, including the ones with no semantic extra installed at all. The
    whole hook is wrapped so that nothing here can fail an export that already
    committed — a derived index is not worth a lost session.
    """
    try:
        semantic = get_semantic_config()
        if not semantic.get("auto_embed", True):
            return

        store = importlib.import_module("agent_session_tools.embedding_store")
        available = store.availability()
        if not available.ready:
            print(
                f"semantic index not built: {available.reason}; run session-maint embed"
            )
            return

        budget = semantic.get("auto_embed_budget_seconds", 20)
        # availability() has just confirmed the model is in the local cache, so
        # the load can run offline: sentence-transformers otherwise issues a HEAD
        # request per model file to look for updates, and a SessionEnd hook must
        # not wait on the network (or fail without it). Process-wide, but this
        # process is the export and ends with it.
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        stats = store.embed(conn, budget_seconds=budget)
        indexed = (
            f", {stats.indexed_chunks} chunks indexed" if stats.indexed_chunks else ""
        )
        print(
            f"semantic index: embedded {stats.embedded_messages} messages, "
            f"{stats.remaining} remaining{indexed} ({stats.seconds:.1f}s)"
        )
    except Exception as exc:
        # Deliberately broad: the export has already committed, and a derived
        # index is never worth failing it. One line, exit 0, backlog intact.
        print(f"warning: semantic index step skipped: {exc}")


def _run_export(
    output_path: Path,
    sources: set[str],
    incremental: bool,
    obsidian: bool | None = None,
    obsidian_vault: Path | None = None,
    obsidian_backfill: bool = False,
    obsidian_dry_run: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    kiro_sessions: list[str] | None = None,
) -> None:
    """Core export logic shared by all entry points.

    One exporter at a time per database (:func:`export_lock`); every statement
    inside then waits up to ``lock_timeout`` for the writers the lock file does
    not cover (``session-sync``, the MCP servers, ``session-maint embed``).
    """
    with export_lock(output_path, lock_timeout):
        _export_under_lock(
            output_path,
            sources,
            incremental,
            obsidian=obsidian,
            obsidian_vault=obsidian_vault,
            obsidian_backfill=obsidian_backfill,
            obsidian_dry_run=obsidian_dry_run,
            lock_timeout=lock_timeout,
            kiro_sessions=kiro_sessions,
        )


def _export_under_lock(
    output_path: Path,
    sources: set[str],
    incremental: bool,
    obsidian: bool | None = None,
    obsidian_vault: Path | None = None,
    obsidian_backfill: bool = False,
    obsidian_dry_run: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    kiro_sessions: list[str] | None = None,
) -> None:
    """The export proper; the caller holds this database's lock file.

    ``kiro_sessions`` exports only those Kiro sessions (a stop hook names the
    chat that just replied) and skips the two whole-database steps that follow
    a full run: the per-source totals and the semantic-index top-up. The
    scheduled sweep runs both; until it does, a new message is found by
    keyword search but not yet by meaning.
    """
    print(f"Exporting to: {output_path}")
    conn = init_db(str(output_path), lock_timeout=lock_timeout)

    # Snapshot (id -> updated_at) before export so we can cheaply identify the
    # sessions actually touched this run for a targeted Obsidian export. Two
    # lightweight queries beat re-hashing every session on every incremental run.
    pre_export_state: dict[str, str] = {}
    if obsidian or (obsidian is None):
        # Only pay for the snapshot when Obsidian export might run. The config
        # gate is re-checked after commit; this is a conservative pre-pass.
        pre_export_state = {
            row["id"]: row["updated_at"]
            for row in conn.execute("SELECT id, updated_at FROM sessions").fetchall()
        }

    # Track aggregate stats
    batch_stats = ExportStats(added=0, updated=0, skipped=0, errors=0)

    # Export each source with progress bars
    progress = create_progress_bar() if len(sources) > 1 else None

    with progress or nullcontext():
        task = (
            progress.add_task("Exporting...", total=len(sources)) if progress else None
        )

        for source in sources:
            source_stats = None
            if kiro_sessions:
                kiro = get_exporter("kiro")
                if not isinstance(kiro, KiroCliExporter):
                    raise TypeError("the kiro exporter cannot export one session")
                source_stats = kiro.export_sessions(conn, kiro_sessions, incremental)
            elif source in EXPORTERS:
                exporter = get_exporter(source)
                source_stats = exporter.export_all(conn, incremental)

            # Capture per-source values before accumulating into batch totals
            source_added = 0
            source_updated = 0
            if source_stats:
                if isinstance(source_stats, dict):
                    source_stats = ExportStats(**source_stats)
                source_added = source_stats.added
                source_updated = source_stats.updated
                batch_stats += source_stats

            if progress and task is not None:
                progress.update(
                    task,
                    description=f"{source.title()}: +{source_added} added, +{source_updated} updated",
                )
                progress.advance(task)

    # Final commit
    conn.commit()
    print("\nExport results:")
    print(f"  added:   {batch_stats.added}")
    print(f"  updated: {batch_stats.updated}")
    print(f"  skipped: {batch_stats.skipped} (unchanged since last export)")
    print(
        f"  empty:   {batch_stats.empty} (no supported conversation or native records)"
    )
    if batch_stats.forgotten:
        print(f"  retired: {batch_stats.forgotten} (excluded by forgetting policy)")
    if batch_stats.errors:
        print(f"  errors:  {batch_stats.errors}")
    if batch_stats.kept_copies:
        print(
            f"  copies:  {batch_stats.kept_copies} "
            "(superseded message rows kept because an evidence row cites them)"
        )
    if incremental and batch_stats.skipped:
        print(
            "\nnote: 'skipped' = sessions already up-to-date since last export; "
            "re-run with --full to force a full re-import."
        )

    # Stats
    stats = (
        []
        if kiro_sessions
        else conn.execute(
            """
        SELECT source, COUNT(*) as sessions,
               (SELECT COUNT(*) FROM messages m WHERE m.session_id IN
                (SELECT id FROM sessions s2 WHERE s2.source = s.source)) as messages
        FROM sessions s GROUP BY source
    """
        ).fetchall()
    )

    if stats:
        print("\nDatabase stats:")
    for row in stats:
        print(
            f"  {row['source']}: {row['sessions']} sessions, {row['messages']} messages"
        )

    # Semantic index top-up (after the commit above, while the connection is
    # still open, and before the Obsidian branch — which can return early).
    if not kiro_sessions:
        _maybe_auto_embed(conn)

    # ---------------------------------------------------------------------------
    # Obsidian vault export (after DB commit, before close)
    # ---------------------------------------------------------------------------
    cfg = get_obsidian_config()

    # Resolve enabled: explicit CLI flag wins; fall back to config gate.
    enabled: bool
    if obsidian is not None:
        enabled = obsidian
    else:
        enabled = bool(cfg.get("export_enabled", False))

    if enabled:
        # Resolve vault path: CLI flag > config > DEFAULT_CONFIG fallback.
        if obsidian_vault is not None:
            vault_path = obsidian_vault
        else:
            vault_path = Path(
                cfg.get("vault_path", str(Path.home() / "Obsidian" / "Personal"))
            )

        # session_ids determination:
        # - --obsidian-backfill: pass None so the writer exports every session
        #   (idempotent; unchanged notes are skipped). This is the one-time
        #   "import all history" path.
        # - normal run: export only the sessions actually added/updated this
        #   run, computed by diffing the pre-export (id -> updated_at) snapshot
        #   against current state. Avoids scanning + hashing all ~N sessions on
        #   every incremental export.
        session_ids: list[str] | None
        if obsidian_backfill:
            session_ids = None
        else:
            post_export_state = {
                row["id"]: row["updated_at"]
                for row in conn.execute(
                    "SELECT id, updated_at FROM sessions"
                ).fetchall()
            }
            session_ids = [
                sid
                for sid, updated in post_export_state.items()
                if pre_export_state.get(sid) != updated
            ]
            if not session_ids:
                # Nothing changed this run — skip the writer entirely.
                print("\nObsidian export: no new or updated sessions this run.")
                conn.close()
                return

        counts = obsidian_writer.write_vault_notes(
            conn,
            cfg,
            vault_path,
            session_ids=session_ids,
            dry_run=obsidian_dry_run,
        )
        dry_tag = " (dry-run)" if obsidian_dry_run else ""
        print(
            f"\nObsidian export{dry_tag}: "
            f"written={counts['written']}, skipped={counts['skipped']}, mocs={counts['mocs']}"
        )

    conn.close()

    # Tiering: every export triggers a background incremental sync of the
    # hot DB into the configured full DB (cadence per database.sync_mode).
    # No-op when tiering is disabled or the target volume is unmounted —
    # the stateless content-hash diff catches up automatically on remount.
    from agent_session_tools.tiering import maybe_spawn_sync

    if maybe_spawn_sync():
        print("↻ Incremental sync to full DB started in background.")

    # Optional hub auto-push when database.hub_auto_sync is enabled.
    fresh_cfg = load_config()
    hub_url = get_hub_url(fresh_cfg)
    if hub_url and bool(fresh_cfg.get("database", {}).get("hub_auto_sync", False)):
        try:
            from agent_session_tools.hub import hub_push

            pushed = hub_push(
                output_path,
                hub_url,
                full=False,
                max_tool_bytes=get_max_tool_evidence_bytes(fresh_cfg),
                connect_timeout=3,
            )
            if pushed.skipped_reason:
                print(f"⚠ Hub auto-sync skipped: {pushed.skipped_reason}")
            elif pushed.sessions_pushed:
                print(
                    f"↻ Hub auto-push ({pushed.node_id}): "
                    f"{pushed.sessions_pushed} sessions, {pushed.messages_pushed} messages."
                )
        except Exception as exc:
            print(f"⚠️ Hub auto-sync skipped: {exc}")


@app.command()
def export(
    output: Annotated[
        Path | None,
        typer.Option(
            "-o", "--output", help="Output database path (default: from config)"
        ),
    ] = None,
    # Source selection flags (mutually exclusive behavior handled in code)
    antigravity_only: Annotated[
        bool,
        typer.Option("--antigravity-only", help="Only export Antigravity CLI"),
    ] = False,
    antigravity_desktop_only: Annotated[
        bool,
        typer.Option(
            "--antigravity-desktop-only", help="Only export Antigravity Desktop"
        ),
    ] = False,
    claude_only: Annotated[
        bool, typer.Option("--claude-only", help="Only export Claude Code")
    ] = False,
    codex_only: Annotated[
        bool, typer.Option("--codex-only", help="Only export OpenAI Codex CLI")
    ] = False,
    grok_only: Annotated[
        bool, typer.Option("--grok-only", help="Only export Grok CLI")
    ] = False,
    kiro_only: Annotated[
        bool, typer.Option("--kiro-only", help="Only export Kiro CLI")
    ] = False,
    kirocrew_only: Annotated[
        bool, typer.Option("--kirocrew-only", help="Only export KiroCrew")
    ] = False,
    opencode_only: Annotated[
        bool, typer.Option("--opencode-only", help="Only export OpenCode CLI")
    ] = False,
    pi_only: Annotated[
        bool, typer.Option("--pi-only", help="Only export pi coding agent")
    ] = False,
    sources: Annotated[
        list[str] | None,
        typer.Option(
            "--sources",
            help=f"Export specific sources ({', '.join(SOURCE_CHOICES)})",
        ),
    ] = None,
    # Safety options
    dated: Annotated[
        bool, typer.Option("--dated", help="Append date suffix to output filename")
    ] = False,
    backup: Annotated[
        bool,
        typer.Option(
            "--backup", help="Create backup of existing database before export"
        ),
    ] = False,
    # Export mode
    full: Annotated[
        bool,
        typer.Option("--full", help="Re-import all files, ignoring change detection"),
    ] = False,
    # Obsidian vault export options
    obsidian: Annotated[
        bool | None,
        typer.Option(
            "--obsidian/--no-obsidian",
            help=(
                "Enable or disable Obsidian vault export for this run. "
                "Overrides the export_enabled config gate. "
                "Omit to use the config setting."
            ),
        ),
    ] = None,
    obsidian_vault: Annotated[
        Path | None,
        typer.Option(
            "--obsidian-vault",
            help="Override the Obsidian vault path for this run.",
            exists=False,  # allow non-existent paths; writer handles the guard
        ),
    ] = None,
    obsidian_backfill: Annotated[
        bool,
        typer.Option(
            "--obsidian-backfill",
            help="Export all historical sessions to the vault (batched, idempotent).",
        ),
    ] = False,
    obsidian_dry_run: Annotated[
        bool,
        typer.Option(
            "--obsidian-dry-run",
            help="Print what would be written to the vault without writing any files.",
        ),
    ] = False,
    lock_timeout: Annotated[
        float,
        typer.Option(
            "--lock-timeout",
            help=(
                "Seconds to wait for another writer (a stop hook's session-export, "
                "session-sync, session-maint embed) before exiting 1"
            ),
        ),
    ] = DEFAULT_LOCK_TIMEOUT,
    kiro_session: Annotated[
        list[str] | None,
        typer.Option(
            "--kiro-session",
            help=(
                "Export only this Kiro CLI session (sess_<uuid>, as Kiro passes "
                "it to a hook); repeat for more. Skips the per-source totals and "
                "the semantic-index top-up, which the next full export does"
            ),
        ),
    ] = None,
) -> None:
    """Export AI coding assistant sessions to SQLite database.

    Supported sources:
    - antigravity_cli: Antigravity CLI (~/.gemini/antigravity-cli/; preview tier)
    - antigravity_desktop: Antigravity Desktop (~/.gemini/antigravity/; export-only,
      not a harness; built to Google's documented layout but not run against a
      real install)
    - claude_code: Claude Code (~/.claude/projects/)
    - codex: Codex (~/.codex/sessions/)
    - kiro_cli: Kiro CLI (~/Library/Application Support/kiro-cli/)
    - kirocrew: KiroCrew (~/.kiro/crew/sessions/ or $KIROCREW_HOME/sessions/; export-only, not a harness)
    - opencode: OpenCode CLI (~/.local/share/opencode/storage/)
    - pi: pi coding agent (~/.pi/agent/sessions/)
    - grok: Grok Build (~/.grok/sessions/, searched recursively for chat_history.jsonl, or $GROK_HOME/sessions/)

    Examples:
        session-export                          # Export all sources
        session-export --claude-only            # Only Claude Code
        session-export --sources opencode --sources pi  # Specific sources
        session-export --kirocrew-only          # Only KiroCrew transcripts
        session-export --kiro-session sess_<uuid>  # One Kiro chat (a stop hook)
        session-export --dated --backup         # Dated output with backup
        session-export --obsidian               # Also write Obsidian vault notes
        session-export --obsidian --obsidian-dry-run  # Preview vault export
        session-export --obsidian --obsidian-backfill  # Backfill all history
        session-export --obsidian --obsidian-vault ~/MyVault  # Custom vault path
    """
    output_path = Path(output) if output else DEFAULT_DB
    if dated:
        output_path = output_path.with_stem(
            f"{output_path.stem}_{datetime.now():%Y-%m-%d}"
        )

    if backup and output_path.exists():
        backup_path = output_path.with_suffix(f".backup{output_path.suffix}")
        shutil.copy2(output_path, backup_path)
        print(f"Created backup: {backup_path}")

    # Determine which sources to export
    only_flags = {
        "antigravity": antigravity_only,
        "antigravity_desktop": antigravity_desktop_only,
        "claude": claude_only,
        "codex": codex_only,
        "grok": grok_only,
        "kiro": kiro_only,
        "kirocrew": kirocrew_only,
        "opencode": opencode_only,
        "pi": pi_only,
    }
    active = [k for k, v in only_flags.items() if v]
    if len(active) > 1:
        raise typer.BadParameter("Only one --*-only flag can be specified at a time")

    if active:
        export_sources = {active[0]}
    elif sources:
        invalid = set(sources) - set(SOURCE_CHOICES)
        if invalid:
            raise typer.BadParameter(
                f"Invalid sources: {invalid}. Valid choices: {SOURCE_CHOICES}"
            )
        export_sources = set(sources)
    else:
        export_sources = set(SOURCE_CHOICES)

    incremental = not full
    if kiro_session:
        if (active and active != ["kiro"]) or sources:
            raise typer.BadParameter(
                "--kiro-session exports Kiro only; drop the other source options"
            )
        export_sources = {"kiro"}
    # Two writers can still hold the file past --lock-timeout: another exporter
    # (its lock file names it) or a writer the lock file does not cover (SQLite
    # says only "database is locked"). Either way: one line, exit 1, no
    # traceback; batches already committed are kept. Same contract as
    # `session-maint embed` (D-8).
    try:
        _run_export(
            output_path,
            export_sources,
            incremental,
            obsidian=obsidian,
            obsidian_vault=obsidian_vault,
            obsidian_backfill=obsidian_backfill,
            obsidian_dry_run=obsidian_dry_run,
            lock_timeout=lock_timeout,
            kiro_sessions=kiro_session,
        )
    except ExportLocked as exc:
        print(
            f"❌ {exc.holder} still holds {exc.lock_path} after {exc.timeout:g}s. "
            "Rerun when it has finished (`pgrep -fl session-export`), "
            "or raise --lock-timeout."
        )
        raise typer.Exit(1) from exc
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):
            raise
        print(
            f"❌ Database still locked after {lock_timeout:g}s: another writer "
            "(session-sync, session-maint embed, an MCP server) is active. "
            "Finished batches are kept; check `pgrep -fl session-` and rerun, "
            "or raise --lock-timeout."
        )
        raise typer.Exit(1) from exc


def main() -> int:
    """Console-script entry point.

    Delegates to the Typer ``app`` so CLI arguments are parsed. The
    ``[project.scripts]`` entry point targets this wrapper, NOT the
    ``@app.command()``-decorated ``export`` function — calling a decorated
    command object directly bypasses Typer's argument parsing entirely
    (every option silently falls back to its default).
    """
    app()
    return 0


if __name__ == "__main__":
    main()
