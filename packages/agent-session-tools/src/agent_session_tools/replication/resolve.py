"""Evict a refused legacy fork locally so the peer's copy can arrive.

The content phase refuses a ``sessions`` row per identity when both sides hold
the same id with different information ("Divergent sessions identity"). The
receipt names the refused rows by basis key on both sides, and the next
transfer refuses them again, forever. ``resolve`` runs on the machine whose
copy is discarded: it evicts that copy with the reversible lifecycle purge
(``lifecycle.eviction`` + ``purge_session(permanent=False)``), which writes
``context_erasure_pending`` and no tombstone, so the peer's copy is inserted
by the next pull or push. Nothing deletes remotely and the wire gains no
operation; ``--keep`` therefore accepts only ``peer``.

Every id is checked before any eviction and the whole invocation is one
transaction: a single refusal rolls everything back.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..context import lifecycle
from ..context.scope import ScopePolicy, _audit
from ..context.store import _hash, _json
from .policy import PeerPolicy, ReplicaError

KEEP_PEER_ONLY = (
    "--keep accepts only peer: run resolve on the machine whose copy is discarded;"
    " keep local there is keep peer here"
)
NATIVE_RECREATES = "the next export re-creates this copy"

# The newest receipt this node holds for the peer, per direction. ``in``
# receipts are the ones this node issued as receiver; ``out`` receipts are the
# peer's, acknowledged after a push from here.
LATEST_RECEIPT = """SELECT receipt_json FROM context_replica_offers
    WHERE peer=? AND direction=? AND receipt_json IS NOT NULL
    ORDER BY created_at DESC, id DESC LIMIT 1"""

USER_TABLES = {
    "notes": "session_notes",
    "tags": "session_tags",
    "learning_metadata": "session_learning_metadata",
}


def refused_session_keys(conn: sqlite3.Connection, peer: str) -> set[str]:
    """Basis keys of the sessions the latest receipt for ``peer`` refused, both directions."""
    keys: set[str] = set()
    for direction in ("in", "out"):
        row = conn.execute(LATEST_RECEIPT, (peer, direction)).fetchone()
        if row is None:
            continue
        refused = json.loads(row[0]).get("refused_keys") or {}
        keys.update(refused.get("sessions") or ())
    return keys


def refused_session_ids(conn: sqlite3.Connection, peer: str) -> list[str]:
    """Local session ids whose basis key the latest receipt for ``peer`` refused."""
    keys = refused_session_keys(conn, peer)
    if not keys:
        return []
    return sorted(
        row[0]
        for row in conn.execute("SELECT id FROM sessions")
        if _hash(_json({"id": row[0]})) in keys
    )


def native_present(source: str, session_id: str) -> bool | None:
    """Whether this machine's harness store still holds the session.

    ``None`` means the source has no known native store to check.
    """
    if source == "kiro_cli":
        return _kiro_present(session_id.removeprefix("kiro_"))
    if source == "codex":
        from ..exporters.codex import CodexExporter

        exporter = CodexExporter()
        name = session_id.removeprefix("codex_") + ".jsonl"
        return any(
            any(root.rglob(name))
            for root in (exporter.sessions_dir, exporter.archived_dir)
            if root.is_dir()
        )
    if source == "grok":
        from ..exporters.grok import GrokExporter

        root = GrokExporter().sessions_dir
        if not root.is_dir():
            return False
        native = session_id.removeprefix("grok_")
        for history in root.rglob("chat_history.jsonl"):
            if history.parent.name == native:
                return True
            try:
                info = json.loads((history.parent / "summary.json").read_text())
                info = info.get("info", {}) if isinstance(info, dict) else {}
            except (OSError, ValueError):
                continue
            if info.get("id") is not None and str(info["id"]) == native:
                return True
        return False
    return None


def _kiro_present(conversation_id: str) -> bool:
    from ..exporters import kiro

    path = Path(kiro.KIRO_DB)
    if not path.is_file():
        return False
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name IN ('conversations_v2','conversations')"
            )
        }
        if (
            "conversations_v2" in tables
            and conn.execute(
                "SELECT 1 FROM conversations_v2 WHERE conversation_id=? LIMIT 1",
                (conversation_id,),
            ).fetchone()
        ):
            return True
        # v1 keeps the id only inside the JSON value.
        return "conversations" in tables and bool(
            conn.execute(
                "SELECT 1 FROM conversations WHERE json_valid(value)"
                " AND json_extract(value,'$.conversation_id')=? LIMIT 1",
                (conversation_id,),
            ).fetchone()
        )
    finally:
        conn.close()


def user_authored_counts(conn: sqlite3.Connection, session_id: str) -> dict[str, int]:
    """Rows a learner wrote against the local copy; losing them needs ``--force``."""
    counts = {
        name: conn.execute(
            f"SELECT count(*) FROM {table} WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        for name, table in USER_TABLES.items()
    }
    with lifecycle.selected_records(conn, session_id) as selected:
        counts["learner_records"] = conn.execute(
            f"SELECT count(*) FROM {selected}"
        ).fetchone()[0]
    counts["citations"] = conn.execute(
        "SELECT count(*) FROM context_citations WHERE evidence_id IN"
        " (SELECT id FROM context_evidence WHERE session_id=?)",
        (session_id,),
    ).fetchone()[0]
    return counts


def read_ids(path: Path | str) -> list[str]:
    """One session id per line; blank lines and ``#`` comments are skipped."""
    ids = []
    for line in Path(path).read_text().splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            ids.append(text)
    return ids


def resolve(
    path: Path | str,
    config: dict[str, Any],
    peer: str,
    ids: list[str],
    *,
    keep: str = "peer",
    force: bool = False,
) -> dict[str, Any]:
    """Evict the listed refused copies so ``peer``'s copies arrive on the next transfer."""
    if keep != "peer":
        raise ReplicaError(KEEP_PEER_ONLY)
    PeerPolicy.from_config(config, peer, controls_only=True)
    if not ids:
        raise ReplicaError("resolve requires at least one session id")
    digest = ScopePolicy.from_config(config).digest
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        lifecycle.require_schema(conn)
        mode = conn.execute(
            "SELECT mode FROM context_lifecycle_mode WHERE id=1"
        ).fetchone()
        if mode is None or mode[0] != "ordinary":
            raise ReplicaError("A lifecycle operation is already active")
        keys = refused_session_keys(conn, peer)
        checked = [_check(conn, peer, sid, keys, force) for sid in ids]
        sessions = [_evict(conn, peer, item, digest) for item in checked]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "peer": peer,
        "kept": "peer",
        "sessions": sessions,
        "totals": {
            "sessions": len(sessions),
            "messages": sum(s["evicted"]["messages"] for s in sessions),
            "evidence": sum(s["evicted"]["evidence"] for s in sessions),
        },
    }


def _check(conn, peer, session_id, keys, force) -> dict[str, Any]:
    row = conn.execute(
        "SELECT source FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    if row is None:
        raise ReplicaError(f"{session_id}: no local session with this id")
    source = row["source"]
    if conn.execute(
        "SELECT 1 FROM context_tombstones WHERE session_id=?", (session_id,)
    ).fetchone():
        raise ReplicaError(
            f"{session_id}: a forget tombstone exists; resolve only evicts refused copies"
        )
    if conn.execute(
        "SELECT 1 FROM context_retirements WHERE kind='session' AND object_id=?",
        (session_id,),
    ).fetchone():
        raise ReplicaError(f"{session_id}: the session is retired")
    if conn.execute(
        "SELECT 1 FROM context_replica_denials WHERE kind='session' AND object_id=?"
        " AND status!='released'",
        (session_id,),
    ).fetchone():
        raise ReplicaError(f"{session_id}: a peer denial is active for this session")
    if _hash(_json({"id": session_id})) not in keys:
        raise ReplicaError(
            f"{session_id}: not named in the latest receipt's refused_keys for peer"
            f" {peer}; run a transfer first or check the id"
        )
    user_rows = user_authored_counts(conn, session_id)
    if any(user_rows.values()) and not force:
        held = ", ".join(f"{name} {n}" for name, n in user_rows.items() if n)
        raise ReplicaError(
            f"{session_id}: the local copy has user-authored rows ({held});"
            " pass --force to discard them"
        )
    present = native_present(source, session_id)
    if present and not force:
        raise ReplicaError(
            f"{session_id}: this machine's {source} store still holds the session;"
            f" {NATIVE_RECREATES}; pass --force to evict anyway"
        )
    return {
        "id": session_id,
        "source": source,
        "native_present": present,
        "user_rows": user_rows,
    }


def _evict(conn, peer, item, digest) -> dict[str, Any]:
    session_id = item["id"]
    project = conn.execute(
        "SELECT project_id, assignment_kind FROM context_session_projects WHERE session_id=?",
        (session_id,),
    ).fetchone()
    evicted = {
        name: conn.execute(
            f"SELECT count(*) FROM {table} WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        for name, table in (("messages", "messages"), ("evidence", "context_evidence"))
    }
    with lifecycle.eviction(conn):
        lifecycle.purge_session(conn, session_id, permanent=False)
    _audit(
        conn,
        action="session",
        subject=session_id,
        before=[project["project_id"], project["assignment_kind"]] if project else None,
        after=None,
        actor=f"resolve:{peer}",
        digest=digest,
    )
    return {**item, "evicted": evicted}
