"""Host inventory under memory.sync: addresses, SSH user and each machine's own DB.

    memory:
      sync:
        node_id: macbook
        username: ataylor                          # default SSH user
        db_path: ~/.config/studyloop/sessions.db   # default own database
        hosts:
          macmini:
            ip_address: {primary: 192.168.125.12, secondary: 192.168.125.22}
            username: ataylor                      # optional per-host override
            db_path: ...                           # optional, own entry only

The inventory only says where a peer is and who to log in as. Whether a peer may
be contacted, with which scopes, key and known-hosts file, stays in the explicit
memory.sync.peers grant. ``db_path`` is read for this machine's own entry only:
the receiver serves its own configured database from its forced command, so a
client can never select a remote file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .policy import ReplicaError, identity

TOP_KEYS = ("username", "db_path")
HOST_KEYS = {"ip_address", "username", "db_path"}
ADDRESS_KEYS = {"primary", "secondary"}


def _sync(config: dict[str, Any]) -> dict[str, Any]:
    memory = config.get("memory", {})
    raw = memory.get("sync", {}) if isinstance(memory, dict) else {}
    if not isinstance(raw, dict):
        raise ReplicaError("memory.sync must be a mapping")
    for key in TOP_KEYS:
        if key in raw and not isinstance(raw[key], str):
            raise ReplicaError(f"memory.sync.{key} must be a string")
    return raw


def hosts(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The validated memory.sync.hosts mapping ({} when absent)."""
    raw = _sync(config).get("hosts", {})
    if not isinstance(raw, dict):
        raise ReplicaError("memory.sync.hosts must map host names to settings")
    for name, entry in raw.items():
        identity(name)
        where = f"memory.sync.hosts.{name}"
        if not isinstance(entry, dict) or set(entry) - HOST_KEYS:
            raise ReplicaError(f"{where} accepts only ip_address, username and db_path")
        for key in ("username", "db_path"):
            if key in entry and not isinstance(entry[key], str):
                raise ReplicaError(f"{where}.{key} must be a string")
        if "ip_address" in entry:
            ips = entry["ip_address"]
            if (
                not isinstance(ips, dict)
                or "primary" not in ips
                or set(ips) - ADDRESS_KEYS
                or any(not isinstance(v, str) or not v for v in ips.values())
            ):
                raise ReplicaError(
                    f"{where}.ip_address needs a primary address and at most a secondary"
                )
    return raw


def addresses(config: dict[str, Any], name: str) -> list[str]:
    """Inventory addresses for ``name`` in try order: primary, then secondary."""
    ips = hosts(config).get(name, {}).get("ip_address", {})
    return [ips[k] for k in ("primary", "secondary") if k in ips]


def username(config: dict[str, Any], name: str) -> str | None:
    """Per-host username, else the top-level default."""
    entry = hosts(config).get(name, {})
    return entry.get("username") or _sync(config).get("username")


def own_db_path(config: dict[str, Any]) -> Path | None:
    """This machine's db_path: its own host entry, else the top-level default."""
    raw = _sync(config)
    node = raw.get("node_id")
    entry = hosts(config).get(node, {}) if isinstance(node, str) else {}
    value = entry.get("db_path") or raw.get("db_path")
    return Path(value).expanduser().resolve() if value else None


def check_own_db(config: dict[str, Any], path: Path) -> None:
    """Refuse to replicate a database other than the one db_path names."""
    expected = own_db_path(config)
    actual = Path(path).expanduser().resolve()
    if expected is not None and expected != actual:
        raise ReplicaError(
            f"memory.sync db_path names {expected} but StudyLoop uses {actual}; "
            "point database.path and db_path at the same file before replicating"
        )
