"""``session-export`` must outwait, or name, a concurrent writer instead of dying.

On 2026-11-22 a manual ``session-export --kiro-only`` died with a Rich traceback
ending in ``sqlite3.OperationalError: database is locked`` at the capture
ledger's ``INSERT ... VALUES (?,?,?,?,?,'started')`` while the Claude Code Stop
hook's ``session-export --claude-only`` was mid-run. The export connection had
sqlite3's default 5 s busy wait (``init_db``), nothing serialised the two
processes, and the busy wait could not say who the other writer was.

Two layers now cover that:

* a per-database advisory lock file (``sessions.db.lock``, ``flock``) held for
  the whole run, so exporters queue behind each other and a waiter can name
  the holder from what it wrote into the file;
* ``--lock-timeout`` (default 120 s, the same as ``session-maint embed``) on
  SQLite's own busy wait for the writers the lock file does not cover.

Either lock still held at the deadline is one ``❌`` line and exit 1, never a
traceback. The fake exporter below is decorated with the real ``capture_run`` so
the database-lock tests hit the exact statement that failed in production.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

from typer.testing import CliRunner

from agent_session_tools import export_sessions
from agent_session_tools.context.capture import capture_run
from agent_session_tools.export_sessions import (
    DEFAULT_LOCK_TIMEOUT,
    ExportLocked,
    app,
    export_lock,
    export_lock_path,
    init_db,
)
from agent_session_tools.exporters.base import ExportStats

runner = CliRunner()


class _LedgerOnlyExporter:
    """Writes exactly what a real exporter writes before reading any source."""

    source_name = "kiro_cli"

    def is_available(self) -> bool:
        return False

    @capture_run("kiro-native-v1")
    def export_all(self, conn, incremental: bool = True, batch_size: int = 50):
        return ExportStats()


def _install_ledger_only_kiro(monkeypatch) -> None:
    monkeypatch.setattr(export_sessions, "EXPORTERS", {"kiro": _LedgerOnlyExporter})
    monkeypatch.setattr(
        export_sessions, "get_exporter", lambda _name: _LedgerOnlyExporter()
    )


def _bootstrapped(path: Path) -> Path:
    init_db(str(path)).close()
    return path


def _hold_write_lock(path: Path) -> sqlite3.Connection:
    """Another writer (a stop hook's session-export) mid-transaction on the same database."""
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def _hold_lock_file(db: Path, text: str = "4242 session-export --claude-only\n") -> int:
    """Another session-export holding this database's lock file, as it writes itself."""
    fd = os.open(export_lock_path(db), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.ftruncate(fd, 0)
    os.pwrite(fd, text.encode(), 0)
    return fd


def _ledger_runs(db: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT harness, outcome FROM context_capture_runs"
        ).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The option
# ---------------------------------------------------------------------------


def test_lock_timeout_is_an_option_with_the_embed_default() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "--lock-timeout" in result.output
    assert DEFAULT_LOCK_TIMEOUT == 120.0


def test_init_db_applies_the_lock_timeout_to_the_busy_wait(tmp_path) -> None:
    conn = init_db(str(tmp_path / "sessions.db"), lock_timeout=7.5)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 7500
    finally:
        conn.close()


def test_init_db_keeps_sqlite3s_five_second_default_for_other_callers(tmp_path) -> None:
    """The web server's and tiering's bootstraps are unchanged."""
    conn = init_db(str(tmp_path / "sessions.db"))
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The database lock (the production traceback)
# ---------------------------------------------------------------------------


def test_a_database_lock_outlasting_the_timeout_is_one_line_and_exit_1(
    tmp_path, monkeypatch
) -> None:
    db = _bootstrapped(tmp_path / "sessions.db")
    _install_ledger_only_kiro(monkeypatch)
    holder = _hold_write_lock(db)
    try:
        result = runner.invoke(
            app, ["--kiro-only", "--output", str(db), "--lock-timeout", "0.2"]
        )
    finally:
        holder.rollback()
        holder.close()

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "❌ Database still locked after 0.2s" in result.output
    assert "session-sync" in result.output
    assert "Traceback" not in result.output
    assert _ledger_runs(db) == []


def test_a_database_lock_released_in_time_is_not_an_error(
    tmp_path, monkeypatch
) -> None:
    """The ledger INSERT that died after 5 s now waits for the other writer."""
    db = _bootstrapped(tmp_path / "sessions.db")
    _install_ledger_only_kiro(monkeypatch)
    locked = threading.Event()

    def hold_then_release() -> None:  # sqlite3 connections are thread-bound
        holder = _hold_write_lock(db)
        locked.set()
        time.sleep(0.6)
        holder.rollback()
        holder.close()

    writer = threading.Thread(target=hold_then_release)
    writer.start()
    assert locked.wait(5)
    try:
        result = runner.invoke(
            app, ["--kiro-only", "--output", str(db), "--lock-timeout", "10"]
        )
    finally:
        writer.join()

    assert result.exit_code == 0, result.output
    assert _ledger_runs(db) == [("kiro_cli", "unavailable")]


# ---------------------------------------------------------------------------
# The lock file (one exporter at a time per database)
# ---------------------------------------------------------------------------


def test_the_lock_file_sits_beside_the_database_and_is_private(tmp_path) -> None:
    db = tmp_path / "sessions.db"
    with export_lock(db, timeout=1):
        lock = export_lock_path(db)
        assert lock == tmp_path / "sessions.db.lock"
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        pid, _, argv = lock.read_text().partition(" ")
        assert int(pid) == os.getpid()
        assert argv.strip()  # the holder names itself for waiters
    assert lock.exists()  # never unlinked: a waiter may still spin on this inode


def test_another_exporter_holding_the_lock_file_is_named_and_exit_1(
    tmp_path, monkeypatch
) -> None:
    db = _bootstrapped(tmp_path / "sessions.db")
    _install_ledger_only_kiro(monkeypatch)
    other = _hold_lock_file(db)
    try:
        result = runner.invoke(
            app, ["--kiro-only", "--output", str(db), "--lock-timeout", "0.3"]
        )
    finally:
        os.close(other)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert (
        "⏳ waiting for session-export --claude-only (pid 4242) to finish"
        in result.output
    )
    assert "❌ session-export --claude-only (pid 4242) still holds" in result.output
    assert "after 0.3s" in result.output
    assert "Traceback" not in result.output
    assert _ledger_runs(db) == []  # it never opened the database


def test_an_exporter_that_finishes_in_time_is_waited_for(tmp_path, monkeypatch) -> None:
    db = _bootstrapped(tmp_path / "sessions.db")
    _install_ledger_only_kiro(monkeypatch)
    other = _hold_lock_file(db)
    released = threading.Event()

    def release_soon() -> None:
        time.sleep(0.6)
        os.close(other)
        released.set()

    threading.Thread(target=release_soon).start()
    result = runner.invoke(
        app, ["--kiro-only", "--output", str(db), "--lock-timeout", "10"]
    )
    assert released.wait(5)

    assert result.exit_code == 0, result.output
    assert "⏳ waiting for session-export --claude-only (pid 4242)" in result.output
    assert _ledger_runs(db) == [("kiro_cli", "unavailable")]


def test_a_holder_that_has_not_written_yet_is_still_reported(tmp_path) -> None:
    fd = os.open(
        export_lock_path(tmp_path / "sessions.db"), os.O_RDWR | os.O_CREAT, 0o600
    )
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            with export_lock(tmp_path / "sessions.db", timeout=0.1):
                raise AssertionError("the lock was free")
        except ExportLocked as exc:
            assert exc.holder == "another session-export"
    finally:
        os.close(fd)


def test_the_lock_is_released_when_the_run_dies(tmp_path, monkeypatch) -> None:
    """A crashed export must not leave the next one waiting."""
    db = tmp_path / "sessions.db"

    def boom(*_args, **_kwargs):
        raise RuntimeError("source parser blew up")

    monkeypatch.setattr(export_sessions, "_export_under_lock", boom)
    try:
        export_sessions._run_export(db, {"kiro"}, True, lock_timeout=1)
    except RuntimeError:
        pass
    fd = os.open(export_lock_path(db), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again
    finally:
        os.close(fd)
