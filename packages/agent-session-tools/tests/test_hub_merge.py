"""What a hub push or pull may overwrite, and what an incremental push must not miss.

Findings of the cross-model review of ``hub/sync.py``. The always-on tests use
the recording fake of ``test_hub_scope``; the real-server tests need
``STUDYLOOP_TEST_HUB_URL`` as the tests there do.
"""

from __future__ import annotations

import importlib
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from agent_session_tools.context import records
from agent_session_tools.hub import hub_pull, hub_push
from agent_session_tools.hub import sync as hub_sync

_scope = importlib.import_module(
    f"{__package__}.test_hub_scope" if __package__ else "test_hub_scope"
)
PERSONAL, WORK = _scope.PERSONAL, _scope.WORK
HUB_URL = _scope.HUB_URL
OTHER_HUB_URL = "postgresql://studyloop@127.0.0.1:2/studyloop"
real_hub = _scope.real_hub
fleet = _scope.fleet

FAR_FUTURE = "2999-01-01T00:00:00+00:00"
LONG_AGO = "2000-01-01T00:00:00+00:00"


def _spoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = _scope._use_config(tmp_path, monkeypatch, _scope._projects(tmp_path))
    return _scope._three_scope_db(tmp_path, config)


_session_states = _scope._session_states


def _use_fake(monkeypatch: pytest.MonkeyPatch, db: Path, **changed: Any) -> Any:
    """A fake hub that holds every session of ``db``, as last pushed."""
    states = _session_states(db)
    states.update(changed)
    pg = _scope._FakePg({**_scope.HELD, "sessions": set(states)}, states)
    monkeypatch.setattr(hub_sync, "_connect_pg", lambda *args, **kwargs: pg)
    return pg


def _write(db: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = records.connect(db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _pushed_sessions(pg: Any) -> set[str]:
    return {row[0] for row in pg.inserted().get("sessions", [])}


def test_incremental_push_resends_a_session_whose_hub_copy_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A session revised without a newer timestamp is still sent: the hub's copy
    is compared, not only the watermark."""
    db = _spoke(tmp_path, monkeypatch)
    sid = f"{PERSONAL}-s"
    _write(db, "UPDATE sessions SET content_hash = 'first' WHERE id = ?", (sid,))
    _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=True)
    before = _session_states(db)

    _write(db, "UPDATE sessions SET content_hash = 'revised' WHERE id = ?", (sid,))
    # The hub still holds what the first push sent.
    pg = _use_fake(monkeypatch, db, **{sid: before[sid]})
    stats = hub_push(db, HUB_URL, node_id="spoke", full=False)

    assert _pushed_sessions(pg) == {sid}
    assert stats.sessions_pushed == 1
    assert {row[0] for row in pg.inserted()["messages"]} == {f"{PERSONAL}-m"}


def test_incremental_push_leaves_a_newer_hub_copy_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = _spoke(tmp_path, monkeypatch)
    _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=True)
    sid = f"{PERSONAL}-s"

    newer_on_hub = ("another-spoke-hash", None, FAR_FUTURE)
    pg = _use_fake(monkeypatch, db, **{sid: newer_on_hub})
    stats = hub_push(db, HUB_URL, node_id="spoke", full=False)

    assert _pushed_sessions(pg) == set()
    assert stats.sessions_pushed == 0


def test_push_watermark_is_taken_before_the_sessions_are_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A session exported while a push runs is at or after the stored
    watermark, so the next push sees it."""
    db = _spoke(tmp_path, monkeypatch)
    _use_fake(monkeypatch, db)
    selected_at: list[str] = []
    real_select = hub_sync.scoping.select_local

    def select(conn: sqlite3.Connection, hub_scope: Any) -> Any:
        selected_at.append(hub_sync._now())
        return real_select(conn, hub_scope)

    monkeypatch.setattr(hub_sync.scoping, "select_local", select)
    hub_push(db, HUB_URL, node_id="spoke", full=True)

    watermark = _scope._column(db, "SELECT last_push_at FROM local_hub_sync_state")
    assert len(selected_at) == 1
    assert watermark and max(watermark) <= selected_at[0]


def test_unchanged_sessions_are_looked_up_inside_the_scope_predicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = _spoke(tmp_path, monkeypatch)
    _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=True)

    pg = _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=False)

    lookups = [
        (sql, params[0])
        for sql, params in pg.statements
        if re.match(r"\s*SELECT\s+o\.id\b.*\bFROM\s+sessions", sql, re.S) and params
    ]
    assert lookups
    for sql, params in lookups:
        assert "context_session_projects" in sql
        assert [f"{PERSONAL}-proj"] in params


def test_a_watermark_from_another_hub_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The first push to a hub is a full one, whatever was pushed elsewhere."""
    db = _spoke(tmp_path, monkeypatch)
    _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=True)

    pg = _scope._FakePg(_scope.HELD)
    monkeypatch.setattr(hub_sync, "_connect_pg", lambda *args, **kwargs: pg)
    stats = hub_push(db, OTHER_HUB_URL, node_id="spoke", full=False)

    assert _pushed_sessions(pg) == {f"{PERSONAL}-s", f"{PERSONAL}-s2"}
    assert stats.sessions_pushed == 2


def test_a_concept_relation_evidenced_by_an_out_of_scope_session_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Both concepts are personal, but the relation was derived from work."""
    db = _spoke(tmp_path, monkeypatch)
    for relation, session_id, message_id in (
        ("from-work-session", f"{WORK}-s", None),
        ("from-work-message", None, f"{WORK}-m"),
        ("from-personal", f"{PERSONAL}-s", f"{PERSONAL}-m"),
    ):
        _write(
            db,
            "INSERT INTO concept_relations(source_concept_id, target_concept_id, "
            "relation_type, evidence_session_id, evidence_message_id) VALUES (?,?,?,?,?)",
            (f"{PERSONAL}-c1", f"{PERSONAL}-c2", relation, session_id, message_id),
        )
    pg = _use_fake(monkeypatch, db)

    hub_push(db, HUB_URL, node_id="spoke", full=True)

    assert {row[2] for row in pg.inserted()["concept_relations"]} == {
        "related",
        "from-personal",
    }


def test_incremental_push_sends_the_evidence_a_new_citation_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A citation added to an unchanged session must not reach the hub without
    its evidence row: the hub refuses the citation on a foreign key."""
    db = _spoke(tmp_path, monkeypatch)
    _use_fake(monkeypatch, db)
    hub_push(db, HUB_URL, node_id="spoke", full=True)

    conn = records.connect(db)
    try:
        conn.execute(
            "INSERT INTO context_assertions(id, statement, proposed_state, generator, created_at) "
            "VALUES (?, ?, 'completed', 'test', ?)",
            (f"{PERSONAL}-a3", f"{PERSONAL} third", _scope._ts(0)),
        )
        conn.execute(
            "INSERT INTO context_citations VALUES (?,?,?,?,?)",
            (f"{PERSONAL}-a3", f"{PERSONAL}-ev", 0, 3, f"{PERSONAL} quote"),
        )
        conn.commit()
    finally:
        conn.close()

    pg = _use_fake(monkeypatch, db)
    stats = hub_push(db, HUB_URL, node_id="spoke", full=False)

    inserted = pg.inserted()
    assert stats.sessions_pushed == 0
    assert f"{PERSONAL}-a3" in {row[0] for row in inserted["context_citations"]}
    assert {row[0] for row in inserted["context_evidence"]} == {f"{PERSONAL}-ev"}


# Real-server tests.


def _hub(url: str, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    import psycopg

    with psycopg.connect(url) as pg, pg.cursor() as cur:
        cur.execute(sql.encode(), params)
        return cur.fetchall() if cur.description else []


def _local(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@real_hub
def test_real_pull_keeps_a_message_scrubbed_here(fleet: Any):
    """The hub still holds the text from before the scrub; a pull must not
    bring it back."""
    fleet.fill()
    db, _config = fleet.spoke()
    hub_pull(db, fleet.url, node_id="spoke", full=True)
    mid = f"{fleet.per}-m"
    _write(db, "UPDATE messages SET content = '[SCRUBBED]' WHERE id = ?", (mid,))

    hub_pull(db, fleet.url, node_id="spoke", full=True)

    assert _local(db, "SELECT content FROM messages WHERE id = ?", (mid,)) == [
        ("[SCRUBBED]",)
    ]
    assert not _local(
        db,
        "SELECT 1 FROM messages_fts WHERE messages_fts MATCH ?",
        (fleet.word,),
    )


@real_hub
def test_real_pull_keeps_learner_values_that_are_newer_here(fleet: Any):
    fleet.fill()
    db, _config = fleet.spoke()
    hub_pull(db, fleet.url, node_id="spoke", full=True)
    sid = f"{fleet.per}-s"
    conn = records.connect(db)
    try:
        conn.execute(
            "UPDATE session_notes SET notes = 'edited here', updated_at = ? "
            "WHERE session_id = ?",
            (FAR_FUTURE, sid),
        )
        conn.execute(
            "UPDATE session_learning_metadata SET notes = 'edited here', updated_at = ? "
            "WHERE session_id = ?",
            (FAR_FUTURE, sid),
        )
        conn.execute(
            "UPDATE study_progress SET confidence = 'mastered', updated_at = ? "
            "WHERE source_session_id = ?",
            (FAR_FUTURE, sid),
        )
        conn.execute(
            "UPDATE parked_topics SET status = 'resolved', resolved_at = ?, updated_at = ? "
            "WHERE session_id = ?",
            (FAR_FUTURE, FAR_FUTURE, sid),
        )
        conn.execute(
            "UPDATE study_notes SET body = 'edited here', updated_at = ? "
            "WHERE session_id = ?",
            (FAR_FUTURE, sid),
        )
        conn.commit()
    finally:
        conn.close()

    hub_pull(db, fleet.url, node_id="spoke", full=True)

    for sql in (
        "SELECT notes FROM session_notes WHERE session_id = ?",
        "SELECT notes FROM session_learning_metadata WHERE session_id = ?",
        "SELECT body FROM study_notes WHERE session_id = ?",
    ):
        assert _local(db, sql, (sid,)) == [("edited here",)], sql
    assert _local(
        db, "SELECT confidence FROM study_progress WHERE source_session_id = ?", (sid,)
    ) == [("mastered",)]
    assert _local(
        db, "SELECT status FROM parked_topics WHERE session_id = ?", (sid,)
    ) == [("resolved",)]


@real_hub
def test_real_push_does_not_put_an_older_learner_value_back_on_the_hub(fleet: Any):
    """Every push re-sends the learner rows it carries. A spoke with an older
    copy must not replace what the hub holds."""
    fleet.fill()
    sid = f"{fleet.per}-s"
    for table, column in (
        ("session_notes", "session_id"),
        ("session_learning_metadata", "session_id"),
        ("study_progress", "source_session_id"),
        ("parked_topics", "session_id"),
        ("study_notes", "session_id"),
    ):
        _hub(
            fleet.url,
            f"UPDATE {table} SET updated_at = %s WHERE {column} = %s",
            ("2026-06-01T00:00:00+00:00", sid),
        )
    _hub(
        fleet.url,
        "UPDATE parked_topics SET status = 'resolved' WHERE session_id = %s",
        (sid,),
    )
    db, _config = fleet.spoke()
    hub_pull(db, fleet.url, node_id="spoke", full=True)
    conn = records.connect(db)
    try:
        for table, column, assignment in (
            ("session_notes", "session_id", "notes = 'stale'"),
            ("session_learning_metadata", "session_id", "notes = 'stale'"),
            ("study_progress", "source_session_id", "confidence = 'stale'"),
            ("parked_topics", "session_id", "status = 'pending'"),
            ("study_notes", "session_id", "body = 'stale'"),
        ):
            conn.execute(
                f"UPDATE {table} SET {assignment}, updated_at = ? WHERE {column} = ?",
                (LONG_AGO, sid),
            )
        conn.commit()
    finally:
        conn.close()

    pushed = hub_push(db, fleet.url, node_id="spoke", full=True)

    assert pushed.skipped_reason is None
    assert _hub(
        fleet.url, "SELECT notes FROM session_notes WHERE session_id = %s", (sid,)
    ) == [(f"{fleet.per} note",)]
    assert _hub(
        fleet.url,
        "SELECT notes FROM session_learning_metadata WHERE session_id = %s",
        (sid,),
    ) == [(f"{fleet.per} learning",)]
    assert _hub(
        fleet.url,
        "SELECT confidence FROM study_progress WHERE source_session_id = %s",
        (sid,),
    ) != [("stale",)]
    assert _hub(
        fleet.url, "SELECT status FROM parked_topics WHERE session_id = %s", (sid,)
    ) == [("resolved",)]
    assert _hub(
        fleet.url, "SELECT body FROM study_notes WHERE session_id = %s", (sid,)
    ) != [("stale",)]


@real_hub
def test_real_pull_does_not_import_what_the_hub_records_as_retired(fleet: Any):
    """The hub keeps a retired object's row. A spoke that never held it must
    not receive it."""
    fleet.fill()
    stamp = _scope._ts(0)
    _hub(
        fleet.url,
        "INSERT INTO context_retirements (kind, object_id, retired_at) "
        "VALUES ('relation', %s, %s), ('record', %s, %s)",
        (f"{fleet.per}-rel", stamp, f"{fleet.per}-rec", stamp),
    )
    first, _config = fleet.spoke("first")
    hub_pull(first, fleet.url, node_id="first", full=True)
    assert _local(first, "SELECT id FROM context_assertions ORDER BY id") == [
        (f"{fleet.per}-a1",),
        (f"{fleet.per}-a2",),
    ]
    assert _local(first, "SELECT id FROM context_relations") == []
    assert _local(first, "SELECT id FROM context_record_owners") == []

    _hub(
        fleet.url,
        "INSERT INTO context_retirements (kind, object_id, retired_at) "
        "VALUES ('assertion', %s, %s), ('evidence', %s, %s)",
        (f"{fleet.per}-a2", stamp, f"{fleet.per}-ev", stamp),
    )
    second, _config = fleet.spoke("second")
    hub_pull(second, fleet.url, node_id="second", full=True)
    assert _local(second, "SELECT id FROM context_evidence") == []
    assert (
        _local(second, "SELECT evidence_id FROM context_native_message_sources") == []
    )
    assert (f"{fleet.per}-a2",) not in _local(
        second, "SELECT id FROM context_assertions"
    )


@real_hub
def test_real_pull_does_not_match_a_parked_topic_of_a_session_out_of_scope(
    fleet: Any,
):
    """Same question, source and owner key, but the local topic belongs to a
    work session: it is not taken for the hub's personal topic. The table
    allows one pending topic per question and owner, so the hub's is not
    imported either."""
    fleet.fill()
    question = f"{fleet.per} parked by session"
    _hub(
        fleet.url,
        "UPDATE parked_topics SET park_count = 5, notes = 'hub notes' WHERE question = %s",
        (question,),
    )
    db, config = fleet.spoke()
    work_sid = f"{fleet.tag}-local-work"
    conn = records.connect(db)
    try:
        conn.execute(
            "INSERT INTO sessions(id, source, project_path, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (
                work_sid,
                "codex",
                str(fleet.tmp_path / "spoke" / "wrk" / "repo"),
                _scope._ts(1),
                _scope._ts(1),
            ),
        )
        conn.execute(
            "INSERT INTO parked_topics(session_id, question, parked_at) VALUES (?,?,?)",
            (work_sid, question, _scope._ts(1)),
        )
        conn.commit()
        _scope._apply(conn, config)
    finally:
        conn.close()

    hub_pull(db, fleet.url, node_id="spoke", full=True)

    assert _local(
        db,
        "SELECT session_id, park_count, notes FROM parked_topics "
        "WHERE question = ? ORDER BY park_count",
        (question,),
    ) == [(work_sid, 1, None)]
