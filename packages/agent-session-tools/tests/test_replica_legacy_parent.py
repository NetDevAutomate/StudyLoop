"""An owned learner row whose parent predates ownership must not refuse the scope.

Learner records written before record ownership existed have no
``context_record_owners`` row. In an entirely unassigned database
(``default_scope: unclassified``, no project assignments) the read path shows
them anyway, and ``records.bind`` lets a new parked topic reference such a
study session. The replication projection, however, selects learner rows only
through their owner rows, so the unowned parent is never part of the
projection; before this fix the owned child was, and the sender's own closure
check refused the whole scope with "Learner study dependency is absent". The
first real push of a 2026 database hit exactly that with three parked topics.

The rule now: a child is carried only when its parent is carried. The parent
needs an explicit owner row; until it is claimed, the child stays local and
everything else in the scope still replicates.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.context.store import ContextStore
from agent_session_tools.replication import snapshot
from agent_session_tools.replication.policy import PeerPolicy


@pytest.fixture
def unassigned_peer_db(migrated_db, tmp_path: Path, monkeypatch):
    """A database shaped like a long-lived install: unclassified, no projects, one peer."""
    conn, path = migrated_db
    conn.row_factory = sqlite3.Row  # Projection.read builds dicts from rows
    conn.execute("PRAGMA foreign_keys=ON")
    config = {
        "memory": {
            "default_scope": "unclassified",
            "projects": {},
            "sync": {
                "node_id": "mac",
                "peers": {"laptop": {"allowed_scopes": ["unclassified"]}},
            },
        }
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(config_path))
    monkeypatch.delenv("SESSION_CONTEXT_SCOPE", raising=False)
    conn.execute(
        "INSERT INTO sessions(id,source,project_path) VALUES ('s1','kiro_cli','/home/learner/repo')"
    )
    conn.commit()
    apply_policy(conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False)
    return conn, path, config


def _legacy_study_session(conn, identity: str) -> None:
    """A study session from before ownership: no owner row, as the migration left them."""
    conn.execute(
        "INSERT INTO study_sessions(id,started_at,notes) VALUES (?,'2026-05-29','legacy')",
        (identity,),
    )
    conn.commit()


def _owned_parked_topic(conn, question: str, study_session_id: str | None) -> int:
    with ContextStore(conn)._atomic(), records.policy_guard(conn):
        cursor = conn.execute(
            "INSERT INTO parked_topics(study_session_id,question) VALUES (?,?)",
            (study_session_id, question),
        )
        assert cursor.lastrowid is not None
        records.bind(
            conn, "parked_topics", cursor.lastrowid, study_session_id=study_session_id
        )
        return cursor.lastrowid


def _owned_study_session(conn, identity: str) -> None:
    with ContextStore(conn)._atomic(), records.policy_guard(conn):
        conn.execute(
            "INSERT INTO study_sessions(id,started_at,notes) VALUES (?,'2026-09-23','owned')",
            (identity,),
        )
        records.bind(conn, "study_sessions", identity)


def _collect(conn, path, config):
    """``(rows, legacy_counts)``: the projection and the unowned rows it left behind.

    ``collect`` creates its selection as temp tables on the connection it is
    given, one projection per connection, as the exporter does; so each call
    here opens its own read connection to the same file.
    """
    conn.commit()
    reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    reader.row_factory = sqlite3.Row
    reader.execute("PRAGMA foreign_keys=ON")
    try:
        policy = PeerPolicy.from_config(config, "laptop").policy
        return snapshot.collect(reader, policy, "unclassified")
    finally:
        reader.close()


def test_child_of_an_unowned_legacy_parent_stays_local_and_the_scope_still_collects(
    unassigned_peer_db,
) -> None:
    conn, path, config = unassigned_peer_db
    _legacy_study_session(conn, "legacy-parent")
    # bind() admits the legacy parent in an unassigned database: this is the
    # real shape of the data, not a contrived one.
    local_only = _owned_parked_topic(conn, "PARKED_UNDER_LEGACY", "legacy-parent")
    _owned_study_session(conn, "owned-parent")
    carried = _owned_parked_topic(conn, "PARKED_UNDER_OWNED", "owned-parent")
    unattached = _owned_parked_topic(conn, "PARKED_UNATTACHED", None)

    # Before the fix: ReplicaError("Learner study dependency is absent").
    rows, legacy_counts = _collect(conn, path, config)

    questions = {row["question"] for row in rows["parked_topics"]}
    assert questions == {"PARKED_UNDER_OWNED", "PARKED_UNATTACHED"}
    assert {row["id"] for row in rows["parked_topics"]} == {carried, unattached}
    assert local_only not in {row["id"] for row in rows["parked_topics"]}
    assert {row["id"] for row in rows["study_sessions"]} == {"owned-parent"}
    # The excluded child's study link goes with it; a dangling link would fail
    # the receiver's closure check instead.
    assert {row["study_session_id"] for row in rows["context_record_study_links"]} == {
        "owned-parent"
    }
    # The row is still the learner's: excluded from the wire, not from the database.
    assert (
        conn.execute(
            "SELECT count(*) FROM parked_topics WHERE id=?", (local_only,)
        ).fetchone()[0]
        == 1
    )
    # The unowned parent is what the projection already reports as legacy, so
    # the operator can see what did not travel.
    assert legacy_counts == {"study_sessions": 1}


def test_claiming_the_legacy_parent_makes_its_child_replicate(
    unassigned_peer_db,
) -> None:
    conn, path, config = unassigned_peer_db
    _legacy_study_session(conn, "legacy-parent")
    child = _owned_parked_topic(conn, "PARKED_UNDER_LEGACY", "legacy-parent")
    before, _ = _collect(conn, path, config)
    assert child not in {row["id"] for row in before["parked_topics"]}

    with ContextStore(conn)._atomic(), records.policy_guard(conn):
        records.bind(conn, "study_sessions", "legacy-parent")

    rows, legacy_counts = _collect(conn, path, config)
    assert {row["id"] for row in rows["parked_topics"]} == {child}
    assert {row["id"] for row in rows["study_sessions"]} == {"legacy-parent"}
    assert legacy_counts == {}
