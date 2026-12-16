"""Design A/B (docs/issues/0013): a Reporter a structured sync run injects.

``replication.progress`` stays silent unless a caller passes a reporter: every
seam a structured run touches defaults to ``NULL_REPORTER``. Rendering --
deciding whether/how to put this on a terminal -- is a separate concern,
``SyncProgressRenderer``, following ``load_indicator.PhaseIndicator``'s own
stderr/TTY/env conventions.

Reuses ``tests/_replica_fixtures.py``'s ``two_replicas``/node shape for the
real in-process push (no subprocess, no SSH: both sides are plain
``Endpoint`` objects, exactly what "real in-process sender+receiver" means),
and ``test_replica_client_heartbeat.py``'s inject-the-heartbeat-interval
pattern for the remote-wait test.
"""

from __future__ import annotations

from contextlib import closing
from importlib import import_module
import io
import json
import re
import sqlite3
import sys
import time

import pytest

from agent_session_tools.replication import coordinator, progress
from agent_session_tools.replication import snapshot as snapshot_mod
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.wire import ProcessConnection

_fixtures = import_module(
    f"{__package__}._replica_fixtures" if __package__ else "_replica_fixtures"
)
two_replicas = _fixtures.two_replicas


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    yield from two_replicas(tmp_path, monkeypatch)


def _seed_one_session(node, *, scope_project="p"):
    conn = node["conn"]
    conn.execute(
        "INSERT INTO sessions(id,source,project_path) VALUES ('s1','codex',?)",
        (node["config"]["memory"]["projects"][scope_project]["roots"][0],),
    )
    conn.execute(
        "INSERT INTO messages(id,session_id,role,content) VALUES ('s1-m','s1','user','hi')"
    )
    conn.commit()
    from agent_session_tools.context.scope import ScopePolicy, apply_policy

    apply_policy(
        conn, ScopePolicy.from_config(node["config"]), actor="fixture", dry_run=False
    )


def local(node, *, peer, reporter=None):
    return Endpoint(
        peer, db=node["path"], loader=lambda: node["config"], reporter=reporter
    )


class RecordingReporter:
    """A reporter that only records every call, in order, for assertions."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def _record(self, name, **kwargs):
        self.calls.append((name, kwargs))

    def begin(self, **kwargs):
        self._record("begin", **kwargs)

    def end(self):
        self._record("end")

    def attach_lock_updater(self, update):
        self._record("attach_lock_updater")

    def lock_wait(self, **kwargs):
        self._record("lock_wait", **kwargs)

    def phase(self, **kwargs):
        self._record("phase", **kwargs)

    def export_table(self, **kwargs):
        self._record("export_table", **kwargs)

    def export_closure(self):
        self._record("export_closure")

    def export_sealed(self, **kwargs):
        self._record("export_sealed", **kwargs)

    def transfer_progress(self, **kwargs):
        self._record("transfer_progress", **kwargs)

    def remote_call_started(self, **kwargs):
        self._record("remote_call_started", **kwargs)

    def remote_heartbeat(self):
        self._record("remote_heartbeat")

    def remote_call_finished(self):
        self._record("remote_call_finished")

    def retry(self, **kwargs):
        self._record("retry", **kwargs)


# ---------------------------------------------------------------------------
# 3. a real in-process push: the reporter sees the coordinator phases in
#    order, "scope k of n", a non-decreasing export row count, and a sealed
#    event.
# ---------------------------------------------------------------------------


def test_reporter_receives_ordered_phases_and_export_events_for_a_real_push(replicas):
    _seed_one_session(replicas["a"])
    recorder = RecordingReporter()
    with (
        closing(local(replicas["a"], peer="b", reporter=recorder)) as a,
        closing(local(replicas["b"], peer="a")) as b,
    ):
        result = coordinator.synchronize(a, b, direction="push", reporter=recorder)

    assert result["canonical_phase_completed"]
    names = [name for name, _ in recorder.calls]
    # The coordinator-level phases, in order, before any per-scope work.
    assert names.index("phase") < names.index("export_table")
    phase_names = [kw["phase"] for name, kw in recorder.calls if name == "phase"]
    for expected in ("hello", "bind", "recover", "controls"):
        assert expected in phase_names
    assert phase_names.index("hello") < phase_names.index("bind")
    assert phase_names.index("bind") < phase_names.index("recover")
    assert phase_names.index("recover") < phase_names.index("controls")
    assert (
        "finish" in phase_names and phase_names.index("finish") == len(phase_names) - 1
    )

    # "scope k of n": exactly one scope was transferred, reported as 1 of 1.
    scoped = [kw for name, kw in recorder.calls if name == "phase" and kw.get("scope")]
    assert scoped, "no scope-tagged phase was reported"
    assert all(kw["scope_index"] == 1 and kw["scope_count"] == 1 for kw in scoped)

    # Export events: a table name with ITS OWN row count -- never a
    # cross-table running total mislabelled under that table's name -- then
    # a closure check, then a sealed event with rows and bytes.
    export_events = [kw for name, kw in recorder.calls if name == "export_table"]
    assert export_events, "no export_table event was reported"
    final_count_by_table: dict = {}
    for kw in export_events:
        final_count_by_table[kw["table"]] = kw["rows"]
    assert final_count_by_table["sessions"] == 1
    assert final_count_by_table["messages"] == 1
    # No table's reported count is a running total across other tables (the
    # whole scope here carries exactly one session and one message).
    assert all(rows <= 1 for rows in final_count_by_table.values())
    assert any(name == "export_closure" for name, _ in recorder.calls)
    sealed = [kw for name, kw in recorder.calls if name == "export_sealed"]
    assert len(sealed) == 1
    assert sealed[0]["rows"] >= 1 and sealed[0]["bytes"] > 0

    assert recorder.calls[-1][0] == "end"


# ---------------------------------------------------------------------------
# 3b. a bug in a CALLER-SUPPLIED reporter must never fail or corrupt the
#     sync it only observes (the Reporter protocol's own "fire-and-forget"
#     contract, enforced structurally by ``progress.guarded`` rather than
#     trusted to every implementation).
# ---------------------------------------------------------------------------


def test_a_bug_in_the_callers_reporter_does_not_fail_the_sync(replicas):
    _seed_one_session(replicas["a"])

    class BrokenReporter(RecordingReporter):
        def phase(self, **kwargs):
            super().phase(**kwargs)
            if kwargs.get("phase") == "prepare":
                raise RuntimeError("boom: a bug in the progress renderer")

    broken = BrokenReporter()
    with (
        closing(local(replicas["a"], peer="b", reporter=broken)) as a,
        closing(local(replicas["b"], peer="a")) as b,
    ):
        result = coordinator.synchronize(a, b, direction="push", reporter=broken)

    assert result["canonical_phase_completed"]
    # The reporter's own bug fired (proving the scenario is real) without
    # ever reaching the caller.
    assert any(
        kw.get("phase") == "prepare" for name, kw in broken.calls if name == "phase"
    )


# ---------------------------------------------------------------------------
# 3c. ``Projection.read()``'s own export-progress reporting: a live,
#     throttled count during a single table's long read, and that table's
#     OWN row count -- never a cross-table running total frozen until the
#     whole table is staged.
# ---------------------------------------------------------------------------


def test_export_table_reports_live_progress_for_one_table_not_a_cross_table_total(
    monkeypatch,
):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)"
    )
    for i in range(3):
        conn.execute("INSERT INTO sessions VALUES (?)", (f"s{i}",))
    for i in range(40):
        conn.execute(
            "INSERT INTO messages VALUES (?,?,?,?)", (f"m{i}", "s0", "user", "hi")
        )
    conn.commit()

    calls = []

    class Recorder(progress.NullReporter):
        def export_table(self, *, table, rows):
            calls.append((table, rows))

    # A fake, strictly-advancing clock: each call to ``time.monotonic()``
    # inside ``Projection._reported`` moves 0.5s forward -- enough to cross
    # a 1.0s throttle every other row -- standing in for a slow disk/network
    # read of one huge table, with no real sleep.
    ticks = iter(i * 0.5 for i in range(100_000))
    monkeypatch.setattr(snapshot_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(snapshot_mod, "TICK_SECONDS", 1.0)

    projection = snapshot_mod.Projection(conn, reporter=Recorder())
    projection.read("sessions")
    projection.read("messages")

    sessions_calls = [rows for table, rows in calls if table == "sessions"]
    messages_calls = [rows for table, rows in calls if table == "messages"]

    # "messages" (40 rows) is read slowly enough (per the fake clock) to
    # cross the throttle several times: more than one report, strictly
    # non-decreasing, ending at messages' OWN true row count (40) -- not
    # sessions' 3 rows added on top of it (the cross-table cumulative bug).
    assert len(messages_calls) > 1, "no live progress during the long read"
    assert messages_calls == sorted(messages_calls)
    assert messages_calls[-1] == 40

    # "sessions" was read (and reported) BEFORE "messages": its own final
    # count must be its own 3 rows, never inflated by rows read after it.
    assert sessions_calls[-1] == 3


# ---------------------------------------------------------------------------
# 4. no percentage/ETA for export; a fraction appears only for transfer, is
#    never negative/over 100%, and never decreases as bytes accumulate.
# ---------------------------------------------------------------------------


def test_no_percentage_is_ever_shown_for_export_phases():
    renderer = progress.SyncProgressRenderer(
        stream=io.StringIO(), render=True, first_render=0, tick=0.01
    )
    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(
            phase="prepare",
            direction="push",
            scope="personal",
            scope_index=1,
            scope_count=1,
        )
        reporter.export_table(table="sessions", rows=10)
        assert "%" not in renderer.line()
        reporter.export_closure()
        assert "%" not in renderer.line()
        reporter.export_sealed(rows=10, bytes=4096)
        assert "%" not in renderer.line()


def test_fraction_only_for_transfer_never_exceeds_100_and_does_not_decrease():
    renderer = progress.SyncProgressRenderer(
        stream=io.StringIO(), render=True, first_render=0, tick=0.01
    )

    def percentage(line):
        match = re.search(r"(\d+) of (\d+) bytes \((\d+)%\)", line)
        assert match, line
        return int(match.group(3))

    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(
            phase="transfer",
            direction="push",
            scope="personal",
            scope_index=2,
            scope_count=2,
        )
        assert "scope 2 of 2" in renderer.line()
        reporter.transfer_progress(bytes_sent=0, bytes_total=1000)
        first = percentage(renderer.line())
        reporter.transfer_progress(bytes_sent=500, bytes_total=1000)
        second = percentage(renderer.line())
        reporter.transfer_progress(bytes_sent=1000, bytes_total=1000)
        third = percentage(renderer.line())
        reporter.transfer_progress(bytes_sent=5000, bytes_total=1000)  # never over 100%
        fourth = percentage(renderer.line())

    assert first <= second <= third == 100
    assert fourth == 100


# ---------------------------------------------------------------------------
# 2. rendering gating: TTY/env-forced on/off, and silence for a fast run.
# ---------------------------------------------------------------------------


def test_nothing_rendered_when_stderr_is_not_a_tty_and_env_override_is_unset(
    monkeypatch,
):
    monkeypatch.delenv(progress.SYNC_PROGRESS_ENV, raising=False)
    stream = io.StringIO()
    stream.isatty = lambda: False
    renderer = progress.SyncProgressRenderer(
        stream=stream, first_render=0.01, tick=0.01
    )
    assert renderer.enabled is False
    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="hello", direction="push")
        time.sleep(0.05)
    assert stream.getvalue() == ""


def test_rendering_happens_when_forced_on_even_without_a_tty(monkeypatch):
    monkeypatch.setenv(progress.SYNC_PROGRESS_ENV, "1")
    stream = io.StringIO()
    stream.isatty = lambda: False
    renderer = progress.SyncProgressRenderer(
        stream=stream, first_render=0.01, tick=0.01
    )
    assert renderer.enabled is True
    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="hello", direction="push")
        time.sleep(0.1)
    assert "hello" in stream.getvalue()


def test_rendering_is_forced_off_even_on_a_real_tty(monkeypatch):
    monkeypatch.setenv(progress.SYNC_PROGRESS_ENV, "0")
    stream = io.StringIO()
    stream.isatty = lambda: True
    renderer = progress.SyncProgressRenderer(
        stream=stream, first_render=0.01, tick=0.01
    )
    assert renderer.enabled is False


def test_nothing_rendered_for_a_run_faster_than_the_first_render_threshold():
    stream = io.StringIO()
    # A deliberately long threshold stands in for the real 0.3s default: the
    # run below finishes in well under a millisecond, so whether the
    # threshold is 0.3s or 5s, the property under test -- a fast run renders
    # nothing -- holds either way, without a flaky real-time race.
    renderer = progress.SyncProgressRenderer(
        stream=stream, render=True, first_render=5.0, tick=0.01
    )
    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="hello", direction="push")
    assert stream.getvalue() == ""


# ---------------------------------------------------------------------------
# 1. stdout is byte-identical with the reporter on and off; all progress
#    text goes to stderr.
# ---------------------------------------------------------------------------


def _slow_structured_run(
    peer, *, direction, db=None, user=None, lock_timeout=None, retries=2, reporter=None
):
    reporter = reporter or progress.NULL_REPORTER
    reporter.begin(peer=peer, direction=direction)
    reporter.phase(phase="hello", direction=direction)
    reporter.phase(
        phase="prepare",
        direction=direction,
        scope="personal",
        scope_index=1,
        scope_count=1,
    )
    reporter.export_table(table="sessions", rows=3)
    time.sleep(0.4)  # give a forced renderer's 0.3s first-render threshold time to fire
    reporter.end()
    return {"cleanup_pending": []}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    from agent_session_tools import sync

    config = {
        "database": {"path": str(tmp_path / "sessions.db")},
        "logging": {"path": str(tmp_path / "test.log"), "level": "WARNING"},
        "memory": {
            "default_scope": "personal",
            "projects": {
                "p": {"scope": "personal", "roots": [str(tmp_path / "personal")]}
            },
            "sync": {"node_id": "a", "peers": {"b": {"allowed_scopes": ["personal"]}}},
        },
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg_path))
    monkeypatch.setattr(sync, "_config", None)
    monkeypatch.setattr(coordinator, "run", _slow_structured_run)
    return sync


def test_structured_push_stdout_is_byte_identical_with_the_reporter_on_and_off(
    cli, monkeypatch
):
    from typer.testing import CliRunner

    monkeypatch.delenv(progress.SYNC_PROGRESS_ENV, raising=False)
    off = CliRunner().invoke(cli.app, ["push", "b"])
    assert off.exit_code == 0, off.output

    monkeypatch.setenv(progress.SYNC_PROGRESS_ENV, "1")
    on = CliRunner().invoke(cli.app, ["push", "b"])
    assert on.exit_code == 0, on.output

    assert off.stdout == on.stdout
    assert json.loads(off.stdout) == {"cleanup_pending": []}
    # Nothing progress-shaped ever reaches stdout, in either mode.
    assert "personal" not in off.stdout and "personal" not in on.stdout
    # Nothing is rendered without the forced env (stderr is not a real tty
    # under CliRunner); forcing it on renders something.
    assert "personal" not in off.stderr
    assert "personal" in on.stderr


# ---------------------------------------------------------------------------
# 5. last-measured durations: a second run shows the first run's duration
#    for the same phase; a corrupt or unwritable file never fails a run.
# ---------------------------------------------------------------------------


def test_second_run_shows_the_first_runs_duration_for_the_same_phase(
    tmp_path, monkeypatch
):
    path = tmp_path / "durations.json"
    monkeypatch.setattr(progress, "durations_path", lambda: path)

    first = progress.SyncProgressRenderer(
        stream=io.StringIO(), render=True, first_render=0, tick=0.01
    )
    with first as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="hello", direction="push")
        time.sleep(0.05)
        reporter.phase(phase="bind", direction="push")  # closes "hello"'s duration

    assert progress.last_duration("b", "push", None, "hello") == pytest.approx(
        0.05, abs=0.2
    )

    stream = io.StringIO()
    second = progress.SyncProgressRenderer(
        stream=stream, render=True, first_render=0, tick=0.01
    )
    with second as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="hello", direction="push")
        line = second.line()
    assert "last" in line


def test_corrupt_durations_file_does_not_fail_reading_or_recording(
    tmp_path, monkeypatch
):
    path = tmp_path / "durations.json"
    path.write_text("{not json")
    monkeypatch.setattr(progress, "durations_path", lambda: path)

    assert progress.read_durations() == {}
    assert progress.last_duration("b", "push", None, "hello") is None
    progress.record_duration("b", "push", None, "hello", 1.5)  # must not raise
    assert progress.last_duration("b", "push", None, "hello") == 1.5


def test_retry_does_not_record_the_aborted_phases_partial_duration(
    tmp_path, monkeypatch
):
    """A retry's aborted phase never completed -- the NEXT ``phase()`` call
    (the retried attempt's first action) must not record its elapsed time as
    if it were a genuine completed duration for that aborted phase."""
    path = tmp_path / "durations.json"
    monkeypatch.setattr(progress, "durations_path", lambda: path)

    renderer = progress.SyncProgressRenderer(
        stream=io.StringIO(), render=True, first_render=0, tick=0.01
    )
    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(
            phase="transfer",
            direction="push",
            scope="personal",
            scope_index=1,
            scope_count=1,
        )
        time.sleep(0.05)  # the attempt is refused almost immediately after
        reporter.retry(reason="Sender access changed", attempt=1)
        reporter.phase(phase="hello", direction="push")  # the retried attempt

    # No real "transfer" phase for this (peer, direction, scope) ever
    # completed -- the aborted one must not have left a bogus ~0.05s record.
    assert progress.last_duration("b", "push", "personal", "transfer") is None


def test_unwritable_durations_file_does_not_fail_the_run(tmp_path, monkeypatch):
    locked_dir = tmp_path / "ro"
    locked_dir.mkdir(mode=0o500)
    path = locked_dir / "nested" / "durations.json"
    monkeypatch.setattr(progress, "durations_path", lambda: path)
    try:
        progress.record_duration("b", "push", None, "hello", 1.5)  # must not raise
    finally:
        locked_dir.chmod(0o700)


# ---------------------------------------------------------------------------
# 6. remote wait: the reporter shows the remote operation name and a
#    heartbeat age that resets when a heartbeat arrives.
# ---------------------------------------------------------------------------

_HEARTBEAT_SERVER = (
    "import sys, time\n"
    "from agent_session_tools.replication import wire\n"
    "wire.HEARTBEAT_SECONDS = 0.05\n"  # set in the SERVER subprocess, not the test process
    "class Endpoint:\n"
    "    def call(self, operation, arguments):\n"
    "        if operation == 'slow':\n"
    "            time.sleep(0.5)\n"
    "        return {'answered': operation}\n"
    "    def check(self): pass\n"
    "    def before_result(self, operation, result): pass\n"
    "wire.serve(Endpoint(), 0, 1, timeout=30)\n"
)


def test_process_connection_reports_remote_call_start_heartbeats_and_finish():
    recorder = RecordingReporter()
    with closing(
        ProcessConnection(
            [sys.executable, "-I", "-c", _HEARTBEAT_SERVER],
            timeout=5,
            reporter=recorder,
        )
    ) as peer:
        peer.call("slow", {})

    names = [name for name, _ in recorder.calls]
    assert names[0] == "remote_call_started"
    assert names[0:].count("remote_heartbeat") >= 2, (
        "a 0.5s call with a 0.05s heartbeat interval should see several heartbeats"
    )
    assert names[-1] == "remote_call_finished"


def test_renderer_shows_remote_operation_and_a_heartbeat_age_that_resets():
    renderer = progress.SyncProgressRenderer(
        stream=io.StringIO(), render=True, first_render=0, tick=0.01
    )

    def heartbeat_age(line):
        match = re.search(r"last heartbeat ([\d.]+)s", line)
        assert match, line
        return float(match.group(1))

    with renderer as reporter:
        reporter.begin(peer="b", direction="push")
        reporter.phase(phase="prepare", direction="push")
        reporter.remote_call_started(operation="prepare")
        time.sleep(0.2)
        first_line = renderer.line()
        assert "remote: prepare" in first_line
        # No heartbeat has arrived yet: say so plainly, never invent an age.
        assert "last heartbeat none yet" in first_line

        reporter.remote_heartbeat()
        age_after = heartbeat_age(renderer.line())
        assert age_after < 0.1

        time.sleep(0.2)
        age_later = heartbeat_age(renderer.line())
        assert age_later > age_after

        reporter.remote_call_finished()
        assert "remote:" not in renderer.line()
