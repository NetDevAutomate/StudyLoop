"""Bounded, deadline-aware JSON frames over authenticated subprocess pipes."""

import json
import os
import select
import struct
import subprocess
import threading
import time
from typing import Any, Callable

from .policy import ReplicaError
from .progress import guarded
from .snapshot import MAX_METADATA_BYTES
from .staging import MAX_STAGED_BYTES

MARKER = "session-replica-stdio-v1"
# A frame carries one request or reply: at most a sealed metadata packet (an
# offer with its full manifest) or a snapshot body, whichever is larger.
MAX_FRAME = MAX_METADATA_BYTES + 1024 * 1024
# One connection carries a whole ``sync``: a staged body and its offer in each
# direction, and every frame read or written counts. The former 4 GiB budget
# equalled one staged body, so a sync of two 2 GB bodies (the work Mac and the
# Mac mini ``personal`` scopes on 2026-12-15) could not finish on one connection.
MAX_SESSION_BYTES = 2 * (MAX_STAGED_BYTES + MAX_METADATA_BYTES)
# A stream chunk holds at most ``stream.MAX_CHUNK_ROWS`` (1,024) rows, and each
# chunk is one request. A body at ``staging.MAX_STAGED_ROWS`` is about 2,000
# chunks, more when rows are large, and a ``sync`` streams one each way. 4,096
# was sized for the former 1,000,000-row bound.
MAX_REQUESTS = 8192
#: How often the server tells a waiting client that an operation is still
#: running. Well inside the 120 s idle deadline, and rare enough that the
#: frames cost nothing against the session byte budget.
HEARTBEAT_SECONDS = 15.0
#: The heartbeat frame. It carries no sequence and no result, so it can never
#: be mistaken for a reply; the client reads past it and resets its deadline.
_HEARTBEAT = {"working": True}


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate frame key")
        value[key] = item
    return value


class ConnectionEnded(ReplicaError):
    """The other side closed the stream part-way through (or before) a frame."""


class FrameTooLarge(ReplicaError):
    """A frame declares a length over ``MAX_FRAME``."""


class Frames:
    """Length-prefixed JSON frames over a pair of pipes, with an idle deadline.

    ``timeout`` bounds how long either side may wait for the OTHER side to make
    progress: a peer that stops reading or writing for that long fails the
    connection. It is not a budget for the whole exchange. The first content
    transfer between two real databases is hundreds of megabytes streamed in
    4 MiB chunks over ssh, and under a whole-connection budget of 120 s it
    failed at ~45 s of steady 4 MiB chunks with both sides healthy
    (2026-11-10). The exchange is bounded by ``MAX_SESSION_BYTES`` and
    ``MAX_REQUESTS`` instead; a peer that keeps answering may take as long as
    those allow.
    """

    def __init__(self, reader, writer, *, timeout: float = 120):
        self.reader, self.writer = reader, writer
        os.set_blocking(reader, False)
        os.set_blocking(writer, False)
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.transferred = 0
        #: Serialises writers: the server's heartbeat thread and its reply.
        self.lock = threading.Lock()

    def _progress(self):
        """The other side moved; it has another ``timeout`` to move again."""
        self.deadline = time.monotonic() + self.timeout

    def _wait(self, fd, *, write=False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ReplicaError("Replica connection deadline exceeded")
        ready = select.select(
            [] if write else [fd], [fd] if write else [], [], remaining
        )
        if not ready[1 if write else 0]:
            raise ReplicaError("Replica connection deadline exceeded")

    def _read(self, count, *, allow_eof=False):
        result = bytearray()
        while len(result) < count:
            self._wait(self.reader)
            try:
                chunk = os.read(self.reader, min(count - len(result), 65536))
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                if allow_eof and not result:
                    raise EOFError
                raise ConnectionEnded(
                    "Replica connection ended before a complete response"
                )
            result.extend(chunk)
            self._progress()
        return bytes(result)

    def _budget(self, size):
        self.transferred += size
        if size > MAX_FRAME:
            raise FrameTooLarge("Replica frame or connection byte limit exceeded")
        if self.transferred > MAX_SESSION_BYTES:
            raise ReplicaError("Replica frame or connection byte limit exceeded")

    def read(self, *, allow_eof=False):
        size = struct.unpack("!I", self._read(4, allow_eof=allow_eof))[0]
        self._budget(size)
        try:
            return json.loads(
                self._read(size),
                object_pairs_hook=_object,
                parse_constant=lambda _: (_ for _ in ()).throw(
                    ValueError("Nonfinite JSON")
                ),
            )
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ReplicaError("Malformed replica JSON frame") from exc

    def write(self, value, *, before_write=None):
        try:
            body = json.dumps(
                value, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        except (ValueError, TypeError, RecursionError) as exc:
            raise ReplicaError("Replica result is not bounded JSON") from exc
        self._budget(len(body))
        if before_write is not None:
            before_write()
        packet = memoryview(struct.pack("!I", len(body)) + body)
        while packet:
            self._wait(self.writer, write=True)
            try:
                written = os.write(self.writer, packet[:65536])
            except (BlockingIOError, InterruptedError):
                continue
            except BrokenPipeError as exc:
                raise ConnectionEnded(
                    "Replica connection ended before a complete response"
                ) from exc
            if not written:
                raise ReplicaError("Replica connection could not write a frame")
            packet = packet[written:]
            self._progress()


class ProcessConnection:
    """Only production transport constructs this with the validated SSH argv.

    A subprocess adapter is also used by isolated tests; it is not an authentication
    mechanism or a user-configurable replacement for SSH.
    """

    def __init__(self, command, *, timeout: float = 120, env=None, reporter=None):
        self.reporter = guarded(reporter)
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        assert self.process.stdout is not None and self.process.stdin is not None
        self.frames = Frames(
            self.process.stdout.fileno(), self.process.stdin.fileno(), timeout=timeout
        )
        self.sequence = 0
        self.before_send: Callable[[str, dict[str, Any]], None] | None = None
        # Raised instead of the bare "ended" error when the remote hangs up
        # before its first complete reply: nothing was negotiated, so the
        # cause is its setup (forced command, grant, db_path), which the
        # caller can name and this transport cannot.
        self.handshake_hint: str | None = None
        self._answered = False
        # The mirror of the server's heartbeat: while this side runs a long
        # local operation (a pull commits here, an ``unchanged`` digest walks a
        # 5 GB file) the server sits in ``frames.read`` and would hit its idle
        # deadline. These frames are written for the whole connection and do
        # not move this side's own deadline, which still measures the server.
        self._heartbeat = _Heartbeat(self.frames, refresh=False)
        self._heartbeat.__enter__()

    def call(self, operation, arguments):
        before_send = self.before_send
        self.sequence += 1
        if self.sequence > MAX_REQUESTS:
            raise ReplicaError("Replica request limit exceeded; retry remaining work")
        with self.frames.lock:
            # The deadline measures the server from the moment it is asked;
            # time this side spent in a local operation is not its silence.
            self.frames._progress()
            self.frames.write(
                {
                    "protocol": MARKER,
                    "sequence": self.sequence,
                    "operation": operation,
                    "arguments": arguments,
                },
                before_write=(lambda: before_send(operation, arguments))
                if before_send
                else None,
            )
        framed = False
        self.reporter.remote_call_started(operation=operation)
        try:
            reply = self.frames.read()
            while reply == _HEARTBEAT:
                # The server is still inside the operation (a 700 MB commit takes
                # minutes); each heartbeat has already moved the idle deadline.
                self.reporter.remote_heartbeat()
                framed = True
                reply = self.frames.read()
        except ConnectionEnded as exc:
            if self._answered or self.handshake_hint is None:
                raise
            raise ReplicaError(self.handshake_hint) from exc
        except FrameTooLarge as exc:
            # ``serve`` prints a startup refusal (no grant, db_path mismatch,
            # missing forced command) as text, and any four characters of text
            # read as a length far over the limit. Before the peer has sent a
            # single frame that is its setup, which the caller's hint names.
            if self._answered or framed or self.handshake_hint is None:
                raise
            raise ReplicaError(self.handshake_hint) from exc
        finally:
            self.reporter.remote_call_finished()
        self._answered = True
        if (
            not isinstance(reply, dict)
            or set(reply) != {"sequence", "ok", "result"}
            or reply["sequence"] != self.sequence
            or type(reply["ok"]) is not bool
        ):
            raise ReplicaError("Invalid replica response envelope")
        if not reply["ok"]:
            reason = refusal_reason(reply["result"])
            raise ReplicaError(
                f"Remote replica refused {operation}; no completion is claimed"
                + (f": {reason}" if reason else "")
            )
        return reply["result"]

    def close(self):
        self._heartbeat.__exit__(None, None, None)
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()


class _Heartbeat:
    """Write a heartbeat frame every ``HEARTBEAT_SECONDS`` while an operation runs.

    The server handles one request at a time and the client has nothing to do
    but wait for the reply; a receiver committing a 700 MB body says nothing
    for minutes, and under an idle deadline that silence is indistinguishable
    from a dead peer. A background thread writes ``_HEARTBEAT`` frames while
    the operation runs; the frame lock keeps a heartbeat and the reply from
    interleaving on the pipe. Stopped before the reply is written, so a reply
    is never preceded by a partial heartbeat.
    """

    def __init__(self, frames, *, refresh=True):
        self.frames = frames
        #: Whether writing a heartbeat moves this side's own deadline. The
        #: server's does (it is busy, not waiting); a client's must not, or a
        #: silent server would never be noticed.
        self.refresh = refresh
        self.stop = threading.Event()
        self.failed: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                with self.frames.lock:
                    if self.stop.is_set():
                        return
                    deadline = self.frames.deadline
                    if not self.refresh:
                        # Writing is bounded by the same deadline as reading;
                        # a heartbeat may always be written, and leaves the
                        # deadline where the server's last frame put it.
                        self.frames._progress()
                    self.frames.write(_HEARTBEAT)
                    if not self.refresh:
                        self.frames.deadline = deadline
            except (
                BaseException
            ) as exc:  # the client went away; the reply will fail too
                self.failed = exc
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


#: Longest refusal reason a server names and a client repeats.
MAX_REFUSAL_CHARS = 200


def refusal(exc):
    """The content-free reason a server may attach to an ``ok: false`` envelope.

    Only a ``ReplicaError`` qualifies: its messages are fixed literals and counts
    written for the peer to read, so repeating one names no row, path or body.
    Any other exception (sqlite, OSError, a bug) stays ``None``, as before, because
    its text can carry paths and values. The text must be one short printable line.
    """
    if not isinstance(exc, ReplicaError):
        return None
    text = str(exc)
    if (
        not text
        or len(text) > MAX_REFUSAL_CHARS
        or not text.isprintable()
        or not text.isascii()
    ):
        return None
    return {"refused": text}


def refusal_reason(result):
    """The reason a client may repeat from an ``ok: false`` envelope, or ``None``."""
    if not isinstance(result, dict) or set(result) != {"refused"}:
        return None
    text = result["refused"]
    if (
        not isinstance(text, str)
        or not text
        or len(text) > MAX_REFUSAL_CHARS
        or not text.isprintable()
        or not text.isascii()
    ):
        return None
    return text


def serve(endpoint, reader, writer, *, timeout=120):
    frames = Frames(reader, writer, timeout=timeout)
    sequence = 0
    while sequence < MAX_REQUESTS:
        try:
            request = frames.read(allow_eof=True)
        except EOFError:
            return
        if request == _HEARTBEAT:
            # The client is alive in a long local operation (a pull's commit);
            # reading it already moved this side's deadline. Not a request.
            continue
        sequence += 1
        if (
            not isinstance(request, dict)
            or set(request) != {"protocol", "sequence", "operation", "arguments"}
            or request["protocol"] != MARKER
            or type(request["sequence"]) is not int
            or request["sequence"] != sequence
        ):
            raise ReplicaError("Invalid replica request envelope")
        try:
            with _Heartbeat(frames):
                result = endpoint.call(request["operation"], request["arguments"])
                # Recheck immediately before encoding the result into transport bytes.
                endpoint.check()
        except Exception as exc:
            with frames.lock:
                frames.write(
                    {"sequence": sequence, "ok": False, "result": refusal(exc)}
                )
            raise ReplicaError("Replica request refused") from None
        with frames.lock:
            frames.write(
                {"sequence": sequence, "ok": True, "result": result},
                before_write=lambda: endpoint.before_result(
                    request["operation"], result
                ),
            )
    raise ReplicaError("Replica request limit exceeded")
