"""``session-sync resolve``: evict a refused legacy fork so the peer's copy can arrive.

Real two-replica schema. The transfer helper runs a staged A→B transfer through
the ledger API so the receipt (and its ``refused_keys``) persists on both sides,
exactly as a real push does.
"""

from importlib import import_module
import json
import sqlite3

import pytest
from typer.testing import CliRunner

from agent_session_tools.context import lifecycle
from agent_session_tools.context.store import _hash, _json
from agent_session_tools.replication import ledger, resolve
from agent_session_tools.replication.policy import ReplicaError

# Resolved under both invocation styles; see test_replica_content.py.
_fixtures = import_module(
    f"{__package__}._replica_fixtures" if __package__ else "_replica_fixtures"
)
legacy_copies = _fixtures.legacy_copies
staged_accepted = _fixtures.staged_accepted
two_replicas = _fixtures.two_replicas


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    yield from two_replicas(tmp_path, monkeypatch)


def transfer(replicas):
    """One staged A→B transfer; returns the receipt B issued and A acknowledged."""
    a, b = replicas["a"], replicas["b"]
    offered = staged_accepted(replicas)
    with ledger.release_staged_content(a["path"], a["config"], "b", offered) as staged:
        receipt = ledger.receive_content(
            b["path"], b["config"], "a", offered["id"], staged
        )
    ledger.acknowledge_content(a["path"], a["config"], "b", receipt)
    return receipt


def _count(conn, sql, *values):
    conn.rollback()
    return conn.execute(sql, values).fetchone()[0]


def _refused_fork(replicas):
    legacy_copies(replicas)
    receipt = transfer(replicas)
    assert receipt["refused_sessions"] == 1
    assert receipt["refused_keys"]["sessions"] == [_hash(_json({"id": "fork"}))]
    return receipt


def test_resolve_evicts_the_refused_fork_and_the_next_transfer_inserts_the_peers_copy(
    replicas,
):
    _refused_fork(replicas)
    b = replicas["b"]

    result = resolve.resolve(b["path"], b["config"], "a", ["fork"])

    assert result["peer"] == "a" and result["kept"] == "peer"
    (item,) = result["sessions"]
    assert item["id"] == "fork" and item["source"] == "kiro_cli"
    assert item["evicted"] == {"messages": 1, "evidence": 0}
    assert result["totals"] == {"sessions": 1, "messages": 1, "evidence": 0}
    assert "FORK_RECEIVER" not in json.dumps(result)
    conn = b["conn"]
    assert _count(conn, "SELECT count(*) FROM sessions WHERE id='fork'") == 0
    assert _count(conn, "SELECT count(*) FROM messages WHERE session_id='fork'") == 0
    audit = conn.execute(
        "SELECT actor, subject_id, after_json FROM context_scope_audit WHERE actor LIKE 'resolve:%'"
    ).fetchall()
    assert [tuple(r) for r in audit] == [("resolve:a", "fork", "null")]
    assert _count(conn, "SELECT count(*) FROM context_tombstones") == 0
    assert _count(conn, "SELECT count(*) FROM context_erasure_pending") == 1

    receipt = transfer(replicas)

    assert receipt["refused_sessions"] == 0
    conn.rollback()
    rows = conn.execute(
        "SELECT id, content FROM messages WHERE session_id='fork'"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("fork-1", "FORK_SENDER")]
    assert (
        conn.execute("SELECT project_path FROM sessions WHERE id='fork'").fetchone()[0]
        == replicas["a"]["config"]["memory"]["projects"]["p"]["roots"][0]
        + "/pdf_by_chapters"
    )
    assert (
        _count(
            conn,
            "SELECT count(*) FROM context_replica_row_bases WHERE offer_id=? AND direction='in'"
            " AND table_name='sessions' AND key_sha256=?",
            receipt["offer_id"],
            _hash(_json({"id": "fork"})),
        )
        == 1
    )


def test_resolve_refuses_an_id_no_receipt_refused(replicas):
    _refused_fork(replicas)
    b = replicas["b"]
    before = _count(b["conn"], "SELECT count(*) FROM messages")

    with pytest.raises(ReplicaError, match="copy: not named in the latest receipt"):
        resolve.resolve(b["path"], b["config"], "a", ["copy"])

    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='copy'") == 1
    assert _count(b["conn"], "SELECT count(*) FROM messages") == before


def test_resolve_refuses_user_authored_rows_unless_forced(replicas):
    _refused_fork(replicas)
    b = replicas["b"]
    b["conn"].execute(
        "INSERT INTO session_notes(session_id, notes) VALUES ('fork', 'mine')"
    )
    b["conn"].commit()

    with pytest.raises(
        ReplicaError, match="fork: the local copy has user-authored rows"
    ):
        resolve.resolve(b["path"], b["config"], "a", ["fork"])

    assert (
        _count(b["conn"], "SELECT count(*) FROM session_notes WHERE session_id='fork'")
        == 1
    )
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1

    result = resolve.resolve(b["path"], b["config"], "a", ["fork"], force=True)

    assert result["sessions"][0]["user_rows"] == {
        "notes": 1,
        "tags": 0,
        "learning_metadata": 0,
        "learner_records": 0,
        "citations": 0,
    }
    assert (
        _count(b["conn"], "SELECT count(*) FROM session_notes WHERE session_id='fork'")
        == 0
    )
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 0


def test_resolve_refuses_a_tombstoned_or_unknown_id(replicas):
    _refused_fork(replicas)
    b = replicas["b"]

    with pytest.raises(ReplicaError, match="missing: no local session"):
        resolve.resolve(b["path"], b["config"], "a", ["missing"])

    b["conn"].execute(
        "INSERT INTO context_tombstones VALUES ('fork', 'deletion', '2026-11-13T00:00:00')"
    )
    b["conn"].commit()
    with pytest.raises(ReplicaError, match="fork: a forget tombstone exists"):
        resolve.resolve(b["path"], b["config"], "a", ["fork"])
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1


def test_resolve_refuses_an_unknown_peer_and_a_kept_local_copy(replicas):
    _refused_fork(replicas)
    b = replicas["b"]

    with pytest.raises(ReplicaError, match="Peer is not configured"):
        resolve.resolve(b["path"], b["config"], "nobody", ["fork"])
    with pytest.raises(ReplicaError, match="keep local there is keep peer here"):
        resolve.resolve(b["path"], b["config"], "a", ["fork"], keep="local")
    with pytest.raises(ReplicaError, match="at least one session id"):
        resolve.resolve(b["path"], b["config"], "a", [])
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1


def test_resolve_is_all_or_nothing(replicas):
    _refused_fork(replicas)
    b = replicas["b"]

    with pytest.raises(ReplicaError, match="copy: not named"):
        resolve.resolve(b["path"], b["config"], "a", ["fork", "copy"])

    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1
    assert _count(b["conn"], "SELECT count(*) FROM messages WHERE id='fork-2'") == 1
    assert (
        _count(
            b["conn"],
            "SELECT count(*) FROM context_scope_audit WHERE actor LIKE 'resolve:%'",
        )
        == 0
    )
    assert _count(b["conn"], "SELECT count(*) FROM context_erasure_pending") == 0


def test_refused_session_ids_maps_receipt_keys_back_to_local_ids(replicas):
    _refused_fork(replicas)
    b = replicas["b"]
    b["conn"].rollback()

    assert resolve.refused_session_ids(b["conn"], "a") == ["fork"]
    assert resolve.refused_session_ids(replicas["a"]["conn"], "b") == ["fork"]
    assert resolve.refused_session_ids(b["conn"], "nobody") == []


def test_native_present_detects_a_kiro_conversation(tmp_path, monkeypatch):
    from agent_session_tools.exporters import kiro

    db_path = tmp_path / "kiro-data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE conversations_v2 (key TEXT NOT NULL, conversation_id TEXT NOT NULL,"
        " value TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (key, conversation_id))"
    )
    conn.execute("CREATE TABLE conversations (key TEXT, value TEXT)")
    conn.execute(
        "INSERT INTO conversations_v2 VALUES ('/p', 'abc', ?, 1, 2)",
        (json.dumps({"conversation_id": "abc", "history": []}),),
    )
    conn.execute(
        "INSERT INTO conversations VALUES ('/q', ?)",
        (json.dumps({"conversation_id": "old", "history": []}),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(kiro, "KIRO_DB", db_path)

    assert resolve.native_present("kiro_cli", "kiro_abc") is True
    assert resolve.native_present("kiro_cli", "kiro_old") is True
    assert resolve.native_present("kiro_cli", "kiro_zzz") is False
    assert resolve.native_present("claude", "x") is None

    monkeypatch.setattr(kiro, "KIRO_DB", tmp_path / "absent.sqlite3")
    assert resolve.native_present("kiro_cli", "kiro_abc") is False


def test_native_present_detects_codex_and_grok_files(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    (codex / "sessions" / "2026" / "11").mkdir(parents=True)
    (codex / "archived_sessions").mkdir()
    (codex / "sessions" / "2026" / "11" / "live.jsonl").write_text("{}\n")
    (codex / "archived_sessions" / "old.jsonl").write_text("{}\n")
    monkeypatch.setenv("CODEX_HOME", str(codex))
    grok = tmp_path / "grok"
    for name, info in (("dir-id", {}), ("other", {"id": "summary-id"})):
        folder = grok / "sessions" / name
        folder.mkdir(parents=True)
        (folder / "chat_history.jsonl").write_text("{}\n")
        (folder / "summary.json").write_text(json.dumps({"info": info}))
    monkeypatch.setenv("GROK_HOME", str(grok))

    assert resolve.native_present("codex", "codex_live") is True
    assert resolve.native_present("codex", "codex_old") is True
    assert resolve.native_present("codex", "codex_gone") is False
    assert resolve.native_present("grok", "grok_dir-id") is True
    assert resolve.native_present("grok", "grok_summary-id") is True
    assert resolve.native_present("grok", "grok_gone") is False


def test_native_copy_is_refused_unless_forced(replicas, monkeypatch):
    _refused_fork(replicas)
    b = replicas["b"]
    monkeypatch.setattr(resolve, "native_present", lambda source, sid: True)

    with pytest.raises(
        ReplicaError, match="fork: .*the next export re-creates this copy"
    ):
        resolve.resolve(b["path"], b["config"], "a", ["fork"])
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1

    result = resolve.resolve(b["path"], b["config"], "a", ["fork"], force=True)
    assert result["sessions"][0]["native_present"] is True


def test_read_ids_skips_blanks_and_comments(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("# refused on 2026-11-13\n\nfork\n  copy  \n# done\n")
    assert resolve.read_ids(path) == ["fork", "copy"]


def test_forget_leaves_a_tombstone_that_blocks_the_kept_copy(
    tmp_path, monkeypatch, replicas
):
    """The contrast that justifies resolve: forget is permanent, so A's copy can never land."""
    _refused_fork(replicas)
    b = replicas["b"]
    config_path = tmp_path / "b-active.json"
    config_path.write_text(json.dumps(b["config"]))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(config_path))

    lifecycle.forget_session(b["conn"], "fork", apply=True)

    assert (
        _count(
            b["conn"], "SELECT count(*) FROM context_tombstones WHERE session_id='fork'"
        )
        == 1
    )
    assert (
        _count(
            b["conn"], "SELECT count(*) FROM context_retirements WHERE object_id='fork'"
        )
        == 1
    )
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 0

    # The retirement turns A's next offer into a retired one: no content phase at all.
    with pytest.raises(ReplicaError, match="no accepted offer"):
        transfer(replicas)

    assert (
        b["conn"]
        .execute(
            "SELECT status FROM context_replica_offers WHERE direction='in'"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        .fetchone()[0]
        == "retired"
    )
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 0
    assert (
        _count(
            b["conn"], "SELECT count(*) FROM context_tombstones WHERE session_id='fork'"
        )
        == 1
    )


def _cli_config(tmp_path, monkeypatch, replicas):
    b = replicas["b"]
    config = {
        "database": {"path": str(b["path"])},
        "logging": {"path": str(tmp_path / "b.log"), "level": "WARNING"},
        **b["config"],
    }
    path = tmp_path / "b-config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(path))
    return b


def test_cli_refuses_keep_local(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    _refused_fork(replicas)
    b = _cli_config(tmp_path, monkeypatch, replicas)

    result = CliRunner().invoke(
        sync.app, ["resolve", "a", "fork", "--keep", "local", "--db", str(b["path"])]
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, ReplicaError)
    assert "keep local there is keep peer here" in str(result.exception)
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 1


def test_cli_resolves_ids_from_a_file_and_prints_counts_only(
    tmp_path, monkeypatch, replicas
):
    from agent_session_tools import sync

    _refused_fork(replicas)
    b = _cli_config(tmp_path, monkeypatch, replicas)
    ids = tmp_path / "ids.txt"
    ids.write_text("# refused\n\nfork\n")

    result = CliRunner().invoke(
        sync.app,
        [
            "resolve",
            "a",
            "--from-file",
            str(ids),
            "--keep",
            "peer",
            "--db",
            str(b["path"]),
        ],
    )

    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    assert output["kept"] == "peer"
    assert output["totals"] == {"sessions": 1, "messages": 1, "evidence": 0}
    assert "FORK_RECEIVER" not in result.output and "FORK_SENDER" not in result.output
    assert _count(b["conn"], "SELECT count(*) FROM sessions WHERE id='fork'") == 0


def test_cli_requires_at_least_one_id(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    b = _cli_config(tmp_path, monkeypatch, replicas)

    result = CliRunner().invoke(
        sync.app, ["resolve", "a", "--keep", "peer", "--db", str(b["path"])]
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, ReplicaError)
    assert "at least one session id" in str(result.exception)
