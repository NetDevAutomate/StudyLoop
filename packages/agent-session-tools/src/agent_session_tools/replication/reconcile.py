"""Exact historical bases for native projection updates, never retention authority.

Only native projection metadata opts into fast-forward. Evidence/interpretations
remain immutable; unknown bases and competing edits remain explicit conflicts.

One rule has no basis: a legacy SQL copy. Before the structured protocol, the
SQL sync copied ``sessions`` and ``messages`` rows between machines, so the
first structured contact finds the same native session on both sides with no
shared basis and exporter-derived differences (``metadata`` keys, an
``import_fingerprint``, message ``seq``/``model``/``timestamp``). Such a
receiver row advances only when it is an information subset of the incoming
row (``legacy_subset``): no timestamp and no claim by the sender decides it,
and nothing only the receiver holds is discarded.
"""

import json
from pathlib import Path
import re

from ..context.store import _hash, _json
from .policy import ReplicaError

MUTABLE = ("sessions", "messages")
#: Column defaults a legacy copy may carry in place of the sender's value.
DEFAULTS = {"sessions": {"session_type": "work"}}
#: The exporter's own cache key, rewritten by every exporter version. Issue
#: 0003: 32 codex rows differed only in its format, the new value embedding
#: the old one.
CACHE_KEYS = {"sessions": ("fingerprint",)}


def _object(value):
    if value is None:
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def unclassifiable_path(value):
    """A non-absolute ``project_path`` no root can ever match (``project_for_path``).

    Old Claude Code subagent exports stored the dash-encoded project directory
    followed by the parent session id (issue 0004).
    """
    return isinstance(value, str) and bool(value) and not Path(value).is_absolute()


def legacy_subset(table, local, incoming, *, relaxed_path=False):
    """Is the receiver's row an information subset of the incoming row?

    ``sessions``: same ``id`` and ``source``; ``project_path`` equal, or (with
    ``relaxed_path``) the receiver's is not absolute, which no root can ever
    classify; every other receiver value NULL, the column default, or equal;
    every receiver ``metadata`` key present in the incoming metadata with an
    equal value, except the exporter cache key. ``messages``: the same
    ``(id, session_id, role, content)``; the sender's other columns are one
    coherent export of that same text.
    """
    if table == "messages":
        return all(
            local.get(key) == incoming.get(key)
            for key in ("id", "session_id", "role", "content")
        )
    if table != "sessions":
        return False
    if any(local.get(key) != incoming.get(key) for key in ("id", "source")):
        return False
    path = local.get("project_path")
    if path != incoming.get("project_path") and not (
        relaxed_path and unclassifiable_path(path)
    ):
        return False
    defaults = DEFAULTS.get(table, {})
    for key, value in local.items():
        if key in ("id", "source", "project_path") or value is None:
            continue
        if key == "metadata":
            mine, theirs = _object(value), _object(incoming.get(key))
            if mine is None or theirs is None:
                return False
            ignored = CACHE_KEYS.get(table, ())
            if any(
                name not in ignored and (name not in theirs or theirs[name] != item)
                for name, item in mine.items()
            ):
                return False
            continue
        if value != incoming.get(key) and not (
            key in defaults and value == defaults[key]
        ):
            return False
    return True


def decide(base, local, incoming):
    """Three-way decision over exact bindings; timestamps never decide ownership."""
    if local == incoming:
        return "identical"
    if base is None:
        return "conflict"
    if local == base:
        return "advance"
    if incoming == base:
        return "keep_local"
    return "conflict"


def row_binding(table, row):
    if table not in MUTABLE or "id" not in row:
        raise ReplicaError("Unsupported mutable projection identity")
    return _hash(_json({"id": row["id"]})), _hash(_json(dict(row)))


def choose_basis(conn, peer, scope):
    row = conn.execute(
        """SELECT o.id,o.direction,o.offer_json FROM context_replica_basis_sets b
        JOIN context_replica_offers o ON o.id=b.offer_id AND o.direction=b.direction
        JOIN context_replica_peers p ON p.peer=o.peer
        JOIN context_access_state a ON a.instance=p.local_instance AND a.id=1
        WHERE o.peer=? AND o.scope=? AND o.receipt_json IS NOT NULL AND (
          (o.direction='out' AND o.status='acknowledged') OR
          (o.direction='in' AND o.status='applied'))
        ORDER BY b.sequence DESC LIMIT 1""",
        (peer, scope),
    ).fetchone()
    if row is None:
        return None
    import json

    return {"offer_id": row[0], "sender": json.loads(row[2])["plan"]["sender"]["node"]}


def record_basis(conn, offer_id, direction, tables, *, refused=frozenset()):
    """Persist a complete wire-version manifest with its offer/merged receipt.

    An inbound kept-local row can retain an already established old basis. This
    table records reconciliation knowledge, not a claim that this peer authored
    or committed the current local row. No source bodies are retained here.
    ``refused`` names sessions the receiver left untouched: neither they nor
    their messages become shared knowledge, so the next transfer judges them
    again from no basis.
    """
    if not conn.in_transaction or direction not in ("in", "out"):
        raise ReplicaError("Basis recording requires an offer transaction")
    if conn.execute(
        "SELECT 1 FROM context_replica_basis_sets WHERE offer_id=? AND direction=?",
        (offer_id, direction),
    ).fetchone():
        return
    count = 0
    for table in MUTABLE:
        owner = "id" if table == "sessions" else "session_id"
        for row in tables[table]:
            if row[owner] in refused:
                continue
            key, binding = row_binding(table, row)
            conn.execute(
                "INSERT INTO context_replica_row_bases VALUES (?,?,?,?,?)",
                (offer_id, direction, table, key, binding),
            )
            count += 1
    conn.execute(
        "INSERT INTO context_replica_basis_sets(offer_id,direction,row_count) VALUES (?,?,?)",
        (offer_id, direction, count),
    )


class Reconciler:
    def __init__(self, conn, peer, local_node, scope, basis):
        self.conn, self.peer = conn, peer
        self.basis, self.direction = None, None
        #: ``(table, key_sha256)`` rows of the basis the receipt says were refused.
        self.excluded = set()
        self.kept_local = 0
        #: ``(table, id)`` rows the content phase decided to adopt before writing
        #: (a never-classified legacy copy taking the sender's classification).
        self.adopted = set()
        if basis is None:
            return
        if (
            not isinstance(basis, dict)
            or set(basis) != {"offer_id", "sender"}
            or not isinstance(basis["offer_id"], str)
            or re.fullmatch(r"[0-9a-f]{64}", basis["offer_id"]) is None
            or basis["sender"] not in (peer, local_node)
        ):
            raise ReplicaError("Invalid reconciliation basis")
        direction = "out" if basis["sender"] == local_node else "in"
        row = conn.execute(
            """SELECT b.row_count,o.receipt_json FROM context_replica_basis_sets b
            JOIN context_replica_offers o ON o.id=b.offer_id AND o.direction=b.direction
            JOIN context_replica_peers p ON p.peer=o.peer
            JOIN context_access_state a ON a.instance=p.local_instance AND a.id=1
            WHERE b.offer_id=? AND b.direction=? AND o.peer=? AND o.scope=? AND o.receipt_json IS NOT NULL
              AND o.status=?""",
            (
                basis["offer_id"],
                direction,
                peer,
                scope,
                "acknowledged" if direction == "out" else "applied",
            ),
        ).fetchone()
        if row is None:
            raise ReplicaError("Reconciliation basis has no completed shared transfer")
        actual = conn.execute(
            "SELECT count(*) FROM context_replica_row_bases WHERE offer_id=? AND direction=?",
            (basis["offer_id"], direction),
        ).fetchone()[0]
        if actual != row[0]:
            raise ReplicaError("Reconciliation basis is incomplete")
        self.basis, self.direction = basis["offer_id"], direction
        # The sender recorded its basis for every row it sent before the
        # receiver decided; the receipt names the rows the receiver refused.
        # They were never shared knowledge, so the lookup treats them as absent.
        refused = json.loads(row[1]).get("refused_keys") or {}
        self.excluded = {
            (table, key) for table in MUTABLE for key in refused.get(table, ())
        }

    def action(self, table, local, incoming):
        action = self.decision(table, local, incoming)
        if action == "keep_local":
            self.kept_local += 1
        return action

    def decision(self, table, local, incoming):
        """The merge decision without side effects; ``action`` counts it."""
        if table not in MUTABLE:
            return "conflict"
        if (table, incoming.get("id")) in self.adopted:
            return "advance"
        # Positional native IDs must not overwrite historical conversation text.
        # Native exporters already issue revision IDs for changed role/content.
        fixed = (
            ("id", "source", "project_path")
            if table == "sessions"
            else ("id", "session_id", "role", "content")
        )
        if any(local[key] != incoming[key] for key in fixed):
            return "conflict"
        key, new = row_binding(table, incoming)
        old = row_binding(table, local)[1]
        base = None
        if self.basis is not None and (table, key) not in self.excluded:
            row = self.conn.execute(
                "SELECT row_sha256 FROM context_replica_row_bases WHERE offer_id=? AND direction=? AND table_name=? AND key_sha256=?",
                (self.basis, self.direction, table, key),
            ).fetchone()
            base = row[0] if row else None
        action = decide(base, old, new)
        if (
            action == "conflict"
            and base is None
            and legacy_subset(table, local, incoming)
        ):
            # First structured contact with a legacy SQL copy of the same row.
            return "advance"
        return action
