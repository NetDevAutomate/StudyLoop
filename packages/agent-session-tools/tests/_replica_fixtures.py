"""Two-replica helpers shared by the replica content and resolve tests.

The underscore prefix keeps pytest from collecting this module. A test module
declares its own ``replicas`` fixture as ``yield from two_replicas(tmp_path,
monkeypatch)``; importing a fixture function would shadow the parameter name.
"""

import json

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.replication.policy import PeerPolicy, hello, negotiate


def two_replicas(tmp_path, monkeypatch):
    """Nodes ``a`` and ``b`` sharing a personal grant; A's config is the active one."""
    result = {}
    for node, other in (("a", "b"), ("b", "a")):
        config = {
            "memory": {
                "default_scope": "personal",
                "projects": {
                    "p": {
                        "scope": "personal",
                        "roots": [str(tmp_path / node / "personal")],
                    },
                    "w": {"scope": "work", "roots": [str(tmp_path / node / "work")]},
                },
                "sync": {
                    "node_id": node,
                    "peers": {other: {"allowed_scopes": ["personal"]}},
                },
            }
        }
        path = tmp_path / f"{node}.db"
        conn = records.connect(path)
        apply_policy(
            conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False
        )
        result[node] = {"conn": conn, "path": path, "config": config}
    config_path = tmp_path / "active.json"
    config_path.write_text(json.dumps(result["a"]["config"]))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(config_path))
    monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
    yield result
    for row in result.values():
        row["conn"].close()


def plan(replicas):
    hellos = []
    for node, other in (("a", "b"), ("b", "a")):
        item = replicas[node]
        item["conn"].rollback()
        hellos.append(
            hello(item["conn"], PeerPolicy.from_config(item["config"], other))
        )
    return negotiate(*hellos)


def staged_accepted(replicas):
    from agent_session_tools.replication import ledger

    a, b = replicas["a"], replicas["b"]
    offered = ledger.prepare_staged_offer(
        a["path"], a["config"], plan(replicas), "personal"
    )
    acceptance = ledger.accept_offer(b["path"], b["config"], "a", offered)
    ledger.record_acceptance(a["path"], a["config"], "b", offered, acceptance)
    return offered


def _share_root(replicas):
    """B also roots A's personal directory, as the extra roots did on both Macs."""
    b = replicas["b"]
    b["config"]["memory"]["projects"]["p"]["roots"].append(
        replicas["a"]["config"]["memory"]["projects"]["p"]["roots"][0]
    )
    apply_policy(
        b["conn"], ScopePolicy.from_config(b["config"]), actor="fixture", dry_run=False
    )


def _session_rows(conn, sid):
    conn.rollback()
    session = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
    messages = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY id", (sid,)
        )
    ]
    return session, messages


def legacy_copies(replicas):
    """A re-imported two native sessions; B holds the legacy SQL copies.

    ``copy`` is the same session: B's row has empty metadata, no import
    fingerprint, the default session type and a message with no seq/model.
    ``fork`` diverged: B's copy sits under another project directory and holds
    a message A never saw.
    """
    a, b = replicas["a"], replicas["b"]
    root = a["config"]["memory"]["projects"]["p"]["roots"][0]
    kiro = json.dumps({"source_path": "/home/a/.kiro/copy.jsonl", "fingerprint": "k2"})
    for conn, path, meta, fingerprint, kind in (
        (a["conn"], root + "/pdf_by_chapters", kiro, "kiro-v2:1", "study"),
        (b["conn"], root + "/notebooklm_pdf_by_chapters", "{}", None, "work"),
    ):
        conn.execute(
            "INSERT INTO sessions(id,source,project_path,metadata,import_fingerprint,session_type,created_at,updated_at)"
            " VALUES ('copy','kiro_cli',?,?,?,?,'2026-10-01T10:00:00','2026-10-01T11:00:00')",
            (root + "/tool", meta, fingerprint, kind),
        )
        conn.execute(
            "INSERT INTO sessions(id,source,project_path,metadata,import_fingerprint,session_type,created_at,updated_at)"
            " VALUES ('fork','kiro_cli',?,?,?,?,'2026-10-01T13:50:00','2026-10-01T15:51:00')",
            (path, meta, fingerprint, kind),
        )
    a["conn"].executemany(
        "INSERT INTO messages(id,session_id,role,content,model,timestamp,metadata,seq) VALUES (?,?,?,?,?,?,?,?)",
        [
            (
                "copy-1",
                "copy",
                "user",
                "LEGACY_SHARED",
                "claude",
                "2026-10-01T10:00:01.5",
                '{"channel":"chat"}',
                1,
            ),
            (
                "copy-2",
                "copy",
                "assistant",
                "SENDER_ONLY",
                "claude",
                "2026-10-01T10:00:02.5",
                '{"channel":"chat"}',
                2,
            ),
            ("fork-1", "fork", "user", "FORK_SENDER", None, None, "{}", 1),
        ],
    )
    b["conn"].executemany(
        "INSERT INTO messages(id,session_id,role,content,model,timestamp,metadata,seq) VALUES (?,?,?,?,?,?,?,?)",
        [
            (
                "copy-1",
                "copy",
                "user",
                "LEGACY_SHARED",
                None,
                "2026-10-01T10:00:01",
                "{}",
                None,
            ),
            ("copy-3", "copy", "assistant", "RECEIVER_ONLY", None, None, "{}", None),
            ("fork-2", "fork", "user", "FORK_RECEIVER", None, None, "{}", 1),
        ],
    )
    for item in (a, b):
        item["conn"].commit()
    _share_root(replicas)
    apply_policy(
        a["conn"], ScopePolicy.from_config(a["config"]), actor="fixture", dry_run=False
    )
