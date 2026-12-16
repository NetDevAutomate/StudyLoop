"""Serialise whole structured sync runs -- and ``serve``'s whole life -- per database.

Two ``session-sync`` runs against one SQLite WAL database refused each other
("Sender access changed during snapshot selection", "Accepted snapshot changed
before release") because the access-state revision counter each side pins is
global to the database: it is bumped by the control round of ANY peer's sync,
not only by writes that touch the offer in flight (docs/issues/0005, 0008,
0011). Those optimistic checks are correct and stay exactly as they are; this
module removes the race they were catching by never letting two structured
runs touch one database at the same time, instead of tightening the pin
further.

Follows the conventions of the export lock (:mod:`agent_session_tools.export_sessions`,
``export_lock``): an advisory ``flock`` held for a whole run, never unlinked (a
waiter may still be spinning on the old inode, and unlinking would let a
newcomer lock a fresh one), with the holder's pid and argv written into the
file so a waiter can name it. It is a SEPARATE file -- ``<realpath>.sync.lock``,
not ``.lock`` -- because a ``session-export`` and a ``session-sync`` run must
stay free to run concurrently; only two structured sync runs serialise against
each other.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import random
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..config_loader import get_db_path
from .policy import ReplicaError
from .progress import NULL_REPORTER, guarded

#: Seconds an initiator (``push``/``pull``/``sync``) waits for another
#: structured run on this database before giving up. Generous: the budget
#: covers however many peer-busy retries it takes, and a single exchange of a
#: large delta can itself take minutes (docs/issues/0011).
DEFAULT_LOCK_TIMEOUT = 900.0

#: Marker inside a refusal's text that lets an initiator recognise "the
#: remote's own run lock is held", as opposed to any other ``ReplicaError``,
#: and therefore release its own lock, back off and retry instead of aborting.
PEER_BUSY_MARKER = "Replica peer busy"


class SyncRunLocked(ReplicaError):
    """Another structured sync run still held the database's run lock at the deadline."""

    def __init__(self, holder: str, lock_path: Path, timeout: float) -> None:
        super().__init__(f"{holder} still holds {lock_path} after {timeout:g}s")
        self.holder = holder
        self.lock_path = lock_path
        self.timeout = timeout


def resolve_db_path(config: dict[str, Any], db: str | Path | None = None) -> Path:
    """The database file a structured run locks: an explicit ``--db``, else ``database.path``.

    Mirrors :class:`~agent_session_tools.replication.endpoint.Endpoint`'s own
    resolution exactly, but without opening the database -- the lock must be
    held before the first connection, including the read-only one ``Endpoint``
    opens in its constructor.
    """
    if db is not None:
        return Path(db).resolve()
    return get_db_path(config).expanduser().resolve()


def sync_lock_path(db_path: str | Path) -> Path:
    """The run lock beside one database: ``<realpath of db>.sync.lock``.

    The realpath, not whatever spelling a caller passed, so ``--db ./x.db``
    and ``--db /abs/x.db`` (or a symlink to it) still serialise against each
    other.
    """
    real = Path(os.path.realpath(db_path))
    return real.with_name(real.name + ".sync.lock")


def _describe_holder(fd: int) -> str:
    """Name the run holding the lock from its JSON record: ``session-sync push b (pid N)``."""
    try:
        text = os.pread(fd, 4096, 0).decode("utf-8", "replace").strip()
        record = json.loads(text) if text else {}
    except (OSError, ValueError):
        record = {}
    pid = record.get("pid")
    if not isinstance(pid, int):
        return "another session-sync run"
    argv = record.get("argv") or "session-sync"
    return f"{argv} (pid {pid})"


#: Longest holder description ``peer_busy_message`` embeds before truncating
#: it. A holder's argv is unbounded -- a real invocation adds ``--db``,
#: ``--lock-timeout``, a long hostname or path -- and the fixed prefix/suffix
#: around it is 73 characters, so this leaves headroom under
#: ``wire.MAX_REFUSAL_CHARS`` (200) no matter how long the holder's own text
#: is. Without a bound here, a realistic holder pushes the whole message
#: over that cap; ``wire.refusal`` drops an over-length ``ReplicaError``
#: message entirely rather than truncating it, so the client would see a
#: bare, reason-less refusal that ``is_peer_busy`` can never recognise --
#: silently defeating the release-lock/back-off/retry contract (design item 5).
_MAX_HOLDER_CHARS = 120


def peer_busy_message(holder: str) -> str:
    """The refusal text ``serve`` sends when it cannot take its own run lock.

    Bounded by ``_MAX_HOLDER_CHARS`` so the result always fits inside the
    wire's refusal-text cap, whatever the holder's own argv looks like.
    """
    if len(holder) > _MAX_HOLDER_CHARS:
        holder = holder[: _MAX_HOLDER_CHARS - 3] + "..."
    return f"{PEER_BUSY_MARKER}: {holder} is already running a structured sync on this database"


def is_peer_busy(exc: BaseException) -> bool:
    """True when ``exc`` is a remote refusal because the peer's own run lock was held."""
    return isinstance(exc, ReplicaError) and PEER_BUSY_MARKER in str(exc)


#: Fixed size every holder record is padded to. A writer never truncates the
#: file (``os.ftruncate`` then ``os.pwrite`` leaves a window where a
#: concurrent reader can see a 0-byte file); instead every write -- the first
#: and every later phase update -- pwrites this many bytes in one syscall, so
#: the file's length never changes and a reader that lands mid-write sees
#: either the old record or the new one, trailing-space-padded, never a torn
#: mix of both lengths. ``status``'s reader still retries a read that fails
#: to parse (belt and suspenders; see ``_read_holder_record``).
_HOLDER_BUFFER = 4096

#: ``status``'s phase-update throttle (design item E): at most one write to
#: the holder record per second while a run is in progress.
_PHASE_UPDATE_MIN_INTERVAL = 1.0


def _encode_holder(record: dict) -> bytes:
    body = json.dumps(record).encode()
    if len(body) >= _HOLDER_BUFFER:  # pragma: no cover - argv is bounded elsewhere
        body = body[: _HOLDER_BUFFER - 1]
    return body.ljust(_HOLDER_BUFFER, b" ")


def _write_holder(fd: int, *, phase: str) -> dict:
    argv = " ".join([Path(sys.argv[0]).name or "session-sync", *sys.argv[1:]])
    now = time.time()
    record = {
        "pid": os.getpid(),
        "argv": argv,
        "started": now,
        "phase": phase,
        "updated": now,
    }
    os.pwrite(fd, _encode_holder(record), 0)
    return record


def _phase_updater(fd: int, record: dict) -> Callable[[str], None]:
    """A throttled, best-effort updater for the holder record's ``phase`` field.

    Returned to the caller of :func:`sync_run_lock` (and wired automatically
    into a :class:`~agent_session_tools.replication.progress.Reporter` via
    ``attach_lock_updater``) so a long run's current phase is visible to
    ``session-sync status`` in another terminal, not just the phase it
    started in.
    """
    state = {"last_write": 0.0}

    def update(phase: str) -> None:
        now = time.time()
        if now - state["last_write"] < _PHASE_UPDATE_MIN_INTERVAL:
            return
        record["phase"] = phase
        record["updated"] = now
        os.pwrite(fd, _encode_holder(record), 0)
        state["last_write"] = now

    return update


@contextmanager
def sync_run_lock(
    db_path: str | Path,
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    phase: str = "run",
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    reporter=NULL_REPORTER,
) -> Iterator[Callable[[str], None]]:
    """Hold one database's structured-sync run lock for the scope ``phase`` names.

    ``timeout=0`` makes this a single non-blocking attempt -- what ``serve``
    needs: it must never wait on a remote peer's run while that peer waits on
    it, or two peers syncing to each other at once would deadlock each other's
    waits. A positive timeout polls a non-blocking ``flock`` so the wait can be
    bounded and the holder named; the kernel releases the lock when its holder
    exits however it exits (crash, SIGKILL, normal return), so there is no
    stale lock to age out, no ``--force`` and no ``--no-lock``. The file is
    never unlinked: a waiter may still be spinning on the old inode.

    The descriptor is marked non-inheritable so a child spawned while this
    lock is held (the ssh subprocess behind a connection) never keeps it
    locked after this process releases it or dies.
    """
    reporter = guarded(reporter)
    lock_path = sync_lock_path(db_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    os.set_inheritable(fd, False)
    try:
        deadline = monotonic() + timeout
        announced = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                holder = _describe_holder(fd)
                if monotonic() >= deadline:
                    raise SyncRunLocked(holder, lock_path, timeout) from None
                reporter.lock_wait(
                    holder=holder,
                    elapsed=monotonic() - (deadline - timeout),
                    timeout=timeout,
                )
                if not announced:
                    print(
                        f"waiting for {holder} to finish (up to {timeout:g}s)...",
                        file=sys.stderr,
                        flush=True,
                    )
                    announced = True
                sleep(0.2)
        record = _write_holder(fd, phase=phase)
        update = _phase_updater(fd, record)
        reporter.attach_lock_updater(update)
        yield update
    finally:
        os.close(fd)


def full_jitter(
    attempt: int,
    *,
    base: float = 1.0,
    cap: float = 8.0,
    rand: Callable[[], float] = random.random,
) -> float:
    """AWS "full jitter" backoff: ``uniform(0, min(cap, base * 2**attempt))``."""
    return rand() * min(cap, base * (2**attempt))


def run_locked(
    db_path: str | Path,
    body: Callable[[], Any],
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    phase: str = "run",
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    rand: Callable[[], float] = random.random,
    reporter=NULL_REPORTER,
) -> Any:
    """Run ``body`` under ``db_path``'s run lock; retry on a peer-busy refusal.

    ``body`` opens whatever connections one structured exchange needs and
    performs it. A peer-busy refusal means the remote's OWN run lock was held
    and it wrote nothing; on that refusal only, this releases the LOCAL lock
    first (by letting the ``with sync_run_lock(...)`` block below exit
    normally), then backs off, then retries from scratch. It never waits on a
    remote lock while holding the local one -- holding both is exactly how two
    peers syncing to each other at the same moment would deadlock each other's
    waits.

    Any other exception, including :class:`SyncRunLocked` from the local wait
    itself, propagates immediately without retrying.
    """
    deadline = monotonic() + timeout
    attempt = 0
    while True:
        remaining = max(deadline - monotonic(), 0.0)
        busy: ReplicaError | None = None
        with sync_run_lock(
            db_path,
            timeout=remaining,
            phase=phase,
            sleep=sleep,
            monotonic=monotonic,
            reporter=reporter,
        ):
            try:
                return body()
            except ReplicaError as exc:
                if not is_peer_busy(exc):
                    raise
                busy = exc
        # The `with` block above has exited normally (we caught the busy
        # exception inside it), so the local lock is already released here.
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise busy
        sleep(full_jitter(attempt, rand=rand))
        attempt += 1


# ---------------------------------------------------------------------------
# ``session-sync status`` (design item E): a non-blocking peek at the lock
# ---------------------------------------------------------------------------


def pid_alive(pid: Any) -> bool | None:
    """Whether ``pid`` names a live process, or ``None`` when it cannot be a pid at all."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _read_holder_record(fd: int) -> dict[str, Any] | None:
    """Best-effort read of the holder record, tolerant of a write in progress.

    A writer never shrinks the file (see ``_encode_holder``), but a reader
    can still land between two ``pwrite`` calls on some filesystems; retry a
    few times on a short delay rather than report a holder as absent because
    of one unlucky read.
    """
    for _ in range(5):
        try:
            raw = os.pread(fd, _HOLDER_BUFFER, 0).rstrip(b" \x00").decode("utf-8")
        except OSError:
            return None
        if not raw:
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            time.sleep(0.01)
            continue
        if isinstance(record, dict):
            return record
        return None
    return None


def read_holder_status(
    db_path: str | Path, *, now: Callable[[], float] = time.time
) -> dict[str, Any]:
    """Whether a structured sync run currently holds ``db_path``'s run lock.

    Never blocks: a non-blocking SHARED ``flock`` attempt either succeeds
    (nobody holds the exclusive run lock right now -- any record left in the
    file is from a past, finished run and is reported as free, never as a
    stale holder) or fails with ``EAGAIN`` (someone does hold it, and the
    kernel guarantees that holder is alive right now, since a crashed or
    killed process's flock is released automatically). Disturbs a genuine
    waiter by at most the one poll that coincides with this call's own very
    brief shared hold.
    """
    lock_path = sync_lock_path(db_path)
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return {"held": False}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            record = _read_holder_record(fd) or {}
            started = record.get("started")
            updated = record.get("updated", started)
            current = now()
            pid = record.get("pid")
            return {
                "held": True,
                "pid": pid,
                "argv": record.get("argv"),
                "phase": record.get("phase"),
                "pid_alive": pid_alive(pid),
                "elapsed": (current - started)
                if isinstance(started, (int, float))
                else None,
                "since_update": (current - updated)
                if isinstance(updated, (int, float))
                else None,
            }
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return {"held": False}
    finally:
        os.close(fd)
