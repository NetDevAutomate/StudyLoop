"""``session-sync forks``: a per-peer decision sheet for refused sessions.

The peer's copy is read through the read-only ``fork_digest`` wire operation,
which carries hashes, roles, timestamps and a 60-character first-line excerpt,
never message bodies. Real two-replica schema; the wire test runs the server
in a subprocess exactly as the coordinator tests do.
"""

from collections import Counter
from contextlib import closing
import hashlib
from importlib import import_module
import json
import os
import sqlite3
import sys

import pytest
from typer.testing import CliRunner

from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.exporters.codex import CodexExporter
from agent_session_tools.replication import coordinator, forks, ledger
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import MARKER, ProcessConnection

# Resolved under both invocation styles; see test_replica_content.py.
_fixtures = import_module(
    f"{__package__}._replica_fixtures" if __package__ else "_replica_fixtures"
)
legacy_copies = _fixtures.legacy_copies
staged_accepted = _fixtures.staged_accepted
two_replicas = _fixtures.two_replicas

LONG = "FORK_SENDER " + "x" * 80  # longer than the excerpt bound


@pytest.fixture(autouse=True)
def _no_live_kiro_store(tmp_path, monkeypatch):
    """Never open this machine's kiro-cli store from a test."""
    from agent_session_tools.exporters import kiro

    monkeypatch.setattr(kiro, "KIRO_DB", tmp_path / "absent-kiro.sqlite3")


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    yield from two_replicas(tmp_path, monkeypatch)


def _transfer(replicas):
    a, b = replicas["a"], replicas["b"]
    offered = staged_accepted(replicas)
    with ledger.release_staged_content(a["path"], a["config"], "b", offered) as staged:
        receipt = ledger.receive_content(
            b["path"], b["config"], "a", offered["id"], staged
        )
    ledger.acknowledge_content(a["path"], a["config"], "b", receipt)
    return receipt


def _refused_fork(replicas, *, long_sender=False):
    legacy_copies(replicas)
    if long_sender:
        a = replicas["a"]
        a["conn"].execute("UPDATE messages SET content=? WHERE id='fork-1'", (LONG,))
        a["conn"].commit()
    receipt = _transfer(replicas)
    assert receipt["refused_sessions"] == 1
    return receipt


def _endpoints(replicas):
    """B's endpoint for peer a and A's endpoint for peer b, bound both ways."""
    a, b = replicas["a"], replicas["b"]
    on_b = Endpoint("a", db=b["path"], loader=lambda: b["config"])
    on_a = Endpoint("b", db=a["path"], loader=lambda: a["config"])
    on_b.call("bind", {"remote": on_a.call("hello", {})})
    on_a.call("bind", {"remote": on_b.call("hello", {})})
    return on_a, on_b


def _hash(text):
    return hashlib.sha256(forks.normalise(text).encode()).hexdigest()


def _entry(messages, *, project_path="/p", native=None, fingerprint: str | None = "f"):
    """A hand-built digest entry; ``messages`` is a list of (role, text)."""
    return {
        "header": {
            "project_path": project_path,
            "created_at": "2026-10-01T10:00:00",
            "updated_at": "2026-10-01T11:00:00",
            "import_fingerprint": fingerprint,
            "metadata_keys": [],
            "session_type": "study",
            "source": "kiro_cli",
            "message_count": len(messages),
        },
        "native_present": native,
        "user_rows": {
            "notes": 0,
            "tags": 0,
            "learning_metadata": 0,
            "learner_records": 0,
            "citations": 0,
        },
        "messages": [
            [role, _hash(text), f"2026-10-01T10:00:{i:02d}", forks.excerpt(text)]
            for i, (role, text) in enumerate(messages)
        ],
    }


# --- normalisation ---------------------------------------------------------


def test_normalise_mirrors_the_old_exporter_renderings():
    assert forks.normalise("a^[[0m b") == forks.normalise("a\x1b[0m b")
    assert forks.normalise("line^Mnext") == forks.normalise("line\rnext")
    assert forks.normalise("  two   words \n\n here ") == "two words here"
    assert forks.normalise(None) == ""


def test_excerpt_is_the_first_line_cut_at_the_bound():
    assert forks.excerpt("first line\nsecond line") == "first line"
    assert forks.excerpt(None) == ""
    long = "w" * 200
    assert forks.excerpt(long) == "w" * forks.EXCERPT
    assert len(forks.excerpt(LONG)) == forks.EXCERPT


def test_excerpt_drops_control_characters_but_the_hash_keeps_them():
    assert forks.excerpt("^[[31mred^[[0m text") == "[31mred[0m text"
    assert forks.excerpt("\x1b[2Jcleared\x07 bell") == "[2Jcleared bell"
    assert forks.excerpt("a\x00b\x7fc") == "abc"
    assert forks.normalise("^[[0m") == "\x1b[0m"


def test_validate_digest_accepts_a_local_digest_and_bounds_the_excerpts():
    entry = _entry([("user", "q"), ("assistant", "a")])
    assert forks.validate_digest({"s": entry}) == {"s": entry}
    hostile = _entry([("user", "q")])
    hostile["messages"][0][3] = "\x1b[2J" + "z" * 500
    checked = forks.validate_digest({"s": hostile})
    assert checked["s"]["messages"][0][3] == "[2J" + "z" * (forks.EXCERPT - 3)
    assert checked["s"]["header"] == hostile["header"]
    checked_none = forks.validate_digest(
        {"s": {**hostile, "messages": [["user", "h", None, None]]}}
    )
    assert checked_none["s"]["messages"] == [["user", "h", None, ""]]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"s": None},
        {"bad id!": _entry([])},
        {"s": {**_entry([]), "header": "x"}},
        {"s": {**_entry([]), "user_rows": []}},
        {"s": {**_entry([]), "native_present": "yes"}},
        {"s": {**_entry([]), "messages": {}}},
        {"s": {**_entry([]), "messages": [["user", "h", None]]}},
        {"s": {**_entry([]), "messages": [["user", "h", None, 3]]}},
        {"s": {**_entry([]), "messages": ["user"]}},
    ],
)
def test_validate_digest_rejects_a_malformed_peer_digest(value):
    with pytest.raises(ReplicaError, match="Invalid fork digest from the peer"):
        forks.validate_digest(value)


# --- classification ----------------------------------------------------------


def test_classify_rendering_only_peer_superset_keeps_the_peer():
    local = _entry([("user", "hello"), ("assistant", "a^[[0m b")])
    peer = _entry(
        [("user", "hello"), ("assistant", "a\x1b[0m b"), ("assistant", "more")],
        native=True,
    )
    (row,) = forks.classify({"s": local}, {"s": peer}, "w", "m")
    assert row["relation"] == "peer_superset"
    assert row["native"] == "peer"
    assert row["recommend"] == "peer"
    assert row["flags"] == []
    assert row["user_only"] == {"local": 0, "peer": 0}
    assert row["only"]["peer"] == {"assistant": 1} and row["only"]["local"] == {}


def test_classify_user_text_only_on_local_keeps_local_and_flags_the_native_peer():
    local = _entry([("user", "q1"), ("assistant", "a1"), ("user", "q2")])
    peer = _entry([("user", "q1"), ("assistant", "a1 rendered")], native=True)
    (row,) = forks.classify({"s": local}, {"s": peer}, "w", "m")
    assert row["relation"] == "neither"
    assert row["recommend"] == "local"
    assert row["user_only"] == {"local": 1, "peer": 0}
    assert "re-export native first" in row["flags"]
    assert row["loses_user_text"] is False


def test_classify_user_text_on_both_sides_is_manual():
    local = _entry([("user", "q1"), ("user", "only-local")])
    peer = _entry([("user", "q1"), ("user", "only-peer")])
    (row,) = forks.classify({"s": local}, {"s": peer}, "w", "m")
    assert row["relation"] == "neither"
    assert row["recommend"] == "manual"
    assert row["user_only"] == {"local": 1, "peer": 1}
    assert row["loses_user_text"] is True


def test_classify_equal_text_with_header_difference_keeps_the_native_side():
    local = _entry([("user", "q1")], project_path="/old", native=True, fingerprint=None)
    peer = _entry([("user", "q1")], project_path="/new", native=False)
    (row,) = forks.classify({"s": local}, {"s": peer}, "w", "m")
    assert row["relation"] == "equal"
    assert row["native"] == "local"
    assert row["recommend"] == "local"
    assert sorted(row["header_diff"]) == ["import_fingerprint", "project_path"]
    assert row["flags"] == []


def test_classify_prefers_the_native_side_when_only_assistant_text_differs():
    local = _entry([("user", "q1"), ("assistant", "short")], native=True)
    peer = _entry([("user", "q1"), ("assistant", "long version")])
    (row,) = forks.classify({"s": local}, {"s": peer}, "w", "m")
    assert row["relation"] == "neither"
    assert row["recommend"] == "local"
    assert row["user_only"] == {"local": 0, "peer": 0}


# --- rendering ---------------------------------------------------------------


def test_render_has_a_summary_the_table_and_no_excerpt_over_the_bound():
    local = _entry([("user", LONG), ("assistant", "a")])
    peer = _entry([("user", LONG), ("assistant", "a"), ("user", "extra " * 30)])
    rows = forks.classify({"s": local}, {"s": peer}, "w", "m")
    text = forks.render(rows, "w", "m")
    assert "## Summary" in text
    assert "| # | Session id | Source / native | project_path L→P |" in text
    assert "Refused as | What differs | Superset? | Recommend | Loses |" in text
    assert LONG not in text
    assert "FORK_SENDER" in text
    assert ("extra " * 30).strip() not in text
    assert "keep m" in text


def test_write_produces_the_sheet_and_both_id_lists(tmp_path):
    rows = forks.classify(
        {
            "keep-peer": _entry([("user", "q")]),
            "keep-local": _entry([("user", "q"), ("user", "mine")]),
            "manual": _entry([("user", "q"), ("user", "mine")]),
        },
        {
            "keep-peer": _entry([("user", "q"), ("assistant", "a")]),
            "keep-local": _entry([("user", "q")]),
            "manual": _entry([("user", "q"), ("user", "theirs")]),
        },
        "w",
        "m",
    )
    output = tmp_path / "sheet.md"
    paths = forks.write(rows, output, "w", "m")
    assert paths == {
        "sheet": output,
        "resolve_local": tmp_path / "sheet.md.resolve-local.txt",
        "resolve_peer": tmp_path / "sheet.md.resolve-peer.txt",
    }
    for path in paths.values():
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    local_list = paths["resolve_local"].read_text().splitlines()
    assert local_list[0].startswith("# ") and "session-sync resolve m" in local_list[0]
    assert "--keep peer" in local_list[0]
    assert local_list[1:] == ["keep-peer"]
    peer_list = paths["resolve_peer"].read_text().splitlines()
    assert peer_list[0].startswith("# ") and "session-sync resolve w" in peer_list[0]
    assert peer_list[1:] == ["keep-local"]
    sheet = output.read_text()
    assert "manual: 1" in sheet and "keep m: 1" in sheet and "keep w: 1" in sheet


def test_write_keeps_one_side_only_ids_out_of_both_lists(tmp_path):
    rows = forks.classify(
        {"local-only": _entry([("user", "q")]), "both": _entry([("user", "q")])},
        {
            "peer-only": _entry([("user", "q")]),
            "both": _entry([("user", "q"), ("assistant", "a")]),
        },
        "w",
        "m",
    )
    by_id = {r["id"]: r for r in rows}
    assert by_id["local-only"]["recommend"] == "local"
    assert by_id["peer-only"]["recommend"] == "peer"
    assert forks.ONE_SIDE in by_id["local-only"]["flags"]
    assert forks.ONE_SIDE in by_id["peer-only"]["flags"]
    paths = forks.write(rows, tmp_path / "sheet.md", "w", "m")
    assert paths["resolve_local"].read_text().splitlines()[1:] == ["both"]
    assert paths["resolve_peer"].read_text().splitlines()[1:] == []
    assert "one side only" in (tmp_path / "sheet.md").read_text()


# --- digest and the wire operation ---------------------------------------------


def test_digest_reads_the_local_copy_without_message_bodies(replicas):
    _refused_fork(replicas, long_sender=True)
    a = replicas["a"]
    a["conn"].rollback()
    entry = forks.digest(a["conn"], ["fork", "missing"])["fork"]
    assert "missing" not in forks.digest(a["conn"], ["fork", "missing"])
    assert entry["header"]["message_count"] == 1
    assert entry["header"]["source"] == "kiro_cli"
    assert entry["header"]["metadata_keys"] == ["fingerprint", "source_path"]
    assert entry["native_present"] is False
    assert set(entry["user_rows"]) == {
        "notes",
        "tags",
        "learning_metadata",
        "learner_records",
        "citations",
    }
    ((role, digest, timestamp, excerpt),) = entry["messages"]
    assert role == "user" and timestamp is None
    assert digest == hashlib.sha256(LONG.encode()).hexdigest()
    assert excerpt == LONG[: forks.EXCERPT] and LONG not in json.dumps(entry)


def test_fork_digest_answers_only_for_refused_ids(replicas):
    _refused_fork(replicas, long_sender=True)
    on_a, on_b = _endpoints(replicas)
    with closing(on_a), closing(on_b):
        result = on_b.call("fork_digest", {"ids": ["fork"]})
        assert set(result) == {"fork"}
        assert result["fork"]["header"]["message_count"] == 1
        assert result["fork"]["messages"][0][3] == "FORK_RECEIVER"
        sender = on_a.call("fork_digest", {"ids": ["fork"]})
        assert sender["fork"]["messages"][0][3] == LONG[: forks.EXCERPT]
        assert LONG not in json.dumps(sender)
        with pytest.raises(
            ReplicaError, match="limited to sessions this replica refused"
        ):
            on_b.call("fork_digest", {"ids": ["copy"]})
        with pytest.raises(
            ReplicaError, match="limited to sessions this replica refused"
        ):
            on_b.call("fork_digest", {"ids": ["fork", "copy"]})
        with pytest.raises(ReplicaError, match="Fork digest ids"):
            on_b.call("fork_digest", {"ids": "fork"})
        with pytest.raises(ReplicaError, match="Fork digest ids"):
            on_b.call("fork_digest", {"ids": ["fork;drop"]})
        with pytest.raises(ReplicaError, match="Unsupported replica operation"):
            on_b.call("fork_digest", {"ids": ["fork"], "extra": 1})


def test_fork_digest_needs_a_bound_peer_but_no_controls_barrier(replicas):
    _refused_fork(replicas)
    b = replicas["b"]
    on_b = Endpoint("a", db=b["path"], loader=lambda: b["config"])
    with pytest.raises(ReplicaError, match="bind the reciprocal replica first"):
        on_b.call("fork_digest", {"ids": ["fork"]})
    on_a, on_b = _endpoints(replicas)
    with closing(on_a), closing(on_b):
        assert on_b.barrier is None
        assert set(on_b.call("fork_digest", {"ids": ["fork"]})) == {"fork"}


# --- the subprocess wire ---------------------------------------------------------


@pytest.fixture
def nodes(tmp_path, monkeypatch):
    """The coordinator test harness plus a divergent ``fork`` session on both sides."""
    result = {}
    for name, peer in (("a", "b"), ("b", "a")):
        root = tmp_path / name
        root.mkdir()
        db, cfg = root / "sessions.db", root / "config.json"
        config = {
            "database": {"path": str(db)},
            "logging": {"path": str(root / "test.log"), "level": "WARNING"},
            "memory": {
                "default_scope": "personal",
                "projects": {
                    scope: {"scope": scope, "roots": [str(root / scope)]}
                    for scope in ("personal", "work")
                },
                "sync": {
                    "node_id": name,
                    "peers": {peer: {"allowed_scopes": ["personal"]}},
                },
            },
        }
        result[name] = {
            "db": db,
            "cfg": cfg,
            "config": config,
            "peer": peer,
            "root": root,
        }
    # B also roots A's personal directory, as the extra roots do on the Macs.
    shared = str(result["a"]["root"] / "personal")
    result["b"]["config"]["memory"]["projects"]["personal"]["roots"].append(shared)
    for name, node in result.items():
        node["cfg"].write_text(json.dumps(node["config"]))
        monkeypatch.setenv("STUDYLOOP_CONFIG", str(node["cfg"]))
        monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
        with closing(records.connect(node["db"])) as conn:
            native = node["root"] / "native"
            native.mkdir()
            rows = [
                {"type": "session_meta", "payload": {"id": name, "cwd": shared}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": name + "_PLAIN"}],
                    },
                },
            ]
            (native / f"rollout-{name}.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows)
            )
            assert CodexExporter(native).export_all(conn).added == 1
            conn.execute(
                "INSERT INTO sessions(id,source,project_path,metadata,session_type,created_at,updated_at)"
                " VALUES ('fork','claude',?,'{}','study','2026-10-01T13:50:00','2026-10-01T15:51:00')",
                (shared + ("/pdf" if name == "a" else "/notebooklm_pdf"),),
            )
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content,metadata,seq) VALUES (?,?,?,?,'{}',1)",
                (
                    f"fork-{name}",
                    "fork",
                    "user",
                    LONG if name == "a" else "FORK_RECEIVER",
                ),
            )
            conn.commit()
            apply_policy(
                conn,
                ScopePolicy.from_config(node["config"]),
                actor="fixture",
                dry_run=False,
            )
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(result["a"]["cfg"]))
    return result


def _process(node):
    env = {
        **os.environ,
        "STUDYLOOP_CONFIG": str(node["cfg"]),
        "SSH_ORIGINAL_COMMAND": MARKER,
        "SSH_CONNECTION": "127.0.0.1 40001 127.0.0.1 40002",
    }
    return ProcessConnection(
        [
            sys.executable,
            "-I",
            "-m",
            "agent_session_tools.replication.server",
            "--peer",
            node["peer"],
        ],
        env=env,
        timeout=30,
    )


def test_fork_digest_crosses_the_process_wire(nodes):
    with closing(_process(nodes["a"])) as a, closing(_process(nodes["b"])) as b:
        result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["refused_sessions"] == 1
    with closing(sqlite3.connect(nodes["b"]["db"])) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM messages WHERE content='a_PLAIN'"
            ).fetchone()[0]
            == 1
        )

    with closing(_process(nodes["a"])) as a, closing(_process(nodes["b"])) as b:
        a_hello, b_hello = a.call("hello", {}), b.call("hello", {})
        a.call("bind", {"remote": b_hello})
        b.call("bind", {"remote": a_hello})
        digest = b.call("fork_digest", {"ids": ["fork"]})
        assert set(digest) == {"fork"}
        assert digest["fork"]["messages"][0][3] == "FORK_RECEIVER"
        sender = a.call("fork_digest", {"ids": ["fork"]})
        assert sender["fork"]["messages"][0][3] == LONG[: forks.EXCERPT]
        assert LONG not in json.dumps(sender)
        with pytest.raises(ReplicaError, match="Remote replica refused fork_digest"):
            b.call("fork_digest", {"ids": ["codex_a"]})


# --- the CLI -------------------------------------------------------------------------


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


def test_cli_writes_the_sheet_and_id_lists_without_message_bodies(
    tmp_path, monkeypatch, replicas
):
    from agent_session_tools import sync

    _refused_fork(replicas, long_sender=True)
    a = replicas["a"]
    b = _cli_config(tmp_path, monkeypatch, replicas)
    connected = []

    def fake_connect(config, peer, user):
        assert peer == "a" and user is None
        remote = Endpoint("b", db=a["path"], loader=lambda: a["config"])
        connected.append(remote)
        return remote

    monkeypatch.setattr(sync, "_connect_remote", fake_connect)
    output = tmp_path / "out" / "sheet.md"
    output.parent.mkdir()

    result = CliRunner().invoke(
        sync.app, ["forks", "a", "--db", str(b["path"]), "--output", str(output)]
    )

    assert result.exit_code == 0, result.output
    assert connected and connected[0].bound
    files = {
        output,
        tmp_path / "out" / "sheet.md.resolve-local.txt",
        tmp_path / "out" / "sheet.md.resolve-peer.txt",
    }
    assert all(path.is_file() for path in files)
    summary = json.loads(result.output)
    assert summary["refused_sessions"] == 1
    assert summary["sheet"] == str(output)
    assert summary["resolve_local"] == str(
        tmp_path / "out" / "sheet.md.resolve-local.txt"
    )
    assert summary["recommend"] == {"keep a": 0, "keep b": 0, "manual": 1}
    everything = result.output + "".join(path.read_text() for path in files)
    assert LONG not in everything
    assert "FORK_SENDER" in output.read_text()
    assert "FORK_RECEIVER" in output.read_text()
    sheet = output.read_text()
    assert "| 1 | `fork` | kiro_cli / none |" in sheet
    # Both copies hold one user message the other lacks: a manual decision.
    assert "manual: 1" in sheet
    assert (tmp_path / "out" / "sheet.md.resolve-local.txt").read_text().splitlines()[
        1:
    ] == []


def test_cli_recommends_a_side_and_lists_the_id_for_it(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    legacy_copies(replicas)
    a, b = replicas["a"], replicas["b"]
    # The peer's copy is a rendering-only superset of the local one.
    b["conn"].execute("UPDATE messages SET content='FORK_SENDER' WHERE id='fork-2'")
    a["conn"].execute(
        "INSERT INTO messages(id,session_id,role,content,metadata,seq) VALUES ('fork-3','fork','assistant','ANSWER','{}',2)"
    )
    for item in (a, b):
        item["conn"].commit()
    assert _transfer(replicas)["refused_sessions"] == 1
    _cli_config(tmp_path, monkeypatch, replicas)
    monkeypatch.setattr(
        sync,
        "_connect_remote",
        lambda config, peer, user: Endpoint(
            "b", db=a["path"], loader=lambda: a["config"]
        ),
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(sync.app, ["forks", "a", "--db", str(b["path"])])

    assert result.exit_code == 0, result.output
    sheet = tmp_path / "forks-a.md"
    assert sheet.is_file()
    assert "keep a: 1" in sheet.read_text()
    local_list = (tmp_path / "forks-a.md.resolve-local.txt").read_text().splitlines()
    assert (
        local_list[0]
        == "# session-sync resolve a --from-file forks-a.md.resolve-local.txt --keep peer"
    )
    assert local_list[1:] == ["fork"]
    assert (tmp_path / "forks-a.md.resolve-peer.txt").read_text().splitlines()[1:] == []


def _second_fork(replicas):
    """A second divergent session on both sides, so two ids are refused."""
    a, b = replicas["a"], replicas["b"]
    for item, text in ((a, "SECOND_SENDER"), (b, "SECOND_RECEIVER")):
        item["conn"].execute(
            "INSERT INTO sessions(id,source,project_path,metadata,import_fingerprint,"
            "session_type,created_at,updated_at) SELECT 'fork2',source,project_path,"
            "metadata,import_fingerprint,session_type,created_at,updated_at"
            " FROM sessions WHERE id='fork'"
        )
        item["conn"].execute(
            "INSERT INTO messages(id,session_id,role,content,metadata,seq)"
            " VALUES ('fork2-1','fork2','user',?,'{}',1)",
            (text,),
        )
        item["conn"].commit()
    apply_policy(
        a["conn"], ScopePolicy.from_config(a["config"]), actor="fixture", dry_run=False
    )


def test_cli_chunks_the_digest_request_and_merges_the_answers(
    tmp_path, monkeypatch, replicas
):
    from agent_session_tools import sync

    legacy_copies(replicas)
    _second_fork(replicas)
    a = replicas["a"]
    b = _cli_config(tmp_path, monkeypatch, replicas)
    assert _transfer(replicas)["refused_sessions"] == 2
    requests = []

    class Recording(Endpoint):
        def call(self, operation, arguments):
            if operation == "fork_digest":
                requests.append(list(arguments["ids"]))
            return super().call(operation, arguments)

    monkeypatch.setattr(forks, "DIGEST_CHUNK", 1)
    monkeypatch.setattr(
        sync,
        "_connect_remote",
        lambda config, peer, user: Recording(
            "b", db=a["path"], loader=lambda: a["config"]
        ),
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(sync.app, ["forks", "a", "--db", str(b["path"])])

    assert result.exit_code == 0, result.output
    assert sorted(len(r) for r in requests) == [1, 1]
    assert sorted(i for r in requests for i in r) == ["fork", "fork2"]
    assert json.loads(result.output)["refused_sessions"] == 2
    sheet = (tmp_path / "forks-a.md").read_text()
    assert "`fork`" in sheet and "`fork2`" in sheet


def test_cli_rejects_a_malformed_peer_digest(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    _refused_fork(replicas)
    a = replicas["a"]
    b = _cli_config(tmp_path, monkeypatch, replicas)

    class Odd(Endpoint):
        def call(self, operation, arguments):
            if operation == "fork_digest":
                return {"fork": {"header": {}, "messages": "not a list"}}
            return super().call(operation, arguments)

    monkeypatch.setattr(
        sync,
        "_connect_remote",
        lambda config, peer, user: Odd("b", db=a["path"], loader=lambda: a["config"]),
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(sync.app, ["forks", "a", "--db", str(b["path"])])

    assert result.exit_code == 1
    assert isinstance(result.exception, ReplicaError)
    assert str(result.exception) == "Invalid fork digest from the peer"
    assert not (tmp_path / "forks-a.md").exists()


def test_cli_without_refused_sessions_says_so(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    b = _cli_config(tmp_path, monkeypatch, replicas)
    monkeypatch.setattr(
        sync,
        "_connect_remote",
        lambda config, peer, user: pytest.fail("no connection without refused ids"),
    )

    result = CliRunner().invoke(sync.app, ["forks", "a", "--db", str(b["path"])])

    assert result.exit_code == 0, result.output
    assert (
        "no refused sessions recorded for a; run session-sync sync a first"
        in result.output
    )
    assert not (tmp_path / "forks-a.md").exists()


def test_cli_names_an_older_peer(tmp_path, monkeypatch, replicas):
    from agent_session_tools import sync

    _refused_fork(replicas)
    a = replicas["a"]
    b = _cli_config(tmp_path, monkeypatch, replicas)

    class Older(Endpoint):
        def call(self, operation, arguments):
            if operation == "fork_digest":
                raise ReplicaError("Unsupported replica operation or arguments")
            return super().call(operation, arguments)

    monkeypatch.setattr(
        sync,
        "_connect_remote",
        lambda config, peer, user: Older("b", db=a["path"], loader=lambda: a["config"]),
    )

    result = CliRunner().invoke(sync.app, ["forks", "a", "--db", str(b["path"])])

    assert result.exit_code == 1
    assert isinstance(result.exception, ReplicaError)
    assert "peer runs an older StudyLoop" in str(result.exception)
    assert "./scripts/install.sh --tools-only" in str(result.exception)


def test_counter_relation_helper_is_a_multiset_comparison():
    assert forks.relation(Counter({"a": 2}), Counter({"a": 2})) == "equal"
    assert forks.relation(Counter({"a": 1}), Counter({"a": 2})) == "peer_superset"
    assert (
        forks.relation(Counter({"a": 2, "b": 1}), Counter({"a": 2})) == "local_superset"
    )
    assert forks.relation(Counter({"a": 1}), Counter({"b": 1})) == "neither"
