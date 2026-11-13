"""Digest, classify and render the sessions two replicas refuse to merge.

A legacy SQL-sync copy and the native re-export of the same session differ in
header fields, exporter rendering or real content, and the content phase leaves
both copies untouched for ever ("Divergent sessions identity"). ``session-sync
forks`` compares the two copies without moving either body: each side computes
a *digest* of its copy (header, native-file presence, learner-row counts and,
per message, role, sha256 of the normalised text, timestamp and a first-line
excerpt of at most :data:`EXCERPT` characters). The peer's digest travels over
the replica channel through the read-only ``fork_digest`` operation, which
answers only for sessions the answering replica has already refused from that
peer. ``classify`` recommends a keep side per id, ``render`` writes the decision
sheet, and ``write`` adds the two id lists that ``session-sync resolve`` reads.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .policy import ReplicaError
from .resolve import LATEST_RECEIPT, native_present, user_authored_counts
from ..context.store import _hash, _json

#: Longest run of any message a digest, sheet or id list may carry.
EXCERPT = 60
#: Mirrors ``sync._SAFE_SESSION_ID`` without importing the CLI module.
SAFE_ID = re.compile(r"^[a-zA-Z0-9_.-]+$")
HEADER_FIELDS = (
    "project_path",
    "created_at",
    "updated_at",
    "import_fingerprint",
    "metadata_keys",
    "session_type",
    "source",
    "message_count",
)
REFUSED_ONLY = "Fork digest is limited to sessions this replica refused from the peer"
INVALID_DIGEST = "Invalid fork digest from the peer"
REEXPORT_FIRST = "re-export native first"
ONE_SIDE = "one side only"
#: Ids per ``fork_digest`` call, so one answer stays well inside the wire's frame bound.
DIGEST_CHUNK = 500
#: Suffixes of the two id lists written beside the sheet.
RESOLVE_LOCAL = ".resolve-local.txt"
RESOLVE_PEER = ".resolve-peer.txt"

_WHITESPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalise(text: str | None) -> str:
    """Undo the old exporter's renderings so equal text hashes equally.

    The legacy exporter wrote ESC as the two characters ``^[`` and CR as ``^M``;
    the current one keeps the bytes. Whitespace runs collapse and the ends strip.
    """
    text = (text or "").replace("^[", "\x1b").replace("^M", "\r")
    return _WHITESPACE.sub(" ", text).strip()


def excerpt(text: str | None) -> str:
    """The first line of the normalised text, at most :data:`EXCERPT` characters.

    C0 control characters (ESC included) are dropped so a sheet never replays a
    terminal escape sequence when it is printed.
    """
    first = (text or "").replace("^[", "\x1b").replace("^M", "\r")
    first = first.strip().split("\n", 1)[0]
    return _CONTROL.sub("", _WHITESPACE.sub(" ", first)).strip()[:EXCERPT]


def validate_ids(ids: Any, *, limit: int) -> list[str]:
    """``ids`` as the wire delivers them: a bounded list of safe session ids."""
    if (
        not isinstance(ids, list)
        or len(ids) > limit
        or not all(isinstance(i, str) and SAFE_ID.match(i) for i in ids)
    ):
        raise ReplicaError(
            f"Fork digest ids must be a list of at most {limit} safe session ids"
        )
    return ids


def validate_digest(value: Any) -> dict[str, dict[str, Any]]:
    """The peer's digest as the wire delivers it, checked and bounded before use.

    Every entry must carry the ``header`` dict, ``native_present``, the
    ``user_rows`` dict and ``messages`` as ``[role, sha256, timestamp, excerpt]``
    lists. Excerpts are cut to :data:`EXCERPT` and stripped of control characters
    here, so the bound holds whatever the peer's build sent. Anything else raises
    :class:`ReplicaError` instead of a traceback from :func:`classify`.
    """
    if not isinstance(value, dict):
        raise ReplicaError(INVALID_DIGEST)
    checked: dict[str, dict[str, Any]] = {}
    for sid, entry in value.items():
        if not (
            isinstance(sid, str)
            and SAFE_ID.match(sid)
            and isinstance(entry, dict)
            and isinstance(entry.get("header"), dict)
            and isinstance(entry.get("user_rows"), dict)
            and isinstance(entry.get("messages"), list)
            and (
                entry.get("native_present") is None
                or isinstance(entry["native_present"], bool)
            )
        ):
            raise ReplicaError(INVALID_DIGEST)
        messages = []
        for message in entry["messages"]:
            if not (
                isinstance(message, list)
                and len(message) == 4
                and all(isinstance(m, str) or m is None for m in message)
            ):
                raise ReplicaError(INVALID_DIGEST)
            role, digest_hash, timestamp, text = message
            messages.append(
                [
                    role,
                    digest_hash,
                    timestamp,
                    _CONTROL.sub("", text or "")[:EXCERPT],
                ]
            )
        checked[sid] = {**entry, "messages": messages}
    return checked


def digest(conn: sqlite3.Connection, ids: list[str]) -> dict[str, dict[str, Any]]:
    """Per id, the header, native presence, learner-row counts and message digests.

    Ids with no local ``sessions`` row are omitted. Message bodies never leave
    this function: each message becomes ``[role, sha256, timestamp, excerpt]``.
    """
    result: dict[str, dict[str, Any]] = {}
    for sid in ids:
        session = conn.execute(
            "SELECT source, project_path, created_at, updated_at, metadata,"
            " import_fingerprint, session_type FROM sessions WHERE id=?",
            (sid,),
        ).fetchone()
        if session is None:
            continue
        source, project_path, created, updated, metadata, fingerprint, kind = session
        try:
            loaded = json.loads(metadata) if metadata else {}
        except ValueError:
            loaded = {}
        messages = [
            [
                role,
                hashlib.sha256(normalise(content).encode()).hexdigest(),
                timestamp,
                excerpt(content),
            ]
            for role, content, timestamp in conn.execute(
                "SELECT role, content, timestamp FROM messages WHERE session_id=?"
                " ORDER BY COALESCE(timestamp,''), COALESCE(seq,0), id",
                (sid,),
            )
        ]
        result[sid] = {
            "header": {
                "project_path": project_path,
                "created_at": created,
                "updated_at": updated,
                "import_fingerprint": fingerprint,
                "metadata_keys": sorted(loaded) if isinstance(loaded, dict) else [],
                "session_type": kind,
                "source": source,
                "message_count": len(messages),
            },
            "native_present": native_present(source, sid),
            "user_rows": user_authored_counts(conn, sid),
            "messages": messages,
        }
    return result


def refused_directions(conn: sqlite3.Connection, peer: str) -> dict[str, str]:
    """Which direction's latest receipt names each local session: ``in``, ``out`` or both.

    ``in`` means this replica refused the peer's copy; ``out`` means the peer
    refused this replica's copy. Both are normal once each side has pushed.
    """
    keys: dict[str, list[str]] = {}
    for direction in ("in", "out"):
        for key in _direction_keys(conn, peer, direction):
            keys.setdefault(key, []).append(direction)
    return {
        row[0]: "+".join(keys[_hash(_json({"id": row[0]}))])
        for row in conn.execute("SELECT id FROM sessions")
        if _hash(_json({"id": row[0]})) in keys
    }


def _direction_keys(conn, peer, direction):
    row = conn.execute(LATEST_RECEIPT, (peer, direction)).fetchone()
    if row is None:
        return ()
    return (json.loads(row[0]).get("refused_keys") or {}).get("sessions") or ()


def relation(local: Counter, peer: Counter) -> str:
    """Multiset relation of the two sides' ``(role, hash)`` pairs."""
    if local == peer:
        return "equal"
    if not (local - peer):
        return "peer_superset"
    if not (peer - local):
        return "local_superset"
    return "neither"


def _native_side(local: dict | None, peer: dict | None) -> str:
    on_local = bool(local and local["native_present"])
    on_peer = bool(peer and peer["native_present"])
    if on_local and on_peer:
        return "both"
    if on_local:
        return "local"
    if on_peer:
        return "peer"
    return "none"


def _pairs(entry: dict | None) -> Counter:
    return Counter((m[0], m[1]) for m in entry["messages"]) if entry else Counter()


def _roles(only: Counter) -> dict[str, int]:
    roles: Counter = Counter()
    for (role, _), n in only.items():
        roles[role] += n
    return dict(sorted(roles.items()))


def _span(entry: dict | None) -> str:
    if not entry or not entry["messages"]:
        return "-"
    stamps = [m[2] for m in entry["messages"] if m[2]]
    if not stamps:
        return "no ts"
    return f"{min(stamps)}–{max(stamps)}"


def _first_excerpt(entry: dict | None) -> str:
    return entry["messages"][0][3] if entry and entry["messages"] else ""


def classify(
    local: dict[str, dict],
    peer: dict[str, dict],
    local_name: str,
    peer_name: str,
    *,
    refused_as: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """One row per id with the text relation, user-text loss and a keep recommendation.

    A superset side is kept. When neither side contains the other, user-authored
    text decides: the side holding user text the other lacks is kept, ``manual``
    when both do, and the native side when only assistant renderings differ.
    Equal text (a header-only difference) keeps the native side. The row is
    flagged ``re-export native first`` whenever the discarded side is the one
    holding the harness's own file, because the next export re-creates it.
    """
    rows = []
    for index, sid in enumerate(sorted(set(local) | set(peer)), start=1):
        entry_local, entry_peer = local.get(sid), peer.get(sid)
        pairs_local, pairs_peer = _pairs(entry_local), _pairs(entry_peer)
        rel = relation(pairs_local, pairs_peer)
        only_local, only_peer = pairs_local - pairs_peer, pairs_peer - pairs_local
        user_only = {
            "local": sum(n for (role, _), n in only_local.items() if role == "user"),
            "peer": sum(n for (role, _), n in only_peer.items() if role == "user"),
        }
        native = _native_side(entry_local, entry_peer)
        flags: list[str] = []
        if entry_local is None or entry_peer is None:
            recommend = "peer" if entry_local is None else "local"
            flags.append(ONE_SIDE)
        elif rel == "peer_superset":
            recommend = "peer"
        elif rel == "local_superset":
            recommend = "local"
        elif user_only["local"] and user_only["peer"]:
            recommend = "manual"
        elif user_only["local"] or user_only["peer"]:
            recommend = "local" if user_only["local"] else "peer"
        else:
            # Equal text, or only assistant renderings differ: keep the native copy.
            recommend = native if native in ("local", "peer") else "peer"
            if native not in ("local", "peer"):
                flags.append("no native side; either copy")
        loser = {"local": "peer", "peer": "local"}.get(recommend)
        if loser is not None and native == loser:
            flags.append(REEXPORT_FIRST)
        header_local = entry_local["header"] if entry_local else {}
        header_peer = entry_peer["header"] if entry_peer else {}
        header_diff = [
            field
            for field in HEADER_FIELDS
            if field != "message_count"
            and header_local.get(field) != header_peer.get(field)
        ]
        rows.append(
            {
                "index": index,
                "id": sid,
                "source": header_local.get("source") or header_peer.get("source"),
                "native": native,
                "relation": rel,
                "recommend": recommend,
                "flags": flags,
                "user_only": user_only,
                "loses_user_text": recommend == "manual"
                or bool(loser and user_only[loser]),
                "only": {"local": _roles(only_local), "peer": _roles(only_peer)},
                "header_diff": header_diff,
                "project_path": {
                    "local": header_local.get("project_path"),
                    "peer": header_peer.get("project_path"),
                },
                "messages": {
                    "local": header_local.get("message_count", 0),
                    "peer": header_peer.get("message_count", 0),
                },
                "span": {"local": _span(entry_local), "peer": _span(entry_peer)},
                "first_excerpt": {
                    "local": _first_excerpt(entry_local),
                    "peer": _first_excerpt(entry_peer),
                },
                "user_rows": {
                    "local": entry_local["user_rows"] if entry_local else {},
                    "peer": entry_peer["user_rows"] if entry_peer else {},
                },
                "refused_as": (refused_as or {}).get(sid, "?"),
            }
        )
    return rows


def _keep_label(row, local_name, peer_name):
    if row["recommend"] == "manual":
        return "manual"
    return f"keep {peer_name if row['recommend'] == 'peer' else local_name}"


def _counts(roles: dict[str, int]) -> str:
    return ", ".join(f"{n} {role}" for role, n in roles.items()) or "0"


def _cell(value) -> str:
    return str(value if value is not None else "-").replace("|", "\\|")


def render(rows: list[dict[str, Any]], local_name: str, peer_name: str) -> str:
    """The decision sheet: a Summary and the table in decision-sheet.md's columns.

    Counts only; the only message text is the digest excerpt, already bounded.
    """
    labels = Counter(_keep_label(r, local_name, peer_name) for r in rows)
    relations = Counter(r["relation"] for r in rows)
    lines = [
        f"# Decision sheet — {len(rows)} session(s) session-sync leaves untouched "
        f"between {local_name} and {peer_name}",
        "",
        f"L = this machine (`{local_name}`), P = the peer (`{peer_name}`). Counts only; "
        f"no message text beyond a {EXCERPT}-character first-line excerpt.",
        "",
        "## Summary",
        "",
        "- Recommendation: "
        + ", ".join(
            f"{label}: {labels[label]}"
            for label in (f"keep {peer_name}", f"keep {local_name}", "manual")
        ),
        "- Text relation: "
        + ", ".join(
            f"{name}: {relations[name]}"
            for name in ("peer_superset", "local_superset", "equal", "neither")
        ),
    ]
    at_risk = [r for r in rows if r["loses_user_text"]]
    lines.append(
        "- Loses user-authored text whichever side is kept: "
        + (
            "; ".join(
                f"`{r['id']}` (user text only on L: {r['user_only']['local']}, "
                f"only on P: {r['user_only']['peer']})"
                for r in at_risk
            )
            or "none"
        )
    )
    lines.append("- Recommended keep side per id:")
    for r in rows:
        flags = f" ({'; '.join(r['flags'])})" if r["flags"] else ""
        lines.append(f"  - `{r['id']}`: {_keep_label(r, local_name, peer_name)}{flags}")
    lines += [
        "",
        "## Table",
        "",
        "| # | Session id | Source / native | project_path L→P | Msgs L/P | "
        "First–last msg ts (L/P) | Refused as | What differs | Superset? | Recommend | Loses |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        native = {"local": local_name, "peer": peer_name}.get(r["native"], r["native"])
        paths = r["project_path"]
        path_cell = (
            f"same: `{_cell(paths['local'])}`"
            if paths["local"] == paths["peer"]
            else f"`{_cell(paths['local'])}` → `{_cell(paths['peer'])}`"
        )
        differs = (
            f"header: {', '.join(r['header_diff']) or 'same'}; "
            f"L-only msgs: {_counts(r['only']['local'])}; "
            f"P-only msgs: {_counts(r['only']['peer'])}"
        )
        loser = {"local": "P", "peer": "L"}.get(r["recommend"])
        if r["recommend"] == "manual":
            loses = (
                f"user text either way (L {r['user_only']['local']}, "
                f"P {r['user_only']['peer']})"
            )
        else:
            side = "peer" if loser == "P" else "local"
            loses = f"{loser}-only msgs: {_counts(r['only'][side])}"
            if r["user_only"][side]:
                loses += f" (**{r['user_only'][side]} user**)"
        flags = f" — {'; '.join(r['flags'])}" if r["flags"] else ""
        lines.append(
            "| "
            + " | ".join(
                [
                    str(r["index"]),
                    f"`{r['id']}`",
                    f"{_cell(r['source'])} / {native}",
                    path_cell,
                    f"{r['messages']['local']} / {r['messages']['peer']}",
                    f"{_cell(r['span']['local'])} / {_cell(r['span']['peer'])}",
                    _cell(r["refused_as"]),
                    differs,
                    r["relation"],
                    f"**{_keep_label(r, local_name, peer_name)}**{flags}",
                    loses,
                ]
            )
            + " |"
        )
    lines += ["", "## First message excerpt (L / P)", ""]
    for r in rows:
        first = r["first_excerpt"]
        lines.append(
            f"- `{r['id']}`: `{_cell(first['local'])}` / `{_cell(first['peer'])}`"
        )
    lines.append("")
    return "\n".join(lines)


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def write(
    rows: list[dict[str, Any]], output: Path, local_name: str, peer_name: str
) -> dict[str, Path]:
    """Write the sheet and the two id lists beside it, all mode 0600.

    ``<output>.resolve-local.txt`` lists the ids to resolve on this machine
    (recommendation keep peer); ``<output>.resolve-peer.txt`` lists the ids the
    peer must resolve (recommendation keep local). Each starts with a ``# ``
    line naming the command. ``manual`` ids appear in neither list, nor do ids
    only one side still holds (flag ``one side only``): ``resolve`` refuses an id
    without a local row and would reject the whole file with it.
    """
    output = Path(output)
    local_list = output.with_name(output.name + RESOLVE_LOCAL)
    peer_list = output.with_name(output.name + RESOLVE_PEER)
    _write_private(output, render(rows, local_name, peer_name))
    _write_private(
        local_list,
        "\n".join(
            [f"# session-sync resolve {peer_name} --from-file {local_list} --keep peer"]
            + [
                r["id"]
                for r in rows
                if r["recommend"] == "peer" and ONE_SIDE not in r["flags"]
            ]
        )
        + "\n",
    )
    _write_private(
        peer_list,
        "\n".join(
            [
                f"# on {peer_name}: session-sync resolve {local_name} "
                f"--from-file {peer_list.name} --keep peer"
            ]
            + [
                r["id"]
                for r in rows
                if r["recommend"] == "local" and ONE_SIDE not in r["flags"]
            ]
        )
        + "\n",
    )
    return {"sheet": output, "resolve_local": local_list, "resolve_peer": peer_list}
