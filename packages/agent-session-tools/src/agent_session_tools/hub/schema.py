"""PostgreSQL 17 + pgvector schema for the optional StudyLoop hub."""

from __future__ import annotations

from typing import Any

HUB_SCHEMA_VERSION = 1

HUB_DDL_STATEMENTS: tuple[str, ...] = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    """
    CREATE TABLE IF NOT EXISTS hub_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        schema_version INTEGER NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS hub_nodes (
        node_id TEXT PRIMARY KEY,
        hostname TEXT,
        retention_days INTEGER,
        last_push_at TIMESTAMPTZ,
        last_pull_at TIMESTAMPTZ,
        sessions_pushed BIGINT NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        project_path TEXT,
        git_branch TEXT,
        created_at TEXT,
        updated_at TEXT,
        metadata TEXT COMPRESSION lz4,
        content_hash TEXT,
        import_fingerprint TEXT,
        session_type TEXT DEFAULT 'work',
        source_node TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pg_sessions_updated ON sessions (COALESCE(updated_at, created_at) DESC)",
    "CREATE INDEX IF NOT EXISTS idx_pg_sessions_source ON sessions (source)",
    "CREATE INDEX IF NOT EXISTS idx_pg_sessions_project ON sessions (project_path)",
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        parent_id TEXT,
        role TEXT NOT NULL,
        content TEXT COMPRESSION lz4,
        model TEXT,
        timestamp TEXT,
        metadata TEXT COMPRESSION lz4,
        content_hash TEXT,
        seq INTEGER,
        search_vec TSVECTOR GENERATED ALWAYS AS (
            to_tsvector('english', LEFT(COALESCE(content, ''), 500000))
        ) STORED
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pg_messages_session ON messages (session_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_pg_messages_timestamp ON messages (timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_pg_messages_search ON messages USING GIN (search_vec)",
    """
    CREATE TABLE IF NOT EXISTS message_embeddings (
        message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        chunk_ix INTEGER NOT NULL,
        model TEXT NOT NULL,
        dim INTEGER NOT NULL,
        content_sha256 TEXT NOT NULL,
        truncated SMALLINT NOT NULL DEFAULT 0,
        embedding halfvec,
        created_at TEXT NOT NULL,
        PRIMARY KEY (message_id, chunk_ix)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS file_references (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        file_path TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        timestamp TEXT,
        PRIMARY KEY (message_id, file_path, tool_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pg_file_refs_session ON file_references (session_id)",
    """
    CREATE TABLE IF NOT EXISTS session_notes (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        notes TEXT COMPRESSION lz4 NOT NULL,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_tags (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        tag TEXT NOT NULL,
        created_at TEXT,
        PRIMARY KEY (session_id, tag)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_learning_metadata (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        topics TEXT,
        concepts_practiced TEXT,
        skill_gaps TEXT,
        assessment_score DOUBLE PRECISION,
        notes TEXT COMPRESSION lz4,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scrub_log (
        sync_key TEXT PRIMARY KEY,
        session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
        message_id TEXT REFERENCES messages(id) ON DELETE CASCADE,
        entity_type TEXT NOT NULL,
        placeholder TEXT NOT NULL,
        scrubbed_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS concepts (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        domain TEXT NOT NULL,
        description TEXT,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS concept_aliases (
        alias TEXT NOT NULL,
        concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
        updated_at TEXT,
        PRIMARY KEY (alias, concept_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS concept_relations (
        source_concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
        target_concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
        relation_type TEXT NOT NULL,
        confidence DOUBLE PRECISION DEFAULT 0.5,
        evidence_session_id TEXT,
        evidence_message_id TEXT,
        created_by TEXT DEFAULT 'agent',
        created_at TEXT,
        updated_at TEXT,
        PRIMARY KEY (source_concept_id, target_concept_id, relation_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS concept_dependencies (
        id TEXT PRIMARY KEY,
        topic TEXT NOT NULL,
        source_concept TEXT NOT NULL,
        target_concept TEXT NOT NULL,
        relation_type TEXT NOT NULL DEFAULT 'prerequisite',
        evidence TEXT,
        source_type TEXT NOT NULL DEFAULT 'explicit',
        confidence DOUBLE PRECISION NOT NULL DEFAULT 0.5,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (topic, source_concept, target_concept, relation_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS message_concepts (
        message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
        confidence DOUBLE PRECISION DEFAULT 0.5,
        updated_at TEXT,
        PRIMARY KEY (message_id, concept_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS study_progress (
        id TEXT PRIMARY KEY,
        topic TEXT NOT NULL,
        concept TEXT NOT NULL,
        confidence TEXT NOT NULL DEFAULT 'struggling',
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        session_count INTEGER NOT NULL DEFAULT 1,
        notes TEXT COMPRESSION lz4,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        last_teachback_score INTEGER,
        angles_used TEXT,
        mastery_signals TEXT,
        concept_id TEXT REFERENCES concepts(id) ON DELETE SET NULL,
        source_course TEXT,
        source_section TEXT,
        source_publisher TEXT,
        created_by TEXT DEFAULT 'agent',
        source_session_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS study_sessions (
        id TEXT PRIMARY KEY,
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        topic TEXT,
        energy_level TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        duration_minutes INTEGER,
        pomodoro_cycles INTEGER DEFAULT 0,
        notes TEXT COMPRESSION lz4,
        created_at TEXT NOT NULL,
        persona_hash TEXT,
        win_count INTEGER,
        struggle_count INTEGER,
        topic_slug TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS teach_back_scores (
        sync_key TEXT PRIMARY KEY,
        concept TEXT NOT NULL,
        topic TEXT NOT NULL,
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        score_accuracy INTEGER,
        score_own_words INTEGER,
        score_structure INTEGER,
        score_depth INTEGER,
        score_transfer INTEGER,
        review_type TEXT NOT NULL,
        question_angle TEXT,
        notes TEXT COMPRESSION lz4,
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_bridges (
        sync_key TEXT PRIMARY KEY,
        source_concept TEXT NOT NULL,
        source_domain TEXT NOT NULL,
        target_concept TEXT NOT NULL,
        target_domain TEXT NOT NULL,
        structural_mapping TEXT COMPRESSION lz4,
        quality TEXT DEFAULT 'proposed',
        times_used INTEGER DEFAULT 0,
        times_helpful INTEGER DEFAULT 0,
        created_by TEXT DEFAULT 'agent',
        created_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS parked_topics (
        sync_key TEXT PRIMARY KEY,
        study_session_id TEXT REFERENCES study_sessions(id) ON DELETE SET NULL,
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        topic_tag TEXT,
        question TEXT NOT NULL,
        context TEXT COMPRESSION lz4,
        status TEXT NOT NULL DEFAULT 'pending',
        scheduled_for TEXT,
        resolved_at TEXT,
        parked_at TEXT NOT NULL,
        created_by TEXT DEFAULT 'agent',
        source TEXT NOT NULL DEFAULT 'parked',
        tech_area TEXT,
        priority INTEGER,
        park_count INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT,
        notes TEXT COMPRESSION lz4,
        board_column TEXT,
        board_order INTEGER,
        owner_key TEXT NOT NULL DEFAULT 'legacy'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS study_notes (
        sync_key TEXT PRIMARY KEY,
        study_session_id TEXT REFERENCES study_sessions(id) ON DELETE SET NULL,
        session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
        title TEXT NOT NULL,
        body TEXT COMPRESSION lz4 NOT NULL DEFAULT '',
        topic TEXT,
        kind TEXT NOT NULL DEFAULT 'note',
        confidence INTEGER,
        origin TEXT NOT NULL DEFAULT 'body-double',
        status TEXT NOT NULL DEFAULT 'active',
        created_by TEXT NOT NULL DEFAULT 'web',
        created_at TEXT NOT NULL,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS practice_attempts (
        id TEXT PRIMARY KEY,
        practice_path TEXT NOT NULL,
        task_index INTEGER NOT NULL,
        task_prompt TEXT NOT NULL,
        verification_kind TEXT NOT NULL,
        passed INTEGER NOT NULL,
        notes TEXT COMPRESSION lz4,
        command TEXT,
        exit_code INTEGER,
        stdout TEXT COMPRESSION lz4,
        stderr TEXT COMPRESSION lz4,
        duration_seconds DOUBLE PRECISION,
        expected_artifacts TEXT,
        missing_artifacts TEXT,
        workdir TEXT,
        created_at TEXT NOT NULL,
        topic TEXT,
        concept TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS card_reviews (
        sync_key TEXT PRIMARY KEY,
        course TEXT NOT NULL,
        card_type TEXT NOT NULL,
        card_hash TEXT NOT NULL,
        correct INTEGER NOT NULL,
        reviewed_at TEXT NOT NULL,
        ease_factor DOUBLE PRECISION DEFAULT 2.5,
        interval_days INTEGER DEFAULT 1,
        next_review TEXT,
        response_time_ms INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_sessions (
        sync_key TEXT PRIMARY KEY,
        course TEXT NOT NULL,
        mode TEXT NOT NULL,
        total INTEGER NOT NULL,
        correct INTEGER NOT NULL,
        duration_seconds INTEGER,
        started_at TEXT NOT NULL,
        finished_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_projects (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        policy_id TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_session_projects (
        session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
        project_id TEXT NOT NULL REFERENCES context_projects(id) ON DELETE CASCADE,
        assignment_kind TEXT NOT NULL DEFAULT 'explicit'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_board_columns (
        scope TEXT NOT NULL,
        key TEXT NOT NULL,
        name TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY (scope, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_evidence (
        id TEXT PRIMARY KEY,
        source_key TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        harness TEXT NOT NULL,
        native_kind TEXT NOT NULL,
        native_locator TEXT NOT NULL,
        parser_version TEXT NOT NULL,
        machine_id TEXT NOT NULL,
        recorded_at TEXT,
        first_captured_at TEXT NOT NULL,
        body TEXT COMPRESSION lz4 NOT NULL,
        body_sha256 TEXT NOT NULL,
        origin TEXT NOT NULL,
        call_id TEXT,
        target TEXT,
        revision TEXT,
        exit_code INTEGER,
        search_vec TSVECTOR GENERATED ALWAYS AS (
            CASE WHEN origin = 'conversation_message'
                 THEN to_tsvector('english', LEFT(COALESCE(body, ''), 500000))
                 ELSE NULL
            END
        ) STORED
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pg_context_evidence_session ON context_evidence (session_id)",
    "CREATE INDEX IF NOT EXISTS idx_pg_context_evidence_search ON context_evidence USING GIN (search_vec) WHERE search_vec IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS context_native_message_sources (
        message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL REFERENCES context_evidence(id) ON DELETE CASCADE,
        rendered_body_sha256 TEXT NOT NULL,
        PRIMARY KEY (message_id, evidence_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_assertions (
        id TEXT PRIMARY KEY,
        statement TEXT COMPRESSION lz4 NOT NULL,
        proposed_state TEXT NOT NULL,
        proposed_target TEXT,
        generator TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_citations (
        assertion_id TEXT NOT NULL REFERENCES context_assertions(id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL REFERENCES context_evidence(id) ON DELETE CASCADE,
        start_offset INTEGER NOT NULL,
        end_offset INTEGER NOT NULL,
        quote TEXT COMPRESSION lz4 NOT NULL,
        PRIMARY KEY (assertion_id, evidence_id, start_offset, end_offset)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_relations (
        id TEXT PRIMARY KEY,
        from_assertion TEXT NOT NULL REFERENCES context_assertions(id) ON DELETE CASCADE,
        to_assertion TEXT NOT NULL REFERENCES context_assertions(id) ON DELETE CASCADE,
        relation TEXT NOT NULL,
        proposer TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (from_assertion, to_assertion, relation, proposer)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observations (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        payload TEXT COMPRESSION lz4 NOT NULL,
        producer TEXT NOT NULL,
        authority TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL,
        subject_sha256 TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_sources (
        observation_id TEXT NOT NULL REFERENCES context_observations(id) ON DELETE CASCADE,
        evidence_id TEXT NOT NULL REFERENCES context_evidence(id) ON DELETE CASCADE,
        PRIMARY KEY (observation_id, evidence_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_owners (
        observation_id TEXT PRIMARY KEY REFERENCES context_observations(id) ON DELETE CASCADE,
        project_id TEXT REFERENCES context_projects(id) ON DELETE CASCADE,
        fixed_scope TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_session_owners (
        observation_id TEXT PRIMARY KEY REFERENCES context_observations(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_supersedes (
        observation_id TEXT NOT NULL,
        previous_id TEXT NOT NULL,
        PRIMARY KEY (observation_id, previous_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_review_targets (
        observation_id TEXT PRIMARY KEY REFERENCES context_observations(id) ON DELETE CASCADE,
        assertion_id TEXT REFERENCES context_assertions(id) ON DELETE CASCADE,
        relation_id TEXT REFERENCES context_relations(id) ON DELETE CASCADE,
        target_sha256 TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_record_owners (
        id TEXT PRIMARY KEY,
        table_name TEXT NOT NULL,
        row_id TEXT NOT NULL,
        session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
        project_id TEXT REFERENCES context_projects(id) ON DELETE CASCADE,
        scope TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_record_study_links (
        record_id TEXT PRIMARY KEY REFERENCES context_record_owners(id) ON DELETE CASCADE,
        study_session_id TEXT NOT NULL REFERENCES study_sessions(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_record_observations (
        record_id TEXT NOT NULL REFERENCES context_record_owners(id) ON DELETE CASCADE,
        observation_id TEXT NOT NULL REFERENCES context_observations(id) ON DELETE CASCADE,
        PRIMARY KEY (record_id, observation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_tombstones (
        session_id TEXT PRIMARY KEY,
        deletion_id TEXT NOT NULL UNIQUE,
        deleted_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_retirements (
        kind TEXT NOT NULL,
        object_id TEXT NOT NULL,
        retired_at TEXT NOT NULL,
        PRIMARY KEY (kind, object_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_annotation_retirements (
        session_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        PRIMARY KEY (session_id, kind)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_tombstones (
        observation_id TEXT PRIMARY KEY,
        deleted_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS context_observation_retired_subjects (
        subject_sha256 TEXT PRIMARY KEY
    )
    """,
)


def init_hub_schema(pg_conn: Any) -> None:
    """Create extensions, tables, indexes, and schema metadata idempotently."""
    with pg_conn.cursor() as cur:
        for stmt in HUB_DDL_STATEMENTS:
            cur.execute(stmt)
        cur.execute(
            """
            INSERT INTO hub_meta (id, schema_version, updated_at)
            VALUES (1, %s, now())
            ON CONFLICT (id) DO UPDATE SET
                schema_version = EXCLUDED.schema_version,
                updated_at = now()
            """,
            (HUB_SCHEMA_VERSION,),
        )
    pg_conn.commit()
