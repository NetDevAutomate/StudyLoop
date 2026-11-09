"""Tests for sync module — unit tests for functions that don't need SSH."""

import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import typer

from agent_session_tools.migrations import migrate
from agent_session_tools.sync import (
    DEFAULT_REMOTE_DB,
    GLOBAL_SYNC_TABLES,
    _dump_delta_sql,
    _get_sync_state,
    _resolve_remote,
    _stream_sql_to_target,
    _timestamp_key,
)

# --- _resolve_remote ---


class TestResolveRemote:
    def test_standard_format(self):
        host, path = _resolve_remote("user@192.168.1.1:/home/user/.config/sessions.db")
        assert host == "user@192.168.1.1"
        assert path == "/home/user/.config/sessions.db"

    def test_hostname_only(self):
        host, path = _resolve_remote("myhost:/tmp/db.sqlite")
        assert host == "myhost"
        assert path == "/tmp/db.sqlite"

    def test_no_colon_and_not_endpoint_raises(self):
        with pytest.raises(typer.BadParameter):
            _resolve_remote("not-an-endpoint-or-remote")

    def test_colon_in_path(self):
        """Colon only splits on first occurrence."""
        host, path = _resolve_remote("user@host:/path/with:colon/db.sqlite")
        assert host == "user@host"
        assert path == "/path/with:colon/db.sqlite"

    def test_user_at_host_defaults_to_the_config_dir_db(self):
        """The DB always lives in ~/.config/studyloop, so the path is optional."""
        host, path = _resolve_remote("ataylor@192.168.125.15")
        assert host == "ataylor@192.168.125.15"
        assert path == DEFAULT_REMOTE_DB == "~/.config/studyloop/sessions.db"

    def test_trailing_colon_also_defaults(self):
        host, path = _resolve_remote("ataylor@192.168.125.15:")
        assert host == "ataylor@192.168.125.15"
        assert path == DEFAULT_REMOTE_DB

    def test_default_is_portable_not_the_local_home(self):
        """A Mac pushing to Linux must not send /Users/<me>/... as the remote path."""
        _, path = _resolve_remote("user@host")
        assert path.startswith("~/")
        assert str(Path.home()) not in path

    def test_full_tier_has_no_default_path(self):
        with pytest.raises(typer.BadParameter, match="full"):
            _resolve_remote("user@host", tier="full")


class TestResolveEndpointFallback:
    """A configured ``hosts:`` entry resolves by name, primary IP first.

    ``ssh -o ConnectTimeout=3 ... true`` is the reachability probe. A host that
    is down does not hang: ssh gives up inside its ConnectTimeout and exits 255,
    so only the exit code says whether the IP answered. The probe used to look
    only for a hung process, which made every failed primary "reachable" and
    left the secondary IP unused.
    """

    ENDPOINT = {
        "xps9510": {
            "username": "ataylor",
            "path": DEFAULT_REMOTE_DB,
            "full_path": "",
            "ip_address": {
                "primary_ip": "192.0.2.15",
                "secondary_ip": "192.0.2.25",
            },
        }
    }

    @pytest.fixture(autouse=True)
    def _endpoint(self, monkeypatch):
        import agent_session_tools.sync as sync_mod

        monkeypatch.setattr(sync_mod, "get_endpoints", lambda _cfg: self.ENDPOINT)
        monkeypatch.setattr(sync_mod, "_ensure_mux_dir", lambda: None)

    @staticmethod
    def _probe(outcomes: dict[str, int | BaseException]):
        """Fake ``subprocess.run``: outcome per probed ``user@ip`` target."""
        calls: list[str] = []

        def run(cmd, **_kwargs):
            target = cmd[-2]
            calls.append(target)
            outcome = outcomes[target]
            if isinstance(outcome, BaseException):
                raise outcome
            return subprocess.CompletedProcess(
                cmd,
                outcome,
                stdout=b"",
                stderr=b"ssh: connect to host port 22: Operation timed out\n",
            )

        return run, calls

    def test_resolves_the_name_to_the_primary_ip_and_the_default_db(self, monkeypatch):
        run, calls = self._probe({"ataylor@192.0.2.15": 0})
        monkeypatch.setattr(subprocess, "run", run)
        host, path = _resolve_remote("xps9510")
        assert (host, path) == ("ataylor@192.0.2.15", "~/.config/studyloop/sessions.db")
        assert calls == ["ataylor@192.0.2.15"]

    def test_a_primary_that_fails_fast_falls_back_to_the_secondary(self, monkeypatch):
        run, calls = self._probe({"ataylor@192.0.2.15": 255, "ataylor@192.0.2.25": 0})
        monkeypatch.setattr(subprocess, "run", run)
        host, _ = _resolve_remote("xps9510")
        assert host == "ataylor@192.0.2.25"
        assert calls == ["ataylor@192.0.2.15", "ataylor@192.0.2.25"]

    def test_a_primary_that_hangs_falls_back_to_the_secondary(self, monkeypatch):
        run, _ = self._probe(
            {
                "ataylor@192.0.2.15": subprocess.TimeoutExpired(cmd="ssh", timeout=5),
                "ataylor@192.0.2.25": 0,
            }
        )
        monkeypatch.setattr(subprocess, "run", run)
        host, _ = _resolve_remote("xps9510")
        assert host == "ataylor@192.0.2.25"

    def test_every_ip_failing_is_an_error_not_a_guess(self, monkeypatch):
        run, _ = self._probe({"ataylor@192.0.2.15": 255, "ataylor@192.0.2.25": 255})
        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(typer.BadParameter, match="all IPs unreachable"):
            _resolve_remote("xps9510")

    def test_an_endpoint_without_a_secondary_ip_probes_once(self, monkeypatch):
        endpoint = {
            "solo": {
                **self.ENDPOINT["xps9510"],
                "ip_address": {"primary_ip": "192.0.2.15", "secondary_ip": ""},
            }
        }
        import agent_session_tools.sync as sync_mod

        monkeypatch.setattr(sync_mod, "get_endpoints", lambda _cfg: endpoint)
        run, calls = self._probe({"ataylor@192.0.2.15": 255})
        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(typer.BadParameter, match="all IPs unreachable"):
            _resolve_remote("solo")
        assert calls == ["ataylor@192.0.2.15"]


class TestTimestampKey:
    def test_normalizes_iso_zulu_and_sqlite_format(self):
        assert _timestamp_key("2024-01-01T12:00:00Z") == _timestamp_key(
            "2024-01-01 12:00:00+00:00"
        )

    def test_normalizes_epoch_millis(self):
        assert _timestamp_key("1717236000000") > _timestamp_key("1717235999000")

    def test_blank_is_smallest(self):
        assert _timestamp_key("") < _timestamp_key("2024-01-01T00:00:00Z")


class TestGetSyncState:
    def test_prefers_semantically_newer_remote_format(self, temp_db):
        conn, db_path = temp_db
        conn.execute(
            "INSERT INTO sessions (id, source, created_at, updated_at) VALUES (?, 'test', ?, ?)",
            ("s1", "2024-01-01T00:00:00Z", "2024-01-01 11:00:00"),
        )
        conn.commit()

        with patch(
            "agent_session_tools.sync._remote_sql",
            return_value="s1|2024-01-01T10:30:00-01:00",
        ):
            new_ids, updated_ids = _get_sync_state(db_path, "host", "/remote.db")

        assert new_ids == set()
        assert updated_ids == set()

    def test_marks_session_updated_when_local_epoch_is_newer(self, temp_db):
        conn, db_path = temp_db
        conn.execute(
            "INSERT INTO sessions (id, source, created_at, updated_at) VALUES (?, 'test', ?, ?)",
            ("s2", "2024-01-01T00:00:00Z", "1717236001000"),
        )
        conn.commit()

        with patch(
            "agent_session_tools.sync._remote_sql",
            return_value="s2|2024-06-01T09:59:59Z",
        ):
            new_ids, updated_ids = _get_sync_state(db_path, "host", "/remote.db")

        assert new_ids == set()
        assert updated_ids == {"s2"}


# --- _dump_delta_sql ---


class TestDumpDeltaSql:
    def test_dumps_specified_sessions(self, populated_db):
        _, db_path = populated_db
        sql = _dump_delta_sql(db_path, {"test-session-001"})
        assert "INSERT INTO" in sql and "ON CONFLICT" in sql
        assert "test-session-001" in sql
        assert "test-msg-001" in sql

    def test_empty_set_returns_empty(self, populated_db):
        _, db_path = populated_db
        sql = _dump_delta_sql(db_path, set())
        assert sql == ""

    def test_only_specified_sessions(self, temp_db):
        conn, db_path = temp_db
        for sid in ["keep", "skip-1", "skip-2"]:
            conn.execute(
                "INSERT INTO sessions (id, source, created_at) VALUES (?, 'test', '2024-01-01')",
                (sid,),
            )
            conn.execute(
                "INSERT INTO messages (id, session_id, role, content, timestamp) "
                "VALUES (?, ?, 'user', 'hello', '2024-01-01')",
                (f"msg-{sid}", sid),
            )
        conn.commit()

        sql = _dump_delta_sql(db_path, {"keep"})
        assert "keep" in sql
        assert "skip-1" not in sql
        assert "skip-2" not in sql

    def test_no_plain_insert_into(self, populated_db):
        """All INSERT statements must be INSERT OR REPLACE."""
        _, db_path = populated_db
        sql = _dump_delta_sql(db_path, {"test-session-001"})
        for line in sql.splitlines():
            if line.startswith("INSERT"):
                assert line.startswith("INSERT INTO") and "ON CONFLICT" in line, (
                    f"Unprotected insert: {line}"
                )

    def test_includes_durable_metadata_tables(self, migrated_db):
        conn, db_path = migrated_db
        conn.execute(
            """
            INSERT INTO sessions (id, source, project_path, git_branch, created_at, updated_at, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "test-session-001",
                "claude_code",
                "/test/project",
                "main",
                "2024-01-01T10:00:00",
                "2024-01-01T12:00:00",
                None,
            ),
        )
        conn.execute(
            """
            INSERT INTO messages (id, session_id, role, content, timestamp, seq)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "test-msg-001",
                "test-session-001",
                "user",
                "hello",
                "2024-01-01T10:00:00",
                1,
            ),
        )
        conn.execute(
            """
            INSERT INTO session_learning_metadata
            (session_id, topics, concepts_practiced, skill_gaps, assessment_score, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("test-session-001", '["python"]', '["decorators"]', "[]", 0.9, "good"),
        )
        conn.execute(
            """
            INSERT INTO file_references
            (session_id, message_id, file_path, tool_name, timestamp)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "test-session-001",
                "test-msg-001",
                "app.py",
                "read_file",
                "2024-01-01T10:00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO study_progress
            (id, topic, concept, confidence, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("prog-1", "python", "decorators", "learning", "2024-01-01", "2024-01-01"),
        )
        conn.execute(
            """
            INSERT INTO study_sessions
            (id, session_id, topic, energy_level, started_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("study-1", "test-session-001", "python", "medium", "2024-01-01T10:00:00"),
        )
        conn.execute(
            """
            INSERT INTO teach_back_scores
            (concept, topic, session_id, review_type)
            VALUES (?, ?, ?, ?)
            """,
            ("decorators", "python", "test-session-001", "teach-back"),
        )
        conn.execute(
            """
            INSERT INTO knowledge_bridges
            (source_concept, source_domain, target_concept, target_domain)
            VALUES (?, ?, ?, ?)
            """,
            ("decorator", "python", "wrapper", "general"),
        )
        conn.execute(
            """
            INSERT INTO parked_topics
            (study_session_id, session_id, question, source)
            VALUES (?, ?, ?, ?)
            """,
            ("study-1", "test-session-001", "What is a closure?", "parked"),
        )
        conn.execute(
            """
            INSERT INTO scrub_log
            (session_id, message_id, entity_type, placeholder)
            VALUES (?, ?, ?, ?)
            """,
            ("test-session-001", "test-msg-001", "email", "[EMAIL_1]"),
        )
        # The four concept-graph tables: two concepts, an alias on one, one
        # relation between them, and a link from the seeded message.
        conn.executemany(
            """
            INSERT INTO concepts (id, name, domain, description)
            VALUES (?, ?, ?, ?)
            """,
            [
                ("concept-1", "decorator", "python", "a callable wrapping a callable"),
                ("concept-2", "closure", "python", "a function capturing its scope"),
            ],
        )
        conn.execute(
            "INSERT INTO concept_aliases (alias, concept_id) VALUES (?, ?)",
            ("wrapper", "concept-1"),
        )
        conn.execute(
            """
            INSERT INTO concept_relations
            (source_concept_id, target_concept_id, relation_type, evidence_session_id)
            VALUES (?, ?, ?, ?)
            """,
            ("concept-1", "concept-2", "requires", "test-session-001"),
        )
        conn.execute(
            "INSERT INTO message_concepts (message_id, concept_id, confidence) VALUES (?, ?, ?)",
            ("test-msg-001", "concept-1", 0.8),
        )
        conn.commit()

        sql = _dump_delta_sql(db_path, {"test-session-001"})

        # Session-scoped tables: the caller has already restricted the row
        # set to this session, so a blind INSERT OR REPLACE is correct.
        for table in ("session_learning_metadata", "file_references"):
            assert f"INSERT INTO {table}" in sql and "ON CONFLICT DO NOTHING" in sql

        # GLOBAL_SYNC_TABLES: R-19's recency gate replaces the blind
        # INSERT OR REPLACE with a conditional upsert (see test_sync_r19.py).
        # Every table the spec names, not a sample: the loop reads the
        # constant so adding a table there without seeding it here fails.
        assert len(GLOBAL_SYNC_TABLES) == 10
        for table in GLOBAL_SYNC_TABLES:
            assert f"INSERT INTO {table}" in sql
            assert f"INSERT OR REPLACE INTO {table}" not in sql
            assert "ON CONFLICT" in sql
            # R-19f: compared through datetime(), not as a bare string
            # (see test_sync_r19.py for the mismatched-format regression test).
            assert 'datetime(excluded."updated_at") >' in sql


# --- _stream_sql_to_target (local path only) ---


class TestStreamSqlToTarget:
    def test_imports_into_local_db(self, temp_db):
        _, db_path = temp_db
        sql = (
            "INSERT OR IGNORE INTO sessions (id, source, created_at) "
            "VALUES ('streamed-1', 'test', '2024-01-01');\n"
            "INSERT OR IGNORE INTO messages (id, session_id, role, content, timestamp) "
            "VALUES ('msg-s1', 'streamed-1', 'user', 'hello', '2024-01-01');\n"
        )
        assert _stream_sql_to_target(sql, db_path) is True

        conn = sqlite3.connect(db_path)
        count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        conn.close()
        assert count == 1

    def test_empty_sql_is_noop(self, temp_db):
        _, db_path = temp_db
        assert _stream_sql_to_target("", db_path) is True
        assert _stream_sql_to_target("   ", db_path) is True

    def test_duplicate_insert_ignored(self, populated_db):
        """INSERT OR IGNORE should not fail on existing rows."""
        _, db_path = populated_db
        sql = (
            "INSERT OR IGNORE INTO sessions (id, source, created_at) "
            "VALUES ('test-session-001', 'claude_code', '2024-01-01');\n"
        )
        assert _stream_sql_to_target(sql, db_path) is True


# --- Round-trip: dump from one DB, import into another ---


class TestRoundTrip:
    def test_dump_and_import(self, populated_db, temp_db):
        """Dump from source DB, import into empty target DB."""
        _, source_path = populated_db
        _, target_path = temp_db

        sql = _dump_delta_sql(source_path, {"test-session-001"})
        assert _stream_sql_to_target(sql, target_path) is True

        conn = sqlite3.connect(target_path)
        sessions = conn.execute("SELECT id FROM sessions").fetchall()
        messages = conn.execute("SELECT id FROM messages").fetchall()
        conn.close()

        assert len(sessions) == 1
        assert sessions[0][0] == "test-session-001"
        assert len(messages) == 1
        assert messages[0][0] == "test-msg-001"

    def test_delta_round_trip(self, temp_db):
        """Only specified sessions transfer; existing data gets replaced."""
        conn_source, source_path = temp_db

        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            target_path = Path(f.name)

        target_conn = sqlite3.connect(target_path)
        schema_path = (
            Path(__file__).parent.parent / "src" / "agent_session_tools" / "schema.sql"
        )
        target_conn.executescript(schema_path.read_text())

        # Source has sessions A, B, C
        for sid in ["A", "B", "C"]:
            conn_source.execute(
                "INSERT INTO sessions (id, source, created_at, updated_at) "
                "VALUES (?, 'test', '2024-01-01', '2024-01-02')",
                (sid,),
            )
            conn_source.execute(
                "INSERT INTO messages (id, session_id, role, content, timestamp) "
                "VALUES (?, ?, 'user', 'msg', '2024-01-01')",
                (f"msg-{sid}", sid),
            )
        conn_source.commit()

        # Target already has session A with older timestamp
        target_conn.execute(
            "INSERT INTO sessions (id, source, created_at, updated_at) "
            "VALUES ('A', 'test', '2024-01-01', '2024-01-01')"
        )
        target_conn.execute(
            "INSERT INTO messages (id, session_id, role, content, timestamp) "
            "VALUES ('msg-A', 'A', 'user', 'old msg', '2024-01-01')"
        )
        target_conn.commit()
        target_conn.close()

        # Dump B and C (new) and import
        sql = _dump_delta_sql(source_path, {"B", "C"})
        assert _stream_sql_to_target(sql, target_path) is True

        target_conn = sqlite3.connect(target_path)
        ids = {r[0] for r in target_conn.execute("SELECT id FROM sessions").fetchall()}
        msg_count = target_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        target_conn.close()
        target_path.unlink()

        assert ids == {"A", "B", "C"}
        assert msg_count == 3

    def test_round_trip_includes_durable_metadata_tables(self, migrated_db):
        conn, source_path = migrated_db
        conn.execute(
            """
            INSERT INTO sessions (id, source, project_path, git_branch, created_at, updated_at, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "test-session-001",
                "claude_code",
                "/test/project",
                "main",
                "2024-01-01T10:00:00",
                "2024-01-01T12:00:00",
                None,
            ),
        )
        conn.execute(
            """
            INSERT INTO messages (id, session_id, role, content, timestamp, seq)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "test-msg-001",
                "test-session-001",
                "user",
                "hello",
                "2024-01-01T10:00:00",
                1,
            ),
        )

        conn.execute(
            """
            INSERT INTO session_learning_metadata
            (session_id, topics, concepts_practiced, skill_gaps, assessment_score)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("test-session-001", '["python"]', '["decorators"]', "[]", 0.8),
        )
        conn.execute(
            """
            INSERT INTO file_references
            (session_id, message_id, file_path, tool_name, timestamp)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                "test-session-001",
                "test-msg-001",
                "study.py",
                "grep",
                "2024-01-01T10:00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO study_progress
            (id, topic, concept, confidence, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("prog-rt", "python", "closures", "learning", "2024-01-01", "2024-01-01"),
        )
        conn.execute(
            """
            INSERT INTO study_sessions
            (id, session_id, topic, energy_level, started_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("study-rt", "test-session-001", "python", "high", "2024-01-01T10:00:00"),
        )
        conn.commit()

        sql = _dump_delta_sql(source_path, {"test-session-001"})

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            target_path = Path(f.name)

        target_conn = sqlite3.connect(target_path)
        schema_path = (
            Path(__file__).parent.parent / "src" / "agent_session_tools" / "schema.sql"
        )
        target_conn.executescript(schema_path.read_text())
        migrate(target_conn)
        target_conn.close()

        assert _stream_sql_to_target(sql, target_path) is True

        target_conn = sqlite3.connect(target_path)
        assert (
            target_conn.execute(
                "SELECT COUNT(*) FROM session_learning_metadata"
            ).fetchone()[0]
            == 1
        )
        assert (
            target_conn.execute("SELECT COUNT(*) FROM file_references").fetchone()[0]
            == 1
        )
        assert (
            target_conn.execute("SELECT COUNT(*) FROM study_progress").fetchone()[0]
            == 1
        )
        assert (
            target_conn.execute("SELECT COUNT(*) FROM study_sessions").fetchone()[0]
            == 1
        )
        target_conn.close()
        target_path.unlink()


# --- _seed_remote_db: the first-sync seed is owner-only from its first byte ---


@pytest.fixture
def umask_022():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def test_seed_snapshot_is_0600_before_sqlite_writes_it(
    tmp_path, umask_022, monkeypatch
):
    """F-AST-14 remainder: the seed is a whole copy of the 0600 record.

    ``sqlite3.connect`` used to create it under the umask (0644 under 022).
    The private temp directory hides that locally, but scp creates the
    remote copy with the local file's mode, so the remote record was
    world-readable. The spy reads the seed when SQLite opens it and again
    when scp is handed it.
    """
    from agent_session_tools import sync

    local = tmp_path / "local.db"
    conn = sqlite3.connect(local)
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT);"
        "INSERT INTO sessions VALUES ('s1', 'test');"
    )
    conn.commit()
    conn.close()
    os.chmod(local, 0o600)

    def _state(path: Path) -> tuple[int, int] | None:
        if not path.exists():
            return None
        return path.stat().st_mode & 0o777, path.stat().st_size

    opened: list[tuple[int, int] | None] = []
    handed_to_scp: list[tuple[int, int] | None] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        path = Path(str(database))
        if path.name == "sessions.db" and path.parent.name.startswith(
            "session-sync-seed-"
        ):
            opened.append(_state(path))
        return real_connect(database, *args, **kwargs)

    def fake_run(argv, *args, **kwargs):
        if argv[0] == "scp":
            handed_to_scp.append(_state(Path(argv[-2])))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sync, "_ensure_mux_dir", lambda: None)
    monkeypatch.setattr(sync.sqlite3, "connect", spy_connect)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    assert sync._seed_remote_db("host", "/remote/sessions.db", local) is True

    # Owner-only and empty when SQLite first opened it; still owner-only
    # (and now holding the copy) when scp read its mode.
    assert opened == [(0o600, 0)]
    assert len(handed_to_scp) == 1
    assert handed_to_scp[0] is not None
    assert handed_to_scp[0][0] == 0o600
    assert handed_to_scp[0][1] > 0
