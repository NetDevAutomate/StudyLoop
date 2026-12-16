"""Set up one replica peer: the grant here, the forced command there.

``add`` runs on the machine that will start transfers. It makes or reuses the
dedicated replica key, pins the peer's host key, writes the
``memory.sync.peers.<name>`` grant and then asks the peer to run ``accept``
over the learner's ordinary SSH login. ``accept`` runs on the receiving
machine and edits only that machine: its node name, the reciprocal grant, the
projects the two sides must agree on, and the ``authorized_keys`` line that
binds the key to ``session-sync serve --peer <node>``.

Trust is never invented here. A host key is pinned only when the learner's own
``known_hosts`` already holds it, when it matches a fingerprint they passed, or
when they confirm the fingerprint shown to them. ``accept`` is reached through
an SSH login the learner already has; the replica key cannot run it.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import os
import shlex
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from ..config_loader import get_config_file, get_db_path, load_config
from ..context.scope import ScopePolicy, apply_policy
from ..migrations import migrate
from . import config_edit, inventory
from .policy import ReplicaError, identity, scopes as valid_scopes

REPLICA_KEY = "~/.ssh/studyloop_replica"
KNOWN_HOSTS = "~/.ssh/studyloop_known_hosts"
#: Host key types in the order they are preferred when a host offers several.
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa")


def _run(argv, *, timeout=30, input=None):
    """One subprocess, text in and out; tests replace this."""
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, input=input
        )
    except subprocess.TimeoutExpired as exc:
        raise ReplicaError(f"{argv[0]} did not finish within {timeout}s") from exc
    except FileNotFoundError as exc:
        raise ReplicaError(f"{argv[0]} is not installed") from exc


# -- keys ---------------------------------------------------------------------


def parse_key(text: str) -> tuple[str, str]:
    """``(type, blob)`` of one public key line; the blob must name that type."""
    parts = text.split() if isinstance(text, str) else []
    if len(parts) < 2 or "\n" in text.strip():
        raise ReplicaError("A public key is `type base64-key [comment]` on one line")
    kind, blob = parts[0], parts[1]
    try:
        raw = base64.b64decode(blob, validate=True)
        size = int.from_bytes(raw[:4], "big")
        named = raw[4 : 4 + size].decode("ascii")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ReplicaError("The public key is not valid base64") from exc
    if (
        named != kind
        or not kind.replace("-", "").replace("@", "").replace(".", "").isalnum()
    ):
        raise ReplicaError("The public key does not match its declared type")
    return kind, blob


def fingerprint(blob: str) -> str:
    """The SHA256 fingerprint ``ssh-keygen -l`` prints for this key."""
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def public_key(path: Path) -> tuple[str, str]:
    """The public half of a private key that needs no passphrase."""
    result = _run(["ssh-keygen", "-y", "-P", "", "-f", str(path)])
    if result.returncode != 0:
        raise ReplicaError(
            f"{path} cannot be read without a passphrase. The replica key is "
            "used unattended, with no agent, so it must not have one."
        )
    return parse_key(result.stdout)


def ensure_key(path: Path, node: str) -> tuple[tuple[str, str], bool]:
    """The replica key at ``path``, created when missing: ``(public, created)``."""
    created = False
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = _run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                f"studyloop-replica@{node}",
                "-f",
                str(path),
            ]
        )
        if result.returncode != 0:
            raise ReplicaError(f"ssh-keygen failed: {result.stderr.strip()}")
        created = True
    return public_key(path), created


# -- host keys ----------------------------------------------------------------


def lookup_name(host: str, port: int) -> str:
    """How OpenSSH names ``host`` in a known_hosts file."""
    return host if port == 22 else f"[{host}]:{port}"


def known_keys(name: str, known_hosts: Path | None = None) -> set[tuple[str, str]]:
    """Keys recorded for ``name``; the learner's own known_hosts when no file is given."""
    if known_hosts is not None and not known_hosts.is_file():
        return set()
    argv = ["ssh-keygen", "-F", name]
    if known_hosts is not None:
        argv += ["-f", str(known_hosts)]
    found = set()
    for line in _run(argv).stdout.splitlines():
        parts = line.split()
        if line.startswith("#") or len(parts) < 3 or parts[0].startswith("@"):
            continue  # a comment, or a @revoked / @cert-authority marker
        found.add((parts[1], parts[2]))
    return found


def scan(host: str, port: int) -> tuple[str, str] | None:
    """The host's preferred public key, read from the network (not yet trusted)."""
    for kind in KEY_TYPES:
        result = _run(
            ["ssh-keyscan", "-T", "8", "-p", str(port), "-t", kind, host], timeout=20
        )
        for line in result.stdout.splitlines():
            parts = line.split()
            if not line.startswith("#") and len(parts) >= 3 and parts[1] == kind:
                return parse_key(f"{parts[1]} {parts[2]}")
    return None


def pin_host_key(
    known_hosts: Path,
    name: str,
    host: str,
    port: int,
    *,
    expected: str | None,
    confirm: Callable[[str], bool],
) -> dict[str, Any]:
    """Record the peer's host key under ``name``; an existing pin is kept."""
    pinned = known_keys(name, known_hosts)
    if pinned:
        return {
            "status": "present",
            "fingerprints": sorted(fingerprint(blob) for _, blob in pinned),
        }
    key = scan(host, port)
    if key is None:
        raise ReplicaError(
            f"{host} port {port} returned no SSH host key; is it reachable?"
        )
    kind, blob = key
    printed = fingerprint(blob)
    if expected is not None:
        if expected != printed:
            raise ReplicaError(
                f"{host} presents {printed}, not the fingerprint you passed"
            )
        source = "the fingerprint you passed"
    elif key in known_keys(lookup_name(host, port)):
        source = "your SSH known_hosts"
    elif confirm(printed):
        source = "your confirmation"
    else:
        raise ReplicaError(
            "Host key not confirmed; nothing was pinned. Compare the fingerprint "
            f"with `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on {name}."
        )
    known_hosts.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = known_hosts.read_text() if known_hosts.is_file() else ""
    if text and not text.endswith("\n"):
        text += "\n"
    known_hosts.write_text(f"{text}{name} {kind} {blob}\n")
    return {"status": "pinned", "fingerprints": [printed], "trusted_by": source}


# -- authorized_keys ----------------------------------------------------------


def serve_path() -> str:
    found = shutil.which("session-sync")
    if found is None or not Path(found).is_absolute():
        raise ReplicaError("session-sync is not on PATH; install StudyLoop's tools")
    return found


def authorized_line(key: tuple[str, str], node: str, serve: str) -> str:
    command = f"{shlex.quote(serve)} serve --peer {node}"
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    return f'command="{escaped}",restrict {key[0]} {key[1]} studyloop-replica@{node}'


def authorize(
    key: tuple[str, str], node: str, *, path: Path, serve: str
) -> dict[str, Any]:
    """Bind ``key`` to ``session-sync serve --peer node`` in authorized_keys."""
    line = authorized_line(key, node, serve)
    text = path.read_text() if path.is_file() else ""
    for number, existing in enumerate(text.splitlines(), 1):
        if existing.strip().startswith("#") or key[1] not in existing.split():
            continue
        if existing.strip() == line:
            return {"status": "present", "path": str(path)}
        raise ReplicaError(
            f"{path} line {number} already authorises this key with different "
            "options. One key takes one entry: remove that line, or use a "
            "dedicated replica key, then run this again."
        )
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if text and not text.endswith("\n"):
        text += "\n"
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(text + line + "\n")
    return {"status": "added", "path": str(path)}


# -- the receiving side -------------------------------------------------------


def _pairs(values: list[str], what: str) -> list[tuple[str, str]]:
    pairs = []
    for value in values:
        name, sep, rest = value.partition("=")
        if not sep or not name or not rest:
            raise ReplicaError(f"{what} takes ID=VALUE, not {value!r}")
        pairs.append((name, rest))
    return pairs


def accept(
    node: str,
    *,
    node_id: str,
    key: str,
    scopes: list[str],
    projects: list[str] | None = None,
    roots: list[str] | None = None,
    authorized_keys: Path | None = None,
) -> dict[str, Any]:
    """Let ``node`` replicate with this machine; run here, on the receiving side."""
    identity(node)
    identity(node_id)
    if node == node_id:
        raise ReplicaError("A replica cannot sync to itself")
    allowed = list(valid_scopes(scopes))
    public = parse_key(key)
    path = get_config_file()
    raw = config_edit.load(path)
    memory = raw.get("memory") or {}
    sync = memory.get("sync") or {} if isinstance(memory, dict) else {}
    current = sync.get("node_id") if isinstance(sync, dict) else None
    if current not in (None, node_id):
        raise ReplicaError(
            f"This machine is already named {current} (memory.sync.node_id). "
            f"On {node}, set the peer up under that name: "
            f"session-sync peer add {current}"
        )
    additions: dict[str, Any] = {"memory": {"sync": {"node_id": node_id}}}
    grant = (sync.get("peers") or {}).get(node) if isinstance(sync, dict) else None
    granted = grant.get("allowed_scopes") if isinstance(grant, dict) else None
    if granted is None:
        additions["memory"]["sync"]["peers"] = {node: {"allowed_scopes": allowed}}
    existing = memory.get("projects") or {} if isinstance(memory, dict) else {}
    wanted_roots: dict[str, list[str]] = {}
    for name, root in _pairs(roots or [], "--root"):
        wanted_roots.setdefault(name, []).append(root)
    created = {}
    for name, scope in _pairs(projects or [], "--project"):
        identity(name)
        if scope not in allowed:
            raise ReplicaError(
                f"Project {name} has scope {scope}, which is not granted"
            )
        if name in existing:
            if (
                not isinstance(existing[name], dict)
                or existing[name].get("scope") != scope
            ):
                raise ReplicaError(
                    f"Project {name} is configured here with a different scope; "
                    "both machines must agree before anything is transferred"
                )
            continue
        found = []
        for root in wanted_roots.get(name, []):
            candidate = Path(os.path.expandvars(root)).expanduser()
            if candidate.is_absolute() and candidate.is_dir():
                found.append(str(candidate))
        created[name] = {"scope": scope, "roots": found}
    if created:
        additions["memory"]["projects"] = created
    written = config_edit.write(path, additions)
    result: dict[str, Any] = {
        "node_id": node_id,
        "peer": node,
        "config": str(path),
        "config_changed": written is not None,
        "config_backup": str(written.backup) if written and written.backup else None,
        "config_rewritten": bool(written and written.rewritten),
        "allowed_scopes": granted if granted is not None else allowed,
        "projects_created": created,
        "policy": _apply_policy(changed=bool(created)),
    }
    result["authorized_keys"] = authorize(
        public,
        node,
        path=authorized_keys or Path("~/.ssh/authorized_keys").expanduser(),
        serve=serve_path(),
    )
    return result


def _apply_policy(*, changed: bool) -> str:
    """Bring the database's applied project policy in line with the config.

    Applied only when this run added a project: an older unapplied edit is the
    owner's to review with ``session-context policy plan``.
    """
    config = load_config()
    policy = ScopePolicy.from_config(config)
    path = get_db_path(config).expanduser().resolve()
    if not path.is_file():
        return "no database yet"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            row = conn.execute(
                "SELECT digest FROM context_policy_state WHERE id=1"
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row is not None and row[0] == policy.digest:
            return "current"
        if not changed:
            return "stale: run `session-context policy apply`"
        migrate(conn)
        apply_policy(conn, policy, actor=getpass.getuser(), dry_run=False)
    return "applied"


# -- the initiating side ------------------------------------------------------


def shared_projects(raw: dict[str, Any], allowed: list[str]):
    """``(--project values, --root values)`` for the projects in the granted scopes.

    A root travels only when it sits under this machine's home directory, as
    ``~/...``, so the peer can look for the same directory under its own home.
    """
    memory = raw.get("memory") or {}
    configured = memory.get("projects") or {} if isinstance(memory, dict) else {}
    home = Path.home()
    projects, roots = [], []
    for name, entry in sorted(configured.items()):
        if not isinstance(entry, dict) or entry.get("scope") not in allowed:
            continue
        projects.append(f"{name}={entry['scope']}")
        for root in entry.get("roots") or []:
            path = Path(os.path.expandvars(str(root))).expanduser()
            if path.is_absolute() and path.is_relative_to(home):
                roots.append(f"{name}=~/{path.relative_to(home).as_posix()}")
    return projects, roots


def accept_command(
    node: str, name: str, key: tuple[str, str], allowed, projects, roots
) -> str:
    """The command to run on ``name`` so it accepts ``node``."""
    argv = [
        "session-sync",
        "peer",
        "accept",
        node,
        "--node-id",
        name,
        "--key",
        f"{key[0]} {key[1]}",
    ]
    for flag, values in (
        ("--scope", allowed),
        ("--project", projects),
        ("--root", roots),
    ):
        for value in values:
            argv += [flag, value]
    # `~/` in a --root must reach the peer unexpanded, so quote every word.
    return " ".join(shlex.quote(word) for word in argv)


def add(
    name: str,
    *,
    scopes: list[str] | None = None,
    host: str | None = None,
    user: str | None = None,
    port: int | None = None,
    node_id: str | None = None,
    expected_fingerprint: str | None = None,
    remote: bool = True,
    confirm: Callable[[str], bool] = lambda _printed: False,
) -> dict[str, Any]:
    """Make ``name`` a replica peer of this machine, then set its side up too."""
    identity(name)
    path = get_config_file()
    raw = config_edit.load(path)
    memory = raw.get("memory")
    if memory is not None and not isinstance(memory, dict):
        raise ReplicaError("memory must be a mapping")
    sync = (memory or {}).get("sync") or {}
    if not isinstance(sync, dict):
        raise ReplicaError("memory.sync must be a mapping")
    node = sync.get("node_id")
    if node is None:
        if node_id is None:
            raise ReplicaError(
                "This machine has no memory.sync.node_id yet. Name it with "
                "--node-id NAME (the name other machines will use for it)."
            )
        node = node_id
    elif node_id not in (None, node):
        raise ReplicaError(f"This machine is already named {node}")
    identity(node)
    if name == node:
        raise ReplicaError("A replica cannot sync to itself")
    inventory.hosts(raw)
    grant = (sync.get("peers") or {}).get(name) or {}
    if not isinstance(grant, dict):
        raise ReplicaError(f"memory.sync.peers.{name} must be a mapping")
    transport = grant.get("ssh") or {}
    additions: dict[str, Any] = {}
    section: dict[str, Any] = {}
    if sync.get("node_id") is None:
        section["node_id"] = node

    granted = grant.get("allowed_scopes")
    if granted is not None:
        allowed = list(valid_scopes(granted))
        if scopes and sorted(scopes) != allowed:
            raise ReplicaError(
                f"{name} is already granted {', '.join(allowed)}. Change a grant "
                "with `session-sync permission`, not by setting the peer up again."
            )
    elif not scopes:
        raise ReplicaError(
            f"Say what {name} may receive: --scope personal, --scope work or "
            "--scope unclassified (repeat the option for more than one)."
        )
    else:
        allowed = list(valid_scopes(scopes))

    entry: dict[str, Any] = {}
    addresses = inventory.addresses(raw, name)
    if "host" in transport:
        if host not in (None, transport["host"]):
            raise ReplicaError(f"{name} already has ssh.host {transport['host']}")
        target = transport["host"]
    elif host is not None and addresses and host not in addresses:
        raise ReplicaError(
            f"memory.sync.hosts.{name} already lists {', '.join(addresses)}"
        )
    elif addresses:
        target = host or addresses[0]
    elif host is None:
        raise ReplicaError(
            f"Where is {name}? Pass --host ADDRESS, or add "
            f"memory.sync.hosts.{name}.ip_address to {path}."
        )
    else:
        target = host
        entry["ip_address"] = {"primary": host}
    login = transport.get("user") or inventory.username(raw, name)
    if user is not None and login not in (None, user):
        raise ReplicaError(f"{name} is already configured with SSH user {login}")
    if login is None:
        if user is None:
            raise ReplicaError(
                f"Which user logs in to {name}? Pass --user NAME, or set "
                "memory.sync.username."
            )
        login = entry["username"] = user
    if entry:
        section["hosts"] = {name: entry}
    number = transport.get("port", port or 22)
    if port is not None and number != port:
        raise ReplicaError(f"{name} is already configured with SSH port {number}")

    ssh_additions: dict[str, Any] = {}
    for field, default in (
        ("identity_file", REPLICA_KEY),
        ("known_hosts", KNOWN_HOSTS),
    ):
        if field not in transport:
            ssh_additions[field] = default
    if number != 22 and "port" not in transport:
        ssh_additions["port"] = number
    peer_additions: dict[str, Any] = {}
    if granted is None:
        peer_additions["allowed_scopes"] = allowed
    if ssh_additions:
        peer_additions["ssh"] = ssh_additions
    if peer_additions:
        section["peers"] = {name: peer_additions}
    if section:
        additions["memory"] = {"sync": section}

    key_path = Path(transport.get("identity_file", REPLICA_KEY)).expanduser()
    hosts_path = Path(transport.get("known_hosts", KNOWN_HOSTS)).expanduser()
    public, created = ensure_key(key_path, node)
    pin = pin_host_key(
        hosts_path,
        lookup_name(target, number) if "host" in transport else name,
        target,
        number,
        expected=expected_fingerprint,
        confirm=confirm,
    )
    written = config_edit.write(path, additions) if additions else None
    projects, roots = shared_projects(raw, allowed)
    command = accept_command(node, name, public, allowed, projects, roots)
    result: dict[str, Any] = {
        "peer": name,
        "node_id": node,
        "address": f"{login}@{target}" + ("" if number == 22 else f":{number}"),
        "allowed_scopes": allowed,
        "key": {
            "path": str(key_path),
            "created": created,
            "fingerprint": fingerprint(public[1]),
        },
        "host_key": pin,
        "config": str(path),
        "config_changed": written is not None,
        "config_backup": str(written.backup) if written and written.backup else None,
        "config_rewritten": bool(written and written.rewritten),
        "accept_command": command,
        "remote": None,
    }
    if remote:
        result["remote"] = run_accept(login, target, number, command)
    return result


def run_accept(user: str, host: str, port: int, command: str) -> dict[str, Any]:
    """Run ``accept`` on the peer through the learner's ordinary SSH login."""
    import json

    result = _run(
        [
            "ssh",
            "-o",
            "ConnectTimeout=10",
            "-p",
            str(port),
            "-l",
            user,
            "--",
            host,
            # A non-login shell often lacks ~/.local/bin, where uv puts the tools.
            f'PATH="$HOME/.local/bin:$PATH" {command}',
        ],
        timeout=120,
    )
    if result.returncode == 0:
        try:
            return {"ok": True, **json.loads(result.stdout)}
        except ValueError:
            pass
    output = (result.stdout + result.stderr).strip()
    if "No such command" in output or "command not found" in output:
        reason = (
            f"{host} has no `session-sync peer accept`; update StudyLoop there "
            "(./scripts/install.sh --tools-only)"
        )
    else:
        reason = (
            output.splitlines()[-1] if output else f"ssh exited {result.returncode}"
        )
    return {"ok": False, "reason": reason}
