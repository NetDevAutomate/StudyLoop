"""Recover metadata, exchange both control directions, then move scoped content."""

from contextlib import closing
import time

from ..config_loader import load_config
from . import fence, ledger, permissions, run_lock, ssh
from .endpoint import Endpoint, SCOPES
from .policy import ReplicaError, negotiate
from .progress import NULL_REPORTER, guarded

MAX_RECOVERY = 256
MAX_PERMISSION_STEPS = 256

#: Default bound for design item F's bounded automatic re-run: a retryable
#: refusal re-runs the whole ``synchronize`` from the top on a new connection
#: this many times before giving up with the last refusal. 0 disables retry.
DEFAULT_RETRIES = 2

#: The optimistic refusals a crossed structured run (0005, 0008) can
#: legitimately hit -- unchanged, exactly as strict as they always were. A
#: substring check on the exception text recognises both a LOCAL raise and a
#: REMOTE refusal reported back through ``wire.ProcessConnection.call``'s
#: "...: <reason>" suffix, the same trick ``run_lock.is_peer_busy`` already
#: uses for its own marker.
#:
#: Deliberately EXCLUDES the two "Sender configuration changed..." refusals
#: (snapshot.py's and ledger.py's): those fire when an OPERATOR edits a
#: peer's sync policy mid-run (``PeerPolicy.from_config(config, peer.peer) !=
#: peer``), not when a second structured run races this one on the content --
#: a different root cause an automatic retry cannot fix, and one the operator
#: should see rather than have silently retried and hidden behind one stderr
#: line.
_RETRYABLE_REFUSALS = (
    "Sender access changed during snapshot selection",
    "Sender state changed after negotiation",
    "Sender state changed while preparing offer",
    "Accepted snapshot changed before release",
)


def _is_retryable_refusal(exc):
    """True for the optimistic refusals design item F re-runs, local or remote-reported."""
    if not isinstance(exc, ReplicaError):
        return False
    text = str(exc)
    return any(marker in text for marker in _RETRYABLE_REFUSALS)


def _recover(sender, receiver):
    after = None
    counts = {"receipts": 0, "superseded": 0, "retired": 0}
    for _ in range(MAX_RECOVERY):
        identity = sender.call("outgoing_next", {"after": after})["offer_id"]
        if identity is None:
            return counts
        status = receiver.call("offer_status", {"offer_id": identity})
        result = sender.call("recover", {"offer_id": identity, "status": status})
        counts[
            "receipts"
            if result.get("recovered_receipt")
            else "retired"
            if result.get("retired")
            else "superseded"
        ] += 1
        after = identity
    raise ReplicaError("Recovery round limit reached; retry remaining durable work")


def _control_round(left, right):
    pending = []
    steps = 0
    for sender, receiver in ((left, right), (right, left)):
        sent, received = sender.call("heads", {}), receiver.call("heads", {})
        for scope in SCOPES:
            first, last = received["in"][scope], sent["out"][scope]
            if first > last:
                raise ReplicaError("Receiver has permission history absent from sender")
            # Revisit the latest existing withdrawal too, so pending canonical
            # cleanup can finish after readers or quarantine recovery unblock it.
            for generation in range(max(1, first), last + 1):
                steps += 1
                if steps > MAX_PERMISSION_STEPS:
                    raise ReplicaError(
                        "Permission reconciliation bound reached; retry remaining work"
                    )
                packet = sender.call(
                    "permission", {"scope": scope, "generation": generation}
                )
                receipt = receiver.call("apply_permission", {"packet": packet})
                result = sender.call("ack_permission", {"receipt": receipt})
                if not result["acknowledged"] and generation == last:
                    pending.append(
                        {"kind": "permission", "scope": scope, "generation": generation}
                    )
        packet = sender.call("retirements", {})
        receipt = receiver.call("apply_retirements", {"packet": packet})
        result = sender.call("ack_retirements", {"receipt": receipt})
        if not result["acknowledged"]:
            pending.append({"kind": "retirement", "batch_id": packet["id"]})
    left_ready = left.call("ready", {"remote_heads": right.call("heads", {})})
    right_ready = right.call("ready", {"remote_heads": left.call("heads", {})})
    return pending, left_ready["controls_reconciled"] and right_ready[
        "controls_reconciled"
    ]


def _controls(left, right):
    for _ in range(8):
        pending, ready = _control_round(left, right)
        if ready:
            return pending
    raise ReplicaError("Controls kept changing; retry before transferring content")


def _stream_transfer(sender, receiver, offer, *, reporter=NULL_REPORTER):
    from .stream import Outgoing
    from .wire import MAX_REQUESTS

    # ``bytes_total`` (the transfer's fraction denominator, design item B) is
    # only knowable here without any wire change when THIS process holds the
    # sender's own staged snapshot in memory -- i.e. ``sender`` is the local
    # ``Endpoint``, never the ssh-connected ``ProcessConnection`` on the other
    # side of a pull. When it is not locally knowable, no fraction is shown
    # (never invent one); bytes sent is still reported on its own.
    bytes_total = None
    try:
        header = sender.call("stream_open", {"offer": offer})
        outgoing = getattr(sender, "outgoing", None)
        # ``bytes_total`` must be measured the SAME way ``bytes_sent`` below
        # accumulates -- the wire's own per-chunk encoding (the
        # sequence/table/rows/last wrapper, repeated per chunk), not
        # ``StagedSnapshot.encoded_bytes``'s whole-object canonical encoding,
        # which omits that per-chunk overhead entirely and adds header
        # fields no chunk ever carries. Mixing the two representations let
        # the displayed fraction overshoot 100% before the transfer actually
        # finished, or never reach it once it had. ``Outgoing.wire_size``
        # reuses the identical chunking ``next()`` itself drives (a
        # throwaway second pass, gated on an active reporter so a caller
        # with none pays nothing extra for it) so it can never drift out of
        # step with what is actually sent.
        if reporter is not NULL_REPORTER and isinstance(outgoing, Outgoing):
            try:
                bytes_total = outgoing.wire_size()
            except Exception:
                bytes_total = None
        bytes_sent = 0
        reporter.transfer_progress(bytes_sent=bytes_sent, bytes_total=bytes_total)
        started = receiver.call(
            "stream_start", {"offer_id": offer["id"], "header": header}
        )
        if "receipt" in started:
            receipt = started["receipt"]
        else:
            from ..context.store import _json

            for sequence in range(MAX_REQUESTS):
                chunk = sender.call(
                    "stream_next", {"offer_id": offer["id"], "sequence": sequence}
                )
                if chunk is None:
                    break
                bytes_sent += len(_json(chunk).encode())
                reporter.transfer_progress(
                    bytes_sent=bytes_sent, bytes_total=bytes_total
                )
                receiver.call(
                    "stream_receive", {"offer_id": offer["id"], "chunk": chunk}
                )
            else:
                raise ReplicaError("Content stream exceeded its frame bound")
            receipt = receiver.call("stream_commit", {"offer_id": offer["id"]})
    except BaseException:
        # The original refusal or transport failure remains the reported error.
        # Connection owners also close staging on process exit/connection close.
        for endpoint in (sender, receiver):
            try:
                endpoint.call("stream_close", {})
            except Exception:
                pass
        raise
    sender.call("stream_close", {})
    receiver.call("stream_close", {})
    return receipt


def _report_release_outcome(sender, reporter, scope_kwargs):
    """Report which path release just took (docs/issues/0014), with full
    per-scope progress context -- ``direction``/``scope_index``/``scope_count``
    live only here, in this loop, never in ``ledger``/``Endpoint``.

    ``sender`` is an ``Endpoint`` only when it did the work itself, locally
    (a push's ``local``, or the ``Endpoint`` played by `remote` in any of
    this suite's in-process pull tests); a ``ProcessConnection`` (a real
    remote peer) has no such attribute, so nothing is reported for it --
    consistent with a served remote ``Endpoint`` using ``NULL_REPORTER``.
    """
    reused = getattr(sender, "last_release_reused", None)
    if reused is not None:
        reporter.phase(
            phase="release (reused)" if reused else "release (re-exported)",
            **scope_kwargs,
        )


def synchronize(local, remote, *, direction, reporter=NULL_REPORTER):
    if direction not in ("push", "pull", "sync"):
        raise ReplicaError("Invalid structured sync direction")
    reporter = guarded(reporter)
    reporter.phase(phase="hello", direction=direction)
    local_hello, remote_hello = local.call("hello", {}), remote.call("hello", {})
    reporter.phase(phase="bind", direction=direction)
    local.call("bind", {"remote": remote_hello})
    remote.call("bind", {"remote": local_hello})
    # Lost acceptance must be recovered before selecting known-recipient controls.
    # No old body is needed to retrieve a durable acceptance or data receipt.
    reporter.phase(phase="recover", direction="push")
    push_recovery = _recover(local, remote)
    reporter.phase(phase="recover", direction="pull")
    recovery = {"push": push_recovery, "pull": _recover(remote, local)}
    reporter.phase(phase="controls", direction=direction)
    pending = _controls(local, remote)
    transfers = []
    unchanged = []
    for label, sender, receiver in (("push", local, remote), ("pull", remote, local)):
        if direction not in (label, "sync"):
            continue
        allowed = sorted(
            set(sender.call("content_scopes", {})["out"])
            & set(receiver.call("content_scopes", {})["in"])
        )
        for index, scope in enumerate(allowed, start=1):
            scope_kwargs = {
                "direction": label,
                "scope": scope,
                "scope_index": index,
                "scope_count": len(allowed),
            }
            reporter.phase(phase="unchanged", **scope_kwargs)
            plan = negotiate(sender.call("hello", {}), receiver.call("hello", {}))
            same = sender.call("unchanged", {"plan": plan, "scope": scope})
            if same["unchanged"]:
                receiver.call("confirm_unchanged", {"plan": plan, "scope": scope})
                unchanged.append(
                    {
                        "direction": label,
                        "scope": scope,
                        "refused_sessions": same.get("refused_sessions", 0),
                    }
                )
                continue
            reporter.phase(phase="prepare", **scope_kwargs)
            prepared = sender.call("prepare_transfer", {"plan": plan, "scope": scope})
            if (
                not isinstance(prepared, dict)
                or set(prepared) != {"mode", "offer"}
                or prepared["mode"] not in ("snapshot", "stream")
            ):
                raise ReplicaError("Invalid prepared transfer mode")
            offer = prepared["offer"]
            reporter.phase(phase="accept", **scope_kwargs)
            acceptance = receiver.call("accept", {"offer": offer})
            sender.call("record_acceptance", {"offer": offer, "acceptance": acceptance})
            if acceptance["status"] != "accepted":
                raise ReplicaError(
                    "A new retirement requires another control reconciliation"
                )
            if prepared["mode"] == "stream":
                reporter.phase(phase="transfer", **scope_kwargs)
                receipt = _stream_transfer(sender, receiver, offer, reporter=reporter)
                _report_release_outcome(sender, reporter, scope_kwargs)
            else:
                reporter.phase(phase="release", **scope_kwargs)
                body = sender.call("release", {"offer": offer})
                _report_release_outcome(sender, reporter, scope_kwargs)
                reporter.phase(phase="receive", **scope_kwargs)
                receipt = receiver.call(
                    "receive", {"offer_id": offer["id"], "snapshot": body}
                )
            reporter.phase(phase="ack", **scope_kwargs)
            sender.call("ack_content", {"receipt": receipt})
            transfer = {
                "direction": label,
                "scope": scope,
                "offer_id": offer["id"],
                "committed": True,
                "mode": prepared["mode"],
                "retained_local_rows": receipt.get("retained_local_rows", 0),
                "refused_sessions": receipt.get("refused_sessions", 0),
            }
            if receiver is local and isinstance(receiver, Endpoint):
                # Only the receiver lists what it refused; a remote receiver's
                # identities never travel back over the connection.
                transfer["refused"] = list(receiver.refused)
            transfers.append(transfer)
    reporter.phase(phase="finish", direction=direction)
    local.call("finish", {})
    remote.call("finish", {})
    reporter.end()
    return {
        "peer": remote_hello["node"],
        "canonical_phase_completed": True,
        "recovered": recovery,
        "transfers": transfers,
        "unchanged": unchanged,
        "cleanup_pending": pending,
        "coverage": "configured_canonical_database_and_known_peer_controls",
        "sync_complete": False,
        "full_store_covered": False,
    }


def run(
    peer,
    *,
    direction,
    db=None,
    user=None,
    lock_timeout=run_lock.DEFAULT_LOCK_TIMEOUT,
    retries=DEFAULT_RETRIES,
    reporter=NULL_REPORTER,
):
    """Run one structured exchange with ``peer``, under the database's run lock.

    Design item F: when the whole exchange fails with one of the two
    optimistic refusals (``_is_retryable_refusal``), the WHOLE exchange is
    re-run from the top on a NEW connection (fresh hello, bind, recover,
    controls, negotiation -- exactly what re-running the command by hand
    does), up to ``retries`` times. Each attempt is its OWN
    ``run_lock.run_locked`` call, so the local run lock is released and
    re-acquired between attempts, like the peer-busy backoff path already
    does -- holding it across every retry could starve a crossed peer
    waiting its own turn while we retry. ``lock_timeout`` bounds the total
    time spent WAITING for the lock across every attempt, not the work a
    successful attempt does once it holds it.
    """
    retries = max(retries, 0)
    reporter = guarded(reporter)
    config = load_config()
    db_path = run_lock.resolve_db_path(config, db)

    #: Real work time this attempt's closure itself spent (Endpoint/ssh
    #: construction, ``check``, the whole ``synchronize`` call) -- reset
    #: before each outer attempt, accumulated across however many times
    #: ``run_lock.run_locked`` invokes ``attempt`` internally within that
    #: ONE call (its own peer-busy retry loop can call it more than once).
    #: Subtracting this from the WHOLE call's wall time below is what keeps
    #: ``wait_budget`` a budget for time spent WAITING for the lock, not for
    #: the work a slow, uncontended, ultimately-refused attempt does once it
    #: already holds it.
    work_elapsed = 0.0

    def attempt():
        nonlocal work_elapsed
        started = time.monotonic()
        try:
            with (
                closing(Endpoint(peer, db=db, reporter=reporter)) as local,
                closing(
                    ssh.connect(load_config(), peer, user=user, reporter=reporter)
                ) as remote,
            ):
                local.check()
                remote.before_send = local.before_remote_send
                reporter.begin(peer=peer, direction=direction)
                return synchronize(
                    local, remote, direction=direction, reporter=reporter
                )
        finally:
            work_elapsed += time.monotonic() - started

    wait_budget = lock_timeout
    last_refusal = None
    for index in range(retries + 1):
        work_elapsed = 0.0
        call_started = time.monotonic()
        try:
            return run_lock.run_locked(
                db_path,
                attempt,
                timeout=wait_budget,
                phase=direction,
                reporter=reporter,
            )
        except ReplicaError as exc:
            if not _is_retryable_refusal(exc) or index == retries:
                raise
            last_refusal = exc
            reporter.retry(reason=str(exc), attempt=index + 1)
        finally:
            call_elapsed = time.monotonic() - call_started
            wait_budget = max(wait_budget - max(call_elapsed - work_elapsed, 0.0), 0.0)
    assert (
        last_refusal is not None
    )  # pragma: no cover - the loop above always returns or raises
    raise last_refusal


def configured_peers():
    config = load_config()
    raw = config.get("memory", {}).get("sync")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("peers"), dict):
        raise ReplicaError("Configure memory.sync.node_id and memory.sync.peers")
    if not raw["peers"]:
        raise ReplicaError("No structured replica peers configured")
    return sorted(raw["peers"])


def queue_permission(peer, scope, action, *, db=None):
    local = Endpoint(peer, db=db)
    with fence.guarded(local.check):
        packet = permissions.prepare_change(
            local.path, local.config, peer, scope, action
        )
        with ledger._write(local.path) as conn:
            acknowledged = (
                conn.execute(
                    "SELECT status='acknowledged' FROM context_replica_permission_batches WHERE id=? AND direction='out'",
                    (packet["id"],),
                ).fetchone()[0]
                == 1
            )
    return {
        "peer": peer,
        "scope": scope,
        "action": action,
        "generation": packet["generation"],
        "queued": not acknowledged,
        "delivery_acknowledged": acknowledged,
        "network_attempted": False,
    }
