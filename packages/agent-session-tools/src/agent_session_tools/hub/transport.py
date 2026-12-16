"""Transport rule for the PostgreSQL hub client.

Session content leaves this machine only over a channel that is encrypted or
never leaves the machine: a loopback or Unix-socket connection (which is what
an SSH local port-forward gives a remote hub), or a connection whose URL
itself requires TLS.
"""

from __future__ import annotations

import ipaddress
import os
import socket

_TLS_REQUIRED_MODES = frozenset({"require", "verify-ca", "verify-full"})


class HubTransportRefused(ValueError):
    """The hub URL would send session data unencrypted to another machine."""


def _is_loopback(host: str) -> bool:
    if host.startswith("/"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if host.lower() != "localhost":
        return False
    # The name is what libpq resolves. It counts only when every address it
    # resolves to is loopback, whatever the hosts file or the resolver says.
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    try:
        return bool(addresses) and all(
            ipaddress.ip_address(str(address).split("%")[0]).is_loopback
            for address in addresses
        )
    except ValueError:
        return False


def _remote_targets(params: dict[str, str]) -> list[str]:
    """Return every non-loopback place the connection could go, in order."""
    service = params.get("service") or os.environ.get("PGSERVICE", "")
    if service:
        # A service file can name any host; it is not read here.
        return [f"service '{service}'"]
    remote: list[str] = []
    for key, variable in (("host", "PGHOST"), ("hostaddr", "PGHOSTADDR")):
        value = params.get(key) or os.environ.get(variable, "")
        for host in value.split(","):
            host = host.strip()
            if host and not _is_loopback(host) and host not in remote:
                remote.append(host)
    return remote


def check_hub_transport(hub_url: str) -> None:
    """Raise HubTransportRefused unless ``hub_url`` is loopback or requires TLS.

    ``sslmode`` counts only when it is in the URL itself, so the rule holds
    whatever the environment says. The message never repeats the URL.
    """
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    try:
        params = {k: str(v) for k, v in conninfo_to_dict(hub_url).items()}
    except psycopg.Error:
        raise HubTransportRefused(
            "The hub URL is not a valid PostgreSQL connection string."
        ) from None

    remote = _remote_targets(params)
    if not remote or params.get("sslmode", "") in _TLS_REQUIRED_MODES:
        return
    raise HubTransportRefused(
        f"Refusing to send session data unencrypted to hub host {', '.join(remote)}. "
        "Either reach the hub through an SSH local port-forward "
        "(ssh -N -L 127.0.0.1:5436:127.0.0.1:5436 <user>@<hub-host>) and point "
        "the hub URL at 127.0.0.1, or, if the hub server has TLS, add "
        "sslmode=require (or verify-full) to the hub URL. "
        "See docs/hub-deployment.md."
    )
