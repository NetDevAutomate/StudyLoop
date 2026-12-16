"""Dedicated-key SSH transport with a receiver-owned forced-command peer binding."""

import os
from pathlib import Path
import re
import socket
import sys

from . import inventory
from .policy import PeerPolicy, ReplicaError
from .wire import MARKER, ProcessConnection

PROBE_TIMEOUT = 3.0
_HOST = re.compile(r"[A-Za-z0-9:][A-Za-z0-9_.:%-]{0,252}")
_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


def _valid_host(host):
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        raise ReplicaError("Invalid configured SSH host")
    return host


def _reachable(host, port):
    """A TCP connect to the SSH port; no SSH session, so no forced command runs."""
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT):
            return True
    except OSError:
        return False


def _resolve_host(config, peer, raw, port):
    """Explicit ssh.host, else the inventory's primary, then secondary address."""
    if "host" in raw:
        return _valid_host(raw["host"]), False
    candidates = [_valid_host(a) for a in inventory.addresses(config, peer)]
    if not candidates:
        raise ReplicaError(
            f"Peer {peer} needs ssh.host or memory.sync.hosts.{peer}.ip_address"
        )
    if len(candidates) == 1:
        return candidates[0], True  # ssh's ConnectTimeout reports one address.
    for index, address in enumerate(candidates):
        if _reachable(address, port):
            if index:
                print(
                    f"{peer}: {candidates[0]} unreachable on port {port}; "
                    f"using secondary {address}",
                    file=sys.stderr,
                )
            return address, True
    raise ReplicaError(
        f"Peer {peer}: every inventory address is unreachable on port {port} "
        f"({', '.join(candidates)})"
    )


def command(config, peer, *, user=None):
    """The fixed SSH argv for ``peer``.

    Host: ssh.host, else memory.sync.hosts.<peer>.ip_address (primary, then
    secondary), verified against the known_hosts entry named ``peer``. User, lowest to highest precedence: memory.sync.username,
    hosts.<peer>.username, ssh.user, the ``user`` argument (CLI --user).
    """
    PeerPolicy.from_config(config, peer, controls_only=True)
    inventory.hosts(config)  # Malformed inventory fails even when unused.
    raw = config["memory"]["sync"]["peers"][peer].get("ssh")
    if (
        not isinstance(raw, dict)
        or not {"identity_file", "known_hosts"} <= set(raw)
        or set(raw) - {"host", "user", "port", "identity_file", "known_hosts"}
    ):
        raise ReplicaError(
            "Peer ssh requires explicit identity_file and known_hosts "
            "(host and user may come from memory.sync.hosts)"
        )
    port = raw.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ReplicaError("Invalid configured SSH port")
    user = user or raw.get("user") or inventory.username(config, peer)
    if user is None:
        raise ReplicaError(
            f"Peer {peer} needs an SSH user: memory.sync.username, "
            f"hosts.{peer}.username, ssh.user or --user"
        )
    if not isinstance(user, str) or not _USER.fullmatch(user):
        raise ReplicaError("Invalid configured SSH user")
    paths = []
    for key in ("identity_file", "known_hosts"):
        if not isinstance(raw[key], str):
            raise ReplicaError("SSH key and known-hosts paths must be explicit files")
        path = Path(raw[key]).expanduser()
        if (
            not path.is_absolute()
            or not path.is_file()
            or any(c in str(path) for c in ("\n", "\r", "%"))
        ):
            raise ReplicaError(
                "SSH key and known-hosts paths must be existing absolute files without substitutions"
            )
        paths.append(str(path))
    # Probe only once the grant is known to be complete: no network on bad config.
    host, from_inventory = _resolve_host(config, peer, raw, port)
    # An inventory host has several addresses but one host key: look it up under
    # the peer name (a validated identity), so the secondary still verifies.
    # Explicit ssh.host keeps its existing known_hosts lookup by host.
    alias = ["-o", f"HostKeyAlias={peer}"] if from_inventory else []
    quoted_known_hosts = paths[1].replace("\\", "\\\\").replace('"', '\\"')
    return [
        "/usr/bin/ssh",
        "-F",
        "/dev/null",
        "-T",
        "-p",
        str(port),
        "-l",
        user,
        "-i",
        paths[0],
        "-o",
        f'UserKnownHostsFile="{quoted_known_hosts}"',
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "PasswordAuthentication=no",
        "-o",
        "KbdInteractiveAuthentication=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=2",
        *alias,
        "--",
        host,
        MARKER,
    ]


def connect(config, peer, *, user=None, reporter=None):
    argv = command(config, peer, user=user)
    connection = ProcessConnection(argv, reporter=reporter)
    connection.handshake_hint = handshake_hint(
        peer,
        user=argv[argv.index("-l") + 1],
        host=argv[-2],
        node=config["memory"]["sync"]["node_id"],
    )
    return connection


def handshake_hint(peer, *, user, host, node):
    """What to check on ``peer`` when it hangs up before answering the hello.

    ``serve`` exits before reading a frame when the forced command is missing,
    the grant is absent or db_path disagrees, and its stderr never reaches the
    client, so the client names the likely causes instead.
    """
    return (
        f"{peer} ({user}@{host}) ended the replica connection before completing "
        f"the handshake. On {peer}, check that: StudyLoop is a version that "
        "supports the structured replication protocol; the authorized_keys line "
        "for this key has a forced command that runs "
        f"`session-sync serve --peer {node}`; its config has a reciprocal "
        f"memory.sync.peers.{node} grant; and its memory.sync db_path "
        f"(hosts.{peer}.db_path, else db_path) names the database its StudyLoop "
        "uses (database.path). A rejected SSH key or host key ends the "
        f"connection the same way. `session-sync peer check {peer}` tests "
        "each of these and names the one that fails."
    )


def require_forced_command():
    # These variables are set by sshd. A shell-capable local owner can fabricate
    # them; this guard is not a sandbox against the owner of the machine.
    if (
        os.environ.get("SSH_ORIGINAL_COMMAND") != MARKER
        or len(os.environ.get("SSH_CONNECTION", "").split()) != 4
    ):
        raise ReplicaError("Replica serve requires its dedicated SSH forced command")
