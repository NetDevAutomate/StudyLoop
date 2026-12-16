"""Progress reporting for a structured sync run: a Reporter a caller injects.

``replication`` stays silent unless a caller passes a reporter: every seam a
structured run touches (the run lock's wait, each coordinator step, the local
export) takes an optional ``reporter`` that defaults to :data:`NULL_REPORTER`,
so nothing changes for a caller that does not ask for progress -- the MCP
server, library callers, and the existing test suite all construct these
objects with no reporter at all.

Rendering -- deciding WHETHER and HOW to put this on a terminal -- is a
separate concern, :class:`SyncProgressRenderer` below. It follows the
stderr/TTY/env conventions ``load_indicator.PhaseIndicator`` already
established for exactly this reason: the owner explicitly rejected invented
percentages (see the E-A9 note in ``load_indicator.py``), so this renderer
never shows one for an export or a remote wait, only for a transfer's
bytes-sent-of-sealed and for "scope k of n", both of which are real counts.

docs/issues/0013 has the full design and what is deliberately not done.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import IO, Callable, Protocol, cast

from ..load_indicator import (
    FIRST_RENDER_SECONDS,
    TICK_SECONDS,
    _rendering_enabled,
    state_dir,
)

#: ``1`` forces rendering even when stderr is a pipe; ``0`` forces it off --
#: same on/off semantics as ``load_indicator.INDICATOR_ENV``.
SYNC_PROGRESS_ENV = "STUDYLOOP_SYNC_PROGRESS"

DURATIONS_RELPATH = "sync-phase-durations.json"
_RECORD_VERSION = 1


class Reporter(Protocol):
    """Everything a structured sync run tells a progress observer.

    Every method is fire-and-forget: a reporter must never be allowed to fail
    the sync it is observing. :class:`NullReporter` answers every one of
    these with nothing at all, which is also the contract any implementation
    should uphold (catch and drop its own rendering errors).
    """

    def begin(self, *, peer: str, direction: str) -> None: ...

    def end(self) -> None: ...

    def attach_lock_updater(self, update: Callable[[str], None]) -> None: ...

    def lock_wait(self, *, holder: str, elapsed: float, timeout: float) -> None: ...

    def phase(
        self,
        *,
        phase: str,
        direction: str | None = None,
        scope: str | None = None,
        scope_index: int | None = None,
        scope_count: int | None = None,
    ) -> None: ...

    def export_table(self, *, table: str, rows: int) -> None: ...

    def export_closure(self) -> None: ...

    def export_sealed(self, *, rows: int, bytes: int) -> None: ...

    def transfer_progress(
        self, *, bytes_sent: int, bytes_total: int | None
    ) -> None: ...

    def remote_call_started(self, *, operation: str) -> None: ...

    def remote_heartbeat(self) -> None: ...

    def remote_call_finished(self) -> None: ...

    def retry(self, *, reason: str, attempt: int) -> None: ...


class NullReporter:
    """Does nothing; the default everywhere, so replication stays silent."""

    def begin(self, **_kwargs) -> None:
        pass

    def end(self) -> None:
        pass

    def attach_lock_updater(self, update) -> None:
        pass

    def lock_wait(self, **_kwargs) -> None:
        pass

    def phase(self, **_kwargs) -> None:
        pass

    def export_table(self, **_kwargs) -> None:
        pass

    def export_closure(self) -> None:
        pass

    def export_sealed(self, **_kwargs) -> None:
        pass

    def transfer_progress(self, **_kwargs) -> None:
        pass

    def remote_call_started(self, **_kwargs) -> None:
        pass

    def remote_heartbeat(self) -> None:
        pass

    def remote_call_finished(self) -> None:
        pass

    def retry(self, **_kwargs) -> None:
        pass


#: The shared no-op instance every seam defaults to.
NULL_REPORTER: Reporter = NullReporter()


class _GuardedReporter:
    """Wraps any ``Reporter`` so a bug in it can never fail or corrupt the
    sync it only observes.

    The ``Reporter`` protocol's own docstring declares every method
    "fire-and-forget" and says an implementation should "catch and drop its
    own rendering errors" -- but nothing enforced that structurally: a
    reporter whose ``phase()`` (or any other method) raises propagated
    straight out of ``coordinator.synchronize``/``run_lock.sync_run_lock``/
    the local export and failed the whole sync. This proxy catches and
    drops every exception from every call instead of trusting each of the
    (potentially many, caller-supplied) ``Reporter`` implementations to
    guard itself at every one of its own call sites.
    """

    __slots__ = ("_inner",)

    def __init__(self, inner: Reporter) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        method = getattr(self._inner, name)

        def _safe(*args, **kwargs):
            try:
                return method(*args, **kwargs)
            except Exception:
                return None

        return _safe


def guarded(reporter: Reporter | None) -> Reporter:
    """``reporter``, wrapped so none of its methods can ever raise into a sync.

    Idempotent and cheap: ``None`` and :data:`NULL_REPORTER` pass through
    unchanged (nothing to guard -- ``NullReporter`` already does nothing),
    and an already-guarded reporter is never wrapped twice. Call this at
    every seam a CALLER-SUPPLIED reporter enters the replication package
    (``Endpoint``, ``ProcessConnection``, ``coordinator.synchronize``,
    ``coordinator.run``, ``run_lock.sync_run_lock``) rather than trusting
    every ``Reporter`` implementation to be exception-safe on its own.
    """
    if reporter is None:
        return NULL_REPORTER
    if reporter is NULL_REPORTER or isinstance(reporter, _GuardedReporter):
        return reporter
    # ``_GuardedReporter`` satisfies ``Reporter`` structurally at RUNTIME --
    # every attribute access resolves through ``__getattr__`` to a safe
    # proxy for the matching method on ``reporter`` -- but a static
    # Protocol check cannot see through a dynamic ``__getattr__``.
    return cast(Reporter, _GuardedReporter(reporter))


# ---------------------------------------------------------------------------
# Last-measured phase durations (design item C)
# ---------------------------------------------------------------------------


def durations_path() -> Path:
    """Where sync phase durations are persisted: ``load_indicator``'s own state dir.

    Reuses ``load_indicator.state_dir()`` rather than re-resolving
    ``state_dir:``/``STUDYLOOP_STATE_DIR``/the hardcoded default a second
    time; a different filename (``DURATIONS_RELPATH`` here, not
    ``encoder-load-durations.json``) keeps the two receipts apart in one
    shared directory.
    """
    return state_dir() / DURATIONS_RELPATH


def _duration_key(peer: str, direction: str, scope: str | None, phase: str) -> str:
    return "|".join([peer, direction, scope or "", phase])


def read_durations() -> dict[str, float]:
    """Every persisted ``(peer, direction, scope, phase)`` duration.

    A missing, corrupt or unreadable file is never an error -- this data only
    decorates a progress line, never worth failing a sync over.
    """
    try:
        raw = json.loads(durations_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("version") != _RECORD_VERSION:
        return {}
    durations = raw.get("durations")
    if not isinstance(durations, dict):
        return {}
    result: dict[str, float] = {}
    for key, value in durations.items():
        if not isinstance(key, str):
            continue
        try:
            result[key] = float(value)
        except (TypeError, ValueError):
            continue
    return result


def last_duration(
    peer: str, direction: str, scope: str | None, phase: str
) -> float | None:
    """The last measured duration of this exact ``(peer, direction, scope, phase)``."""
    return read_durations().get(_duration_key(peer, direction, scope, phase))


def record_duration(
    peer: str, direction: str, scope: str | None, phase: str, seconds: float
) -> None:
    """Persist one measured phase duration, replacing any previous one for the same key.

    Best-effort and atomic (temp file + ``os.replace``), matching
    ``load_indicator.record_load``'s own convention: never allowed to raise
    into a sync.
    """
    try:
        durations = read_durations()
        durations[_duration_key(peer, direction, scope, phase)] = float(seconds)
        payload = {"version": _RECORD_VERSION, "durations": durations}
        path = durations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        return  # a progress note is never worth failing a sync over


# ---------------------------------------------------------------------------
# Rendering (design item B)
# ---------------------------------------------------------------------------


class _State:
    """Mutable snapshot the ticker renders; all access is through the renderer's lock."""

    def __init__(self) -> None:
        self.peer: str | None = None
        self.direction: str | None = None
        self.phase: str | None = None
        self.scope: str | None = None
        self.scope_index: int | None = None
        self.scope_count: int | None = None
        self.phase_started: float | None = None
        self.last_duration: float | None = None
        self.export_table: str | None = None
        self.export_rows = 0
        self.sealed_rows: int | None = None
        self.sealed_bytes: int | None = None
        self.bytes_sent: int | None = None
        self.bytes_total: int | None = None
        self.remote_op: str | None = None
        self.remote_started: float | None = None
        self.last_heartbeat: float | None = None
        self.lock_holder: str | None = None
        self.lock_elapsed: float | None = None
        self.lock_timeout: float | None = None

    def reset_phase_counters(self) -> None:
        self.export_table = None
        self.export_rows = 0
        self.sealed_rows = self.sealed_bytes = None
        self.bytes_sent = self.bytes_total = None
        self.remote_op = self.remote_started = self.last_heartbeat = None

    def render(self, *, now: float) -> str:
        if self.lock_holder is not None:
            timeout = self.lock_timeout if self.lock_timeout is not None else 0.0
            elapsed = self.lock_elapsed if self.lock_elapsed is not None else 0.0
            return (
                f"session-sync: waiting for {self.lock_holder} "
                f"({elapsed:.1f}s of {timeout:g}s)..."
            )
        if self.phase is None:
            return ""
        head = [part for part in (self.peer, self.direction) if part]
        if self.scope_index is not None and self.scope_count is not None:
            label = f"scope {self.scope_index} of {self.scope_count}"
            if self.scope:
                label += f" ({self.scope})"
            head.append(label)
        head.append(self.phase)
        elapsed = now - self.phase_started if self.phase_started is not None else 0.0
        tail = [f"{elapsed:.1f}s"]
        if self.last_duration is not None:
            tail.append(f"last {self.last_duration:.1f}s")
        if self.remote_op is not None:
            remote_elapsed = now - (self.remote_started or now)
            age = (
                f"{now - self.last_heartbeat:.1f}s"
                if self.last_heartbeat is not None
                else "none yet"
            )
            tail.append(
                f"remote: {self.remote_op} ({remote_elapsed:.1f}s, "
                f"last heartbeat {age})"
            )
        elif self.sealed_bytes is not None:
            tail.append(f"sealed {self.sealed_rows} rows, {self.sealed_bytes} bytes")
        elif self.export_table is not None:
            tail.append(f"{self.export_table}: {self.export_rows} rows")
        elif self.bytes_total:
            sent = min(self.bytes_sent or 0, self.bytes_total)
            tail.append(
                f"{sent} of {self.bytes_total} bytes ({sent / self.bytes_total:.0%})"
            )
        elif self.bytes_sent is not None:
            tail.append(f"{self.bytes_sent} bytes sent")
        return " ".join(head) + ": " + ", ".join(tail)


class SyncProgressRenderer:
    """A timer-driven stderr reporter for one structured sync run.

    Use as a context manager around the whole CLI invocation::

        with SyncProgressRenderer() as reporter:
            result = coordinator.run(peer, direction=direction, reporter=reporter)

    Rendered only when ``stream`` is a TTY, unless :data:`SYNC_PROGRESS_ENV`
    forces it on or off (reusing ``load_indicator._rendering_enabled``).
    Nothing is written before ``first_render`` seconds -- a fast run stays
    silent, like ``PhaseIndicator`` -- and a background ticker re-renders
    every ``tick`` seconds so elapsed time visibly advances during one long
    blocking call. stdout is never touched.
    """

    def __init__(
        self,
        *,
        stream: IO[str] | None = None,
        render: bool | None = None,
        first_render: float = FIRST_RENDER_SECONDS,
        tick: float = TICK_SECONDS,
    ) -> None:
        self._stream: IO[str] | None = sys.stderr if stream is None else stream
        self._first_render = first_render
        self._tick = tick
        self.enabled = _rendering_enabled(
            render, self._stream, env_var=SYNC_PROGRESS_ENV
        )
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._wrote = False
        self._width = 0
        self._finished = False
        self._state = _State()
        self._lock_update: Callable[[str], None] | None = None

    # -- lifecycle ----------------------------------------------------

    def start(self) -> SyncProgressRenderer:
        if self.enabled:
            self._thread = threading.Thread(
                target=self._tick_loop, name="sync-progress-indicator", daemon=True
            )
            self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1)
        with self._lock:
            self._finished = True
            if self._wrote and self._stream is not None:
                try:
                    self._stream.write("\n")
                    self._stream.flush()
                except (OSError, ValueError):  # pragma: no cover - closed pipe
                    pass

    def __enter__(self) -> SyncProgressRenderer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- Reporter protocol ----------------------------------------------

    def begin(self, *, peer: str, direction: str) -> None:
        with self._lock:
            self._state.peer, self._state.direction = peer, direction

    def end(self) -> None:
        with self._lock:
            self._record_current_phase_duration()

    def attach_lock_updater(self, update: Callable[[str], None]) -> None:
        self._lock_update = update

    def lock_wait(self, *, holder: str, elapsed: float, timeout: float) -> None:
        with self._lock:
            self._state.lock_holder = holder
            self._state.lock_elapsed = elapsed
            self._state.lock_timeout = timeout

    def _record_current_phase_duration(self) -> None:
        state = self._state
        if (
            state.peer
            and state.direction
            and state.phase
            and state.phase_started is not None
        ):
            record_duration(
                state.peer,
                state.direction,
                state.scope,
                state.phase,
                time.monotonic() - state.phase_started,
            )

    def phase(
        self,
        *,
        phase: str,
        direction: str | None = None,
        scope: str | None = None,
        scope_index: int | None = None,
        scope_count: int | None = None,
    ) -> None:
        with self._lock:
            self._record_current_phase_duration()
            state = self._state
            state.lock_holder = None
            if direction is not None:
                state.direction = direction
            state.phase = phase
            state.scope = scope
            state.scope_index = scope_index
            state.scope_count = scope_count
            state.phase_started = time.monotonic()
            state.last_duration = (
                last_duration(state.peer, state.direction, scope, phase)
                if state.peer and state.direction
                else None
            )
            state.reset_phase_counters()
        self._notify_lock_phase(phase)

    def _notify_lock_phase(self, phase: str) -> None:
        update = self._lock_update
        if update is None:
            return
        try:
            update(phase)
        except OSError:  # pragma: no cover - a status note is never fatal
            pass

    def export_table(self, *, table: str, rows: int) -> None:
        with self._lock:
            self._state.export_table, self._state.export_rows = table, rows

    def export_closure(self) -> None:
        with self._lock:
            self._state.export_table = "closure validation"

    def export_sealed(self, *, rows: int, bytes: int) -> None:
        with self._lock:
            self._state.sealed_rows, self._state.sealed_bytes = rows, bytes

    def transfer_progress(self, *, bytes_sent: int, bytes_total: int | None) -> None:
        with self._lock:
            self._state.bytes_sent, self._state.bytes_total = bytes_sent, bytes_total

    def remote_call_started(self, *, operation: str) -> None:
        with self._lock:
            self._state.remote_op = operation
            self._state.remote_started = time.monotonic()
            self._state.last_heartbeat = None
        self._notify_lock_phase(f"remote: {operation}")

    def remote_heartbeat(self) -> None:
        with self._lock:
            self._state.last_heartbeat = time.monotonic()

    def remote_call_finished(self) -> None:
        with self._lock:
            self._state.remote_op = None
            self._state.remote_started = None
            self._state.last_heartbeat = None

    def retry(self, *, reason: str, attempt: int) -> None:
        """One unconditional stderr line naming the refusal (design item F).

        Unlike the ticker-driven status line, this is always written
        (matching ``run_lock``'s own unconditional "waiting for ..." line):
        a retry is an event worth knowing about even when progress rendering
        itself is disabled.
        """
        with self._lock:
            # The aborted attempt's current phase never completed -- clear
            # it so the next ``phase()`` call (the retried attempt's first
            # action) does not record ITS elapsed time as if it were a
            # genuine completed duration for whatever phase this attempt
            # was in when it was refused.
            state = self._state
            state.phase = None
            state.phase_started = None
            state.reset_phase_counters()
        if self._stream is None:
            return
        with self._lock:
            try:
                if self._wrote:
                    self._stream.write("\n")
                self._stream.write(
                    f"session-sync: retrying (attempt {attempt}) after refusal: {reason}\n"
                )
                self._stream.flush()
            except (OSError, ValueError):  # pragma: no cover - closed pipe
                self._stream = None
                return
            self._wrote = False
            self._width = 0

    # -- rendering -------------------------------------------------------

    def line(self) -> str:
        with self._lock:
            return self._state.render(now=time.monotonic())

    def _tick_loop(self) -> None:
        if self._stop.wait(self._first_render):
            return  # finished before the threshold: stay silent
        while True:
            self._write(self.line())
            if self._stop.wait(self._tick):
                return

    def _write(self, line: str) -> None:
        if not line:
            return
        with self._lock:
            if self._finished or self._stream is None:
                return
            self._width = max(self._width, len(line))
            padded = line.ljust(self._width)
            try:
                self._stream.write(f"\r{padded}")
                self._stream.flush()
            except (OSError, ValueError):  # pragma: no cover - closed pipe
                self._stream = None
                return
            self._wrote = True


__all__ = [
    "DURATIONS_RELPATH",
    "SYNC_PROGRESS_ENV",
    "NULL_REPORTER",
    "NullReporter",
    "Reporter",
    "SyncProgressRenderer",
    "durations_path",
    "guarded",
    "last_duration",
    "read_durations",
    "record_duration",
]
