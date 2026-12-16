"""The structured-sync run lock: one run (push/pull/sync, or one ``serve``) at a time per database.

Two ``session-sync`` runs against one SQLite WAL database used to refuse each
other ("Sender access changed during snapshot selection",
"Accepted snapshot changed before release") because the access-state revision
counter either side pins is global to the database, bumped by the control
round of ANY peer's sync (docs/issues/0005, 0008, 0011). ``run_lock`` removes
the race with a per-database cross-process lock instead of tightening the
pin further; this module proves each property of that lock with real
subprocesses or threads, never a mock of ``flock``.

Reuses the two-replica setup and ``process``/``local`` patterns from
``test_replica_coordinator.py`` (and, for the three-peer scenario, the same
shape extended to a third node) rather than mocking the wire.
"""

from __future__ import annotations

from contextlib import closing
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from typer.testing import CliRunner

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.exporters.codex import CodexExporter
from agent_session_tools.replication import coordinator, ledger, run_lock
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.policy import ReplicaError, open_read
from agent_session_tools.replication.wire import (
    MARKER,
    MAX_REFUSAL_CHARS,
    ProcessConnection,
    refusal,
    refusal_reason,
)


# ---------------------------------------------------------------------------
# Small subprocess scripts (no mocking of flock: these are real processes)
# ---------------------------------------------------------------------------

HOLDER_SCRIPT = """
import sys, time
from agent_session_tools.replication import run_lock
db, hold_seconds = sys.argv[1], float(sys.argv[2])
with run_lock.sync_run_lock(db, timeout=5, phase="test-holder"):
    print("LOCKED", flush=True)
    time.sleep(hold_seconds)
print("RELEASED", flush=True)
"""

WAITER_SCRIPT = """
import sys
from agent_session_tools.replication import run_lock
db, timeout = sys.argv[1], float(sys.argv[2])
try:
    with run_lock.sync_run_lock(db, timeout=timeout, phase="test-waiter"):
        print("ACQUIRED", flush=True)
except run_lock.SyncRunLocked as exc:
    print(f"TIMEDOUT:{exc.holder}", flush=True)
"""

# Holds the lock, then spawns a grandchild with close_fds=False that outlives
# it. If the lock descriptor were inheritable, the grandchild would keep the
# real flock held after this process exits and releases its own copy.
HOLDER_WITH_CHILD_SCRIPT = """
import subprocess, sys
from agent_session_tools.replication import run_lock
db = sys.argv[1]
with run_lock.sync_run_lock(db, timeout=5, phase="test-holder"):
    print("LOCKED", flush=True)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        close_fds=False,
    )
    print(f"CHILD_PID {child.pid}", flush=True)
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
# Two- and three-node replica fixtures (same shape as test_replica_coordinator.py)
# ---------------------------------------------------------------------------


def _write_node(tmp_path, monkeypatch, name, peers):
    root = tmp_path / name
    root.mkdir()
    db, cfg = root / "sessions.db", root / "config.json"
    config = {
        "database": {"path": str(db)},
        "logging": {"path": str(root / "test.log"), "level": "WARNING"},
        "memory": {
            "default_scope": "personal",
            "projects": {
                scope: {"scope": scope, "roots": [str(root / scope)]}
                for scope in ("personal", "work")
            },
            "sync": {
                "node_id": name,
                "peers": {p: {"allowed_scopes": ["personal"]} for p in peers},
            },
        },
    }
    cfg.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
    monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
    with closing(records.connect(db)) as conn:
        apply_policy(
            conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False
        )
        native = root / "native"
        native.mkdir()
        rows = [
            {
                "type": "session_meta",
                "payload": {"id": name + "personal", "cwd": str(root / "personal")},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": name + "_LOCKTEST"}],
                },
            },
        ]
        (native / f"rollout-{name}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows)
        )
        assert CodexExporter(native).export_all(conn).added == 1
    return {"db": db, "cfg": cfg, "config": config}


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    """Nodes ``a`` and ``b``, each granting the other a personal-scope sync."""
    nodes = {
        "a": _write_node(tmp_path, monkeypatch, "a", ("b",)),
        "b": _write_node(tmp_path, monkeypatch, "b", ("a",)),
    }
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(nodes["a"]["cfg"]))
    return nodes


@pytest.fixture
def triangle(tmp_path, monkeypatch):
    """Node ``a`` granting both ``b`` and ``c``; ``b``/``c`` only know ``a``."""
    nodes = {
        "a": _write_node(tmp_path, monkeypatch, "a", ("b", "c")),
        "b": _write_node(tmp_path, monkeypatch, "b", ("a",)),
        "c": _write_node(tmp_path, monkeypatch, "c", ("a",)),
    }
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(nodes["a"]["cfg"]))
    return nodes


def process(node, *, served_as):
    """A real ``session-sync serve`` subprocess answering as ``node``, for a caller named ``served_as``."""
    env = {
        **os.environ,
        "STUDYLOOP_CONFIG": str(node["cfg"]),
        "SSH_ORIGINAL_COMMAND": MARKER,
        "SSH_CONNECTION": "127.0.0.1 40001 127.0.0.1 40002",
    }
    return ProcessConnection(
        [
            sys.executable,
            "-I",
            "-m",
            "agent_session_tools.replication.server",
            "--peer",
            served_as,
        ],
        env=env,
        timeout=30,
    )


def local(node, *, peer):
    """A direct, in-process ``Endpoint`` for ``node``, talking to ``peer``."""
    return Endpoint(
        peer, db=node["db"], loader=lambda: json.loads(node["cfg"].read_text())
    )


# ---------------------------------------------------------------------------
# a. a second process blocks while the first holds the lock, then proceeds
# ---------------------------------------------------------------------------


def test_a_second_process_waits_then_proceeds_and_names_the_holder(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db), "0.6")
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"

        waiter = _spawn(WAITER_SCRIPT, str(db), "5")
        out, err = waiter.communicate(timeout=10)
        waiter.wait(timeout=5)

        assert out.strip() == "ACQUIRED", (out, err)
        assert f"(pid {holder.pid})" in err, err
        assert "waiting for" in err
    finally:
        holder.wait(timeout=5)
    assert holder.stdout.read().strip() == "RELEASED"


# ---------------------------------------------------------------------------
# b. timeout: one line, exit 1, no traceback (CLI convention)
# ---------------------------------------------------------------------------


def _single_peer_config(tmp_path, *, name="a", peer="b"):
    db = tmp_path / "sessions.db"
    config = {
        "database": {"path": str(db)},
        "logging": {"path": str(tmp_path / "test.log"), "level": "WARNING"},
        "memory": {
            "default_scope": "personal",
            "projects": {
                "personal": {"scope": "personal", "roots": [str(tmp_path / "personal")]}
            },
            "sync": {
                "node_id": name,
                "peers": {peer: {"allowed_scopes": ["personal"]}},
            },
        },
    }
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(config))
    return db, cfg


def test_b_timeout_is_one_line_exit_1_no_traceback(tmp_path, monkeypatch):
    from agent_session_tools import sync

    db, cfg = _single_peer_config(tmp_path)
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
    holder = _spawn(HOLDER_SCRIPT, str(db), "2")
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        result = CliRunner().invoke(
            sync.app, ["push", "b", "--db", str(db), "--lock-timeout", "0.2"]
        )
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    assert result.exit_code == 1, result.output
    assert "still holds" in result.output, result.output
    assert f"pid {holder.pid}" in result.output, result.output
    assert "Traceback" not in result.output, result.output


# ---------------------------------------------------------------------------
# c. SIGKILLed holder: the kernel frees the lock; the file still exists
# ---------------------------------------------------------------------------


def test_c_holder_killed_releases_the_lock_immediately(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_SCRIPT, str(db), "30")
    assert holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        holder.kill()  # SIGKILL
        holder.wait(timeout=5)

        began = time.monotonic()
        with run_lock.sync_run_lock(db, timeout=5):
            pass
        assert time.monotonic() - began < 2.0
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)

    assert run_lock.sync_lock_path(db).exists()


# ---------------------------------------------------------------------------
# d. the lock fd is not inherited by a child spawned while it is held
# ---------------------------------------------------------------------------


def test_d_lock_fd_is_not_inherited_by_a_child_process(tmp_path):
    db = tmp_path / "sessions.db"
    holder = _spawn(HOLDER_WITH_CHILD_SCRIPT, str(db))
    assert holder.stdout is not None
    child_pid = None
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        child_line = holder.stdout.readline().strip()
        assert child_line.startswith("CHILD_PID "), child_line
        child_pid = int(child_line.split()[1])
        assert holder.stdout.readline().strip() == "RELEASED"
        holder.wait(timeout=5)

        began = time.monotonic()
        with run_lock.sync_run_lock(db, timeout=2):
            pass
        elapsed = time.monotonic() - began
        assert elapsed < 1.0, (
            f"acquire took {elapsed:.2f}s -- the long-lived child process "
            "must still be holding the lock, so the fd was inherited"
        )
    finally:
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


# ---------------------------------------------------------------------------
# e. serve cannot take the lock: nothing is written; initiator sees peer-busy
# ---------------------------------------------------------------------------


def test_e_serve_busy_writes_nothing_and_refuses(replicas):
    a, b = replicas["a"], replicas["b"]

    def row_counts():
        with closing(sqlite3.connect(b["db"])) as conn:
            return (
                conn.execute("SELECT count(*) FROM sessions").fetchone()[0],
                conn.execute("SELECT count(*) FROM messages").fetchone()[0],
            )

    before = row_counts()
    with run_lock.sync_run_lock(b["db"], timeout=5, phase="test-holder"):
        with (
            closing(local(a, peer="b")) as loc,
            closing(process(b, served_as="a")) as remote,
        ):
            loc.check()
            remote.before_send = loc.before_remote_send
            with pytest.raises(ReplicaError) as raised:
                coordinator.synchronize(loc, remote, direction="push")

    assert run_lock.PEER_BUSY_MARKER in str(raised.value), str(raised.value)
    assert row_counts() == before


# ---------------------------------------------------------------------------
# f. on peer-busy the initiator's own local lock is free during the backoff
# ---------------------------------------------------------------------------


def test_f_initiator_releases_local_lock_during_backoff(tmp_path):
    db = tmp_path / "sessions.db"
    calls = {"n": 0}
    observed_free = {"seen": False}

    def body():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ReplicaError(
                "Remote replica refused hello; no completion is claimed: "
                + run_lock.peer_busy_message("session-sync serve (pid 999)")
            )
        return {"ok": True}

    def fake_sleep(_seconds):
        # If the local lock were still held here, this would raise
        # SyncRunLocked instead of acquiring it.
        with run_lock.sync_run_lock(db, timeout=0):
            observed_free["seen"] = True

    result = run_lock.run_locked(
        db, body, timeout=5, phase="push", sleep=fake_sleep, rand=lambda: 0.0
    )

    assert result == {"ok": True}
    assert calls["n"] == 2
    assert observed_free["seen"]


# ---------------------------------------------------------------------------
# g. crossed runs: X -> Y while Y -> X; both finish, neither deadlocks
# ---------------------------------------------------------------------------


def test_g_crossed_runs_both_finish_without_deadlock(replicas):
    a, b = replicas["a"], replicas["b"]
    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}

    def side(name, local_node, local_peer, remote_node):
        def body():
            with (
                closing(local(local_node, peer=local_peer)) as loc,
                closing(
                    process(
                        remote_node,
                        served_as=local_node["config"]["memory"]["sync"]["node_id"],
                    )
                ) as remote,
            ):
                loc.check()
                remote.before_send = loc.before_remote_send
                return coordinator.synchronize(loc, remote, direction="push")

        try:
            results[name] = run_lock.run_locked(
                local_node["db"],
                body,
                timeout=20,
                phase="push",
                sleep=lambda s: time.sleep(min(s, 0.05)),
            )
        except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
            errors[name] = exc

    t1 = threading.Thread(target=side, args=("a_to_b", a, "b", b))
    t2 = threading.Thread(target=side, args=("b_to_a", b, "a", a))
    t1.start()
    t2.start()
    t1.join(timeout=40)
    t2.join(timeout=40)

    assert not t1.is_alive() and not t2.is_alive(), (
        "crossed sync did not finish: deadlock"
    )
    assert errors == {}, errors
    assert results["a_to_b"]["canonical_phase_completed"]
    assert results["b_to_a"]["canonical_phase_completed"]


# ---------------------------------------------------------------------------
# h. the incident itself: two runs from one db to two peers now serialise
# ---------------------------------------------------------------------------


def test_h_two_runs_from_one_db_to_two_peers_serialise(triangle):
    a, b, c = triangle["a"], triangle["b"], triangle["c"]
    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}
    # (start, end) of the *synchronize* call itself, excluding subprocess
    # startup -- the direct, deterministic check that the two runs never
    # touch `a`'s database at the same time, which is the property the
    # original incident (docs/issues/0005/0008/0011) violated.
    intervals: dict[str, tuple[float, float]] = {}

    def side(name, remote_peer, remote_node):
        def body():
            with (
                closing(local(a, peer=remote_peer)) as loc,
                closing(process(remote_node, served_as="a")) as remote,
            ):
                loc.check()
                remote.before_send = loc.before_remote_send
                started = time.monotonic()
                try:
                    return coordinator.synchronize(loc, remote, direction="push")
                finally:
                    intervals[name] = (started, time.monotonic())

        try:
            results[name] = run_lock.run_locked(
                a["db"],
                body,
                timeout=20,
                phase="push",
                sleep=lambda s: time.sleep(min(s, 0.05)),
            )
        except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
            errors[name] = exc

    t1 = threading.Thread(target=side, args=("a_to_b", "b", b))
    t2 = threading.Thread(target=side, args=("a_to_c", "c", c))
    t1.start()
    t2.start()
    t1.join(timeout=40)
    t2.join(timeout=40)

    assert not t1.is_alive() and not t2.is_alive(), (
        "two runs from one db did not finish"
    )
    assert errors == {}, errors
    assert results["a_to_b"]["canonical_phase_completed"]
    assert results["a_to_c"]["canonical_phase_completed"]
    (s1, e1), (s2, e2) = intervals["a_to_b"], intervals["a_to_c"]
    assert e1 <= s2 or e2 <= s1, (
        f"the two structured runs overlapped in time ({s1:.3f}-{e1:.3f} vs "
        f"{s2:.3f}-{e2:.3f}): the run lock did not serialise them"
    )


# ---------------------------------------------------------------------------
# i. busy_timeout: an external BEGIN IMMEDIATE outlasting sqlite3's own
#    bare default (5s, applied whenever a connection omits ``timeout=``)
#    does not fail a ledger write
# ---------------------------------------------------------------------------


def test_i_ledger_write_waits_through_a_brief_busy_timeout(replicas):
    a = replicas["a"]
    locked = threading.Event()
    # Longer than sqlite3.connect's own built-in default timeout (5s, used
    # whenever a connection omits ``timeout=`` entirely) so this test only
    # passes because ``ledger._write`` explicitly asks for
    # ``BUSY_TIMEOUT_SECONDS`` (30s). A shorter hold (the previous 0.5s) is
    # absorbed by that 5s default regardless of whether the explicit timeout
    # is wired up at all, and proves nothing.
    hold_seconds = 6.0

    def hold_then_release():
        holder = sqlite3.connect(a["db"], isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        locked.set()
        time.sleep(hold_seconds)
        holder.rollback()
        holder.close()

    writer = threading.Thread(target=hold_then_release)
    writer.start()
    assert locked.wait(5)
    try:
        with ledger._write(a["db"]) as conn:
            conn.execute("SELECT 1")
    finally:
        writer.join()


# ---------------------------------------------------------------------------
# j. a realistic holder argv must not silently drop the peer-busy marker
# ---------------------------------------------------------------------------


def test_j_peer_busy_message_survives_a_realistic_holder_argv():
    """A holder's argv is unbounded in practice (``--db``, ``--lock-timeout``,
    a long hostname or path), but ``wire.refusal`` drops any ``ReplicaError``
    text longer than ``MAX_REFUSAL_CHARS`` entirely rather than truncating
    it. Unless ``peer_busy_message`` itself stays within that cap, a
    realistic holder silently turns a normal peer-busy refusal into a
    reason-less one the initiator cannot recognise, defeating the
    release-lock/back-off/retry contract (design item 5)."""
    holder = (
        "session-sync push analytics-host.internal.example.com --db "
        "/Users/jdoe/.config/studyloop/sessions.db --lock-timeout 900 (pid 48213)"
    )
    message = run_lock.peer_busy_message(holder)
    assert len(message) <= MAX_REFUSAL_CHARS, message

    refused = refusal(ReplicaError(message))
    assert refused is not None, "the busy marker was dropped by the wire's refusal cap"

    reason = refusal_reason(refused)
    reconstructed = ReplicaError(
        "Remote replica refused hello; no completion is claimed"
        + (f": {reason}" if reason else "")
    )
    assert run_lock.is_peer_busy(reconstructed), str(reconstructed)


# ---------------------------------------------------------------------------
# k. busy_timeout: the same guarantee for the replication read connection
# ---------------------------------------------------------------------------


def test_k_open_read_waits_through_a_busy_period_longer_than_sqlites_bare_default(
    replicas,
):
    """Plain WAL readers never block on an ordinary writer's ``BEGIN
    IMMEDIATE`` -- that is the point of WAL -- so this uses
    ``PRAGMA locking_mode=EXCLUSIVE`` to take the same kind of real,
    OS-level exclusive hold a checkpoint or ``VACUUM`` (``lifecycle.compact``,
    reached from ``ledger.apply_controls``) takes in production, which does
    block a new reader. Longer than sqlite3's own 5s bare default so this
    only passes because ``open_read`` explicitly asks for
    ``BUSY_TIMEOUT_SECONDS`` (30s)."""
    a = replicas["a"]
    locked = threading.Event()
    hold_seconds = 6.0

    def hold_then_release():
        holder = sqlite3.connect(a["db"], isolation_level=None)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN IMMEDIATE")  # eagerly takes the OS-level exclusive hold
        locked.set()
        time.sleep(hold_seconds)
        holder.rollback()
        holder.close()

    writer = threading.Thread(target=hold_then_release)
    writer.start()
    assert locked.wait(5)
    try:
        with closing(open_read(a["db"])) as conn:
            conn.execute("SELECT 1 FROM context_access_state").fetchall()
    finally:
        writer.join()
