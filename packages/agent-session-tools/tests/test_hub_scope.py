"""The hub carries only sessions of an allowed scope, and rows that reach one.

Always-on tests replace ``hub.sync._connect_pg`` with a recording fake. The
real-server tests at the end need ``STUDYLOOP_TEST_HUB_URL`` (a throwaway
PostgreSQL 17 with pgvector published on loopback); every id they write carries
a random tag, so they neither read nor disturb other rows on that server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.hub import hub_prune, hub_pull, hub_push, hub_search
from agent_session_tools.hub import hub_status
from agent_session_tools.hub import sync as hub_sync
from agent_session_tools.hub.schema import HUB_DDL_STATEMENTS
from agent_session_tools.sync import app as sync_app

PERSONAL, WORK, UNASSIGNED, UNANCHORED = "zzper", "zzwrk", "zzuna", "zznone"
MARKERS = (PERSONAL, WORK, UNASSIGNED, UNANCHORED)
HUB_URL = "postgresql://studyloop@127.0.0.1:1/studyloop"

#: Tables that have no key path to a session: the hub never receives them.
NEVER_CARRIED = {
    "knowledge_bridges",
    "practice_attempts",
    "card_reviews",
    "review_sessions",
}
#: Every other table the hub writes: each must receive the personal rows only.
CARRIED = {
    "sessions",
    "messages",
    "message_embeddings",
    "file_references",
    "session_notes",
    "session_tags",
    "session_learning_metadata",
    "scrub_log",
    "concepts",
    "concept_aliases",
    "concept_relations",
    "concept_dependencies",
    "message_concepts",
    "study_progress",
    "study_sessions",
    "teach_back_scores",
    "parked_topics",
    "study_notes",
    "context_projects",
    "context_session_projects",
    "context_board_columns",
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
    "context_tombstones",
    "context_retirements",
    "context_annotation_retirements",
    "context_observation_tombstones",
    "context_observation_retired_subjects",
}


def _ts(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _hub_tables() -> set[str]:
    return {
        match.group(1)
        for statement in HUB_DDL_STATEMENTS
        if (match := re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", statement))
    }


def _projects(root: Path, tag: str = "") -> dict[str, Any]:
    return {
        f"{PERSONAL}-proj{tag}": {"scope": "personal", "roots": [str(root / "per")]},
        f"{WORK}-proj{tag}": {"scope": "work", "roots": [str(root / "wrk")]},
    }


def _use_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projects: dict[str, Any],
    *,
    allowed: list[str] | None = None,
    name: str = "hub-scope-config.json",
) -> dict[str, Any]:
    """Make ``projects`` (and the hub's allowed scopes) the active configuration."""
    config: dict[str, Any] = {"memory": {"projects": projects}}
    if allowed is not None:
        config["database"] = {"hub_allowed_scopes": allowed}
    path = tmp_path / name
    path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(path))
    return config


def _apply(conn: sqlite3.Connection, config: dict[str, Any]) -> None:
    apply_policy(conn, ScopePolicy.from_config(config), actor="test", dry_run=False)
    conn.commit()


def _seed_session(
    conn: sqlite3.Connection,
    tag: str,
    project_path: str | None,
    *,
    project_id: str | None = None,
    days: int = 2,
    word: str = "needle",
) -> None:
    """One session with a row in every table that reaches a session.

    Every text value carries ``tag``, so a pushed row names the session it
    belongs to. ``project_id`` owns the evidence-backed observation; without it
    that observation is owned by the fixed scope ``unclassified``.
    """
    ts = _ts(days)
    sid, mid, ev, ss = f"{tag}-s", f"{tag}-m", f"{tag}-ev", f"{tag}-ss"
    c1, c2, a1, a2 = f"{tag}-c1", f"{tag}-c2", f"{tag}-a1", f"{tag}-a2"
    body = f"{tag} evidence body"
    conn.execute(
        "INSERT INTO sessions(id, source, project_path, created_at, updated_at) VALUES (?,?,?,?,?)",
        (sid, "codex", project_path, ts, ts),
    )
    conn.execute(
        "INSERT INTO messages(id, session_id, role, content, timestamp, seq) VALUES (?,?,?,?,?,1)",
        (mid, sid, "user", f"{tag} {word} message body", ts),
    )
    conn.execute(
        "INSERT INTO message_embeddings(message_id, chunk_ix, model, dim, content_sha256, embedding) VALUES (?,0,?,2,?,?)",
        (mid, f"{tag}-model", "a" * 64, struct.pack("<2f", 0.5, 0.25)),
    )
    conn.execute(
        "INSERT INTO file_references(session_id, message_id, file_path, tool_name) VALUES (?,?,?,?)",
        (sid, mid, f"/{tag}/file.py", "read"),
    )
    conn.execute(
        "INSERT INTO session_notes(session_id, notes) VALUES (?,?)",
        (sid, f"{tag} note"),
    )
    conn.execute(
        "INSERT INTO session_tags(session_id, tag) VALUES (?,?)", (sid, f"{tag}-tag")
    )
    conn.execute(
        "INSERT INTO session_learning_metadata(session_id, topics, notes) VALUES (?,?,?)",
        (sid, "[]", f"{tag} learning"),
    )
    conn.execute(
        "INSERT INTO scrub_log(session_id, message_id, entity_type, placeholder) VALUES (?,?,?,?)",
        (sid, mid, "email", f"<{tag}>"),
    )
    conn.executemany(
        "INSERT INTO concepts(id, name, domain) VALUES (?,?,'d')",
        [(c1, f"{tag} one"), (c2, f"{tag} two")],
    )
    conn.execute(
        "INSERT INTO concept_aliases(alias, concept_id) VALUES (?,?)",
        (f"{tag}-alias", c1),
    )
    conn.execute(
        "INSERT INTO concept_relations(source_concept_id, target_concept_id, relation_type) VALUES (?,?,'related')",
        (c1, c2),
    )
    conn.execute(
        "INSERT INTO concept_dependencies(id, topic, source_concept, target_concept) VALUES (?,?,?,?)",
        (f"{tag}-dep", "t", f"{tag} one", f"{tag} two"),
    )
    conn.execute(
        "INSERT INTO message_concepts(message_id, concept_id) VALUES (?,?)", (mid, c1)
    )
    conn.execute(
        "INSERT INTO study_progress(id, topic, concept, first_seen, last_seen, concept_id, source_session_id) VALUES (?,?,?,?,?,?,?)",
        (f"{tag}-sp", "t", f"{tag} one", ts, ts, c2, sid),
    )
    conn.execute(
        "INSERT INTO study_sessions(id, session_id, topic, started_at) VALUES (?,?,?,?)",
        (ss, sid, f"{tag} topic", ts),
    )
    conn.execute(
        "INSERT INTO teach_back_scores(concept, topic, session_id, review_type, created_at) VALUES (?,?,?,?,?)",
        (f"{tag} one", "t", sid, "teachback", ts),
    )
    conn.executemany(
        "INSERT INTO parked_topics(session_id, study_session_id, question, parked_at) VALUES (?,?,?,?)",
        [
            (sid, None, f"{tag} parked by session", ts),
            (None, ss, f"{tag} parked by study session", ts),
        ],
    )
    conn.executemany(
        "INSERT INTO study_notes(session_id, study_session_id, title, created_at) VALUES (?,?,?,?)",
        [
            (sid, None, f"{tag} note by session", ts),
            (None, ss, f"{tag} note by study session", ts),
        ],
    )
    conn.execute(
        "INSERT INTO context_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ev,
            f"{tag}-key",
            sid,
            "codex",
            "conversation",
            f"/{tag}#1",
            "1.0",
            "m1",
            ts,
            ts,
            body,
            hashlib.sha256(body.encode()).hexdigest(),
            "conversation_message",
            None,
            None,
            None,
            None,
        ),
    )
    conn.execute(
        "INSERT INTO context_native_message_sources VALUES (?,?,?)",
        (mid, ev, f"{tag}-rendered"),
    )
    conn.executemany(
        "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) VALUES (?,?,'completed','test',?)",
        [(a1, f"{tag} first", ts), (a2, f"{tag} second", ts)],
    )
    conn.executemany(
        "INSERT INTO context_citations VALUES (?,?,?,?,?)",
        [(a1, ev, 0, 5, f"{tag} quote"), (a2, ev, 5, 9, f"{tag} quote")],
    )
    conn.execute(
        "INSERT INTO context_relations VALUES (?,?,?,'supports','test',?)",
        (f"{tag}-rel", a1, a2, ts),
    )
    review = json.dumps({"citations": [{"evidence_id": ev}]})
    conn.executemany(
        "INSERT INTO context_observations VALUES (?,?,?,?,'test','reported',?,?,?)",
        [
            # Owned by the session itself.
            (f"{tag}-obs-s", "note", f"{tag} s", "{}", ts, f"{tag}-b1", f"{tag}-subj"),
            # Reaches the session through its source evidence.
            (f"{tag}-obs-e", "note", f"{tag} e", "{}", ts, f"{tag}-b2", f"{tag}-sub2"),
            # A review of the first assertion, superseding the one above.
            (
                f"{tag}-obs-r",
                "review",
                f"{tag} r",
                review,
                ts,
                f"{tag}-b3",
                f"{tag}-sub3",
            ),
        ],
    )
    conn.execute(
        "INSERT INTO context_observation_session_owners VALUES (?,?)",
        (f"{tag}-obs-s", sid),
    )
    conn.executemany(
        "INSERT INTO context_observation_sources VALUES (?,?)",
        [(f"{tag}-obs-e", ev), (f"{tag}-obs-r", ev)],
    )
    conn.execute(
        "INSERT INTO context_observation_owners VALUES (?,?,?)",
        (f"{tag}-obs-e", project_id, None if project_id else "unclassified"),
    )
    conn.execute(
        "INSERT INTO context_observation_supersedes VALUES (?,?)",
        (f"{tag}-obs-r", f"{tag}-obs-e"),
    )
    conn.execute(
        "INSERT INTO context_review_targets VALUES (?,?,NULL,?)",
        (f"{tag}-obs-r", a1, "0" * 64),
    )
    conn.execute(
        "INSERT INTO context_record_owners VALUES (?,?,?,?,NULL,NULL,?)",
        (f"{tag}-rec", "study_sessions", ss, sid, ts),
    )
    # A parked topic's owner record links to its study session. The topic's
    # row id is a local integer, the record id carries the tag.
    parked = conn.execute(
        "SELECT id FROM parked_topics WHERE question = ?",
        (f"{tag} parked by study session",),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO context_record_owners VALUES (?,?,?,?,NULL,NULL,?)",
        (f"{tag}-rec-pt", "parked_topics", str(parked), sid, ts),
    )
    conn.execute(
        "INSERT INTO context_record_study_links VALUES (?,?)", (f"{tag}-rec-pt", ss)
    )
    conn.execute(
        "INSERT INTO context_record_observations VALUES (?,?)",
        (f"{tag}-rec", f"{tag}-obs-s"),
    )
    conn.execute(
        "INSERT INTO context_observation_retired_subjects VALUES (?)",
        (f"{tag}-subj",),
    )
    # A second, plain session: nothing anchors it (so a hub prune may remove
    # it), and its tags were retired (which deletes the tags themselves).
    conn.execute(
        "INSERT INTO sessions(id, source, project_path, created_at, updated_at) VALUES (?,?,?,?,?)",
        (f"{tag}-s2", "codex", project_path, ts, ts),
    )
    conn.execute(
        "INSERT INTO messages(id, session_id, role, content, timestamp, seq) VALUES (?,?,?,?,?,1)",
        (f"{tag}-m2", f"{tag}-s2", "user", f"{tag} second body", ts),
    )
    conn.execute(
        "INSERT INTO context_annotation_retirements VALUES (?, 'tags')",
        (f"{tag}-s2",),
    )


def _seed_unanchored(conn: sqlite3.Connection, personal_project: str) -> None:
    """Rows with no key path to any session, and rows that straddle two scopes."""
    ts = _ts(2)
    tag = UNANCHORED
    for ddl in (
        "CREATE TABLE IF NOT EXISTS card_reviews (id INTEGER PRIMARY KEY, course TEXT, "
        "card_type TEXT, card_hash TEXT, correct INTEGER, reviewed_at TEXT, "
        "ease_factor REAL, interval_days INTEGER, next_review TEXT, response_time_ms INTEGER)",
        "CREATE TABLE IF NOT EXISTS review_sessions (id INTEGER PRIMARY KEY, course TEXT, "
        "mode TEXT, total INTEGER, correct INTEGER, duration_seconds REAL, "
        "started_at TEXT, finished_at TEXT)",
    ):
        conn.execute(ddl)
    conn.execute(
        "INSERT INTO card_reviews(course, card_type, card_hash, correct, reviewed_at) VALUES (?,?,?,1,?)",
        (f"{tag} course", "flash", "h1", ts),
    )
    conn.execute(
        "INSERT INTO review_sessions(course, mode, total, correct, started_at) VALUES (?,?,1,1,?)",
        (f"{tag} course", "flash", ts),
    )
    conn.execute(
        "INSERT INTO knowledge_bridges(source_concept, source_domain, target_concept, target_domain) VALUES (?,?,?,?)",
        (f"{tag} a", "d", f"{tag} b", "d"),
    )
    conn.execute(
        "INSERT INTO practice_attempts(id, practice_path, task_index, task_prompt, verification_kind, passed) VALUES (?,?,0,?,?,1)",
        (f"{tag}-pa", f"/{tag}", f"{tag} prompt", "manual"),
    )
    conn.execute(
        "INSERT INTO concepts(id, name, domain) VALUES (?,?,'d')",
        (f"{tag}-c", f"{tag} concept"),
    )
    conn.execute(
        "INSERT INTO concept_aliases(alias, concept_id) VALUES (?,?)",
        (f"{tag}-alias", f"{tag}-c"),
    )
    conn.execute(
        "INSERT INTO study_progress(id, topic, concept, first_seen, last_seen) VALUES (?,?,?,?,?)",
        (f"{tag}-sp", "t", f"{tag} concept", ts, ts),
    )
    conn.execute(
        "INSERT INTO study_sessions(id, topic, started_at) VALUES (?,?,?)",
        (f"{tag}-ss", f"{tag} topic", ts),
    )
    conn.execute(
        "INSERT INTO teach_back_scores(concept, topic, review_type, created_at) VALUES (?,?,?,?)",
        (f"{tag} concept", "t", "teachback", ts),
    )
    conn.execute(
        "INSERT INTO parked_topics(question, parked_at) VALUES (?,?)",
        (f"{tag} parked", ts),
    )
    conn.execute(
        "INSERT INTO study_notes(title, created_at) VALUES (?,?)", (f"{tag} note", ts)
    )
    conn.execute(
        "INSERT INTO scrub_log(entity_type, placeholder) VALUES ('email', ?)",
        (f"<{tag}>",),
    )
    conn.execute(
        "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) VALUES (?,?,'completed','test',?)",
        (f"{tag}-a", f"{tag} uncited", ts),
    )
    # Owned by the personal project, but by no session: project-owned rows stay local.
    conn.execute(
        "INSERT INTO context_observations VALUES (?,?,?,?,'test','reported',?,?,?)",
        (f"{tag}-obs", "note", f"{tag} o", "{}", ts, f"{tag}-b", f"{tag}-subj"),
    )
    conn.execute(
        "INSERT INTO context_observation_owners VALUES (?,?,NULL)",
        (f"{tag}-obs", personal_project),
    )
    conn.execute(
        "INSERT INTO context_record_owners VALUES (?,?,?,NULL,?,NULL,?)",
        (f"{tag}-rec", "practice_attempts", f"{tag}-pa", personal_project, ts),
    )
    conn.execute(
        "INSERT INTO context_observation_retired_subjects VALUES (?)",
        (f"{tag}-subj",),
    )
    # A concept relation, an assertion and a relation that straddle personal and work.
    conn.execute(
        "INSERT INTO concept_relations(source_concept_id, target_concept_id, relation_type) VALUES (?,?,'related')",
        (f"{PERSONAL}-c1", f"{WORK}-c1"),
    )
    conn.execute(
        "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) VALUES (?,?,'completed','test',?)",
        (f"{tag}-mixed-a", f"{tag} cites two scopes", ts),
    )
    conn.executemany(
        "INSERT INTO context_citations VALUES (?,?,0,5,?)",
        [
            (f"{tag}-mixed-a", f"{PERSONAL}-ev", f"{tag} quote"),
            (f"{tag}-mixed-a", f"{WORK}-ev", f"{tag} quote"),
        ],
    )
    conn.execute(
        "INSERT INTO context_relations VALUES (?,?,?,'contradicts','test',?)",
        (f"{tag}-mixed-rel", f"{PERSONAL}-a1", f"{WORK}-a1", ts),
    )
    for scope, column in (
        ("personal", PERSONAL),
        ("work", WORK),
        ("unclassified", UNASSIGNED),
    ):
        conn.execute(
            "INSERT INTO context_board_columns VALUES (?,?,?,0)",
            (scope, f"{column}-col", f"{column} column"),
        )
    # Deletion records: one object the hub holds for each scope, see ``HELD``.
    for owner in (PERSONAL, WORK):
        conn.execute(
            "INSERT INTO context_tombstones VALUES (?,?,?)",
            (f"{owner}-gone-s", f"{owner}-deletion", ts),
        )
        conn.execute(
            "INSERT INTO context_retirements VALUES ('evidence',?,?)",
            (f"{owner}-gone-ev", ts),
        )
        conn.execute(
            "INSERT INTO context_observation_tombstones VALUES (?,?)",
            (f"{owner}-gone-obs", ts),
        )


#: What the fake hub says it already holds: the deleted personal objects. It
#: cannot evaluate the scope predicate, so it answers a question about sessions
#: as a hub would for rows inside that predicate.
HELD = {
    "sessions": {f"{PERSONAL}-gone-s"},
    "context_evidence": {f"{PERSONAL}-gone-ev"},
    "context_observations": {f"{PERSONAL}-gone-obs"},
}


class _FakeCursor:
    rowcount = 0

    def __init__(self, pg: _FakePg) -> None:
        self.pg = pg
        self.result: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.pg.statements.append((sql, [tuple(params)] if params else []))
        self.result = []
        held = re.match(r"\s*SELECT\s+(?:\w+\.)?id\s+FROM\s+(\w+)", sql)
        if held and params and isinstance(params[0], list):
            known = self.pg.held.get(held.group(1), set())
            self.result = [(i,) for i in params[0] if i in known]
        # The state of sessions the hub holds: id, hashes and updated_at.
        if re.match(r"\s*SELECT\s+o\.id,\s*o\.content_hash\b", sql) and params:
            known = self.pg.held.get("sessions", set())
            unknown = (None, None, None)
            self.result = [
                (i, *self.pg.states.get(i, unknown)) for i in params[0] if i in known
            ]

    def executemany(self, sql: str, rows: Any) -> None:
        self.pg.statements.append((sql, [tuple(r) for r in rows]))

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.result[0] if self.result else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.result

    def fetchmany(self, size: int = 0) -> list[tuple[Any, ...]]:
        rows, self.result = self.result, []
        return rows


class _FakePg:
    """Records every statement a hub command sends."""

    def __init__(
        self,
        held: dict[str, set[str]] | None = None,
        states: dict[str, tuple[Any, ...]] | None = None,
    ) -> None:
        self.statements: list[tuple[str, list[tuple[Any, ...]]]] = []
        self.held = held or {}
        #: session id -> (content_hash, import_fingerprint, updated_at) on the hub
        self.states = states or {}

    def __enter__(self) -> _FakePg:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        return None

    def inserted(self) -> dict[str, list[tuple[Any, ...]]]:
        """Rows per hub table, registry tables left out."""
        rows: dict[str, list[tuple[Any, ...]]] = {}
        for sql, params in self.statements:
            match = re.match(r"\s*INSERT INTO (\w+)", sql)
            if match and match.group(1) not in {"hub_meta", "hub_nodes"}:
                rows.setdefault(match.group(1), []).extend(params)
        return rows


@pytest.fixture
def fake_pg(monkeypatch: pytest.MonkeyPatch) -> _FakePg:
    pg = _FakePg(HELD)
    monkeypatch.setattr(hub_sync, "_connect_pg", lambda *args, **kwargs: pg)
    return pg


@pytest.fixture
def no_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the hub must not be contacted")

    monkeypatch.setattr(hub_sync, "_connect_pg", refuse)


def _three_scope_db(tmp_path: Path, config: dict[str, Any]) -> Path:
    """A personal, a work and an unassigned session, plus rows no session reaches."""
    root = tmp_path
    db = tmp_path / "spoke.db"
    conn = records.connect(db)
    try:
        _apply(conn, config)
        _seed_session(
            conn, PERSONAL, str(root / "per" / "repo"), project_id=f"{PERSONAL}-proj"
        )
        _seed_session(conn, WORK, str(root / "wrk" / "repo"), project_id=f"{WORK}-proj")
        _seed_session(conn, UNASSIGNED, None)
        _seed_unanchored(conn, f"{PERSONAL}-proj")
        conn.commit()
        _apply(conn, config)
    finally:
        conn.close()
    return db


def _session_states(db: Path) -> dict[str, tuple[Any, ...]]:
    """What a hub holds for each session after this database pushed it."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {
            row[0]: tuple(row[1:])
            for row in conn.execute(
                "SELECT id, content_hash, import_fingerprint, updated_at FROM sessions"
            )
        }
    finally:
        conn.close()


def _column(db: Path, sql: str) -> set[Any]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {row[0] for row in conn.execute(sql)}
    finally:
        conn.close()


def _markers(row: tuple[Any, ...]) -> set[str]:
    text = " ".join(str(value) for value in row)
    return {marker for marker in MARKERS if marker in text}


def test_hub_allowed_scopes_default_and_validation():
    from agent_session_tools.config_loader import (
        DEFAULT_CONFIG,
        get_hub_allowed_scopes,
    )

    assert DEFAULT_CONFIG["database"]["hub_allowed_scopes"] == ["personal"]
    assert get_hub_allowed_scopes({}) == ["personal"]
    assert get_hub_allowed_scopes({"database": {}}) == ["personal"]
    assert get_hub_allowed_scopes(
        {"database": {"hub_allowed_scopes": ["personal", "unclassified"]}}
    ) == ["personal", "unclassified"]
    for bad in ([], "personal", ["personal", "personal"], ["private"], [1], None):
        with pytest.raises(ValueError, match=r"database\.hub_allowed_scopes"):
            get_hub_allowed_scopes({"database": {"hub_allowed_scopes": bad}})


def test_every_hub_table_has_a_scope_rule():
    assert CARRIED | NEVER_CARRIED == _hub_tables() - {"hub_meta", "hub_nodes"}
    assert not CARRIED & NEVER_CARRIED


def test_push_sends_only_rows_of_the_personal_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pg: _FakePg
):
    config = _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    db = _three_scope_db(tmp_path, config)

    stats = hub_push(db, HUB_URL, node_id="spoke", full=True, include_embeddings=True)

    inserted = fake_pg.inserted()
    leaked = {
        table: sorted({marker for row in rows for marker in _markers(row)} - {PERSONAL})
        for table, rows in inserted.items()
    }
    assert {table: found for table, found in leaked.items() if found} == {}
    unmarked = {t: r for t, rows in inserted.items() for r in rows if not _markers(r)}
    assert unmarked == {}
    assert {table for table, rows in inserted.items() if rows} == CARRIED
    assert not NEVER_CARRIED & {table for table, rows in inserted.items() if rows}
    assert stats.sessions_pushed == 2
    assert stats.messages_pushed == 2
    assert stats.skipped_reason is None
    # One row in each of the four never-carried tables, six learner rows with
    # no session, an unreferenced concept, a project-owned observation and a
    # project-owned record.
    assert stats.withheld_unscoped == 13


def test_push_asks_the_hub_about_deleted_sessions_inside_the_scope_predicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pg: _FakePg
):
    config = _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    db = _three_scope_db(tmp_path, config)

    hub_push(db, HUB_URL, node_id="spoke", full=True)

    questions = [
        (sql, params[0])
        for sql, params in fake_pg.statements
        if re.match(r"\s*SELECT\s+o\.id\s+FROM\s+sessions", sql) and params
    ]
    assert questions
    for sql, params in questions:
        assert "context_session_projects" in sql
        assert [f"{PERSONAL}-proj"] in params
        assert not any(f"{WORK}-proj" in str(value) for value in params)
    inserted = fake_pg.inserted()
    assert [row[0] for row in inserted["context_tombstones"]] == [f"{PERSONAL}-gone-s"]
    assert {row[:2] for row in inserted["context_retirements"]} == {
        ("session", f"{PERSONAL}-gone-s"),
        ("evidence", f"{PERSONAL}-gone-ev"),
        ("observation", f"{PERSONAL}-gone-obs"),
    }
    assert [row[0] for row in inserted["context_observation_tombstones"]] == [
        f"{PERSONAL}-gone-obs"
    ]


def test_allowing_unclassified_adds_the_unassigned_session_never_the_work_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pg: _FakePg
):
    config = _use_config(
        tmp_path,
        monkeypatch,
        _projects(tmp_path),
        allowed=["personal", "unclassified"],
    )
    db = _three_scope_db(tmp_path, config)

    stats = hub_push(db, HUB_URL, node_id="spoke", full=True, include_embeddings=True)

    inserted = fake_pg.inserted()
    found = {
        marker for rows in inserted.values() for r in rows for marker in _markers(r)
    }
    assert found == {PERSONAL, UNASSIGNED}
    assert {row[0] for row in inserted["sessions"]} == {
        f"{PERSONAL}-s",
        f"{PERSONAL}-s2",
        f"{UNASSIGNED}-s",
        f"{UNASSIGNED}-s2",
    }
    assert {row[0] for row in inserted["context_board_columns"]} == {
        "personal",
        "unclassified",
    }
    assert stats.sessions_pushed == 4


def test_incremental_push_sends_dependent_rows_only_for_sessions_on_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A session that is in scope but neither changed nor on the hub is not referenced.

    Its study session would otherwise name a session the hub does not hold.
    """
    config = _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    db = _three_scope_db(tmp_path, config)
    first = _FakePg(HELD)
    monkeypatch.setattr(hub_sync, "_connect_pg", lambda *args, **kwargs: first)
    hub_push(db, HUB_URL, node_id="spoke", full=True)

    conn = records.connect(db)
    try:
        old = "zzper-old"
        _seed_session(
            conn,
            old,
            str(tmp_path / "per" / "other"),
            project_id=f"{PERSONAL}-proj",
            days=30,
        )
        conn.commit()
        _apply(conn, config)
    finally:
        conn.close()

    on_hub = {f"{PERSONAL}-s", f"{PERSONAL}-s2", f"{PERSONAL}-gone-s"}
    second = _FakePg({**HELD, "sessions": on_hub}, _session_states(db))
    monkeypatch.setattr(hub_sync, "_connect_pg", lambda *args, **kwargs: second)
    stats = hub_push(db, HUB_URL, node_id="spoke", full=False)

    inserted = second.inserted()
    assert stats.sessions_pushed == 0
    assert stats.sessions_missing_on_hub == 2
    assert {row[0] for row in inserted["study_sessions"]} == {f"{PERSONAL}-ss"}
    assert not any(old in str(row) for rows in inserted.values() for row in rows)


def _expect_nothing_sent(db: Path, reason: str) -> None:
    """Every hub command returns the reason; ``no_hub`` fails the test on a connection."""
    counts = "SELECT (SELECT count(*) FROM sessions), (SELECT count(*) FROM messages)"
    before = _column(db, counts)
    assert reason in (hub_push(db, HUB_URL, full=True).skipped_reason or "")
    assert reason in (hub_pull(db, HUB_URL, full=True).skipped_reason or "")
    hits = hub_search(HUB_URL, "needle", db_path=db)
    assert hits == [] and reason in (hits.skipped_reason or "")
    status = hub_status(HUB_URL, db_path=db)
    assert status.counts == {} and reason in (status.skipped_reason or "")
    for dry_run in (True, False):
        pruned = hub_prune(HUB_URL, days=1, dry_run=dry_run, db_path=db)
        assert pruned.candidates == 0 and pruned.sessions_deleted == 0
        assert reason in (pruned.skipped_reason or "")
    assert _column(db, counts) == before
    assert _column(db, "SELECT count(*) FROM local_hub_sync_state") == {0}


def _expect_cli_prints(db: Path, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_PATH", str(db))
    monkeypatch.setenv("COLUMNS", "400")
    runner = CliRunner()
    for command in (
        ["push", "--db", str(db)],
        ["pull", "--db", str(db)],
        ["sync", "--db", str(db)],
        ["status"],
        ["prune"],
        ["search", "needle"],
    ):
        result = runner.invoke(sync_app, ["hub", *command, "--hub-url", HUB_URL])
        output = " ".join(result.output.split())
        assert reason in output, (command, result.output)
        assert result.exit_code == 1, (command, result.output)


def test_nothing_is_sent_without_a_project_of_an_allowed_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_hub: None
):
    # Both projects are work here, and the hub may carry personal only (the default).
    projects = _projects(tmp_path)
    projects[f"{PERSONAL}-proj"]["scope"] = "work"
    config = _use_config(tmp_path, monkeypatch, projects)
    db = _three_scope_db(tmp_path, config)

    _expect_nothing_sent(db, "database.hub_allowed_scopes")
    _expect_cli_prints(db, "database.hub_allowed_scopes", monkeypatch)


def test_nothing_is_sent_without_any_scope_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_hub: None
):
    # The isolated test configuration defines no project at all.
    db = tmp_path / "plain.db"
    records.connect(db).close()

    stats = hub_push(db, HUB_URL, full=True)

    assert "memory.projects" in (stats.skipped_reason or "")
    assert stats.sessions_pushed == 0


def test_nothing_is_sent_while_a_policy_change_is_not_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_hub: None
):
    config = _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    db = _three_scope_db(tmp_path, config)
    changed = _projects(tmp_path)
    changed[f"{PERSONAL}-proj"]["roots"].append(str(tmp_path / "another-root"))
    _use_config(tmp_path, monkeypatch, changed)

    _expect_nothing_sent(db, "session-context policy apply")
    _expect_cli_prints(db, "session-context policy apply", monkeypatch)


def test_pull_into_a_new_database_waits_for_the_policy_to_be_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_hub: None
):
    _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    db = tmp_path / "fresh.db"

    pulled = hub_pull(db, HUB_URL, full=True)

    assert "session-context policy apply" in (pulled.skipped_reason or "")
    assert _column(db, "SELECT count(*) FROM sessions") == {0}


def test_export_prints_why_the_hub_was_sent_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_hub: None,
):
    from agent_session_tools.export_sessions import _run_export

    db = tmp_path / "sessions.db"
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.get_semantic_config",
        lambda: {"auto_embed_on_export": False},
    )
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.get_obsidian_config",
        lambda: {"export_enabled": False},
    )
    monkeypatch.setattr("agent_session_tools.tiering.maybe_spawn_sync", lambda: False)
    monkeypatch.setattr(
        "agent_session_tools.export_sessions.load_config",
        lambda: {
            "database": {
                "path": str(db),
                "hub_url": HUB_URL,
                "hub_auto_sync": True,
                "max_tool_evidence_bytes": 2048,
            }
        },
    )

    _run_export(db, set(), incremental=True)

    captured = capsys.readouterr().out
    assert "Hub auto-sync skipped" in captured
    assert "memory.projects" in captured


def test_pg_session_predicate_uses_local_project_ids_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from agent_session_tools.hub import scope as hub_scope

    config = _use_config(tmp_path, monkeypatch, _projects(tmp_path))
    resolved = hub_scope.resolve(config)
    assert resolved.reason is None
    assert resolved.project_ids == (f"{PERSONAL}-proj",)
    assert resolved.include_unassigned is False
    sql, params = hub_scope.pg_session_predicate(resolved, "s.id")
    assert params == [[f"{PERSONAL}-proj"]]
    assert sql.count("context_session_projects") == 1
    assert "context_tombstones" in sql and "s.id" in sql

    config = _use_config(
        tmp_path, monkeypatch, _projects(tmp_path), allowed=["unclassified", "personal"]
    )
    both = hub_scope.resolve(config)
    sql, params = hub_scope.pg_session_predicate(both, "x.session_id")
    assert both.include_unassigned is True
    assert params == [[f"{PERSONAL}-proj"]]
    # The second mention is the branch for sessions the hub holds unassigned.
    assert sql.count("context_session_projects") == 2
    assert "x.session_id" in sql and "s.id" not in sql

    config = _use_config(
        tmp_path, monkeypatch, _projects(tmp_path), allowed=["unclassified"]
    )
    only_unassigned = hub_scope.resolve(config)
    sql, params = hub_scope.pg_session_predicate(only_unassigned, "s.id")
    assert only_unassigned.reason is None and only_unassigned.project_ids == ()
    assert params == [] and sql.count("context_session_projects") == 1
    with pytest.raises(ValueError):
        hub_scope.pg_session_predicate(only_unassigned, "s.id; DROP TABLE sessions")


# --- Real PostgreSQL -------------------------------------------------------

real_hub = pytest.mark.skipif(
    not os.environ.get("STUDYLOOP_TEST_HUB_URL"),
    reason="STUDYLOOP_TEST_HUB_URL not set",
)


class _Fleet:
    """Three spokes that fill one hub, and the spoke under test.

    Each filling spoke calls its own project personal (or allows unclassified),
    which is how a hub comes to hold sessions that the spoke under test
    classifies as work, or not at all.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.url = os.environ["STUDYLOOP_TEST_HUB_URL"]
        self.tag = uuid4().hex[:8]
        self.per, self.wrk, self.una = (
            f"{self.tag}-{PERSONAL}",
            f"{self.tag}-{WORK}",
            f"{self.tag}-{UNASSIGNED}",
        )
        self.word = f"needle{self.tag}"
        self.personal_project = f"{PERSONAL}-proj-{self.tag}"
        self.work_project = f"{WORK}-proj-{self.tag}"

    def view(self, name: str, projects: dict[str, Any], allowed=None) -> dict[str, Any]:
        return _use_config(
            self.tmp_path,
            self.monkeypatch,
            projects,
            allowed=allowed,
            name=f"{name}.json",
        )

    def fill(self, *, days: int = 2) -> None:
        from agent_session_tools.hub import hub_init

        hub_init(self.url)
        for name, marker, project, allowed in (
            ("filler-per", self.per, self.personal_project, None),
            ("filler-wrk", self.wrk, self.work_project, None),
            ("filler-una", self.una, None, ["unclassified"]),
        ):
            root = self.tmp_path / name
            projects = (
                {project: {"scope": "personal", "roots": [str(root / "root")]}}
                if project
                else {}
            )
            config = self.view(name, projects, allowed)
            conn = records.connect(self.tmp_path / f"{name}.db")
            try:
                _apply(conn, config)
                _seed_session(
                    conn,
                    marker,
                    str(root / "root" / "repo") if project else None,
                    project_id=project,
                    days=days,
                    word=self.word,
                )
                conn.commit()
                _apply(conn, config)
            finally:
                conn.close()
            pushed = hub_push(
                self.tmp_path / f"{name}.db", self.url, node_id=name, full=True
            )
            assert pushed.skipped_reason is None and pushed.sessions_pushed == 2

    def spoke(self, name: str = "spoke") -> tuple[Path, dict[str, Any]]:
        """The spoke under test: it knows both projects, and work is work."""
        root = self.tmp_path / name
        config = self.view(
            name,
            {
                self.personal_project: {
                    "scope": "personal",
                    "roots": [str(root / "per")],
                },
                self.work_project: {"scope": "work", "roots": [str(root / "wrk")]},
            },
        )
        db = self.tmp_path / f"{name}.db"
        conn = records.connect(db)
        try:
            _apply(conn, config)
        finally:
            conn.close()
        return db, config

    def as_work_owner(self) -> None:
        """Look at the hub as the spoke that pushed the work session."""
        root = self.tmp_path / "filler-wrk"
        self.view(
            "filler-wrk",
            {self.work_project: {"scope": "personal", "roots": [str(root / "root")]}},
        )


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    return _Fleet(tmp_path, monkeypatch)


@real_hub
def test_real_pull_writes_only_the_personal_session_and_its_rows(fleet: _Fleet):
    fleet.fill()
    db, _config = fleet.spoke()

    pulled = hub_pull(db, fleet.url, node_id="spoke", full=True)

    mine = {f"{fleet.per}-s", f"{fleet.per}-s2"}
    assert pulled.skipped_reason is None
    assert pulled.sessions_pulled == 2
    assert _column(db, "SELECT id FROM sessions") == mine
    for table, column in (
        ("messages", "id"),
        ("session_notes", "notes"),
        ("session_tags", "tag"),
        ("file_references", "file_path"),
        ("context_evidence", "id"),
        ("context_native_message_sources", "evidence_id"),
        ("concepts", "id"),
        ("concept_aliases", "alias"),
        ("study_progress", "id"),
        ("study_sessions", "id"),
        ("teach_back_scores", "concept"),
        ("parked_topics", "question"),
        ("study_notes", "title"),
        ("context_assertions", "id"),
        ("context_citations", "assertion_id"),
        ("context_relations", "id"),
        ("context_observations", "id"),
        ("context_observation_session_owners", "observation_id"),
        ("context_observation_sources", "observation_id"),
        ("context_record_owners", "id"),
        ("context_annotation_retirements", "session_id"),
    ):
        values = _column(db, f"SELECT {column} FROM {table}")
        assert values, table
        assert all(fleet.per in str(value) for value in values), (table, values)
    assert _column(db, "SELECT id FROM context_projects") == {
        fleet.personal_project,
        fleet.work_project,
    }
    assert _column(
        db, "SELECT project_id || ':' || assignment_kind FROM context_session_projects"
    ) == {f"{fleet.personal_project}:explicit"}
    assert _column(db, "SELECT table_name FROM context_record_owners") == {
        "study_sessions"
    }
    # A second pull changes nothing.
    again = hub_pull(db, fleet.url, node_id="spoke", full=True)
    assert again.sessions_pulled == 2
    assert _column(db, "SELECT id FROM sessions") == mine


@real_hub
def test_real_pull_leaves_a_session_that_is_work_here_untouched(fleet: _Fleet):
    fleet.fill()
    db, config = fleet.spoke()
    sid = f"{fleet.per}-s"
    conn = records.connect(db)
    try:
        conn.execute(
            "INSERT INTO sessions(id, source, project_path, created_at, updated_at) VALUES (?,?,?,?,?)",
            (
                sid,
                "codex",
                str(fleet.tmp_path / "spoke" / "wrk" / "repo"),
                _ts(1),
                _ts(1),
            ),
        )
        conn.execute(
            "INSERT INTO messages(id, session_id, role, content, seq) VALUES ('local-m', ?, 'user', 'LOCAL WORK BODY', 1)",
            (sid,),
        )
        conn.commit()
        _apply(conn, config)
    finally:
        conn.close()

    pulled = hub_pull(db, fleet.url, node_id="spoke", full=True)

    # The hub's other personal session is new here and arrives; this one does not.
    assert pulled.sessions_pulled == 1
    assert pulled.skipped_local_scope == 1
    assert _column(
        db, "SELECT content FROM messages WHERE session_id = '%s'" % sid
    ) == {"LOCAL WORK BODY"}
    assert _column(
        db, "SELECT session_id || ':' || project_id FROM context_session_projects"
    ) == {f"{sid}:{fleet.work_project}", f"{sid}2:{fleet.personal_project}"}
    for table in ("context_evidence", "study_sessions", "context_assertions"):
        assert _column(db, f"SELECT count(*) FROM {table}") == {0}, table


@real_hub
def test_real_search_and_status_see_only_the_personal_session(fleet: _Fleet):
    fleet.fill()
    db, _config = fleet.spoke()

    hits = hub_search(fleet.url, fleet.word, db_path=db)
    assert {hit["session_id"] for hit in hits} == {f"{fleet.per}-s"}
    assert hits.skipped_reason is None

    status = hub_status(fleet.url, db_path=db)
    assert status.skipped_reason is None
    assert status.counts == {
        "sessions": 2,
        "messages": 2,
        "context_evidence": 1,
        "message_embeddings": 0,
        "concepts": 2,
        "study_progress": 1,
        "study_sessions": 1,
        "parked_topics": 2,
    }
    assert all("live_rows_est" not in table for table in status.top_tables)


@real_hub
def test_real_push_does_not_send_a_tombstone_for_a_session_outside_the_scope(
    fleet: _Fleet,
):
    import psycopg

    fleet.fill()
    db, config = fleet.spoke()
    conn = records.connect(db)
    try:
        for marker in (fleet.per, fleet.wrk):
            conn.execute(
                "INSERT INTO context_tombstones VALUES (?,?,?)",
                (f"{marker}-s", f"{marker}-deletion", _ts(0)),
            )
        conn.commit()
        _apply(conn, config)
    finally:
        conn.close()

    hub_push(db, fleet.url, node_id="spoke", full=True)

    with psycopg.connect(fleet.url) as pg, pg.cursor() as cur:
        cur.execute(
            "SELECT session_id FROM context_tombstones WHERE session_id LIKE %s",
            (f"{fleet.tag}-%",),
        )
        assert {row[0] for row in cur.fetchall()} == {f"{fleet.per}-s"}


@real_hub
def test_real_prune_touches_only_personal_sessions(fleet: _Fleet):
    import psycopg

    fleet.fill(days=420)
    db, _config = fleet.spoke()
    # Each scope holds one session anchored by learner rows and citations, and
    # one plain session: the plain one is what a prune removes.
    dry = hub_prune(fleet.url, days=365, dry_run=True, db_path=db)
    assert dry.candidates == 1 and dry.sessions_deleted == 0
    pruned = hub_prune(fleet.url, days=365, dry_run=False, db_path=db)
    assert pruned.sessions_deleted == 1 and pruned.messages_deleted == 1

    with psycopg.connect(fleet.url) as pg, pg.cursor() as cur:
        cur.execute("SELECT id FROM sessions WHERE id LIKE %s", (f"{fleet.tag}-%",))
        remaining = {row[0] for row in cur.fetchall()}
        cur.execute(
            "SELECT count(*) FROM messages WHERE session_id = %s",
            (f"{fleet.wrk}-s2",),
        )
        work_messages = cur.fetchall()[0][0]
    assert remaining == {
        f"{fleet.per}-s",
        f"{fleet.wrk}-s",
        f"{fleet.wrk}-s2",
        f"{fleet.una}-s",
        f"{fleet.una}-s2",
    }
    assert work_messages == 1
    fleet.as_work_owner()
    assert (
        hub_status(fleet.url, db_path=fleet.tmp_path / "filler-wrk.db").counts[
            "sessions"
        ]
        == 2
    )
