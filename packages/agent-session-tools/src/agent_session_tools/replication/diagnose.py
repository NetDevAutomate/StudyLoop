"""Find which part of a peer's setup is broken, one check at a time.

A failed transfer says little: the peer's own refusal does not travel back, and
OpenSSH reports a rejected key, an unknown host key and a missing forced command
as the same closed connection. ``run`` walks the chain in order (grant, key,
pinned host key, address, local database, SSH login and the peer's answer, then
the negotiation) and stops at the first link that fails, naming it and the fix.

The connection check sends one ``hello`` request and nothing else. ``hello`` is
the content-free capability announcement, so no session body is read on either
side and nothing is written.
"""

from __future__ import annotations

import json
import sqlite3
import stat
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config_loader import load_config
from ..context.scope import ScopeError
from . import peering, ssh
from .endpoint import Endpoint
from .policy import PeerPolicy, ReplicaError, negotiate
from .wire import MARKER

OK, FAIL, SKIP = "ok", "FAIL", "skip"
STEPS = (
    "grant",
    "key",
    "host key",
    "address",
    "local database",
    "connection",
    "negotiation",
)


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    fix: str | None = None


@dataclass
class Report:
    peer: str
    checks: list[Check] = field(default_factory=list)
    #: OpenSSH's own ``-v`` log of the connection attempt, when one was made.
    ssh_log: str = ""

    @property
    def ok(self) -> bool:
        return all(check.status != FAIL for check in self.checks)

    def add(self, name, status, detail="", fix=None):
        self.checks.append(Check(name, status, detail, fix))
        return status == OK

    def finish(self):
        done = {check.name for check in self.checks}
        for name in STEPS:
            if name not in done:
                self.checks.append(Check(name, SKIP, "not reached"))
        return self


def _exchange(argv, timeout=45):
    """Send one hello over the real SSH command; tests replace this."""
    body = json.dumps(
        {"protocol": MARKER, "sequence": 1, "operation": "hello", "arguments": {}},
        separators=(",", ":"),
    ).encode()
    try:
        done = subprocess.run(
            [argv[0], "-v", *argv[1:]],
            input=struct.pack("!I", len(body)) + body,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return None, exc.stdout or b"", (exc.stderr or b"").decode(errors="replace")
    return done.returncode, done.stdout, done.stderr.decode(errors="replace")


def _reply(data: bytes) -> dict[str, Any] | None:
    """The first non-heartbeat frame in ``data``, or None when it is not frames."""
    offset = 0
    while len(data) - offset >= 4:
        size = struct.unpack("!I", data[offset : offset + 4])[0]
        body = data[offset + 4 : offset + 4 + size]
        if len(body) != size:
            return None
        try:
            value = json.loads(body)
        except (ValueError, UnicodeError):
            return None
        if value != {"working": True}:
            return value if isinstance(value, dict) else None
        offset += 4 + size
    return None


def run(peer: str, *, user: str | None = None, db=None, config=None) -> Report:
    report = Report(peer)
    config = load_config() if config is None else config
    try:
        _run(report, peer, config, user, db)
    except (ReplicaError, ScopeError) as exc:
        # A validation the steps below did not anticipate still names itself.
        done = {check.name for check in report.checks}
        report.add(next(n for n in STEPS if n not in done), FAIL, str(exc))
    return report.finish()


def _run(report, peer, config, user, db):
    sync = (config.get("memory") or {}).get("sync")
    setup = f"session-sync peer add {peer}"
    if not isinstance(sync, dict) or not sync.get("node_id"):
        return report.add(
            "grant",
            FAIL,
            "memory.sync.node_id is not set, so this machine has no peer name",
            f"{setup} --node-id NAME --scope SCOPE",
        )
    node = sync["node_id"]
    grant = (sync.get("peers") or {}).get(peer)
    if not isinstance(grant, dict):
        return report.add(
            "grant",
            FAIL,
            f"no memory.sync.peers.{peer} grant",
            f"{setup} --scope SCOPE",
        )
    policy = PeerPolicy.from_config(config, peer)
    transport = grant.get("ssh")
    if not isinstance(transport, dict) or not {"identity_file", "known_hosts"} <= set(
        transport
    ):
        return report.add(
            "grant",
            FAIL,
            f"memory.sync.peers.{peer}.ssh needs identity_file and known_hosts",
            setup,
        )
    report.add("grant", OK, f"{node} to {peer}, scopes: {', '.join(policy.allowed)}")

    key = Path(str(transport["identity_file"])).expanduser()
    if not key.is_file():
        return report.add("key", FAIL, f"{key} does not exist", setup)
    mode = stat.S_IMODE(key.stat().st_mode)
    if mode & 0o077:
        return report.add(
            "key",
            FAIL,
            f"{key} is readable by others (mode {mode:o}); OpenSSH refuses to use it",
            f"chmod 600 {key}",
        )
    try:
        public = peering.public_key(key)
    except ReplicaError as exc:
        return report.add(
            "key",
            FAIL,
            str(exc),
            f"point memory.sync.peers.{peer}.ssh.identity_file at a key with no "
            "passphrase",
        )
    report.add("key", OK, f"{key} ({public[0]} {peering.fingerprint(public[1])})")

    argv = ssh.command(config, peer, user=user)  # validates and picks the address
    host, login = argv[-2], argv[argv.index("-l") + 1]
    port = int(argv[argv.index("-p") + 1])
    known = Path(str(transport["known_hosts"])).expanduser()
    name = peering.lookup_name(host, port) if "host" in transport else peer
    pinned = peering.known_keys(name, known)
    if not pinned:
        return report.add(
            "host key",
            FAIL,
            f"{known} has no entry named {name}",
            setup,
        )
    prints = ", ".join(sorted(peering.fingerprint(blob) for _, blob in pinned))
    report.add("host key", OK, f"{name} pinned in {known} ({prints})")

    where = f"{login}@{host} port {port}"
    if not ssh._reachable(host, port):
        return report.add(
            "address",
            FAIL,
            f"{host} does not accept a TCP connection on port {port}",
            f"check that {peer} is on and its address is right in "
            f"memory.sync.hosts.{peer}",
        )
    report.add("address", OK, where)

    try:
        local = Endpoint(peer, db=db)
    except (ReplicaError, ScopeError, sqlite3.Error, OSError) as exc:
        fix = (
            "session-context policy apply"
            if isinstance(exc, ScopeError)
            else "session-maint status"
        )
        return report.add("local database", FAIL, str(exc), fix)
    try:
        mine = local.call("hello", {})
    finally:
        local.close()
    report.add("local database", OK, str(local.path))

    code, out, log = _exchange(argv)
    report.ssh_log = log
    problem = _connection_problem(peer, node, code, out, log, public)
    if problem is not None:
        return report.add("connection", FAIL, *problem)
    reply = _reply(out)
    assert reply is not None
    theirs = reply["result"]
    report.add("connection", OK, f"{peer} accepted the key and answered")

    try:
        plan = negotiate(mine, theirs)
    except ReplicaError as exc:
        detail = str(exc)
        if isinstance(theirs, dict) and "Project IDs" in detail:
            detail += f" (here: {_projects(mine)}; on {peer}: {_projects(theirs)})"
        return report.add(
            "negotiation",
            FAIL,
            detail,
            "make memory.projects and memory.sync agree on both machines, then "
            "run `session-context policy apply` on the one you changed",
        )
    shared = ", ".join(sorted(plan["projects"])) or "none"
    report.add(
        "negotiation",
        OK,
        f"scopes: {', '.join(plan['scopes'])}; shared projects: {shared}",
    )


def _projects(hello):
    projects = hello.get("projects") if isinstance(hello, dict) else None
    if not isinstance(projects, dict) or not projects:
        return "none"
    return ", ".join(f"{name}={scope}" for name, scope in sorted(projects.items()))


def _errors(log: str) -> str:
    """What OpenSSH and the peer said, without the ``debug1:`` chatter."""
    lines = [
        line.strip()
        for line in log.splitlines()
        if line.strip()
        and not line.startswith(
            (
                "debug",
                "OpenSSH_",
                "Authenticated to",
                "Transferred:",
                "Bytes per second:",
            )
        )
    ]
    return " ".join(lines)[-400:]


def _connection_problem(peer, node, code, out, log, public):
    """``(detail, fix)`` for a failed hello exchange, or None when it succeeded."""
    accept = f"on {peer}: session-sync peer accept {node} ... (printed by `session-sync peer add {peer} --no-remote`)"
    said = _errors(log)
    if code is None:
        return (f"{peer} did not answer within the time limit", None)
    if (
        "REMOTE HOST IDENTIFICATION HAS CHANGED" in log
        or "Host key verification failed" in log
    ):
        return (
            f"{peer} presents a host key that differs from the pinned one. This "
            "is what a reinstalled machine looks like, and also what an "
            "impersonated one looks like.",
            f"check the fingerprint on {peer} (ssh-keygen -lf "
            "/etc/ssh/ssh_host_ed25519_key.pub); if it is right, delete the "
            f"{peer} line from the known_hosts file above and run "
            f"`session-sync peer add {peer}`",
        )
    if "UNPROTECTED PRIVATE KEY FILE" in log or "bad permissions" in log:
        return (
            "OpenSSH refused the key file because others can read it",
            "chmod 600 the key",
        )
    if "Permission denied" in log:
        return (
            f"{peer} rejected the key {peering.fingerprint(public[1])}: its "
            "authorized_keys has no entry for it (or the SSH user is wrong)",
            accept,
        )
    if code == 255:
        return (f"SSH could not connect: {said or 'no reason given'}", None)
    reply = _reply(out)
    if reply is not None and reply.get("ok") is True:
        return None
    if reply is not None:
        result = reply.get("result")
        reason = result.get("refused") if isinstance(result, dict) else None
        return (f"{peer} refused the request: {reason or 'no reason given'}", None)
    text = out.decode(errors="replace").strip()
    if code == 127 or "command not found" in said or "No such file" in said:
        return (
            f"the key is accepted, but {peer} could not run its forced command "
            f"({said or 'exit 127'}). Either the authorized_keys entry has no "
            '`command="... session-sync serve --peer ..."` prefix, or that '
            "path no longer exists.",
            accept,
        )
    if "Peer is not configured" in text:
        return (
            f"{peer} has no memory.sync.peers.{node} grant for this machine",
            accept,
        )
    if "forced command" in text:
        return (
            f"{peer} ran serve outside a forced command: its authorized_keys "
            "entry for this key lacks the command= prefix",
            accept,
        )
    if "project policy" in text or "scope" in text.lower():
        return (f"{peer} says: {text}", f"on {peer}: session-context policy apply")
    if text or said:
        return (f"{peer} says: {text or said}", None)
    return (
        f"{peer} closed the connection without answering (exit {code})",
        f"on {peer}: check that StudyLoop is current (./scripts/install.sh --tools-only)",
    )
