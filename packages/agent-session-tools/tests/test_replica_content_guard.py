"""Migration 49: the replica content generation can only advance.

``context_replica_content_state.revision`` is bumped by a trigger on every
content-tracked table. The release fast path (docs/issues/0014) reads "the
generation has not moved" as "no body row changed", which is only sound if a
value can never come back. Migration 46 left the row open to a plain
``UPDATE``, ``DELETE`` or ``INSERT OR REPLACE``; migration 49 closes those.
"""

from importlib.resources import files
import sqlite3

import pytest

from agent_session_tools import migrations
from agent_session_tools.migrations import CURRENT_VERSION, MIGRATIONS, migrate

GUARD = "Replica content generation"
GUARDS = {
    "replica_generation_guard_update",
    "replica_generation_guard_delete",
    "replica_generation_guard_insert",
}


def _schema(tmp_path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "sessions.db")
    conn.executescript(files("agent_session_tools").joinpath("schema.sql").read_text())
    return conn


def _fresh(tmp_path) -> sqlite3.Connection:
    conn = _schema(tmp_path)
    migrate(conn)
    return conn


def _revision(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT revision FROM context_replica_content_state WHERE id=1"
    ).fetchone()[0]


def _body_write(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "INSERT INTO sessions(id, source) VALUES (?, 'kiro_cli')", (session_id,)
    )
    conn.commit()


def _guards(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='context_replica_content_state'"
        )
    }


def test_migration_49_is_registered_and_reached():
    assert 49 in MIGRATIONS
    assert CURRENT_VERSION >= 49


def test_fresh_database_carries_exactly_the_three_guards(tmp_path):
    conn = _fresh(tmp_path)
    assert _guards(conn) == GUARDS


def test_a_body_write_still_advances_the_generation_by_one(tmp_path):
    conn = _fresh(tmp_path)
    before = _revision(conn)
    _body_write(conn, "s1")
    assert _revision(conn) == before + 1


REFUSED = [
    pytest.param(
        "UPDATE context_replica_content_state SET revision=revision-1", id="lower"
    ),
    pytest.param("UPDATE context_replica_content_state SET revision=0", id="reset"),
    pytest.param(
        "UPDATE context_replica_content_state SET revision=revision", id="same-value"
    ),
    pytest.param("DELETE FROM context_replica_content_state", id="delete"),
    pytest.param(
        "INSERT OR REPLACE INTO context_replica_content_state VALUES (1,0)",
        id="insert-or-replace",
    ),
    pytest.param(
        "REPLACE INTO context_replica_content_state VALUES (1,0)", id="replace"
    ),
]


@pytest.mark.parametrize("statement", REFUSED)
@pytest.mark.parametrize("recursive_triggers", ["ON", "OFF"])
def test_the_generation_cannot_go_back_or_be_replaced(
    tmp_path, statement, recursive_triggers
):
    conn = _fresh(tmp_path)
    for session_id in ("s1", "s2", "s3"):
        _body_write(conn, session_id)
    before = _revision(conn)
    assert before >= 3
    # REPLACE conflict resolution only fires DELETE triggers when
    # recursive_triggers is ON, so the insert guard has to hold on its own.
    conn.execute(f"PRAGMA recursive_triggers={recursive_triggers}")

    with pytest.raises(sqlite3.IntegrityError, match=GUARD):
        conn.execute(statement)
    conn.rollback()

    assert _revision(conn) == before
    _body_write(conn, "after-refusal")
    assert _revision(conn) == before + 1


def test_a_refused_rollback_does_not_undo_the_body_write_beside_it(tmp_path):
    conn = _fresh(tmp_path)
    captured = _revision(conn)
    conn.execute("INSERT INTO sessions(id, source) VALUES ('s1', 'kiro_cli')")
    with pytest.raises(sqlite3.IntegrityError, match=GUARD):
        conn.execute("UPDATE context_replica_content_state SET revision=?", (captured,))
    conn.commit()
    assert _revision(conn) == captured + 1
    assert conn.execute("SELECT count(*) FROM sessions WHERE id='s1'").fetchone()[0]


def test_the_generation_may_jump_forward(tmp_path):
    conn = _fresh(tmp_path)
    before = _revision(conn)
    conn.execute(
        "UPDATE context_replica_content_state SET revision=?", (before + 1000,)
    )
    conn.commit()
    assert _revision(conn) == before + 1000


def test_upgrade_from_48_keeps_the_generation_and_then_guards_it(tmp_path, monkeypatch):
    conn = _schema(tmp_path)
    with monkeypatch.context() as old:
        old.setattr(migrations, "CURRENT_VERSION", 48)
        migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 48
    assert _guards(conn) == set()
    for session_id in ("s1", "s2"):
        _body_write(conn, session_id)
    # Schema 48 has no guard: this is the write migration 49 exists to refuse.
    conn.execute("UPDATE context_replica_content_state SET revision=revision-1")
    conn.commit()
    carried = _revision(conn)

    # Every migration from 49 to the current one is pending, 49 first.
    assert [entry.split(":")[0] for entry in migrate(conn)] == [
        f"v{version}" for version in range(49, CURRENT_VERSION + 1)
    ]

    assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_VERSION
    assert _revision(conn) == carried
    assert _guards(conn) == GUARDS
    with pytest.raises(sqlite3.IntegrityError, match=GUARD):
        conn.execute("UPDATE context_replica_content_state SET revision=revision-1")


def test_replaying_migration_49_is_harmless(tmp_path, monkeypatch):
    conn = _fresh(tmp_path)
    _body_write(conn, "s1")
    carried = _revision(conn)
    conn.execute("PRAGMA user_version=48")
    conn.commit()

    # Stop at 49: this test replays migration 49 alone, not the later ones.
    monkeypatch.setattr(migrations, "CURRENT_VERSION", 49)
    assert [entry.split(":")[0] for entry in migrate(conn)] == ["v49"]

    assert _revision(conn) == carried
    assert _guards(conn) == GUARDS
