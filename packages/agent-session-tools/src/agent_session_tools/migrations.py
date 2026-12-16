#!/usr/bin/env python3
"""Database migration system using PRAGMA user_version.

Provides forward-only migrations for schema evolution without data loss.
Each migration is idempotent and can be safely re-run.
"""

import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Current schema version - increment when adding new migrations
CURRENT_VERSION = 51

# Migration functions: version -> (description, migration_func)
MIGRATIONS: dict[int, tuple[str, Callable[[sqlite3.Connection], None]]] = {}


def migration(version: int, description: str):
    """Decorator to register a migration function."""

    def decorator(func: Callable[[sqlite3.Connection], None]):
        MIGRATIONS[version] = (description, func)
        return func

    return decorator


def get_user_version(conn: sqlite3.Connection) -> int:
    """Get current database schema version."""
    result = conn.execute("PRAGMA user_version").fetchone()
    return result[0] if result else 0


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the column names currently present on a table."""
    cursor = conn.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cursor.fetchall()}


def set_user_version(conn: sqlite3.Connection, version: int) -> None:
    """Set database schema version."""
    conn.execute(f"PRAGMA user_version = {version}")


def _install_messages_fts_update_trigger(conn: sqlite3.Connection) -> None:
    """Install the FTS update trigger with NULL transition handling."""
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_update")
    conn.execute("""
        CREATE TRIGGER messages_fts_update AFTER UPDATE ON messages
        BEGIN
            DELETE FROM messages_fts WHERE rowid = OLD.rowid;
            INSERT INTO messages_fts(rowid, content, session_id, role)
            SELECT NEW.rowid, NEW.content, NEW.session_id, NEW.role
            WHERE NEW.content IS NOT NULL;
        END
    """)


#: Migrations whose entire body is connection/database-level ``PRAGMA`` work.
#:
#: SQLite makes both ``PRAGMA journal_mode`` and ``PRAGMA foreign_keys`` a
#: **silent no-op** while a transaction is open -- this file already documents
#: that for the v26 table rebuild. Now that :func:`migrate` runs the whole
#: sequence inside one ``BEGIN IMMEDIATE``, a pragma-only migration would
#: quietly stop having any effect, so these are re-applied after the commit.
#:
#: Safe precisely because they carry no DDL and no data change, so their
#: position relative to the transaction cannot alter the schema or its contents.
#: A migration added here that *does* touch schema or data would be a bug.
PRAGMA_ONLY_VERSIONS: frozenset[int] = frozenset({6})


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Run all pending migrations.

    Returns list of migration descriptions that were applied.

    Concurrency
    -----------
    The migrations are NOT idempotent -- they ``ALTER TABLE ... ADD COLUMN``,
    ``CREATE INDEX`` and ``CREATE TABLE`` without ``IF NOT EXISTS``. This
    function used to read ``user_version`` with no lock held and then
    ``commit()`` after *each* individual migration, which made two failures
    possible whenever two connections opened the same fresh database at once:

    * both read the same stale version and then applied the same DDL, producing
      ``duplicate column name: seq``, ``index ... already exists`` and
      ``table messages_fts already exists``;
    * the per-migration commit released the write lock mid-sequence, so a second
      migrator could enter partway through and start from a version that was
      only half-applied.

    That is not a theoretical race. The SPA fires ``/api/now``, ``/api/backlog``,
    ``/api/session/last`` and ``/api/history`` in parallel on page load, and each
    one reaches this function through its own lazily-opened connection -- so a
    first run on a new machine races its own schema setup.

    The sequence is now wrapped in a single ``BEGIN IMMEDIATE`` transaction: the
    write lock is taken up front, the version is re-read *under* that lock, and
    exactly one commit ends the whole run. A loser of the race blocks on the
    lock, re-reads the now-current version, and correctly does nothing.

    The initial read stays outside the lock on purpose. Every request calls this
    function, and taking a write lock unconditionally would serialise reads that
    have no migrating to do.
    """
    # Fast path, unlocked: the overwhelming majority of calls have nothing to do.
    # Safe because the version only ever increases, and a migration in flight is
    # not yet committed -- so this read either sees the old version (and we go on
    # to take the lock and block) or the final one (and we correctly skip).
    observed_version = get_user_version(conn)
    if observed_version > CURRENT_VERSION:
        raise RuntimeError(
            f"Database schema v{observed_version} is newer than supported v{CURRENT_VERSION}; "
            "upgrade agent-session-tools before accessing it"
        )
    if observed_version == CURRENT_VERSION:
        logger.debug(
            "Database already at version %d, no migrations needed", CURRENT_VERSION
        )
        return []

    # Only manage the transaction if we opened it; a caller that already holds
    # one keeps ownership of its commit/rollback.
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("SAVEPOINT context_schema_migration")

    try:
        # Re-read under the lock: another migrator may have finished the whole
        # sequence while we were waiting for it.
        current = get_user_version(conn)
        applied: list[str] = []

        if current > CURRENT_VERSION:
            raise RuntimeError(f"Unsupported newer database schema: v{current}")
        if current == CURRENT_VERSION:
            logger.debug(
                "Another migrator brought the database to version %d while we waited",
                current,
            )
            if owns_transaction:
                conn.commit()
            else:
                conn.execute("RELEASE context_schema_migration")
            return applied

        logger.info(f"Migrating database from version {current} to {CURRENT_VERSION}")
        pragma_only_applied: list[int] = []

        for version in range(current + 1, CURRENT_VERSION + 1):
            if version not in MIGRATIONS:
                raise RuntimeError(f"Missing migration for version {version}")

            description, migration_func = MIGRATIONS[version]
            logger.info(f"Applying migration v{version}: {description}")

            if version in PRAGMA_ONLY_VERSIONS:
                # Deferred past the commit, never run in here. Inside the
                # transaction a journal_mode change is a silent no-op once a
                # page is dirty -- but when the pragma-only migration is the
                # FIRST pending one (a database stopped at exactly v5) nothing
                # is dirty yet and SQLite refuses it outright: "cannot change
                # into wal mode from within a transaction", which rolled back
                # the whole run.
                pragma_only_applied.append(version)
            else:
                migration_func(conn)
            set_user_version(conn, version)
            applied.append(f"v{version}: {description}")

        # One commit for the entire sequence, so the lock is never released
        # part-way through and no other migrator can observe a half-applied
        # schema.
        if owns_transaction:
            conn.commit()

            # Only now, with no transaction open, can the pragma-only
            # migrations actually take effect. See PRAGMA_ONLY_VERSIONS. (A
            # caller that owns the transaction keeps its own journal/foreign
            # key settings; init_db sets both before it ever migrates.)
            for version in pragma_only_applied:
                MIGRATIONS[version][1](conn)
        else:
            conn.execute("RELEASE context_schema_migration")

        return applied
    except Exception as e:
        logger.error(f"Migration failed, rolling back the whole sequence: {e}")
        if owns_transaction:
            conn.rollback()
        else:
            conn.execute("ROLLBACK TO context_schema_migration")
            conn.execute("RELEASE context_schema_migration")
        raise


# ============================================================================
# MIGRATIONS
# ============================================================================


@migration(1, "Add content_hash and import_fingerprint for change detection")
def migrate_v1(conn: sqlite3.Connection) -> None:
    """Add columns for incremental export support."""
    # Check if columns exist before adding
    cursor = conn.execute("PRAGMA table_info(sessions)")
    columns = {row[1] for row in cursor.fetchall()}

    if "content_hash" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN content_hash TEXT")

    if "import_fingerprint" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN import_fingerprint TEXT")

    cursor = conn.execute("PRAGMA table_info(messages)")
    columns = {row[1] for row in cursor.fetchall()}

    if "content_hash" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN content_hash TEXT")

    # Add index for faster lookups
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_content_hash ON sessions(content_hash)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_fingerprint ON sessions(import_fingerprint)"
    )


@migration(2, "Add message sequence number for ordering without timestamps")
def migrate_v2(conn: sqlite3.Connection) -> None:
    """Add seq column for reliable message ordering."""
    cursor = conn.execute("PRAGMA table_info(messages)")
    columns = {row[1] for row in cursor.fetchall()}

    if "seq" not in columns:
        conn.execute("ALTER TABLE messages ADD COLUMN seq INTEGER")

    # Create index for ordering
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages(session_id, seq)"
    )

    # Backfill seq values for existing messages using rowid order
    conn.execute(
        """
        UPDATE messages SET seq = (
            SELECT COUNT(*) FROM messages m2
            WHERE m2.session_id = messages.session_id
            AND m2.rowid <= messages.rowid
        ) WHERE seq IS NULL
    """
    )


@migration(3, "Add session tags and notes tables for annotation")
def migrate_v3(conn: sqlite3.Connection) -> None:
    """Add tables for session tagging and notes."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_tags (
            session_id TEXT NOT NULL,
            tag TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (session_id, tag),
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )
    """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_notes (
            session_id TEXT PRIMARY KEY,
            notes TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )
    """
    )

    conn.execute("CREATE INDEX IF NOT EXISTS idx_session_tags_tag ON session_tags(tag)")


@migration(4, "Add critical performance indexes for 10K+ session scale")
def migrate_v4(conn: sqlite3.Connection) -> None:
    """Add indexes for common query patterns at scale."""

    # Session listing optimization
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_updated_source ON sessions(updated_at DESC, source)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_project_updated ON sessions(project_path, updated_at DESC)"
    )

    # Message querying optimization
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_session_role ON messages(session_id, role)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp DESC)"
    )

    # Covering index for list operations (most common query)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_sessions_list_covering
        ON sessions(updated_at DESC, source, project_path, id)
    """)

    # Tag operations optimization (uses tables from migration v3)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_session_tags_tag ON session_tags(tag)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_tags_session ON session_tags(session_id)"
    )


@migration(5, "Optimize FTS5 with porter stemming and metadata columns")
def migrate_v5(conn: sqlite3.Connection) -> None:
    """Rebuild FTS5 table with porter stemming for better search quality."""

    # Drop triggers FIRST (they reference the FTS table)
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_insert")
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_update")
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_delete")

    # Now safe to drop the FTS table
    conn.execute("DROP TABLE IF EXISTS messages_fts")

    # Create optimized FTS table with porter stemming and unindexed metadata
    conn.execute("""
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            content,
            session_id UNINDEXED,
            role UNINDEXED,
            tokenize='porter unicode61'
        )
    """)

    # Populate with existing messages
    conn.execute("""
        INSERT INTO messages_fts(rowid, content, session_id, role)
        SELECT m.rowid, m.content, m.session_id, m.role
        FROM messages m
        WHERE m.content IS NOT NULL
    """)

    # Create triggers for automatic FTS updates
    conn.execute("""
        CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages
        WHEN NEW.content IS NOT NULL
        BEGIN
            INSERT INTO messages_fts(rowid, content, session_id, role)
            VALUES (NEW.rowid, NEW.content, NEW.session_id, NEW.role);
        END
    """)

    _install_messages_fts_update_trigger(conn)

    conn.execute("""
        CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages
        BEGIN
            DELETE FROM messages_fts WHERE rowid = OLD.rowid;
        END
    """)


@migration(6, "Enable WAL mode for concurrent batch processing")
def migrate_v6(conn: sqlite3.Connection) -> None:
    """Set journal_mode=WAL and foreign_keys=ON."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")


@migration(7, "Add embeddings tables and session metadata for semantic search")
def migrate_v7(conn: sqlite3.Connection) -> None:
    """Add infrastructure for semantic search and tutoring/learning tracking.

    This migration supports both:
    1. Session memory - finding relevant historical context for current work
    2. Tutoring/learning - tracking progress and identifying gaps over time
    """
    # Message-level embeddings for semantic search
    conn.execute("""
        CREATE TABLE IF NOT EXISTS message_embeddings (
            message_id TEXT PRIMARY KEY,
            embedding BLOB NOT NULL,
            model TEXT DEFAULT 'all-MiniLM-L6-v2',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
        )
    """)

    # Session-level embeddings (aggregate representation of session)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS session_embeddings (
            session_id TEXT PRIMARY KEY,
            embedding BLOB NOT NULL,
            model TEXT DEFAULT 'all-MiniLM-L6-v2',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )
    """)

    # Add session_type for differentiating use cases (work, learning, debugging, etc.)
    cursor = conn.execute("PRAGMA table_info(sessions)")
    columns = {row[1] for row in cursor.fetchall()}

    if "session_type" not in columns:
        conn.execute("ALTER TABLE sessions ADD COLUMN session_type TEXT DEFAULT 'work'")

    # Learning/tutoring metadata for sessions
    conn.execute("""
        CREATE TABLE IF NOT EXISTS session_learning_metadata (
            session_id TEXT PRIMARY KEY,
            topics JSON,
            concepts_practiced JSON,
            skill_gaps JSON,
            assessment_score REAL,
            notes TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        )
    """)

    # Indexes for efficient querying
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_sessions_type
        ON sessions(session_type)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_sessions_type_updated
        ON sessions(session_type, updated_at DESC)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_learning_metadata_score
        ON session_learning_metadata(assessment_score)
    """)


@migration(8, "Remove conflicting legacy FTS triggers")
def migrate_v8(conn: sqlite3.Connection) -> None:
    """Drop old messages_ai/ad/au triggers that conflict with v5 FTS triggers."""
    conn.execute("DROP TRIGGER IF EXISTS messages_ai")
    conn.execute("DROP TRIGGER IF EXISTS messages_ad")
    conn.execute("DROP TRIGGER IF EXISTS messages_au")


@migration(9, "Add study_progress and study_sessions tables for win tracking")
def migrate_v9(conn: sqlite3.Connection) -> None:
    """Add tables for tracking learning progress and study sessions."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS study_progress (
            id TEXT PRIMARY KEY,
            topic TEXT NOT NULL,
            concept TEXT NOT NULL,
            confidence TEXT NOT NULL DEFAULT 'struggling',
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            session_count INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_progress_topic ON study_progress(topic)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_progress_confidence ON study_progress(confidence)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_progress_updated ON study_progress(updated_at DESC)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS study_sessions (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id),
            topic TEXT,
            energy_level TEXT,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            duration_minutes INTEGER,
            pomodoro_cycles INTEGER DEFAULT 0,
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_study_sessions_topic ON study_sessions(topic)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_study_sessions_energy ON study_sessions(energy_level)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_study_sessions_started ON study_sessions(started_at DESC)"
    )


@migration(10, "Add teach-back scoring and study progress extensions")
def migrate_v10(conn: sqlite3.Connection) -> None:
    """Add teach_back_scores table and extend study_progress for teach-back tracking."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS teach_back_scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            concept TEXT NOT NULL,
            topic TEXT NOT NULL,
            session_id TEXT REFERENCES sessions(id),
            score_accuracy INTEGER CHECK(score_accuracy BETWEEN 1 AND 4),
            score_own_words INTEGER CHECK(score_own_words BETWEEN 1 AND 4),
            score_structure INTEGER CHECK(score_structure BETWEEN 1 AND 4),
            score_depth INTEGER CHECK(score_depth BETWEEN 1 AND 4),
            score_transfer INTEGER CHECK(score_transfer BETWEEN 1 AND 4),
            total_score INTEGER GENERATED ALWAYS AS (
                COALESCE(score_accuracy, 0) + COALESCE(score_own_words, 0)
                + COALESCE(score_structure, 0) + COALESCE(score_depth, 0)
                + COALESCE(score_transfer, 0)
            ) STORED,
            review_type TEXT NOT NULL,
            question_angle TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_teachback_concept "
        "ON teach_back_scores(concept, topic)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_teachback_date "
        "ON teach_back_scores(created_at DESC)"
    )

    # Extend study_progress with teach-back tracking columns
    cursor = conn.execute("PRAGMA table_info(study_progress)")
    columns = {row[1] for row in cursor.fetchall()}

    if "last_teachback_score" not in columns:
        conn.execute(
            "ALTER TABLE study_progress ADD COLUMN last_teachback_score INTEGER"
        )
    if "angles_used" not in columns:
        conn.execute("ALTER TABLE study_progress ADD COLUMN angles_used TEXT")
    if "mastery_signals" not in columns:
        conn.execute("ALTER TABLE study_progress ADD COLUMN mastery_signals TEXT")


@migration(11, "Add knowledge bridges table for configurable domain analogies")
def migrate_v11(conn: sqlite3.Connection) -> None:
    """Add knowledge_bridges table for dynamic concept bridging."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_bridges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_concept TEXT NOT NULL,
            source_domain TEXT NOT NULL,
            target_concept TEXT NOT NULL,
            target_domain TEXT NOT NULL,
            structural_mapping TEXT,
            quality TEXT DEFAULT 'proposed',
            times_used INTEGER DEFAULT 0,
            times_helpful INTEGER DEFAULT 0,
            created_by TEXT DEFAULT 'agent',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bridge_target "
        "ON knowledge_bridges(target_concept, target_domain)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bridge_source "
        "ON knowledge_bridges(source_domain)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bridge_quality ON knowledge_bridges(quality)"
    )


@migration(12, "Add concept graph layer — concepts, aliases, and relations")
def migrate_v12(conn: sqlite3.Connection) -> None:
    """Add concept graph tables for tracking concept relationships."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS concepts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            domain TEXT NOT NULL,
            description TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_concepts_name_domain "
        "ON concepts(name, domain)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS concept_aliases (
            alias TEXT NOT NULL,
            concept_id TEXT NOT NULL REFERENCES concepts(id),
            PRIMARY KEY (alias, concept_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_aliases_alias ON concept_aliases(alias)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS concept_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_concept_id TEXT NOT NULL REFERENCES concepts(id),
            target_concept_id TEXT NOT NULL REFERENCES concepts(id),
            relation_type TEXT NOT NULL,
            confidence REAL DEFAULT 0.5,
            evidence_session_id TEXT,
            evidence_message_id TEXT,
            created_by TEXT DEFAULT 'agent',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            UNIQUE(source_concept_id, target_concept_id, relation_type)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_relations_source "
        "ON concept_relations(source_concept_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_relations_target "
        "ON concept_relations(target_concept_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_relations_type "
        "ON concept_relations(relation_type)"
    )


@migration(13, "Add message_concepts table and concept_id to study_progress")
def migrate_v13(conn: sqlite3.Connection) -> None:
    """Add message-concept linking and concept FK on study_progress."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS message_concepts (
            message_id TEXT NOT NULL REFERENCES messages(id),
            concept_id TEXT NOT NULL REFERENCES concepts(id),
            confidence REAL DEFAULT 0.5,
            PRIMARY KEY (message_id, concept_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_concepts_concept "
        "ON message_concepts(concept_id)"
    )

    # Add concept_id FK to study_progress
    cursor = conn.execute("PRAGMA table_info(study_progress)")
    columns = {row[1] for row in cursor.fetchall()}
    if "concept_id" not in columns:
        conn.execute(
            "ALTER TABLE study_progress ADD COLUMN concept_id TEXT "
            "REFERENCES concepts(id)"
        )


@migration(14, "Add parked_topics table for parking lot persistence")
def migrate_v14(conn: sqlite3.Connection) -> None:
    """Add table for persisting parking lot questions across sessions."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS parked_topics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            study_session_id TEXT REFERENCES study_sessions(id) ON DELETE SET NULL,
            session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
            topic_tag TEXT,
            question TEXT NOT NULL,
            context TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'scheduled', 'resolved', 'dismissed')),
            scheduled_for TEXT,
            resolved_at TEXT,
            parked_at TEXT NOT NULL DEFAULT (datetime('now')),
            created_by TEXT DEFAULT 'agent'
        )
    """)


@migration(15, "Add unique constraint to prevent parking lot duplication")
def migrate_v15(conn: sqlite3.Connection) -> None:
    """Prevent duplicate parked topics when session_end re-inserts entries
    already written by the park CLI command during the session."""
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uix_parked_topics_session_question
        ON parked_topics (study_session_id, question)
    """)


@migration(16, "Add source and tech_area columns to parked_topics for study backlog")
def migrate_v16(conn: sqlite3.Connection) -> None:
    """Extend parked_topics for study backlog: distinguish parked/struggled/manual
    entries and allow technology area categorization.

    - source: where the entry came from (parked, struggled, manual)
    - tech_area: technology category (Python, SQL, etc.)
    - Updated unique index to allow same question from different sources
    - FKs are already nullable (ON DELETE SET NULL) from v14
    """
    columns = _table_columns(conn, "parked_topics")

    if "source" not in columns:
        conn.execute("""
            ALTER TABLE parked_topics
            ADD COLUMN source TEXT NOT NULL DEFAULT 'parked'
            CHECK(source IN ('parked', 'struggled', 'manual'))
        """)
    if "tech_area" not in columns:
        conn.execute("""
            ALTER TABLE parked_topics
            ADD COLUMN tech_area TEXT
        """)

    # Rebuild unique index to include source — allows same question
    # from different sources (e.g. parked during session, then manually added)
    conn.execute("DROP INDEX IF EXISTS uix_parked_topics_session_question")
    conn.execute("""
        CREATE UNIQUE INDEX uix_parked_topics_session_question
        ON parked_topics (study_session_id, question, source)
    """)


@migration(17, "Add priority column to parked_topics for agent-assessed importance")
def migrate_v17(conn: sqlite3.Connection) -> None:
    """Add agent-assessed importance score to backlog items.

    Priority is set by the AI agent during study sessions to indicate
    how foundational a topic is in the learning path:
    - NULL = not yet assessed (defaults to 3 in scoring)
    - 1 = low importance (niche/optional)
    - 5 = critical/foundational (e.g. OOP basics, closures)
    """
    columns = _table_columns(conn, "parked_topics")
    if "priority" not in columns:
        conn.execute("""
            ALTER TABLE parked_topics ADD COLUMN priority INTEGER
        """)


@migration(18, "Add scrub_log table for PII redaction audit trail")
def migrate_v18(conn: sqlite3.Connection) -> None:
    """Create scrub_log table to record what was scrubbed (never stores original values)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scrub_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            message_id TEXT,
            entity_type TEXT NOT NULL,
            placeholder TEXT NOT NULL,
            scrubbed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id),
            FOREIGN KEY (message_id) REFERENCES messages(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_scrub_log_session
        ON scrub_log(session_id)
    """)


@migration(19, "Add file_references table for file hotspot tracking")
def migrate_v19(conn: sqlite3.Connection) -> None:
    """Track file paths referenced in tool calls for hotspot analysis."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS file_references (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            file_path TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            timestamp TEXT,
            UNIQUE(message_id, file_path, tool_name),
            FOREIGN KEY (session_id) REFERENCES sessions(id),
            FOREIGN KEY (message_id) REFERENCES messages(id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_path ON file_references(file_path)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_session "
        "ON file_references(session_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_tool ON file_references(tool_name)"
    )


@migration(20, "Add persona effectiveness tracking to study_sessions")
def migrate_v20(conn: sqlite3.Connection) -> None:
    """Track persona version and structured outcome counts for effectiveness analysis.

    persona_hash: SHA-256[:16] of the injected persona content at session start.
    win_count / struggle_count: structured counts extracted from session-topics.md
    at session end (previously only stored as unstructured text in notes).
    """
    for col, typedef in [
        ("persona_hash", "TEXT"),
        ("win_count", "INTEGER"),
        ("struggle_count", "INTEGER"),
    ]:
        try:
            conn.execute(f"ALTER TABLE study_sessions ADD COLUMN {col} {typedef}")
        except sqlite3.OperationalError:
            pass  # Column already exists (idempotent)

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_study_sessions_persona "
        "ON study_sessions(persona_hash)"
    )


@migration(21, "Add topic_slug to study_sessions for course-level aggregation")
def migrate_v21(conn: sqlite3.Connection) -> None:
    """Store the resolved topic slug alongside the raw topic string.

    Enables grouping sessions by course (slug) rather than raw free-text topic.
    Example: "Python Decorators", "Python OOP", "python" all map to slug "python".
    """
    try:
        conn.execute("ALTER TABLE study_sessions ADD COLUMN topic_slug TEXT")
    except sqlite3.OperationalError:
        pass  # Column already exists (idempotent)

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_study_sessions_slug "
        "ON study_sessions(topic_slug)"
    )


@migration(
    22, "Add course/section provenance to study_progress for web-flagged struggles"
)
def migrate_v22(conn: sqlite3.Connection) -> None:
    """Add source_course, source_section, source_publisher, created_by to study_progress.

    These columns record where a struggle was flagged from (web UI, agent, etc.)
    and which course/section triggered the flag. All columns are nullable so
    existing rows remain valid; created_by defaults to 'agent' for back-compat.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(study_progress)")}
    for col in ("source_course", "source_section", "source_publisher", "created_by"):
        if col not in existing:
            default = " DEFAULT 'agent'" if col == "created_by" else ""
            conn.execute(f"ALTER TABLE study_progress ADD COLUMN {col} TEXT{default}")


@migration(23, "Fix messages FTS update trigger NULL transitions")
def migrate_v23(conn: sqlite3.Connection) -> None:
    """Ensure message content updates keep FTS in sync across NULL transitions."""
    _install_messages_fts_update_trigger(conn)


@migration(24, "Add practice attempts and explicit concept dependencies")
def migrate_v24(conn: sqlite3.Connection) -> None:
    """Add active-learning evidence tables for practice and mastery graph features."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS practice_attempts (
            id TEXT PRIMARY KEY,
            practice_path TEXT NOT NULL,
            task_index INTEGER NOT NULL,
            task_prompt TEXT NOT NULL,
            verification_kind TEXT NOT NULL,
            passed INTEGER NOT NULL CHECK(passed IN (0, 1)),
            notes TEXT,
            command TEXT,
            exit_code INTEGER,
            stdout TEXT,
            stderr TEXT,
            duration_seconds REAL,
            expected_artifacts TEXT,
            missing_artifacts TEXT,
            workdir TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_practice_attempts_path "
        "ON practice_attempts(practice_path, task_index)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_practice_attempts_created "
        "ON practice_attempts(created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_practice_attempts_passed "
        "ON practice_attempts(passed)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS concept_dependencies (
            id TEXT PRIMARY KEY,
            topic TEXT NOT NULL,
            source_concept TEXT NOT NULL,
            target_concept TEXT NOT NULL,
            relation_type TEXT NOT NULL DEFAULT 'prerequisite',
            evidence TEXT,
            source_type TEXT NOT NULL DEFAULT 'explicit',
            confidence REAL NOT NULL DEFAULT 0.5,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(topic, source_concept, target_concept, relation_type)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_concept_dependencies_topic "
        "ON concept_dependencies(topic)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_concept_dependencies_source "
        "ON concept_dependencies(topic, source_concept)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_concept_dependencies_target "
        "ON concept_dependencies(topic, target_concept)"
    )


@migration(25, "Add ON DELETE CASCADE to scrub_log/file_references message_id FKs")
def migrate_v25(conn: sqlite3.Connection) -> None:
    """Rebuild scrub_log and file_references so deleting a message cascades.

    The v18 scrub_log and v19 file_references FKs on ``message_id`` (and
    scrub_log's ``session_id``) lacked ``ON DELETE CASCADE`` — every other FK
    in the schema has it. With ``PRAGMA foreign_keys=ON`` (set on the export
    path), an exporter's update-path ``DELETE FROM messages WHERE session_id``
    hit a FK violation once any message had a scrub_log/file_references row.
    Gemini's bare ``except`` swallowed it (aborting the rest of the export);
    kiro surfaced it as an error. Rebuild both tables with cascading FKs.

    SQLite cannot ALTER a constraint, so this is the create-new / copy /
    drop / rename dance. No FK toggle is needed: nothing REFERENCES these two
    tables, and their own outward FKs (to sessions/messages) aren't violated
    by copying existing rows. (A ``PRAGMA foreign_keys`` change is a no-op
    inside a transaction anyway, and migrate() runs inside one.)
    """
    # scrub_log — cascade on both session_id and message_id.
    conn.execute("""
        CREATE TABLE scrub_log_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            message_id TEXT,
            entity_type TEXT NOT NULL,
            placeholder TEXT NOT NULL,
            scrubbed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        INSERT INTO scrub_log_new
            (id, session_id, message_id, entity_type, placeholder, scrubbed_at)
        SELECT id, session_id, message_id, entity_type, placeholder, scrubbed_at
        FROM scrub_log
    """)
    conn.execute("DROP TABLE scrub_log")
    conn.execute("ALTER TABLE scrub_log_new RENAME TO scrub_log")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrub_log_session ON scrub_log(session_id)"
    )

    # file_references — cascade on both session_id and message_id.
    conn.execute("""
        CREATE TABLE file_references_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            file_path TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            timestamp TEXT,
            UNIQUE(message_id, file_path, tool_name),
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        INSERT INTO file_references_new
            (id, session_id, message_id, file_path, tool_name, timestamp)
        SELECT id, session_id, message_id, file_path, tool_name, timestamp
        FROM file_references
    """)
    conn.execute("DROP TABLE file_references")
    conn.execute("ALTER TABLE file_references_new RENAME TO file_references")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_path ON file_references(file_path)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_session ON file_references(session_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_refs_tool ON file_references(tool_name)"
    )


@migration(
    26,
    "Fix parked_topics deduplication: partial unique index on (question, source) WHERE pending",
)
def migrate_v26(conn: sqlite3.Connection) -> None:
    """Collapse duplicate pending parked_topics rows and fix uniqueness scope.

    Issue 0004: The old index scoped uniqueness to (study_session_id, question, source),
    so the same question parked from different sessions created duplicate rows. NULLs in
    study_session_id also bypassed deduplication entirely (SQLite NULL distinctness).

    This migration:
    1. Adds park_count column (default 1) to preserve re-park frequency signal
    2. Collapses duplicate pending rows per (question, source), keeping the earliest
       parked_at and dismissing the rest (no rows deleted)
    3. Drops the old broken index
    4. Creates a partial unique index on (question, source) WHERE status = 'pending'
    """
    columns = _table_columns(conn, "parked_topics")

    # Step 1: Add park_count column if missing
    if "park_count" not in columns:
        conn.execute(
            "ALTER TABLE parked_topics ADD COLUMN park_count INTEGER NOT NULL DEFAULT 1"
        )

    # Step 2: Collapse duplicate pending rows — keep the row with the earliest
    # parked_at per (question, source) group (tie-break on lowest id). Dismiss all
    # others. The keeper inherits the group's size as its park_count, so the
    # "this keeps coming up" signal survives the rows that carried it.
    # Strategy: find the single keeper per group (MIN parked_at, then MIN id for ties),
    # then dismiss every other pending row in that group.
    keeper_ids_sql = """
        SELECT MIN(sub.id)
        FROM parked_topics sub
        WHERE sub.status = 'pending'
          AND sub.parked_at = (
              SELECT MIN(sub2.parked_at)
              FROM parked_topics sub2
              WHERE sub2.question = sub.question
                AND sub2.source = sub.source
                AND sub2.status = 'pending'
          )
        GROUP BY sub.question, sub.source
    """

    # Backfill park_count on the keepers BEFORE dismissing the losers, while the
    # group is still countable. park_count is at least 1 for a singleton group.
    conn.execute(f"""
        UPDATE parked_topics
        SET park_count = MAX(park_count, (
            SELECT COUNT(*) FROM parked_topics grp
            WHERE grp.question = parked_topics.question
              AND grp.source = parked_topics.source
              AND grp.status = 'pending'
        ))
        WHERE id IN ({keeper_ids_sql})
    """)  # noqa: S608 - keeper_ids_sql is a module-local literal, no user input

    conn.execute(f"""
        UPDATE parked_topics
        SET status = 'dismissed'
        WHERE status = 'pending'
          AND id NOT IN ({keeper_ids_sql})
    """)  # noqa: S608 - keeper_ids_sql is a module-local literal, no user input

    # Step 3: Drop the old index
    conn.execute("DROP INDEX IF EXISTS uix_parked_topics_session_question")

    # Step 4: Create the partial unique index
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uix_parked_topics_question_source_pending
        ON parked_topics (question, source) WHERE status = 'pending'
    """)

    # Log the collapse for audit
    dismissed_count = conn.execute(
        "SELECT COUNT(*) FROM parked_topics WHERE status = 'dismissed'"
    ).fetchone()[0]
    logger.info(
        f"v26 dedup: partial index created, {dismissed_count} total dismissed rows"
    )


@migration(27, "Add source-session provenance to extracted study progress")
def migrate_v27(conn: sqlite3.Connection) -> None:
    """Add nullable source_session_id without inventing historical provenance."""
    columns = _table_columns(conn, "study_progress")
    if not columns:
        return
    if "source_session_id" not in columns:
        conn.execute("ALTER TABLE study_progress ADD COLUMN source_session_id TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_progress_source_session "
        "ON study_progress(source_session_id)"
    )


@migration(28, "Add updated_at to every GLOBAL_SYNC_TABLES row for R-19's recency gate")
def migrate_v28(conn: sqlite3.Connection) -> None:
    """Add ``updated_at`` to the global-sync tables that lack it.

    ``sync.py``'s cross-machine push/pull/sync gates every row of
    ``GLOBAL_SYNC_TABLES`` on ``updated_at`` (matching the check already done
    for ``sessions``/``messages``) so a stale machine's dump cannot silently
    revert a newer row on the receiving side (R-19 / D1). That gate needs the
    column to exist everywhere it dumps from. ``study_progress``,
    ``knowledge_bridges``, ``concepts`` and ``concept_relations`` already have
    it (added in v9/v11/v12); this backfills the rest:

    - ``study_sessions``, ``teach_back_scores``: seed from ``created_at`` --
      the closest existing signal of "when was this row last true".
    - ``parked_topics``: seed from ``parked_at``.
    - ``scrub_log``: seed from ``scrubbed_at``.
    - ``concept_aliases``, ``message_concepts``: pure link tables with no
      existing timestamp of any kind; seed with ``datetime('now')`` at
      migration time. This does not invent false history -- these rows have
      never participated in the recency gate before, so "now" is a safe,
      conservative starting point (it makes existing rows lose ties against
      a genuinely new row from either side, which is the same "no signal ->
      don't assume I'm newer" default the code already applies elsewhere).

    The column is added with no ``DEFAULT`` at all, deliberately: SQLite's
    ``ALTER TABLE ADD COLUMN`` refuses a non-constant default (``CURRENT_
    TIMESTAMP`` or ``datetime('now')`` included) the moment the table holds
    at least one row -- exactly the case this migration runs against in
    practice. Adding the column bare (NULL for every existing row) and then
    backfilling with an ``UPDATE`` sidesteps that restriction; ``UPDATE``
    has no such limit. A row that still ends up NULL (no ``source_column``
    value to backfill from) simply never wins the recency gate in
    ``sync.py`` -- the same safe "no signal -> don't overwrite" behaviour as
    everywhere else in that gate.
    """
    backfill_from = {
        "study_sessions": "created_at",
        "teach_back_scores": "created_at",
        "parked_topics": "parked_at",
        "scrub_log": "scrubbed_at",
    }
    no_backfill_source = ("concept_aliases", "message_concepts")

    for table, source_column in backfill_from.items():
        columns = _table_columns(conn, table)
        if not columns or "updated_at" in columns:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN updated_at TEXT")
        # Older/minimal schemas (older fixtures, partial tables) may lack
        # even the backfill source column -- leave updated_at NULL rather
        # than referencing a column that doesn't exist.
        if source_column in columns:
            conn.execute(
                f"UPDATE {table} SET updated_at = {source_column} "
                f"WHERE updated_at IS NULL AND {source_column} IS NOT NULL"
            )

    for table in no_backfill_source:
        columns = _table_columns(conn, table)
        if not columns or "updated_at" in columns:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN updated_at TEXT")
        conn.execute(
            f"UPDATE {table} SET updated_at = datetime('now') WHERE updated_at IS NULL"
        )


@migration(
    29,
    "R-19b: backfill residual NULL updated_at on GLOBAL_SYNC_TABLES rows and "
    "auto-stamp it on every future insert/update",
)
def migrate_v29(conn: sqlite3.Connection) -> None:
    """Close the "NULL freezes the destination" gap in the R-19 recency gate.

    Two separate problems, both real (M3 council, arbitration rows A1/A1'):

    1. **Residual NULLs on existing rows.** v28's backfill used each table's
       best available existing timestamp column, but a row is left NULL if
       that source column was itself NULL, or (for `study_progress`,
       `knowledge_bridges`, `concepts`, `concept_relations`, which already
       had `updated_at` since v9/v11/v12) if a NULL ever reached this table
       another way -- most plausibly a pre-R-19 cross-machine sync blindly
       replicating a NULL from an older source (`INSERT OR REPLACE` copied
       literal column values, including NULL, before the recency gate
       existed). This migration sweeps every `GLOBAL_SYNC_TABLES` row still
       NULL and backfills from `created_at` (or the same per-table column
       v28 used) with `datetime('now')` as the last resort.

    2. **Every future row was silently exempt.** This is the part v28 missed
       and the council's second reviewer (verified) escalated to High:
       `history/sessions.py` never writes `updated_at` for `study_sessions`,
       and v28 added that column via a bare `ALTER TABLE ... ADD COLUMN`
       with **no default** (SQLite refuses a non-constant default on a
       populated table -- see v28's own docstring). So every `study_sessions`
       row created *after* v28 ran is NULL from the moment it's written, not
       just the ones that predate the migration.

       Fixed with an ``AFTER INSERT`` + ``AFTER UPDATE`` trigger per table,
       rather than touching every writer (several -- `parking.py`,
       `mcp_server.py` -- are outside this lane's ownership; a schema-level
       trigger fixes every current and future writer regardless of which
       file it lives in):

       - ``AFTER INSERT ... WHEN NEW.updated_at IS NULL``: stamps a fresh row
         that omitted it (matches this exact defect).
       - ``AFTER UPDATE ... WHEN NEW.updated_at IS OLD.updated_at``: stamps
         any update that didn't already set `updated_at` itself (several
         `parking.py` update paths -- board_order, priority, park_count --
         don't; a few others already do, and the guard makes this a no-op
         for those instead of double-stamping).

       Only the six tables whose `updated_at` was added via v28's bare
       `ALTER TABLE` (no default) need this: `study_sessions`,
       `teach_back_scores`, `parked_topics`, `scrub_log`, `concept_aliases`,
       `message_concepts`. The other four (`study_progress`,
       `knowledge_bridges`, `concepts`, `concept_relations`) have had
       `updated_at TEXT DEFAULT (datetime('now'))` since their original
       `CREATE TABLE` (v9/v11/v12) -- that default *does* apply to a fresh
       INSERT that omits the column, even though ALTER TABLE cannot add one
       retroactively to a populated table. Confirmed no writer of those four
       tables ever explicitly inserts a literal NULL.
    """
    residual_backfill_column = {
        "study_progress": "created_at",
        "study_sessions": "created_at",
        "teach_back_scores": "created_at",
        "knowledge_bridges": "created_at",
        "concepts": "created_at",
        "concept_relations": "created_at",
        "parked_topics": "parked_at",
        "scrub_log": "scrubbed_at",
    }
    for table, source_column in residual_backfill_column.items():
        columns = _table_columns(conn, table)
        if not columns or "updated_at" not in columns:
            continue
        if source_column in columns:
            conn.execute(
                f"UPDATE {table} SET updated_at = COALESCE({source_column}, datetime('now')) "
                "WHERE updated_at IS NULL"
            )
        else:
            conn.execute(
                f"UPDATE {table} SET updated_at = datetime('now') WHERE updated_at IS NULL"
            )
    for table in ("concept_aliases", "message_concepts"):
        columns = _table_columns(conn, table)
        if not columns or "updated_at" not in columns:
            continue
        conn.execute(
            f"UPDATE {table} SET updated_at = datetime('now') WHERE updated_at IS NULL"
        )

    # Auto-stamp updated_at going forward -- only the six tables whose column
    # has no schema-level default (see docstring). Keyed by the table's full
    # PRIMARY KEY (composite for the two link tables) so the trigger's own
    # UPDATE matches exactly the one row that was just written, never a
    # sibling row sharing part of that key.
    trigger_pk_columns: dict[str, tuple[str, ...]] = {
        "study_sessions": ("id",),
        "teach_back_scores": ("id",),
        "parked_topics": ("id",),
        "scrub_log": ("id",),
        "concept_aliases": ("alias", "concept_id"),
        "message_concepts": ("message_id", "concept_id"),
    }
    for table, pk_columns in trigger_pk_columns.items():
        columns = _table_columns(conn, table)
        if not columns or "updated_at" not in columns:
            continue
        match_clause = " AND ".join(f"{col} = NEW.{col}" for col in pk_columns)
        conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_updated_at_ins")
        conn.execute(f"""
            CREATE TRIGGER trg_{table}_updated_at_ins AFTER INSERT ON {table}
            WHEN NEW.updated_at IS NULL
            BEGIN
                UPDATE {table} SET updated_at = datetime('now') WHERE {match_clause};
            END
        """)
        conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_updated_at_upd")
        conn.execute(f"""
            CREATE TRIGGER trg_{table}_updated_at_upd AFTER UPDATE ON {table}
            WHEN NEW.updated_at IS OLD.updated_at
            BEGIN
                UPDATE {table} SET updated_at = datetime('now') WHERE {match_clause};
            END
        """)


@migration(
    30,
    "R-19e: add a cross-machine-stable sync_key to autoincrement-keyed "
    "GLOBAL_SYNC_TABLES tables",
)
def migrate_v30(conn: sqlite3.Connection) -> None:
    """Stop cross-machine sync from using a per-machine counter as identity.

    M3 council, arbitration A5 (High, verified by direct reproduction): four
    of the ten `GLOBAL_SYNC_TABLES` tables (`teach_back_scores`,
    `knowledge_bridges`, `parked_topics`, `scrub_log`) are keyed by
    `id INTEGER PRIMARY KEY AUTOINCREMENT` -- a counter private to *this*
    database, starting at 1 independently on every machine. `sync.py`'s
    recency-gated upsert used that `id` as its `ON CONFLICT` target, so two
    machines' *different* row #1s (a teach-back score on one, a knowledge
    bridge on the other) collide as if they were the same row the moment
    both reach `id = 1` -- reproduced directly: row count on the destination
    does not grow, and no error is raised, so the incoming row is dropped
    with no trace at all.

    (The other six are already safe: `study_progress`/`concepts` use a
    `uuid5`-derived `id` (`progress_id_for`, and the equivalent in
    `concepts.py`); `study_sessions` uses `uuid.uuid4()`; `concept_aliases`/
    `message_concepts` are keyed by their own composite natural key
    (`alias, concept_id` / `message_id, concept_id`); `concept_relations`
    has an `id INTEGER PRIMARY KEY AUTOINCREMENT` **and** an existing
    `UNIQUE(source_concept_id, target_concept_id, relation_type)` constraint
    -- fixed by switching `sync.py`'s conflict target to that natural key,
    no schema change needed there.)

    Fix, for the four that need a schema change: add a `sync_key TEXT`
    column with a `UNIQUE` index, auto-populated by an ``AFTER INSERT``
    trigger (`lower(hex(randomblob(16)))` -- 128 bits of randomness, plenty
    collision-resistant across any realistic number of machines; it does
    not need to look like a UUID, only to be one). Same trigger-based
    approach as v29 and for the same reason: `parked_topics` is written from
    `parking.py` and `scrub_log` from `mcp_server.py`, both outside this
    lane's ownership, so a schema-level trigger fixes every writer without
    touching either file.

    `id` itself is intentionally dropped from `sync.py`'s
    `TABLE_SYNC_COLUMNS` for these four tables (a separate change, in
    `sync.py`) rather than merely stopping being the conflict target: if it
    stayed in the synced column list as a plain "update on conflict"
    column, a first-time INSERT would still carry the *source* machine's
    numeric `id` value across, which can collide with an unrelated
    pre-existing local row that happens to occupy that same number. Letting
    the destination assign its own fresh `id` (by never mentioning the
    column) decouples the two machines' counters completely; `sync_key`
    becomes the only identity that travels.

    No table here is referenced by a foreign key on its `id` (verified: no
    `REFERENCES teach_back_scores|knowledge_bridges|parked_topics|scrub_log`
    anywhere in the schema), and `history/bridges.py`'s
    `update_bridge_usage(bridge_id)` is a purely local lookup (a web request
    reads a `knowledge_bridges.id` it just fetched from the same machine and
    uses it in the same request) -- unaffected by `id` no longer being a
    cross-machine identity.
    """
    tables = ("teach_back_scores", "knowledge_bridges", "parked_topics", "scrub_log")
    for table in tables:
        columns = _table_columns(conn, table)
        if not columns or "sync_key" in columns:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN sync_key TEXT")
        conn.execute(
            f"UPDATE {table} SET sync_key = lower(hex(randomblob(16))) "
            "WHERE sync_key IS NULL"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS uix_{table}_sync_key ON {table}(sync_key)"
        )
        conn.execute(f"DROP TRIGGER IF EXISTS trg_{table}_sync_key")
        conn.execute(f"""
            CREATE TRIGGER trg_{table}_sync_key AFTER INSERT ON {table}
            WHEN NEW.sync_key IS NULL
            BEGIN
                UPDATE {table} SET sync_key = lower(hex(randomblob(16)))
                WHERE id = NEW.id;
            END
        """)


@migration(
    31, "Add immutable evidence, scoped projects, citations and deletion suppression"
)
def migrate_v31(conn: sqlite3.Connection) -> None:
    from .context.schema import install

    install(conn)


@migration(32, "Add explicit scope policy state and classification audit")
def migrate_v32(conn: sqlite3.Connection) -> None:
    import hashlib

    # Guarded: init_db's legacy reconciliation may have added this column to a
    # v31 database before the migrations ran (see learner_schema.install).
    if "assignment_kind" not in _table_columns(conn, "context_session_projects"):
        conn.execute(
            "ALTER TABLE context_session_projects ADD COLUMN assignment_kind TEXT NOT NULL DEFAULT 'explicit' CHECK(assignment_kind IN ('explicit','root_policy','sync'))"
        )
    conn.execute(
        "CREATE TABLE context_policy_state(id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL,applied_at TEXT)"
    )
    conn.execute(
        "INSERT INTO context_policy_state VALUES (1,?,NULL)",
        (hashlib.sha256(b"{}").hexdigest(),),
    )
    conn.execute("""CREATE TABLE context_scope_audit (
        id TEXT PRIMARY KEY, action TEXT NOT NULL, subject_id TEXT NOT NULL,
        before_json TEXT NOT NULL, after_json TEXT NOT NULL, actor TEXT NOT NULL,
        policy_digest TEXT NOT NULL, recorded_at TEXT NOT NULL
    )""")


@migration(33, "Add source-linked observations, explicit owners and durable retirement")
def migrate_v33(conn: sqlite3.Connection) -> None:
    from .context.observation_schema import install

    install(conn)


@migration(34, "Link native archive evidence and persist capture-run health")
def migrate_v34(conn: sqlite3.Connection) -> None:
    from .context.capture import install

    install(conn)


@migration(35, "Bind interpretation reviews to immutable targets and source lifecycle")
def migrate_v35(conn: sqlite3.Connection) -> None:
    from .context.review_schema import install

    install(conn)


@migration(36, "Own legacy learning sessions, teachbacks and bridges explicitly")
def migrate_v36(conn: sqlite3.Connection) -> None:
    from .context.record_schema import install

    install(conn)


@migration(37, "Own learner notes, parking, practice and scoped board metadata")
def migrate_v37(conn: sqlite3.Connection) -> None:
    from .context.learner_schema import install

    install(conn)


@migration(38, "Track access generations for consistent read responses")
def migrate_v38(conn: sqlite3.Connection) -> None:
    from .context.response_schema import install

    install(conn)


@migration(39, "Own session annotations without invented source inputs")
def migrate_v39(conn: sqlite3.Connection) -> None:
    from .context.session_owner_schema import install

    install(conn)


@migration(40, "Ordered immutable observation history index")
def migrate_v40(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX context_observations_ordered "
        "ON context_observations(kind,subject,recorded_at,id)"
    )


@migration(41, "Durable retirement identities and explicit lifecycle modes")
def migrate_v41(conn: sqlite3.Connection) -> None:
    from .context.lifecycle_schema import install

    install(conn)


@migration(42, "Durable replica offers, known recipients and control receipts")
def migrate_v42(conn: sqlite3.Connection) -> None:
    from .replication.ledger_schema import install

    install(conn)


@migration(43, "Content-bound local capture and committed peer contribution history")
def migrate_v43(conn: sqlite3.Connection) -> None:
    from .replication.retention_schema import install

    install(conn)


@migration(44, "Ordered replica permissions and durable withdrawal denials")
def migrate_v44(conn: sqlite3.Connection) -> None:
    from .replication.withdrawal_schema import install

    install(conn)


@migration(45, "Audited local quarantine discard with exact preview binding")
def migrate_v45(conn: sqlite3.Connection) -> None:
    from .replication.quarantine_schema import install

    install(conn)


@migration(46, "Replica content generations and durable superseded attempts")
def migrate_v46(conn: sqlite3.Connection) -> None:
    # Freeze this migration's schema. Future projections must add their own
    # migration, rather than making old upgrades depend on new application code.
    tables = (
        "sessions",
        "messages",
        "session_notes",
        "session_tags",
        "session_learning_metadata",
        "file_references",
        "study_sessions",
        "teach_back_scores",
        "knowledge_bridges",
        "parked_topics",
        "study_notes",
        "practice_attempts",
        "context_session_projects",
        "context_evidence",
        "context_native_message_sources",
        "context_assertions",
        "context_citations",
        "context_relations",
        "context_observations",
        "context_observation_sources",
        "context_observation_owners",
        "context_observation_session_owners",
        "context_observation_supersedes",
        "context_review_targets",
        "context_record_owners",
        "context_record_study_links",
        "context_record_observations",
        "context_annotation_retirements",
        "context_observation_retired_subjects",
    )

    conn.execute("""CREATE TABLE context_replica_content_state (
        id INTEGER PRIMARY KEY CHECK(id=1),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=0)
    )""")
    conn.execute("INSERT INTO context_replica_content_state VALUES (1,0)")
    for table in tables:
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER replica_content_{table}_{event.lower()}
                AFTER {event} ON {table} BEGIN
                UPDATE context_replica_content_state SET revision=revision+1 WHERE id=1;
                END""")
    conn.execute("""CREATE TABLE context_replica_superseded (
        offer_id TEXT PRIMARY KEY NOT NULL,
        peer TEXT NOT NULL REFERENCES context_replica_peers(peer),
        observed_status TEXT NOT NULL CHECK(observed_status IN ('unknown','accepted')),
        checked_at TEXT NOT NULL
    )""")
    for event in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER replica_superseded_{event.lower()}
            BEFORE {event} ON context_replica_superseded
            BEGIN SELECT RAISE(ABORT,'Replica attempt resolution is immutable'); END""")


@migration(47, "Exact shared bases for native projection reconciliation")
def migrate_v47(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE context_replica_basis_sets (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        offer_id TEXT NOT NULL,direction TEXT NOT NULL,
        row_count INTEGER NOT NULL CHECK(row_count>=0),
        UNIQUE(offer_id,direction),
        FOREIGN KEY(offer_id,direction) REFERENCES context_replica_offers(id,direction)
    )""")
    conn.execute("""CREATE TABLE context_replica_row_bases (
        offer_id TEXT NOT NULL,direction TEXT NOT NULL,
        table_name TEXT NOT NULL CHECK(table_name IN ('sessions','messages')),
        key_sha256 TEXT NOT NULL CHECK(length(key_sha256)=64),
        row_sha256 TEXT NOT NULL CHECK(length(row_sha256)=64),
        PRIMARY KEY(offer_id,direction,table_name,key_sha256),
        FOREIGN KEY(offer_id,direction) REFERENCES context_replica_offers(id,direction)
    )""")
    for table in ("context_replica_basis_sets", "context_replica_row_bases"):
        for event in ("UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER replica_basis_{table}_{event.lower()}
              BEFORE {event} ON {table} BEGIN
              SELECT RAISE(ABORT,'Shared reconciliation bases are immutable'); END""")


@migration(
    48, "Embedding substrate aligned by construction: chunked, hashed, trigger-swept"
)
def migrate_v48(conn: sqlite3.Connection) -> None:
    """Replace the migration-7 embedding tables with a shape that can prove its alignment.

    Migration 7 keyed one vector per message, stored no dimension and no hash of
    the text embedded, and nothing production ever wrote it. This shape keys on
    ``(message_id, chunk_ix)`` so a message longer than the model's token cap is
    several chunks rather than a truncation; carries ``model`` and ``dim`` so a
    mismatched row is detectable rather than compared byte-wise; and carries
    ``content_sha256`` of the message text it embedded so a stale vector is a
    fact (hash mismatch) rather than a suspicion.

    Alignment is enforced by two triggers on ``messages`` that reference ONLY
    this plain table (never a ``vec0`` virtual table, so every ordinary
    connection keeps working): a content or id change deletes the message's
    vectors, and a delete removes them whether or not ``foreign_keys`` is on.
    The derived ``sqlite-vec`` index lives in a sidecar database and is
    reconciled from this table; nothing here depends on the extension.

    The migration REFUSES to run when either old table holds rows: nothing in
    production wrote them, so rows mean someone ran the retired backfill by
    hand, and derived or not, we do not delete data nobody asked us to.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(message_embeddings)")}
    already_aligned = {"chunk_ix", "content_sha256", "dim"} <= columns
    # The session table is checked on every run, aligned message table or not: a
    # replay must never drop a populated legacy table it was never asked about.
    legacy_tables = ("session_embeddings",) + (
        () if already_aligned else ("message_embeddings",)
    )
    for table in legacy_tables:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if exists and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
            raise RuntimeError(
                f"{table} holds rows from the retired embedding layer; migration 48 "
                "will not delete them. Export or drop them deliberately, then rerun."
            )
    conn.execute("DROP TABLE IF EXISTS session_embeddings")
    # A replay (an older version restored under a database that already carries
    # the aligned table, as the rollback tests do) keeps the table and its rows
    # and only re-asserts the index and triggers.
    if not already_aligned:
        conn.execute("DROP TABLE IF EXISTS message_embeddings")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS message_embeddings (
            message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE ON UPDATE CASCADE,
            chunk_ix INTEGER NOT NULL CHECK (chunk_ix >= 0),
            model TEXT NOT NULL,
            dim INTEGER NOT NULL CHECK (dim > 0),
            content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
            truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
            embedding BLOB NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            PRIMARY KEY (message_id, chunk_ix)
        )
    """)
    # No secondary index on (model, dim): measured on a 1 GB clone, its presence
    # made the planner probe it (model=?) inside the correlated NOT EXISTS of the
    # backlog query instead of the primary key on message_id -- 289 s against
    # 0.19 s for the same count. Every lookup this table serves is by message_id,
    # which the primary key already covers; the mismatch count is an inequality
    # scan an index cannot help. Dropped here as well for databases that ran the
    # first form of this migration before it shipped anywhere.
    conn.execute("DROP INDEX IF EXISTS idx_message_embeddings_model")
    conn.execute("DROP TRIGGER IF EXISTS message_embeddings_content_changed")
    conn.execute("DROP TRIGGER IF EXISTS message_embeddings_message_deleted")
    # Content rewritten in place (export upsert, scrub, dedup repair) or an id
    # re-keyed: the vectors describe text that no longer exists, so they go.
    # Both ids are named on purpose: with foreign_keys=ON the FK's ON UPDATE
    # CASCADE has already moved the rows to new.id by the time this AFTER
    # trigger runs, so deleting by old.id alone would leave the old text's
    # vectors alive under the new identity (Stage 3 council, astra finding 1).
    conn.execute("""
        CREATE TRIGGER message_embeddings_content_changed
        AFTER UPDATE OF content, id ON messages
        WHEN old.content IS NOT new.content OR old.id IS NOT new.id
        BEGIN
            DELETE FROM message_embeddings WHERE message_id IN (old.id, new.id);
        END
    """)
    # The FK cascade covers connections with foreign_keys=ON; this covers the rest.
    conn.execute("""
        CREATE TRIGGER message_embeddings_message_deleted
        AFTER DELETE ON messages
        BEGIN
            DELETE FROM message_embeddings WHERE message_id = old.id;
        END
    """)


@migration(49, "Replica content generation can only advance")
def migrate_v49(conn: sqlite3.Connection) -> None:
    """Refuse every write that could make the content generation repeat a value.

    Migration 46 created ``context_replica_content_state`` with nothing but a
    ``CHECK(revision>=0)``: the triggers it installed only ever add one, but a
    plain ``UPDATE``, a ``DELETE`` or an ``INSERT OR REPLACE`` could set the
    counter back. The release fast path (docs/issues/0014) reads "the
    generation is the one the export saw" as "no body row has changed since",
    and that inference needs a value never to come back.

    Three guards, because each closes a different statement:

    * update: the new value must be strictly greater. A jump forward is fine
      (it only makes the fast path fall back); equal or lower is refused.
    * delete: the row cannot be removed.
    * insert: ``INSERT OR REPLACE`` removes the conflicting row without firing
      a DELETE trigger unless ``recursive_triggers`` is on, so the delete guard
      alone would not see it. Refused whenever a row already exists.

    This stops accidents and plain SQL. It is not tamper-proof: anyone who can
    write the file can also drop a trigger or restore an older copy over it.

    ``DROP TRIGGER IF EXISTS`` first, so a replay over a database that already
    carries the guards (an older ``user_version`` restored under them) re-asserts
    them and does not fail.
    """
    for event in ("update", "delete", "insert"):
        conn.execute(f"DROP TRIGGER IF EXISTS replica_generation_guard_{event}")
    conn.execute("""CREATE TRIGGER replica_generation_guard_update
        BEFORE UPDATE ON context_replica_content_state
        WHEN NOT (new.revision > old.revision)
        BEGIN SELECT RAISE(ABORT,'Replica content generation can only advance'); END""")
    conn.execute("""CREATE TRIGGER replica_generation_guard_delete
        BEFORE DELETE ON context_replica_content_state
        BEGIN SELECT RAISE(ABORT,'Replica content generation cannot be removed'); END""")
    conn.execute("""CREATE TRIGGER replica_generation_guard_insert
        BEFORE INSERT ON context_replica_content_state
        WHEN EXISTS (SELECT 1 FROM context_replica_content_state)
        BEGIN SELECT RAISE(ABORT,'Replica content generation cannot be replaced'); END""")


@migration(
    50,
    "Lean local schema: external-content FTS, selective evidence FTS, retention floor, hub sync state, compaction mode",
)
def migrate_v50(conn: sqlite3.Connection) -> None:
    """Eliminate duplicate message FTS text, stop FTS-indexing raw tool dumps,
    and add local retention / hub sync tracking tables plus 'compact' lifecycle mode.
    """
    # 1. Switch messages_fts to external-content (content='messages')
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_insert")
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_update")
    conn.execute("DROP TRIGGER IF EXISTS messages_fts_delete")
    fts_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages_fts'"
    ).fetchone()
    already_external = bool(
        fts_row
        and fts_row[0]
        and "content='messages'" in fts_row[0].replace('"', "'").lower()
    )
    if not already_external:
        conn.execute("DROP TABLE IF EXISTS messages_fts")
        conn.execute("""
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                content,
                session_id UNINDEXED,
                role UNINDEXED,
                content='messages',
                content_rowid='rowid',
                tokenize='porter unicode61'
            )
        """)
    conn.execute("""
        CREATE TRIGGER messages_fts_insert AFTER INSERT ON messages
        WHEN NEW.content IS NOT NULL
        BEGIN
            INSERT INTO messages_fts(rowid, content, session_id, role)
            VALUES (NEW.rowid, NEW.content, NEW.session_id, NEW.role);
        END
    """)
    conn.execute("""
        CREATE TRIGGER messages_fts_update AFTER UPDATE ON messages
        BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content, session_id, role)
            SELECT 'delete', OLD.rowid, OLD.content, OLD.session_id, OLD.role
            WHERE OLD.content IS NOT NULL;
            INSERT INTO messages_fts(rowid, content, session_id, role)
            SELECT NEW.rowid, NEW.content, NEW.session_id, NEW.role
            WHERE NEW.content IS NOT NULL;
        END
    """)
    conn.execute("""
        CREATE TRIGGER messages_fts_delete AFTER DELETE ON messages
        WHEN OLD.content IS NOT NULL
        BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, content, session_id, role)
            VALUES ('delete', OLD.rowid, OLD.content, OLD.session_id, OLD.role);
        END
    """)
    if not already_external:
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")

    # 2. Selective context_evidence_fts triggers (conversation_message only)
    conn.execute("DROP TRIGGER IF EXISTS context_evidence_fts_insert")
    conn.execute("DROP TRIGGER IF EXISTS context_evidence_fts_delete")
    conn.execute("""
        CREATE TRIGGER context_evidence_fts_insert AFTER INSERT ON context_evidence
        WHEN NEW.origin = 'conversation_message'
        BEGIN
            INSERT INTO context_evidence_fts(rowid, body)
            VALUES (new.rowid, new.body);
        END
    """)
    conn.execute("""
        CREATE TRIGGER context_evidence_fts_delete AFTER DELETE ON context_evidence
        WHEN OLD.origin = 'conversation_message'
        BEGIN
            INSERT INTO context_evidence_fts(context_evidence_fts, rowid, body)
            VALUES ('delete', old.rowid, old.body);
        END
    """)
    # Rebuild context_evidence_fts immediately only for small DBs; large DBs
    # rebuild cleanly during `session-maint slim`.
    ev_count = conn.execute("SELECT COUNT(*) FROM context_evidence").fetchone()[0]
    if 0 < ev_count <= 20_000:
        conn.execute(
            "INSERT INTO context_evidence_fts(context_evidence_fts) VALUES('delete-all')"
        )
        conn.execute(
            "INSERT INTO context_evidence_fts(rowid, body) "
            "SELECT rowid, body FROM context_evidence WHERE origin = 'conversation_message'"
        )

    # 3. Local retention floor and hub sync watermark tables
    conn.execute("""
        CREATE TABLE IF NOT EXISTS local_retention_state (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            retention_days INTEGER,
            pruned_before TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS local_hub_sync_state (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            hub_url TEXT,
            node_id TEXT,
            last_push_at TEXT,
            last_pull_at TEXT,
            updated_at TEXT NOT NULL
        )
    """)

    # 4. Extend context_lifecycle_mode to allow 'compact' for controlled maintenance
    mode_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='context_lifecycle_mode'"
    ).fetchone()
    if mode_sql_row and "'compact'" not in (mode_sql_row[0] or ""):
        current_mode_row = conn.execute(
            "SELECT mode FROM context_lifecycle_mode WHERE id=1"
        ).fetchone()
        current_mode = current_mode_row[0] if current_mode_row else "ordinary"
        conn.execute("DROP TRIGGER IF EXISTS lifecycle_mode_required")
        conn.execute("DROP TABLE context_lifecycle_mode")
        conn.execute("""
            CREATE TABLE context_lifecycle_mode (
                id INTEGER PRIMARY KEY CHECK(id=1),
                mode TEXT NOT NULL CHECK(mode IN ('ordinary','evict','compact'))
            )
        """)
        conn.execute(
            "INSERT INTO context_lifecycle_mode VALUES (1, ?)", (current_mode,)
        )
        conn.execute("""
            CREATE TRIGGER lifecycle_mode_required BEFORE DELETE ON context_lifecycle_mode
            BEGIN SELECT RAISE(ABORT,'Lifecycle mode row is required'); END
        """)

    compact_guard = "(SELECT mode FROM context_lifecycle_mode WHERE id=1) != 'compact'"
    for trig_name in (
        "replica_basis_context_replica_basis_sets_delete",
        "replica_basis_context_replica_row_bases_delete",
        "replica_identity_context_replica_offers",
        "replica_history_context_replica_offers_delete",
        "replica_history_context_replica_objects_delete",
        "context_retention_origins_delete",
        "context_retention_origins_update",
    ):
        trig_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trig_name,),
        ).fetchone()
        if trig_row is None:
            continue
        trig_sql = trig_row[0]
        if "context_lifecycle_mode" in trig_sql:
            continue
        conn.execute(f"DROP TRIGGER {trig_name}")
        before, body = trig_sql.split("BEGIN", 1)
        if "WHEN" in before.upper():
            before += f" AND {compact_guard} "
        else:
            before += f" WHEN {compact_guard} "
        conn.execute(before + "BEGIN" + body)


# The window that exempts three guards while `session-maint slim` and
# `session-maint prune --local` compact the ledgers. Its only possible row
# (id=1, blocker=2) refers to a row (id=2) that the CHECK forbids, and the key
# is deferred: the row can be inserted and deleted inside a transaction, but
# SQLite refuses COMMIT while it exists.
_COMPACTION_WINDOW_TABLE_V51 = """CREATE TABLE IF NOT EXISTS local_compaction_window (
    id INTEGER PRIMARY KEY CHECK(id=1),
    blocker INTEGER NOT NULL DEFAULT 2 CHECK(blocker=2)
        REFERENCES local_compaction_window(id) DEFERRABLE INITIALLY DEFERRED
)"""

_OUTSIDE_COMPACTION_WINDOW = "WHEN NOT EXISTS (SELECT 1 FROM local_compaction_window)"

# The seven guard triggers migration 50 rewrote, as migration 51 installs them.
# Each value is the exact text SQLite stores. The three that carry
# _OUTSIDE_COMPACTION_WINDOW are the ones local_maintenance.py deletes through;
# the other four are the definitions of schemas 42 and 43, unconditional again.
GUARD_TRIGGERS_V51: dict[str, str] = {
    "replica_basis_context_replica_basis_sets_delete": f"""\
CREATE TRIGGER replica_basis_context_replica_basis_sets_delete
    BEFORE DELETE ON context_replica_basis_sets
    {_OUTSIDE_COMPACTION_WINDOW}
    BEGIN SELECT RAISE(ABORT,'Shared reconciliation bases are immutable'); END""",
    "replica_basis_context_replica_row_bases_delete": f"""\
CREATE TRIGGER replica_basis_context_replica_row_bases_delete
    BEFORE DELETE ON context_replica_row_bases
    {_OUTSIDE_COMPACTION_WINDOW}
    BEGIN SELECT RAISE(ABORT,'Shared reconciliation bases are immutable'); END""",
    "replica_identity_context_replica_offers": """\
CREATE TRIGGER replica_identity_context_replica_offers
    BEFORE UPDATE ON context_replica_offers
    WHEN NEW.id IS NOT OLD.id OR NEW.direction IS NOT OLD.direction
      OR NEW.peer IS NOT OLD.peer OR NEW.offer_json IS NOT OLD.offer_json
      OR NEW.created_at IS NOT OLD.created_at OR NEW.scope IS NOT OLD.scope
    BEGIN SELECT RAISE(ABORT,'Replica transfer identity is immutable'); END""",
    "replica_history_context_replica_offers_delete": """\
CREATE TRIGGER replica_history_context_replica_offers_delete
    BEFORE DELETE ON context_replica_offers
    BEGIN SELECT RAISE(ABORT,'Replica transfer history cannot be discarded'); END""",
    "replica_history_context_replica_objects_delete": """\
CREATE TRIGGER replica_history_context_replica_objects_delete
    BEFORE DELETE ON context_replica_objects
    BEGIN SELECT RAISE(ABORT,'Replica history requires explicit managed reconciliation'); END""",
    "context_retention_origins_delete": f"""\
CREATE TRIGGER context_retention_origins_delete
    BEFORE DELETE ON context_retention_origins
    {_OUTSIDE_COMPACTION_WINDOW}
    BEGIN SELECT RAISE(ABORT,'Retention history requires managed reconciliation'); END""",
    "context_retention_origins_update": """\
CREATE TRIGGER context_retention_origins_update
    BEFORE UPDATE ON context_retention_origins
    BEGIN SELECT RAISE(ABORT,'Retention history requires managed reconciliation'); END""",
}


@migration(
    51,
    "Replica and retention guards as explicit triggers; compaction exemption that cannot be committed",
)
def migrate_v51(conn: sqlite3.Connection) -> None:
    """Drop the seven guard triggers migration 50 rewrote and recreate each one
    from an explicit definition (``GUARD_TRIGGERS_V51``).

    Migration 50 rebuilt them by splitting the stored SQL on the text ``BEGIN``
    and appending ``mode != 'compact'``. Three things were wrong with the result:

    * all seven were switched off during a compaction, and four of them guard
      rows no compaction touches;
    * on ``replica_identity_context_replica_offers`` the condition was appended
      with ``AND`` to a chain of ``OR``s, so in compact mode only the scope
      check was switched off;
    * the exemption was keyed on ``context_lifecycle_mode.mode``, a value a
      commit inside the compaction would have persisted, guards off.

    Three guards stay exempt, each for one statement in ``local_maintenance.py``:

    * ``replica_basis_context_replica_row_bases_delete``: ``session-maint slim``
      deletes the row bases of superseded offers (``DELETE FROM
      context_replica_row_bases`` in ``_compact_replication_ledgers``).
    * ``replica_basis_context_replica_basis_sets_delete``: the same function
      then deletes the basis set of each of those offers (``DELETE FROM
      context_replica_basis_sets``).
    * ``context_retention_origins_delete``: ``session-maint prune --local``
      deletes the origins of the rows it removed
      (``_delete_retention_origins_for_keys``), and slim rewrites the table
      without dead and duplicate rows (``DELETE FROM context_retention_origins``
      then an INSERT, so the update guard is never needed).

    The other four are unconditional again, as schemas 42 and 43 defined them:
    ``replica_identity_context_replica_offers``,
    ``replica_history_context_replica_offers_delete``,
    ``replica_history_context_replica_objects_delete`` and
    ``context_retention_origins_update``.

    The exemption is a row in ``local_compaction_window``, not a mode.
    ``local_maintenance.compaction_mode`` inserts the row and deletes it again
    inside the caller's transaction. The row violates a deferred foreign key for
    as long as it exists, so SQLite refuses ``COMMIT`` while the window is open,
    and a failure or a crash rolls the row back with the rest of the
    transaction. The guards cannot be left off in a committed database.

    This stops accidents and plain SQL. It is not tamper-proof: a connection
    with ``PRAGMA foreign_keys`` off can commit the window row
    (``compaction_mode`` refuses to start on one), and anyone who can write the
    file can drop a trigger.

    ``DROP TRIGGER IF EXISTS`` and ``CREATE TABLE IF NOT EXISTS``, so a replay
    over a database that already carries this schema re-asserts it.

    It also finishes the evidence index, which is data and not schema.
    Migration 50 made the index conversation-only, but on a store of more than
    20,000 evidence rows it left the existing entries for tool rows in place
    while its delete trigger stopped unindexing them: a deleted tool row left
    its entry behind, and a later row with the same rowid was returned for the
    old text. When the index holds a different number of documents than there
    are conversation evidence rows, it is emptied and filled from those rows.
    A store that migration 50 or ``session-maint slim`` already rebuilt is in
    line and is left alone.
    """
    conn.execute(_COMPACTION_WINDOW_TABLE_V51)
    for name, definition in GUARD_TRIGGERS_V51.items():
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(definition)
    _make_evidence_index_conversation_only(conn)


def _make_evidence_index_conversation_only(conn: sqlite3.Connection) -> None:
    """Rebuild ``context_evidence_fts`` from conversation rows when it is out of line."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='context_evidence_fts_docsize'"
    ).fetchone():
        return
    indexed = conn.execute(
        "SELECT COUNT(*) FROM context_evidence_fts_docsize"
    ).fetchone()[0]
    wanted = conn.execute(
        "SELECT COUNT(*) FROM context_evidence WHERE origin = 'conversation_message'"
    ).fetchone()[0]
    if indexed == wanted:
        return
    conn.execute(
        "INSERT INTO context_evidence_fts(context_evidence_fts) VALUES('delete-all')"
    )
    conn.execute(
        "INSERT INTO context_evidence_fts(rowid, body) "
        "SELECT rowid, body FROM context_evidence WHERE origin = 'conversation_message'"
    )


def check_migration_status(db_path: Path) -> dict:
    """Check migration status without modifying database.

    Returns dict with current_version, target_version, and pending migrations.
    """
    conn = sqlite3.connect(db_path)
    try:
        current = get_user_version(conn)
        pending = []

        for version in range(current + 1, CURRENT_VERSION + 1):
            if version in MIGRATIONS:
                desc, _ = MIGRATIONS[version]
                pending.append(f"v{version}: {desc}")

        return {
            "current_version": current,
            "target_version": CURRENT_VERSION,
            "pending_migrations": pending,
            "up_to_date": current >= CURRENT_VERSION,
        }
    finally:
        conn.close()
