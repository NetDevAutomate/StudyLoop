"""Migration 51: the seven replica and retention guards as explicit triggers.

Migration 50 rewrote seven guard triggers by splitting their stored SQL on the
text ``BEGIN`` and appending a ``mode != 'compact'`` condition. That switched
all seven off during a compaction (four of them for no reason), switched only
the scope check off on the offer identity guard (``AND`` binds tighter than the
``OR`` chain it was appended to), and keyed the exemption on a value that a
commit inside the compaction would persist.

Migration 51 drops and recreates each of the seven from an explicit definition.
Only the three guards ``local_maintenance.py`` deletes through stay exempt, and
the exemption is keyed on a row in ``local_compaction_window`` that SQLite
refuses to commit.

Migration 50 is already applied to live databases, so its body is pinned here
by hash, and a database built by commit 832abc57 and then migrated to 51 must
have the same schema as one the integrated code builds on its own.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_session_tools import migrations
from agent_session_tools.export_sessions import init_db
from agent_session_tools.local_maintenance import compaction_mode

# The commit that applied migration 50 to the live databases, and main before it.
V50_COMMIT = "832abc57a1eb5d123ca2d3071397bb2f7cde8410"
V49_COMMIT = "1a5eb723bdff54ddf8db472bf88074eb3c6e3b10"
MIGRATE_V50_SHA256 = "0b4db7a0e0ff67e32a564e804ddf4cc58e8118d7206f0f5b9199b34a69a06272"

BASES_IMMUTABLE = "Shared reconciliation bases are immutable"
IDENTITY_IMMUTABLE = "Replica transfer identity is immutable"
HISTORY_KEPT = "Replica transfer history cannot be discarded"
OBJECTS_KEPT = "Replica history requires explicit managed reconciliation"
RETENTION_KEPT = "Retention history requires managed reconciliation"

# trigger name -> (a write it must refuse, the text it refuses with)
GUARDS: dict[str, tuple[str, str]] = {
    "replica_basis_context_replica_basis_sets_delete": (
        "DELETE FROM context_replica_basis_sets",
        BASES_IMMUTABLE,
    ),
    "replica_basis_context_replica_row_bases_delete": (
        "DELETE FROM context_replica_row_bases",
        BASES_IMMUTABLE,
    ),
    "replica_identity_context_replica_offers": (
        "UPDATE context_replica_offers SET scope='work' WHERE id='o-bare'",
        IDENTITY_IMMUTABLE,
    ),
    # 'o-bare' has no basis rows, so only the trigger can refuse its delete
    # (the other offers would also be refused by a foreign key).
    "replica_history_context_replica_offers_delete": (
        "DELETE FROM context_replica_offers WHERE id='o-bare'",
        HISTORY_KEPT,
    ),
    "replica_history_context_replica_objects_delete": (
        "DELETE FROM context_replica_objects",
        OBJECTS_KEPT,
    ),
    "context_retention_origins_delete": (
        "DELETE FROM context_retention_origins",
        RETENTION_KEPT,
    ),
    "context_retention_origins_update": (
        "UPDATE context_retention_origins SET contributor='someone-else'",
        RETENTION_KEPT,
    ),
}

# The guards local_maintenance.py deletes through (slim and prune --local).
EXEMPT = (
    "replica_basis_context_replica_basis_sets_delete",
    "replica_basis_context_replica_row_bases_delete",
    "context_retention_origins_delete",
)
NOT_EXEMPT = tuple(name for name in GUARDS if name not in EXEMPT)

GUARDED_TABLES = (
    "context_replica_basis_sets",
    "context_replica_row_bases",
    "context_replica_offers",
    "context_replica_objects",
    "context_retention_origins",
)


def _seed(conn: sqlite3.Connection) -> None:
    """Two acknowledged offers with basis rows, a bare offer, an object, two origins."""
    stamp = "2026-01-01T00:00:00+00:00"
    local_instance = conn.execute(
        "SELECT instance FROM context_access_state WHERE id=1"
    ).fetchone()[0]
    for peer in ("peer-b", "peer-c"):
        conn.execute(
            "INSERT INTO context_replica_peers VALUES (?, ?, 'node-a', ?, ?)",
            (peer, f"inst-{peer}", local_instance, stamp),
        )
    for offer_id in ("o1", "o2", "o-bare"):
        conn.execute(
            "INSERT INTO context_replica_offers VALUES "
            "(?,'out','peer-b','personal','{}','acknowledged','{}','{}',?)",
            (offer_id, stamp),
        )
    for offer_id in ("o1", "o2"):
        conn.execute(
            "INSERT INTO context_replica_basis_sets(offer_id, direction, row_count) "
            "VALUES (?,'out',1)",
            (offer_id,),
        )
        conn.execute(
            "INSERT INTO context_replica_row_bases VALUES (?,'out','sessions',?,?)",
            (offer_id, "a" * 64, "b" * 64),
        )
    conn.execute(
        "INSERT INTO context_replica_objects VALUES "
        "('peer-b','session','s1','personal','o1')"
    )
    for receipt in ("o1", "o2"):
        conn.execute(
            "INSERT INTO context_retention_origins VALUES "
            "('sessions',?,?,'peer_commit','peer-b',?,?)",
            ("c" * 64, "d" * 64, receipt, stamp),
        )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "sessions.db"
    conn = init_db(str(path))
    try:
        with conn:
            _seed(conn)
    finally:
        conn.close()
    return path


@pytest.fixture
def conn(db: Path) -> Iterator[sqlite3.Connection]:
    connection = _open(db)
    try:
        yield connection
    finally:
        connection.close()


def _open(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _rows(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        table: sorted(conn.execute(f"SELECT * FROM {table}").fetchall())
        for table in GUARDED_TABLES
    }


def _mode(conn: sqlite3.Connection) -> str:
    return conn.execute(
        "SELECT mode FROM context_lifecycle_mode WHERE id=1"
    ).fetchone()[0]


def _window(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM local_compaction_window").fetchone()[0]


def _refused(conn: sqlite3.Connection, name: str) -> None:
    statement, message = GUARDS[name]
    with pytest.raises(sqlite3.IntegrityError, match=message):
        conn.execute(statement)


def _all_guards_refuse(conn: sqlite3.Connection) -> None:
    before = _rows(conn)
    for name in GUARDS:
        _refused(conn, name)
    conn.rollback()
    assert _rows(conn) == before


def _stored_triggers(conn: sqlite3.Connection) -> dict[str, str]:
    marks = ",".join("?" * len(GUARDS))
    return dict(
        conn.execute(
            f"SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ({marks})",
            tuple(GUARDS),
        )
    )


# a. every guard refuses its write in ordinary mode


@pytest.mark.parametrize("name", GUARDS)
def test_guard_refuses_its_write_in_ordinary_mode(conn: sqlite3.Connection, name: str):
    before = _rows(conn)
    assert _mode(conn) == "ordinary"
    _refused(conn, name)
    conn.rollback()
    assert _rows(conn) == before


# b. the four guards compaction never needs stay on inside a compaction


@pytest.mark.parametrize("name", NOT_EXEMPT)
def test_guard_compaction_does_not_need_refuses_inside_compaction(
    conn: sqlite3.Connection, name: str
):
    before = _rows(conn)
    conn.execute("BEGIN IMMEDIATE")
    with compaction_mode(conn):
        _refused(conn, name)
    conn.rollback()
    assert _rows(conn) == before


@pytest.mark.parametrize(
    "assignment",
    [
        "id='o-renamed'",
        "direction='in'",
        "peer='peer-c'",
        """offer_json='{"changed":true}'""",
        "created_at='2000-01-01T00:00:00+00:00'",
        "scope='work'",
    ],
)
def test_every_offer_identity_column_is_immutable_inside_compaction(
    conn: sqlite3.Connection, assignment: str
):
    """Migration 50 appended ``AND mode != 'compact'`` to an ``OR`` chain, which
    switched off only the scope check. No column may change, in any mode."""
    statement = f"UPDATE context_replica_offers SET {assignment} WHERE id='o-bare'"
    with pytest.raises(sqlite3.IntegrityError, match=IDENTITY_IMMUTABLE):
        conn.execute(statement)
    conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    with (
        compaction_mode(conn),
        pytest.raises(sqlite3.IntegrityError, match=IDENTITY_IMMUTABLE),
    ):
        conn.execute(statement)
    conn.rollback()


# c. the three exempt guards allow their delete only inside compaction_mode


@pytest.mark.parametrize("name", EXEMPT)
def test_exempt_guard_allows_its_delete_only_inside_compaction(
    conn: sqlite3.Connection, name: str
):
    statement, _ = GUARDS[name]
    before = _rows(conn)
    conn.execute("BEGIN IMMEDIATE")
    with compaction_mode(conn):
        assert _window(conn) == 1
        assert conn.execute(statement).rowcount == 2
    assert _mode(conn) == "ordinary"
    assert _window(conn) == 0
    conn.rollback()
    assert _rows(conn) == before
    _refused(conn, name)
    conn.rollback()


@pytest.mark.parametrize("name", EXEMPT)
def test_compact_mode_set_by_hand_does_not_lift_an_exempt_guard(
    conn: sqlite3.Connection, name: str
):
    before = _rows(conn)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE context_lifecycle_mode SET mode='compact' WHERE id=1")
    _refused(conn, name)
    conn.rollback()
    assert _rows(conn) == before


def test_compaction_commits_its_deletes_and_leaves_every_guard_on(
    db: Path, conn: sqlite3.Connection
):
    conn.execute("BEGIN IMMEDIATE")
    with compaction_mode(conn):
        conn.execute("DELETE FROM context_replica_row_bases WHERE offer_id='o1'")
        conn.execute("DELETE FROM context_replica_basis_sets WHERE offer_id='o1'")
        conn.execute("DELETE FROM context_retention_origins WHERE receipt_id='o1'")
    conn.commit()
    conn.close()

    reopened = _open(db)
    try:
        assert _mode(reopened) == "ordinary"
        assert _window(reopened) == 0
        rows = _rows(reopened)
        assert [row[1] for row in rows["context_replica_basis_sets"]] == ["o2"]
        assert [row[0] for row in rows["context_replica_row_bases"]] == ["o2"]
        assert [row[5] for row in rows["context_retention_origins"]] == ["o2"]
        _all_guards_refuse(reopened)
    finally:
        reopened.close()


# d. a compaction cannot be committed while its exemption is open


def test_commit_inside_compaction_is_refused_and_rollback_restores_the_guards(
    db: Path, conn: sqlite3.Connection
):
    before = _rows(conn)
    conn.execute("BEGIN IMMEDIATE")
    with (
        pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"),
        compaction_mode(conn),
    ):
        assert conn.execute("DELETE FROM context_replica_row_bases").rowcount == 2
        conn.commit()
    # SQLite keeps the transaction open when a deferred key refuses COMMIT.
    assert conn.in_transaction
    conn.rollback()
    assert _mode(conn) == "ordinary"
    assert _window(conn) == 0
    assert _rows(conn) == before
    _all_guards_refuse(conn)

    other = _open(db)
    try:
        assert _mode(other) == "ordinary"
        assert _window(other) == 0
        assert _rows(other) == before
    finally:
        other.close()


def test_failure_inside_compaction_then_commit_leaves_every_guard_on(
    db: Path, conn: sqlite3.Connection
):
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(ValueError, match="boom"), compaction_mode(conn):
        conn.execute("DELETE FROM context_replica_row_bases WHERE offer_id='o1'")
        raise ValueError("boom")
    # A caller that commits instead of rolling back still ends with the guards on.
    conn.commit()
    conn.close()

    reopened = _open(db)
    try:
        assert _mode(reopened) == "ordinary"
        assert _window(reopened) == 0
        _all_guards_refuse(reopened)
    finally:
        reopened.close()


def test_the_window_row_can_never_be_committed(conn: sqlite3.Connection):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        conn.execute("INSERT INTO local_compaction_window(id) VALUES (2)")
    conn.rollback()
    # blocker=1 would satisfy the foreign key by pointing the row at itself.
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        conn.execute("INSERT INTO local_compaction_window(id, blocker) VALUES (1, 1)")
    conn.rollback()
    conn.execute("INSERT INTO local_compaction_window(id) VALUES (1)")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        conn.commit()
    conn.rollback()
    assert _window(conn) == 0


# e. a compaction that never finishes leaves the guards on


def test_connection_closed_mid_compaction_leaves_every_guard_on(db: Path):
    doomed = _open(db)
    before = _rows(doomed)
    doomed.execute("BEGIN IMMEDIATE")
    manager = compaction_mode(doomed)
    manager.__enter__()
    assert doomed.execute("DELETE FROM context_replica_row_bases").rowcount == 2
    assert doomed.execute("DELETE FROM context_retention_origins").rowcount == 2
    doomed.close()
    # The block never ends normally: on a closed connection there is nothing
    # left for it to restore, and SQLite has already rolled the window back.
    with pytest.raises(sqlite3.ProgrammingError):
        manager.__exit__(None, None, None)

    reopened = _open(db)
    try:
        assert _mode(reopened) == "ordinary"
        assert _window(reopened) == 0
        assert _rows(reopened) == before
        _all_guards_refuse(reopened)
    finally:
        reopened.close()


_KILLED_MID_COMPACTION = """
import os, sqlite3, sys
from agent_session_tools.local_maintenance import compaction_mode

conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA foreign_keys=ON")
conn.execute("BEGIN IMMEDIATE")
with compaction_mode(conn):
    assert conn.execute("DELETE FROM context_replica_row_bases").rowcount == 2
    assert conn.execute("DELETE FROM context_retention_origins").rowcount == 2
    os._exit(17)
"""


def test_process_killed_mid_compaction_leaves_every_guard_on(db: Path):
    probe = _open(db)
    before = _rows(probe)
    probe.close()

    killed = subprocess.run(
        [sys.executable, "-c", _KILLED_MID_COMPACTION, str(db)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert killed.returncode == 17, killed.stderr

    reopened = _open(db)
    try:
        assert _mode(reopened) == "ordinary"
        assert _window(reopened) == 0
        assert _rows(reopened) == before
        _all_guards_refuse(reopened)
    finally:
        reopened.close()


# f. compaction refuses to start where the window could be committed


def test_compaction_requires_foreign_keys_on(db: Path):
    unguarded = sqlite3.connect(db)
    try:
        assert unguarded.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        unguarded.execute("BEGIN IMMEDIATE")
        with (
            pytest.raises(RuntimeError, match="foreign_keys"),
            compaction_mode(unguarded),
        ):
            pytest.fail("compaction started with foreign keys off")
        assert _mode(unguarded) == "ordinary"
        assert _window(unguarded) == 0
        unguarded.rollback()
    finally:
        unguarded.close()


def test_compaction_requires_schema_51(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("PRAGMA user_version = 50")
    with pytest.raises(RuntimeError, match="v51"), compaction_mode(conn):
        pytest.fail("compaction started on schema 50")
    assert _mode(conn) == "ordinary"
    conn.rollback()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 51


# g. the stored triggers are the explicit definitions in code


def test_stored_guard_triggers_equal_the_definitions_in_code(conn: sqlite3.Connection):
    definitions = migrations.GUARD_TRIGGERS_V51
    assert set(definitions) == set(GUARDS)
    stored = _stored_triggers(conn)
    assert stored == definitions
    for name, sql in stored.items():
        assert "context_lifecycle_mode" not in sql, name
    assert {
        name for name, sql in stored.items() if "local_compaction_window" in sql
    } == set(EXEMPT)


def test_replaying_migration_51_is_harmless(conn: sqlite3.Connection):
    before = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    conn.execute("PRAGMA user_version = 50")
    applied = migrations.migrate(conn)
    assert [entry.split(":")[0] for entry in applied] == ["v51"]
    assert (
        conn.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        == before
    )
    _all_guards_refuse(conn)


# h. migration 50 is frozen: it has been applied to live databases


def test_migrate_v50_source_is_unchanged():
    source = inspect.getsource(migrations.migrate_v50)
    assert hashlib.sha256(source.encode()).hexdigest() == MIGRATE_V50_SHA256
    assert migrations.CURRENT_VERSION == 51


# i. a database commit 832abc57 took to 50 reaches the same schema at 51


_BUILD_WITH_EXTRACTED_TREE = """
import sys
from pathlib import Path

import agent_session_tools

source = Path(sys.argv[1]).resolve()
loaded = Path(agent_session_tools.__file__).resolve()
assert source in loaded.parents, f"imported {loaded}, not the extracted tree"

from agent_session_tools.export_sessions import init_db

conn = init_db(sys.argv[2])
conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
print("user_version", conn.execute("PRAGMA user_version").fetchone()[0])
conn.close()
"""


def _extracted_source(commit: str, dest: Path) -> Path:
    """The package source of ``commit``, extracted from this clone's object store."""
    repository = Path(__file__).resolve().parents[3]
    try:
        present = subprocess.run(
            ["git", "-C", str(repository), "cat-file", "-e", f"{commit}^{{commit}}"],
            capture_output=True,
            check=False,
        )
    except OSError:
        pytest.skip(f"commit {commit[:8]} not in this clone")
    if present.returncode != 0:
        pytest.skip(f"commit {commit[:8]} not in this clone")
    archive = subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "archive",
            "--format=tar",
            commit,
            "packages/agent-session-tools/src",
        ],
        capture_output=True,
        check=True,
    )
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(dest, filter="data")
    return dest / "packages" / "agent-session-tools" / "src"


def _init_db_with_tree(source: Path, db_path: Path, home: Path) -> int:
    """Run ``init_db`` from an extracted tree in its own process; return user_version."""
    home.mkdir(exist_ok=True)
    built = subprocess.run(
        [sys.executable, "-c", _BUILD_WITH_EXTRACTED_TREE, str(source), str(db_path)],
        env={**os.environ, "PYTHONPATH": str(source), "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    return int(built.stdout.strip().splitlines()[-1].split()[-1])


def _init_db_with_integrated_code(db_path: Path) -> None:
    conn = init_db(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _schema(db_path: Path) -> tuple[int, list[tuple]]:
    conn = sqlite3.connect(db_path)
    try:
        return (
            conn.execute("PRAGMA user_version").fetchone()[0],
            conn.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall(),
        )
    finally:
        conn.close()


def _guard_sql(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(db_path)
    try:
        return _stored_triggers(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("base", ["fresh", "upgraded"])
def test_database_migrated_to_50_by_832abc57_reaches_the_integrated_schema(
    tmp_path: Path, base: str
):
    """Hard constraint: what migration 50 did to the live databases stays, and 51
    brings them to exactly the schema a database gets from the integrated code.

    ``fresh``: created and taken to 50 by 832abc57, compared with a database the
    integrated code creates. ``upgraded``: created at 49 by main (1a5eb723),
    taken to 50 by 832abc57, compared with a copy of the same version 49 file
    the integrated code takes 49 -> 50 -> 51.
    """
    v50_tree = _extracted_source(V50_COMMIT, tmp_path / "tree-v50")
    home = tmp_path / "home"
    deployed = tmp_path / "deployed.db"
    integrated = tmp_path / "integrated.db"

    if base == "upgraded":
        v49_tree = _extracted_source(V49_COMMIT, tmp_path / "tree-v49")
        assert _init_db_with_tree(v49_tree, deployed, home) == 49
        shutil.copyfile(deployed, integrated)

    assert _init_db_with_tree(v50_tree, deployed, home) == 50
    # The base really carries migration 50's rewrite of all seven triggers.
    deployed_guards = _guard_sql(deployed)
    assert set(deployed_guards) == set(GUARDS)
    assert all("context_lifecycle_mode" in sql for sql in deployed_guards.values())

    _init_db_with_integrated_code(deployed)
    _init_db_with_integrated_code(integrated)

    deployed_version, deployed_schema = _schema(deployed)
    integrated_version, integrated_schema = _schema(integrated)
    assert deployed_version == integrated_version == 51
    assert deployed_schema == integrated_schema
    assert _guard_sql(deployed) == migrations.GUARD_TRIGGERS_V51


def test_explicit_definitions_match_the_triggers_before_migration_50(tmp_path: Path):
    """The explicit definitions say what schemas 42, 43 and 47 said: the four
    guards compaction does not need are the originals, and the three exempt ones
    differ from the originals only by the window condition."""
    v49_tree = _extracted_source(V49_COMMIT, tmp_path / "tree-v49")
    original_db = tmp_path / "v49.db"
    assert _init_db_with_tree(v49_tree, original_db, tmp_path / "home") == 49
    original = {
        name: " ".join(sql.split()) for name, sql in _guard_sql(original_db).items()
    }
    assert set(original) == set(GUARDS)

    exemption = " WHEN NOT EXISTS (SELECT 1 FROM local_compaction_window)"
    for name, sql in migrations.GUARD_TRIGGERS_V51.items():
        normalised = " ".join(sql.split())
        if name in EXEMPT:
            assert exemption in normalised, name
            normalised = normalised.replace(exemption, "")
        assert normalised == original[name], name


def _evidence_matches(conn: sqlite3.Connection, token: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM context_evidence_fts WHERE context_evidence_fts MATCH ?",
        (token,),
    ).fetchone()[0]


def test_large_store_reaches_a_conversation_only_evidence_index(tmp_path: Path):
    """Migration 50 leaves the evidence index alone above 20,000 evidence rows,
    while its delete trigger stops unindexing tool rows. Migration 51 finishes
    the job, so the index is conversation-only on every store and deleting a
    legacy tool row leaves nothing behind."""
    from agent_session_tools.tiering import fts_integrity

    v49_tree = _extracted_source(V49_COMMIT, tmp_path / "tree-v49")
    db_path = tmp_path / "large.db"
    assert _init_db_with_tree(v49_tree, db_path, tmp_path / "home") == 49
    stamp = "2026-01-01T00:00:00+00:00"

    def evidence(n: int, origin: str, body: str) -> tuple:
        return (
            f"ev-{n}",
            f"key-{n}",
            "s1",
            "codex",
            "kind",
            f"/t#{n}",
            "1.0",
            "m1",
            stamp,
            stamp,
            body,
            hashlib.sha256(body.encode()).hexdigest(),
            origin,
            None,
            None,
            None,
            None,
        )

    conn = _open(db_path)
    try:
        conn.execute(
            "INSERT INTO sessions(id, source, created_at) VALUES ('s1','codex',?)",
            (stamp,),
        )
        conn.executemany(
            "INSERT INTO context_evidence VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [evidence(n, "tool_result", f"tooldump{n} output") for n in range(20_000)]
            + [evidence(20_000, "conversation_message", "spokenword question")],
        )
        conn.commit()
        assert _evidence_matches(conn, "tooldump7") == 1
    finally:
        conn.close()

    _init_db_with_integrated_code(db_path)

    conn = _open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 51
        assert fts_integrity(conn).healthy
        assert _evidence_matches(conn, "tooldump7") == 0
        assert _evidence_matches(conn, "spokenword") == 1
        with conn:
            conn.execute("UPDATE context_lifecycle_mode SET mode='evict' WHERE id=1")
            conn.execute("DELETE FROM context_evidence WHERE id='ev-7'")
            conn.execute("UPDATE context_lifecycle_mode SET mode='ordinary' WHERE id=1")
        assert fts_integrity(conn).healthy
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_migration_51_leaves_an_evidence_index_that_is_in_line_alone(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
):
    """A database `session-maint slim` already repaired is not re-indexed."""
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    with conn:
        migrations.migrate_v51(conn)
    conn.set_trace_callback(None)
    assert not any("delete-all" in statement for statement in statements)
