"""Design E (docs/issues/0013): ``session-sync status`` -- a non-blocking peek
at the structured-sync run lock, for another terminal while a long run is in
progress.

Real second processes for the cross-process properties (the convention
``test_sync_run_lock.py`` already uses): a SIGKILLed holder's own stale
record must be ignored, not reported as a dead-but-still-held lock, and a
genuine waiter must still acquire promptly while ``status`` is polled in a
loop.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

from typer.testing import CliRunner

from agent_session_tools import sync
from agent_session_tools.replication import run_lock

# Holds the lock, updates its phase once (past the 1/s throttle), then
# releases -- real process, real flock, no mocking.
HOLDER_SCRIPT = """
import sys, time
from agent_session_tools.replication import run_lock
db = sys.argv[1]
with run_lock.sync_run_lock(db, timeout=5, phase="test-holder") as update:
    print("LOCKED", flush=True)
    time.sleep(1.3)
    update("second-phase")
    print("UPDATED", flush=True)
    time.sleep(1.3)
print("RELEASED", flush=True)
"""


def _spawn(script, *args):
    return subprocess.Popen(
        [sys.executable, "-I", "-c", script, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# ---------------------------------------------------------------------------
# 7. the status helper itself
# ---------------------------------------------------------------------------


def test_reports_no_run_when_free(tmp_path):
    db = tmp_path / "sessions.db"
    assert run_lock.read_holder_status(db) == {"held": False}


def test_reports_no_run_when_the_lock_file_does_not_exist_either(tmp_path):
    # No prior run has ever touched this database: not even the lock file exists.
    assert run_lock.read_holder_status(tmp_path / "never-synced.db") == {"held": False}


def test_reports_holder_pid_argv_phase_and_elapsed_while_a_real_process_holds_it(
    tmp_path,
):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        status = run_lock.read_holder_status(db)
        assert status["held"] is True
        assert status["pid"] == holder.pid
        assert status["phase"] == "test-holder"
        assert status["pid_alive"] is True
        assert status["elapsed"] is not None and status["elapsed"] >= 0
        assert status["since_update"] is not None and status["since_update"] >= 0
        assert status["argv"]  # some real argv string, not empty/None

        # The phase update (past the 1/s throttle) is visible to a fresh poll.
        assert holder.stdout.readline().strip() == "UPDATED"
        status2 = run_lock.read_holder_status(db)
        assert status2["phase"] == "second-phase"

        assert holder.stdout.readline().strip() == "RELEASED"
    finally:
        holder.wait(timeout=5)
    assert run_lock.read_holder_status(db) == {"held": False}


def test_reports_a_dead_holder_correctly_after_sigkill(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        holder.kill()  # SIGKILL
        holder.wait(timeout=5)
        status = run_lock.read_holder_status(db)
        assert status == {"held": False}, (
            "the kernel already freed a SIGKILLed holder's flock; its own "
            f"leftover record must be ignored as stale, not reported: {status}"
        )
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


def test_status_never_blocks_even_while_a_run_holds_the_lock(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        began = time.monotonic()
        run_lock.read_holder_status(db)
        assert time.monotonic() - began < 0.5, "status must never wait for the lock"
    finally:
        holder.wait(timeout=5)


def test_a_waiter_still_acquires_promptly_while_status_is_polled_in_a_loop(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    acquired = threading.Event()
    acquired_at: dict[str, float] = {}
    stop_polling = threading.Event()

    def waiter():
        with run_lock.sync_run_lock(db, timeout=10, phase="waiter"):
            acquired_at["time"] = time.monotonic()
        acquired.set()

    def poll_status():
        while not stop_polling.is_set():
            run_lock.read_holder_status(db)
            time.sleep(0.01)

    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        waiter_thread = threading.Thread(target=waiter)
        poller_thread = threading.Thread(target=poll_status, daemon=True)
        waiter_thread.start()
        poller_thread.start()

        assert holder.stdout.readline().strip() == "UPDATED"
        assert holder.stdout.readline().strip() == "RELEASED"
        release_observed = time.monotonic()
        holder.wait(timeout=5)

        assert acquired.wait(timeout=3), "the waiter did not acquire a freed lock"
        waiter_thread.join(timeout=2)
        stop_polling.set()
        poller_thread.join(timeout=2)

        assert acquired_at["time"] - release_observed < 1.0, (
            f"waiter took {acquired_at['time'] - release_observed:.2f}s to acquire "
            "a lock that had just been freed, while status was being polled"
        )
    finally:
        stop_polling.set()
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)


def test_cli_json_parses_for_both_a_free_and_a_held_lock(tmp_path, monkeypatch):
    db = tmp_path / "sessions.db"
    config = {
        "database": {"path": str(db)},
        "logging": {"path": str(tmp_path / "test.log"), "level": "WARNING"},
        "memory": {"default_scope": "personal", "projects": {}},
    }
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
    monkeypatch.setattr(sync, "_config", None)

    free = CliRunner().invoke(sync.app, ["status", "--db", str(db), "--json"])
    assert free.exit_code == 0, free.output
    assert json.loads(free.stdout) == {"held": False}

    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        held = CliRunner().invoke(sync.app, ["status", "--db", str(db), "--json"])
        assert held.exit_code == 0, held.output
        payload = json.loads(held.stdout)
        assert payload["held"] is True
        assert payload["pid"] == holder.pid
        assert payload["phase"] == "test-holder"
    finally:
        holder.wait(timeout=5)


def test_cli_human_text_names_no_run_and_a_held_run(tmp_path, monkeypatch):
    db = tmp_path / "sessions.db"
    config = {
        "database": {"path": str(db)},
        "logging": {"path": str(tmp_path / "test.log"), "level": "WARNING"},
        "memory": {"default_scope": "personal", "projects": {}},
    }
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
    monkeypatch.setattr(sync, "_config", None)
    # The non-JSON path also shows local DB stats, which need a real schema.
    import sqlite3

    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT)")
        conn.execute("CREATE TABLE messages(id TEXT PRIMARY KEY)")

    free = CliRunner().invoke(sync.app, ["status", "--db", str(db)])
    assert free.exit_code == 0, free.output
    assert "No session-sync run holds the lock" in free.stdout

    holder = _spawn(HOLDER_SCRIPT, str(db))
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        held = CliRunner().invoke(sync.app, ["status", "--db", str(db)])
        assert held.exit_code == 0, held.output
        assert f"pid {holder.pid}" in held.stdout
        assert "phase: test-holder" in held.stdout
    finally:
        holder.wait(timeout=5)


# ---------------------------------------------------------------------------
# 8. the holder record is never observed torn by a hammering reader
# ---------------------------------------------------------------------------


def test_holder_record_is_never_observed_torn_by_a_hammering_reader(tmp_path):
    db = tmp_path / "sessions.db"
    lock_path = run_lock.sync_lock_path(db)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    write_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    stop = threading.Event()
    torn_reads: list[Exception] = []

    def write_loop():
        n = 0
        while not stop.is_set():
            n += 1
            record = {
                "pid": os.getpid(),
                "argv": f"session-sync push peer-{n} --db /x/sessions.db",
                "started": time.time(),
                "phase": f"phase-{n % 7}",
                "updated": time.time(),
            }
            # Bypasses the 1/s throttle deliberately: this test hammers the
            # SAME write primitive (_encode_holder + one pwrite) the throttled
            # updater uses, to stress the no-truncate fixed-buffer strategy.
            os.pwrite(write_fd, run_lock._encode_holder(record), 0)

    def read_loop():
        read_fd = os.open(lock_path, os.O_RDONLY)
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                raw = os.pread(read_fd, run_lock._HOLDER_BUFFER, 0)
                text = raw.rstrip(b" \x00").decode("utf-8", "replace")
                if not text:
                    continue
                try:
                    json.loads(text)
                except ValueError as exc:
                    torn_reads.append(exc)
        finally:
            os.close(read_fd)

    writer = threading.Thread(target=write_loop)
    reader = threading.Thread(target=read_loop)
    writer.start()
    reader.start()
    reader.join(timeout=5)
    stop.set()
    writer.join(timeout=2)
    os.close(write_fd)

    assert torn_reads == [], (
        f"{len(torn_reads)} torn/corrupt holder-record read(s) observed, e.g. "
        f"{torn_reads[:1]}"
    )
