"""Actual subprocess protocol, current config and recovery without body replay."""

from contextlib import closing
import json
import os
import sqlite3
import sys
import struct
import subprocess

import pytest

from agent_session_tools.context import records
from agent_session_tools.context.lifecycle import purge_session
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.context.store import ContextStore
from agent_session_tools.exporters.codex import CodexExporter
from agent_session_tools.replication import coordinator, ledger, permissions, ssh
from agent_session_tools.replication.endpoint import Endpoint
from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import MARKER, ProcessConnection


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    nodes = {}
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
        cfg.write_text(json.dumps(config))
        monkeypatch.setenv("STUDYLOOP_CONFIG", str(cfg))
        monkeypatch.setenv("SESSION_CONTEXT_SCOPE", "personal")
        with closing(records.connect(db)) as conn:
            apply_policy(
                conn, ScopePolicy.from_config(config), actor="fixture", dry_run=False
            )
            native = root / "native"
            native.mkdir()
            for scope in ("personal", "work"):
                rows = [
                    {
                        "type": "session_meta",
                        "payload": {"id": name + scope, "cwd": str(root / scope)},
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": name + "_STAGE38_" + scope.upper(),
                                }
                            ],
                        },
                    },
                ]
                (native / f"rollout-{name}-{scope}.jsonl").write_text(
                    "".join(json.dumps(r) + "\n" for r in rows)
                )
            assert CodexExporter(native).export_all(conn).added == 2
        nodes[name] = {"db": db, "cfg": cfg, "config": config, "peer": peer}
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(nodes["a"]["cfg"]))
    return nodes


def process(node):
    # This test adapter proves pipe/process behavior, not SSH authentication.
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


def local(node):
    return Endpoint(
        node["peer"], db=node["db"], loader=lambda: json.loads(node["cfg"].read_text())
    )


def count(node, text):
    with closing(sqlite3.connect(node["db"])) as conn:
        return conn.execute(
            "SELECT count(*) FROM messages WHERE content=?", (text,)
        ).fetchone()[0]


def exchange(nodes, direction="sync"):
    with closing(process(nodes["a"])) as a, closing(process(nodes["b"])) as b:
        return coordinator.synchronize(a, b, direction=direction)


def test_two_process_scoped_transfer_and_unchanged_retry(replicas):
    result = exchange(replicas, "push")
    assert result["canonical_phase_completed"] and not result["sync_complete"]
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    assert count(replicas["b"], "a_STAGE38_WORK") == 0
    assert count(replicas["a"], "b_STAGE38_PERSONAL") == 0
    repeated = exchange(replicas, "push")
    assert repeated["transfers"] == []
    assert repeated["unchanged"] == [
        {"direction": "push", "scope": "personal", "refused_sessions": 0}
    ]
    result = exchange(replicas, "pull")
    assert result["transfers"][0]["direction"] == "pull"
    assert count(replicas["a"], "b_STAGE38_PERSONAL") == 1
    assert count(replicas["a"], "b_STAGE38_WORK") == 0


def test_actual_native_continuation_reaches_existing_replica(replicas):
    """A continuing capture must merge safely, not look like an arbitrary edit."""
    exchange(replicas, "push")
    a, b = replicas["a"], replicas["b"]
    native = a["db"].parent / "native"
    archive = native / "rollout-a-personal.jsonl"
    continued = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "STAGE41_CONTINUED_NATIVE_MESSAGE"}
            ],
        },
    }
    with archive.open("a") as output:
        output.write(json.dumps(continued) + "\n")
    with closing(records.connect(a["db"])) as conn:
        assert CodexExporter(native).export_all(conn).updated == 1
    result = exchange(replicas, "push")
    assert result["canonical_phase_completed"]
    assert count(b, "STAGE41_CONTINUED_NATIVE_MESSAGE") == 1
    assert count(b, "a_STAGE38_PERSONAL") == 1
    assert count(b, "a_STAGE38_WORK") == 0


def test_new_content_without_access_change_is_transferred(replicas):
    from agent_session_tools.replication.policy import state

    exchange(replicas, "push")
    with ledger._write(replicas["a"]["db"]) as conn:
        before = state(conn)
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES ('new-content','codex_rollout-a-personal','user','new source content')"
        )
        after = state(conn)
    assert after["revision"] == before["revision"]
    assert after["content_revision"] > before["content_revision"]
    result = exchange(replicas, "push")
    assert len(result["transfers"]) == 1 and not result["unchanged"]
    assert count(replicas["b"], "new source content") == 1


def test_other_scope_changes_invalidate_shortcut_without_exporting_that_scope(replicas):
    exchange(replicas, "push")
    with ledger._write(replicas["a"]["db"]) as conn:
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES ('work-change','codex_rollout-a-work','user','new private work body')"
        )
    result = exchange(replicas, "push")
    assert len(result["transfers"]) == 1 and not result["unchanged"]
    assert count(replicas["b"], "new private work body") == 0


def _write_during_selection(monkeypatch, db, statement, *, calls, only_call=None):
    """Run ``statement`` on a second connection while the sender's read transaction is open.

    ``snapshot.collect`` runs inside ``_export`` after the first read has pinned
    the WAL snapshot, so a write here is exactly "another local process writes
    during selection" (docs/issues/0005). A push exports twice (prepare, then
    the release re-export); ``only_call`` restricts the write to one of them.
    """
    from agent_session_tools.replication import snapshot

    original = snapshot.collect

    def collect(conn, policy, scope, **kwargs):
        rows = original(conn, policy, scope, **kwargs)
        calls.append(statement)
        if only_call is None or only_call == len(calls):
            with ledger._write(db) as writer:
                writer.execute(statement)
        return rows

    monkeypatch.setattr(snapshot, "collect", collect)


def test_push_tolerates_unrelated_local_write_during_snapshot_selection(
    replicas, monkeypatch
):
    """0005: a body written outside the offer while selecting must not abort the push."""
    calls = []
    _write_during_selection(
        monkeypatch,
        replicas["a"]["db"],
        "INSERT INTO messages(id,session_id,role,content) VALUES "
        "(hex(randomblob(8)),'codex_rollout-a-work','user','concurrent private work body')",
        calls=calls,
    )
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    # Both the prepare export and the release re-export ran with a writer racing them.
    assert len(calls) == 2
    assert result["transfers"][0]["committed"]
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    assert count(replicas["b"], "concurrent private work body") == 0
    assert count(replicas["a"], "concurrent private work body") == 2


def test_push_tolerates_in_scope_write_after_selection_but_sends_the_selected_state(
    replicas, monkeypatch
):
    """A write to the offered session after a read pinned its snapshot is not sent.

    The committed body is the one consistent state that read saw; the new
    message is carried by the next push, which is not shortcut as unchanged.

    docs/issues/0014: the release fast path means release may skip reading
    altogether when nothing changed since prepare, so there is no longer a
    reliable "release's own second collect() call" to hook. Call 1's write is
    unrelated (a different scope) purely to force content_revision to differ
    and make release actually re-export; call 2 is then release's own
    fallback read, and the scenario under test -- a write landing after THAT
    read already completed -- is unchanged from before.
    """
    from agent_session_tools.replication import snapshot as snapshot_module

    calls = []
    original = snapshot_module.collect

    def collect(conn, policy, scope, **kwargs):
        rows = original(conn, policy, scope, **kwargs)
        calls.append(1)
        with ledger._write(replicas["a"]["db"]) as writer:
            if len(calls) == 1:
                writer.execute(
                    "INSERT INTO messages(id,session_id,role,content) VALUES "
                    "(hex(randomblob(8)),'codex_rollout-a-work','user','force fallback')"
                )
            else:
                writer.execute(
                    "INSERT INTO messages(id,session_id,role,content) VALUES "
                    "('late','codex_rollout-a-personal','user','written after selection')"
                )
        return rows

    monkeypatch.setattr(snapshot_module, "collect", collect)
    a, b = local(replicas["a"]), local(replicas["b"])
    result = coordinator.synchronize(a, b, direction="push")
    assert result["transfers"][0]["committed"] and len(calls) == 2
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    assert count(replicas["b"], "written after selection") == 0
    monkeypatch.undo()
    again = exchange(replicas, "push")
    assert len(again["transfers"]) == 1 and not again["unchanged"]
    assert count(replicas["b"], "written after selection") == 1


def test_push_still_refuses_an_access_change_during_snapshot_selection(
    replicas, monkeypatch
):
    """Only the content generation is tolerated; the access generation stays fatal."""
    _write_during_selection(
        monkeypatch,
        replicas["a"]["db"],
        "UPDATE context_access_state SET revision=revision+1 WHERE id=1",
        calls=[],
    )
    a, b = local(replicas["a"]), local(replicas["b"])
    with pytest.raises(ReplicaError, match="Sender access changed"):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_push_still_refuses_an_offered_row_changed_before_release(
    replicas, monkeypatch
):
    """A write that touches the accepted offer between prepare and release aborts it."""
    a, b = local(replicas["a"]), local(replicas["b"])
    original = a._release

    def change_then_release(offer):
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content) VALUES "
                "('raced','codex_rollout-a-personal','user','changed before release')"
            )
        return original(offer)

    monkeypatch.setattr(a, "_release", change_then_release)
    with pytest.raises(ReplicaError, match="Accepted snapshot changed before release"):
        coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_content_revision_overflow_rolls_back_the_body_write(replicas):
    with ledger._write(replicas["a"]["db"]) as conn:
        conn.execute(
            "UPDATE context_replica_content_state SET revision=?", (2**63 - 1,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
        with ledger._write(replicas["a"]["db"]) as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content) VALUES ('overflow','codex_rollout-a-personal','user','must not commit')"
            )
    assert count(replicas["a"], "must not commit") == 0
    with closing(sqlite3.connect(replicas["a"]["db"])) as conn:
        assert (
            conn.execute(
                "SELECT revision FROM context_replica_content_state"
            ).fetchone()[0]
            == 2**63 - 1
        )


def test_every_projected_table_has_all_three_content_change_triggers(replicas):
    from agent_session_tools.replication.snapshot import TABLES

    with closing(sqlite3.connect(replicas["a"]["db"])) as conn:
        triggers = conn.execute(
            "SELECT tbl_name,sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'replica_content_%'"
        ).fetchall()
    assert {table for table, _ in triggers} == set(TABLES)
    for table in TABLES:
        definitions = [sql for target, sql in triggers if target == table]
        assert len(definitions) == 3
        for event in ("INSERT", "UPDATE", "DELETE"):
            assert any(f"AFTER {event} ON {table} " in sql for sql in definitions)


@pytest.mark.parametrize("lost_operation", ["accept", "receive"])
def test_lost_response_recovers_durable_metadata_before_bodies(
    replicas, lost_operation
):
    class Lost:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def call(self, operation, arguments):
            result = self.endpoint.call(operation, arguments)
            if operation == lost_operation:
                raise ReplicaError("simulated lost response")
            return result

    with closing(process(replicas["a"])) as a, closing(process(replicas["b"])) as b:
        with pytest.raises(ReplicaError, match="simulated"):
            coordinator.synchronize(a, Lost(b), direction="push")
    result = exchange(replicas, "push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    if lost_operation == "receive":
        assert result["recovered"]["push"]["receipts"] == 1
        assert not result["transfers"]  # No old or new duplicate body is sent.
    else:
        assert result["recovered"]["push"]["superseded"] == 1


def test_push_reconciles_receivers_forgetting_back_to_sender_first(replicas):
    exchange(replicas, "push")
    with (
        closing(records.connect(replicas["b"]["db"])) as conn,
        ContextStore(conn)._atomic(),
    ):
        purge_session(conn, "codex_rollout-a-personal")
    exchange(replicas, "push")
    assert count(replicas["a"], "a_STAGE38_PERSONAL") == 0
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_config_change_inside_receiver_transaction_rolls_back(replicas, monkeypatch):
    original = ledger.apply_in_transaction

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        config = replicas["b"]["config"]
        config["memory"]["sync"]["peers"]["a"]["allowed_scopes"] = []
        replicas["b"]["cfg"].write_text(json.dumps(config))
        return result

    monkeypatch.setattr(ledger, "apply_in_transaction", revoke)
    with pytest.raises(ReplicaError, match="configuration changed"):
        coordinator.synchronize(
            local(replicas["a"]), local(replicas["b"]), direction="push"
        )
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0
    with closing(sqlite3.connect(replicas["b"]["db"])) as conn:
        assert not conn.execute(
            "SELECT 1 FROM context_replica_offers WHERE receipt_json IS NOT NULL"
        ).fetchone()


def test_controls_required_before_any_content_operation(replicas):
    a, b = local(replicas["a"]), local(replicas["b"])
    a.call("bind", {"remote": b.call("hello", {})})
    with pytest.raises(ReplicaError, match="both directions"):
        a.call("prepare", {"plan": {}, "scope": "personal"})
    with pytest.raises(ReplicaError, match="Unsupported"):
        a.call("execute_sql", {"sql": "SELECT * FROM messages"})


def test_withdrawal_and_empty_grants_still_reconcile_known_controls(replicas):
    exchange(replicas, "push")
    a = replicas["a"]
    permissions.prepare_change(a["db"], a["config"], "b", "personal", "withdraw")
    for node in replicas.values():
        node["config"]["memory"]["sync"]["peers"][node["peer"]]["allowed_scopes"] = []
        node["cfg"].write_text(json.dumps(node["config"]))
    result = exchange(replicas, "push")
    assert not result["transfers"]
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_ssh_uses_dedicated_key_and_strict_known_hosts(replicas, tmp_path):
    config = replicas["a"]["config"]
    key, known = tmp_path / "key", tmp_path / "known"
    key.write_text("fixture placeholder")
    known.write_text("fixture placeholder")
    config["memory"]["sync"]["peers"]["b"]["ssh"] = {
        "host": "127.0.0.1",
        "user": "fixture",
        "port": 22022,
        "identity_file": str(key),
        "known_hosts": str(known),
    }
    command = ssh.command(config, "b")
    assert command[-3:] == ["--", "127.0.0.1", MARKER]
    assert "StrictHostKeyChecking=yes" in command and "IdentityAgent=none" in command
    assert "ClearAllForwardings=yes" in command and command[1:3] == ["-F", "/dev/null"]
    config["memory"]["sync"]["peers"]["b"]["ssh"]["host"] = "-oProxyCommand=unexpected"
    with pytest.raises(ReplicaError, match="host"):
        ssh.command(config, "b")


def test_endpoint_refuses_when_own_inventory_db_path_is_another_database(
    replicas, tmp_path
):
    """Both ends build an Endpoint; neither replicates a file other than db_path."""
    node = replicas["a"]
    config = json.loads(node["cfg"].read_text())
    config["memory"]["sync"]["db_path"] = str(tmp_path / "elsewhere.db")
    with pytest.raises(ReplicaError, match="db_path"):
        Endpoint(node["peer"], loader=lambda: config)
    # The machine's own host entry overrides the top-level default.
    config["memory"]["sync"]["hosts"] = {
        "a": {"ip_address": {"primary": "127.0.0.1"}, "db_path": str(node["db"])}
    }
    Endpoint(node["peer"], loader=lambda: config).close()
    # --db is an explicit local choice and is not second-guessed.
    config["memory"]["sync"]["hosts"]["a"]["db_path"] = str(tmp_path / "x.db")
    Endpoint(node["peer"], db=node["db"], loader=lambda: config).close()


def test_forced_command_rejects_caller_command(monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "127.0.0.1 1 127.0.0.1 2")
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "session-sync serve --peer someone-else")
    with pytest.raises(ReplicaError, match="forced command"):
        ssh.require_forced_command()


@pytest.mark.parametrize("body", [b'{"x":1,"x":2}', b'{"x":NaN}', b"\xff", b"{"])
def test_wire_rejects_malformed_json_without_reading_source(replicas, body):
    env = {
        **os.environ,
        "STUDYLOOP_CONFIG": str(replicas["b"]["cfg"]),
        "SSH_ORIGINAL_COMMAND": MARKER,
        "SSH_CONNECTION": "127.0.0.1 1 127.0.0.1 2",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "agent_session_tools.replication.server",
            "--peer",
            "a",
        ],
        input=struct.pack("!I", len(body)) + body,
        env=env,
        capture_output=True,
        timeout=5,
    )
    assert (
        result.returncode == 1 and not result.stdout and b"STAGE38" not in result.stderr
    )


def test_wire_bounds_header_and_deadline(replicas):
    from agent_session_tools.replication.wire import MAX_FRAME

    code = "import os,struct,time;os.write(1,struct.pack('!I',int(__import__('sys').argv[1])));time.sleep(60)"
    with closing(
        ProcessConnection(
            [sys.executable, "-I", "-c", code, str(MAX_FRAME + 1)], timeout=1
        )
    ) as peer:
        with pytest.raises(ReplicaError, match="limit"):
            peer.call("hello", {})
    with closing(
        ProcessConnection(
            [sys.executable, "-I", "-c", "import time;time.sleep(60)"], timeout=0.05
        )
    ) as peer:
        with pytest.raises(ReplicaError, match="deadline"):
            peer.call("hello", {})


def test_wire_deadline_is_idle_time_not_a_whole_connection_budget(replicas):
    """A peer that keeps answering is never cut off by the connection's age.

    The first real content transfer (hundreds of 4 MiB chunks over ssh) failed
    at ~45 s under a whole-connection budget of 120 s with both sides healthy
    (2026-11-10). The deadline bounds how long a peer may go silent; the
    exchange itself is bounded by MAX_SESSION_BYTES and MAX_REQUESTS.
    """
    import time

    # A peer that answers every request after a pause of half the timeout:
    # each individual wait is fine, the total exceeds the timeout several times.
    code = (
        "import os,struct,json,sys,time\n"
        "r,w=0,1\n"
        "def read(n):\n"
        "    b=b''\n"
        "    while len(b)<n:\n"
        "        c=os.read(r,n-len(b))\n"
        "        if not c: sys.exit(0)\n"
        "        b+=c\n"
        "    return b\n"
        "while True:\n"
        "    size=struct.unpack('!I',read(4))[0]; req=json.loads(read(size))\n"
        "    time.sleep(0.12)\n"
        "    body=json.dumps({'sequence':req['sequence'],'ok':True,'result':{'n':req['sequence']}}).encode()\n"
        "    os.write(w,struct.pack('!I',len(body))+body)\n"
    )
    with closing(
        ProcessConnection([sys.executable, "-I", "-c", code], timeout=0.25)
    ) as peer:
        started = time.monotonic()
        for n in range(1, 7):
            assert peer.call("hello", {}) == {"n": n}
        assert time.monotonic() - started > 0.6, (
            "six answers took longer than two timeouts"
        )
    # The same peer, silent once, still fails on the idle rule.
    silent = code.replace(
        "time.sleep(0.12)", "time.sleep(0.12 if req['sequence']<3 else 60)"
    )
    with closing(
        ProcessConnection([sys.executable, "-I", "-c", silent], timeout=0.25)
    ) as peer:
        assert peer.call("hello", {}) == {"n": 1}
        assert peer.call("hello", {}) == {"n": 2}
        with pytest.raises(ReplicaError, match="deadline"):
            peer.call("hello", {})


def test_unanswered_handshake_carries_the_connection_hint():
    """A remote that hangs up before any reply gets the caller's hint, not only "ended"."""
    with closing(ProcessConnection([sys.executable, "-I", "-c", "pass"])) as peer:
        peer.handshake_hint = "far side hung up; check it"
        with pytest.raises(ReplicaError) as raised:
            peer.call("hello", {})
    assert str(raised.value) == "far side hung up; check it"
    assert "ended before a complete response" in str(raised.value.__cause__)


def test_unanswered_handshake_without_a_hint_keeps_the_plain_message():
    with closing(ProcessConnection([sys.executable, "-I", "-c", "pass"])) as peer:
        with pytest.raises(ReplicaError) as raised:
            peer.call("hello", {})
    assert str(raised.value) == "Replica connection ended before a complete response"


def test_connection_ending_after_a_reply_is_not_a_handshake_failure():
    """Once the remote has answered, a later hang-up is not blamed on its setup."""
    code = (
        "import os,struct,json,sys\n"
        "def read(n):\n"
        "    b=b''\n"
        "    while len(b)<n:\n"
        "        c=os.read(0,n-len(b))\n"
        "        if not c: sys.exit(0)\n"
        "        b+=c\n"
        "    return b\n"
        "size=struct.unpack('!I',read(4))[0]; req=json.loads(read(size))\n"
        "body=json.dumps({'sequence':req['sequence'],'ok':True,'result':{}}).encode()\n"
        "os.write(1,struct.pack('!I',len(body))+body)\n"
    )
    with closing(ProcessConnection([sys.executable, "-I", "-c", code])) as peer:
        peer.handshake_hint = "check the far side"
        assert peer.call("hello", {}) == {}
        with pytest.raises(ReplicaError) as raised:
            peer.call("bind", {})
    assert str(raised.value) == "Replica connection ended before a complete response"


#: A peer whose ``serve`` refuses to start prints its reason as plain text and
#: exits; over SSH that text is the first thing on the wire. This stand-in
#: prints one line and then waits, so the client's request is always written.
_REFUSAL = (
    "import sys\n"
    "print('Peer laptop has no memory.sync.peers grant here')\n"
    "sys.stdout.flush()\n"
    "sys.stdin.buffer.read()\n"
)


def test_text_instead_of_the_first_reply_carries_the_connection_hint():
    """The refusal's first four bytes read as a frame length of over a
    gigabyte; that is the peer's setup talking, not a frame that is too big."""
    with closing(ProcessConnection([sys.executable, "-I", "-c", _REFUSAL])) as peer:
        peer.handshake_hint = "far side refused; check it"
        with pytest.raises(ReplicaError) as raised:
            peer.call("hello", {})
    assert str(raised.value) == "far side refused; check it"
    assert "byte limit exceeded" in str(raised.value.__cause__)


def test_text_instead_of_the_first_reply_without_a_hint_keeps_the_plain_message():
    with closing(ProcessConnection([sys.executable, "-I", "-c", _REFUSAL])) as peer:
        with pytest.raises(ReplicaError) as raised:
            peer.call("hello", {})
    assert str(raised.value) == "Replica frame or connection byte limit exceeded"


def test_an_oversized_frame_after_a_reply_is_not_a_handshake_failure():
    """Once the remote has answered, an oversized frame is a protocol fault."""
    code = (
        "import os,struct,json,sys\n"
        "def read(n):\n"
        "    b=b''\n"
        "    while len(b)<n:\n"
        "        c=os.read(0,n-len(b))\n"
        "        if not c: sys.exit(0)\n"
        "        b+=c\n"
        "    return b\n"
        "size=struct.unpack('!I',read(4))[0]; req=json.loads(read(size))\n"
        "body=json.dumps({'sequence':req['sequence'],'ok':True,'result':{}}).encode()\n"
        "os.write(1,struct.pack('!I',len(body))+body)\n"
        "read(4)\n"
        "os.write(1,b'Peer text where a frame should be')\n"
        "sys.stdin.buffer.read()\n"
    )
    with closing(ProcessConnection([sys.executable, "-I", "-c", code])) as peer:
        peer.handshake_hint = "check the far side"
        assert peer.call("hello", {}) == {}
        with pytest.raises(ReplicaError) as raised:
            peer.call("bind", {})
    assert str(raised.value) == "Replica frame or connection byte limit exceeded"


def test_server_heartbeats_keep_a_long_operation_alive(replicas, monkeypatch):
    """A receiver that is working, not silent, must not be cut off by the client.

    The first real commit of a 700 MB body took 187 s on the receiver while
    the protocol carried nothing, so the sender's idle deadline fired with
    the receiver mid-commit and the receipt was lost (2026-11-10). ``serve``
    now writes a heartbeat frame while an operation runs; the client reads
    past it as progress. The real server is driven here with a heartbeat
    period and deadline scaled down 100x: a 0.5 s operation under a 0.2 s
    deadline survives only because heartbeats arrive every 0.05 s.

    Only the operation runs under the scaled deadline. Starting the server
    interpreter and importing the package is a fixed cost that does not
    scale down (0.13 s median, over 0.2 s under CPU load) and comes before
    the first heartbeat, so a ``ready`` call under a generous deadline lets
    the server reach ``serve`` first. The server's own deadline (its wait for
    the next request) is not under test and stays generous too.
    """
    import time

    from agent_session_tools.replication import wire

    code = (
        "import sys\n"
        "from agent_session_tools.replication import wire\n"
        "wire.HEARTBEAT_SECONDS = float(sys.argv[1])\n"
        "class Slow:\n"
        "    def call(self, operation, arguments):\n"
        "        if operation == 'ready': return {'ready': True}\n"
        "        import time; time.sleep(0.5); return {'slept': True}\n"
        "    def check(self): pass\n"
        "    def before_result(self, operation, result): pass\n"
        "wire.serve(Slow(), 0, 1, timeout=30)\n"
    )

    def started(heartbeat):
        peer = ProcessConnection([sys.executable, "-c", code, heartbeat], timeout=30)
        assert peer.call("ready", {}) == {"ready": True}
        peer.frames.timeout = 0.2  # the next request starts the scaled deadline
        return peer

    with closing(started("0.05")) as peer:
        began = time.monotonic()
        assert peer.call("slow", {}) == {"slept": True}
        assert time.monotonic() - began >= 0.5
    # Without heartbeats the same operation is a dead peer to the client.
    with closing(started("60")) as peer:
        with pytest.raises(ReplicaError, match="deadline"):
            peer.call("slow", {})
    assert wire.HEARTBEAT_SECONDS == 15.0, "production period is the documented one"


def test_hello_cannot_relabel_an_authenticated_peer(replicas):
    a, b = local(replicas["a"]), local(replicas["b"])
    hello = b.call("hello", {})
    hello["node"] = "impostor"
    with pytest.raises(ReplicaError, match="authenticated peer"):
        a.call("bind", {"remote": hello})


def test_all_keeps_push_then_pull_order_and_attempts_other_peers(replicas, monkeypatch):
    from agent_session_tools import sync
    from typer.testing import CliRunner

    config = replicas["a"]["config"]
    config["memory"]["sync"]["peers"]["offline"] = {"allowed_scopes": ["personal"]}
    replicas["a"]["cfg"].write_text(json.dumps(config))
    monkeypatch.setattr(sync, "_config", None)
    seen = []

    def run(peer, *, direction, db=None, user=None, lock_timeout=None, **_kwargs):
        seen.append((direction, peer))
        if peer == "offline":
            raise ReplicaError("offline fixture")
        return {"cleanup_pending": []}

    monkeypatch.setattr(coordinator, "run", run)
    result = CliRunner().invoke(sync.app, ["all"])
    assert result.exit_code == 1
    assert seen == [
        ("push", "b"),
        ("push", "offline"),
        ("pull", "b"),
        ("pull", "offline"),
    ]


def test_source_change_at_wire_release_refuses_buffered_body(replicas, monkeypatch):
    a = local(replicas["a"])
    original = a._release

    def revoke(offer):
        result = original(offer)
        permissions.prepare_change(
            replicas["a"]["db"], replicas["a"]["config"], "b", "personal", "withdraw"
        )
        return result

    monkeypatch.setattr(a, "_release", revoke)
    with closing(process(replicas["b"])) as b:
        b.before_send = a.before_remote_send
        with pytest.raises(ReplicaError, match="Source or controls changed"):
            coordinator.synchronize(a, b, direction="push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_lost_acceptance_then_forget_recovers_interest_before_controls(replicas):
    class LostAcceptance:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def call(self, operation, arguments):
            value = self.endpoint.call(operation, arguments)
            if operation == "accept":
                raise ReplicaError("lost acceptance fixture")
            return value

    with closing(process(replicas["a"])) as a, closing(process(replicas["b"])) as b:
        with pytest.raises(ReplicaError, match="lost acceptance"):
            coordinator.synchronize(a, LostAcceptance(b), direction="push")
    with (
        closing(records.connect(replicas["a"]["db"])) as conn,
        ContextStore(conn)._atomic(),
    ):
        assert not conn.execute("SELECT 1 FROM context_replica_objects").fetchone()
        purge_session(conn, "codex_rollout-a-personal")
    result = exchange(replicas, "push")
    assert result["recovered"]["push"]["superseded"] == 1
    with closing(sqlite3.connect(replicas["b"]["db"])) as conn:
        assert conn.execute(
            "SELECT 1 FROM context_retirements WHERE kind='session' AND object_id='codex_rollout-a-personal'"
        ).fetchone()
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_historical_offer_schema_can_recover_acceptance_but_not_release(replicas):
    from agent_session_tools.replication.policy import negotiate
    from agent_session_tools.context.store import _json, _now

    a, b = local(replicas["a"]), local(replicas["b"])
    ah, bh = a.call("hello", {}), b.call("hello", {})
    a.call("bind", {"remote": bh})
    b.call("bind", {"remote": ah})
    plan = negotiate(ah, bh)
    plan["sender"]["schema"] = plan["receiver"]["schema"] = 45
    plan["protocol"] = plan["sender"]["protocol"] = plan["receiver"]["protocol"] = (
        "session-replica/v1"
    )
    del plan["sender"]["state"]["content_revision"]
    del plan["receiver"]["state"]["content_revision"]
    old = ledger._seal(
        {
            "contract": "session-replica-offer/v2",
            "plan": plan,
            "scope": "personal",
            "snapshot_sha256": "0" * 64,
            "objects": [],
            "generation": 0,
        }
    )
    acceptance = ledger._seal(
        {
            "contract": "session-replica-acceptance/v1",
            "offer_id": old["id"],
            "receiver": "b",
            "instance": bh["state"]["instance"],
            "status": "accepted",
        }
    )
    with ledger._write(replicas["a"]["db"]) as conn:
        conn.execute(
            "INSERT INTO context_replica_offers VALUES (?,'out','b','personal',?,'prepared',NULL,NULL,?)",
            (old["id"], _json(old), _now()),
        )
    ledger.record_acceptance(
        replicas["a"]["db"], replicas["a"]["config"], "b", old, acceptance
    )
    with pytest.raises(ReplicaError, match="schema"):
        ledger.release_content(replicas["a"]["db"], replicas["a"]["config"], "b", old)


def test_schema46_migration_failure_preserves_schema45_content(replicas, monkeypatch):
    from agent_session_tools import migrations

    db = replicas["a"]["db"]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE context_replica_row_bases")
        conn.execute("DROP TABLE context_replica_basis_sets")
        for (trigger,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'replica_content_%'"
        ).fetchall():
            conn.execute('DROP TRIGGER "' + trigger + '"')
        conn.execute("DROP TABLE context_replica_content_state")
        conn.execute("DROP TABLE context_replica_superseded")
        conn.execute("PRAGMA user_version=45")
        conn.commit()
        before = list(conn.iterdump())
        description, implementation = migrations.MIGRATIONS[46]

        def fail(connection):
            implementation(connection)
            raise RuntimeError("injected schema46 failure")

        with monkeypatch.context() as fault:
            fault.setitem(migrations.MIGRATIONS, 46, (description, fail))
            with pytest.raises(RuntimeError, match="schema46 failure"):
                migrations.migrate(conn)
        assert list(conn.iterdump()) == before
        migrations.migrate(conn)
        assert (
            conn.execute("PRAGMA user_version").fetchone()[0]
            == migrations.CURRENT_VERSION
        )
        assert not conn.execute("SELECT 1 FROM context_replica_superseded").fetchone()
    assert count(replicas["a"], "a_STAGE38_PERSONAL") == 1


def test_permission_queue_reports_acknowledgement_without_claiming_new_delivery(
    replicas,
):
    exchange(replicas, "push")
    first = coordinator.queue_permission("b", "personal", "withdraw")
    assert (
        first["queued"]
        and not first["delivery_acknowledged"]
        and not first["network_attempted"]
    )
    exchange(replicas, "push")
    repeated = coordinator.queue_permission("b", "personal", "withdraw")
    assert not repeated["queued"] and repeated["delivery_acknowledged"]
    assert (
        repeated["generation"] == first["generation"]
        and not repeated["network_attempted"]
    )


def test_receiver_change_before_no_body_confirmation_is_refused(replicas, monkeypatch):
    exchange(replicas, "push")
    a, b = local(replicas["a"]), local(replicas["b"])
    from agent_session_tools.replication.policy import negotiate

    current = negotiate(a.call("hello", {}), b.call("hello", {}))
    with ledger._write(replicas["a"]["db"]) as check:
        saved = check.execute(
            "SELECT offer_json,receipt_json FROM context_replica_offers WHERE direction='out' AND status='acknowledged'"
        ).fetchone()
    assert current["sender"] == json.loads(saved[0])["plan"]["sender"]
    assert current["receiver"]["state"] == json.loads(saved[1])["committed_state"]
    assert a._unchanged(current, "personal")["unchanged"], (
        current["receiver"],
        json.loads(saved[0])["plan"]["receiver"],
    )
    original = b._confirm_unchanged

    def change(plan, scope):
        with ledger._write(replicas["b"]["db"]) as conn:
            conn.execute(
                "INSERT INTO messages(id,session_id,role,content) VALUES ('late-message','codex_rollout-a-personal','user','late receiver change')"
            )
        return original(plan, scope)

    monkeypatch.setattr(b, "_confirm_unchanged", change)
    with pytest.raises(ReplicaError, match="Receiver changed"):
        coordinator.synchronize(a, b, direction="push")


def test_control_change_before_finish_never_reports_completed_phase(
    replicas, monkeypatch
):
    a, b = local(replicas["a"]), local(replicas["b"])
    original = a._finish

    def change():
        permissions.prepare_change(
            replicas["a"]["db"], replicas["a"]["config"], "b", "personal", "withdraw"
        )
        return original()

    monkeypatch.setattr(a, "_finish", change)
    with pytest.raises(ReplicaError, match="Controls changed"):
        coordinator.synchronize(a, b, direction="push")
    # Earlier permitted content committed; retry must reconcile the newer control.
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    exchange(replicas, "push")
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_new_control_during_round_is_reconciled_before_content(replicas, monkeypatch):
    a, b = local(replicas["a"]), local(replicas["b"])
    original = b._apply_retirements
    rounds = []

    def change(packet):
        result = original(packet)
        rounds.append(packet["id"])
        if len(rounds) == 1:
            permissions.prepare_change(
                replicas["b"]["db"],
                replicas["b"]["config"],
                "a",
                "personal",
                "withdraw",
            )
        return result

    monkeypatch.setattr(b, "_apply_retirements", change)
    assert coordinator.synchronize(a, b, direction="push")["canonical_phase_completed"]
    assert len(rounds) >= 2
    assert a.call("heads", {})["in"]["personal"] == 1


def test_continuously_unstable_controls_stop_after_eight_rounds(replicas, monkeypatch):
    a, b = local(replicas["a"]), local(replicas["b"])
    calls = []

    def unstable(remote_heads):
        calls.append(remote_heads)
        return {"controls_reconciled": False}

    monkeypatch.setattr(b, "_ready", unstable)
    with pytest.raises(ReplicaError, match="Controls kept changing"):
        coordinator.synchronize(a, b, direction="push")
    assert len(calls) == 8
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_two_process_large_scope_streams_and_retry_sends_no_body(replicas):
    with ledger._write(replicas["a"]["db"]) as conn:
        conn.executemany(
            "INSERT INTO messages(id,session_id,role,content) VALUES (?,'codex_rollout-a-personal','user',?)",
            (
                (f"large-{i:06d}", "fictional streamed history " * 800)
                for i in range(2300)
            ),
        )
    result = exchange(replicas, "push")
    assert result["transfers"][0]["mode"] == "stream"
    with closing(sqlite3.connect(replicas["b"]["db"])) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM messages WHERE session_id='codex_rollout-a-personal'"
            ).fetchone()[0]
            == 2301
        )
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert count(replicas["b"], "a_STAGE38_WORK") == 0
    repeated = exchange(replicas, "push")
    assert not repeated["transfers"] and len(repeated["unchanged"]) == 1


def streamed_endpoints(replicas, monkeypatch):
    from agent_session_tools.replication import snapshot

    # Force the same production stream path with small data for failure cases.
    monkeypatch.setattr(snapshot, "MAX_BYTES", 1)
    return local(replicas["a"]), local(replicas["b"])


def test_lost_stream_commit_reply_recovers_only_the_durable_receipt(
    replicas, monkeypatch
):
    a, b = streamed_endpoints(replicas, monkeypatch)
    original = b._stream_commit

    def lost(offer_id):
        original(offer_id)
        raise OSError("injected lost commit response")

    monkeypatch.setattr(b, "_stream_commit", lost)
    with pytest.raises(OSError, match="lost commit"):
        coordinator.synchronize(a, b, direction="push")
    assert a.outgoing is None and b.incoming is None
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 1
    retried = coordinator.synchronize(
        local(replicas["a"]), local(replicas["b"]), direction="push"
    )
    assert retried["recovered"]["push"]["receipts"] == 1
    assert not retried["transfers"]


@pytest.mark.parametrize("change", ["withdraw", "forget", "config"])
def test_midstream_change_discards_staging_without_canonical_promotion(
    replicas, monkeypatch, change
):
    a, b = streamed_endpoints(replicas, monkeypatch)
    original = b._stream_receive
    changed = False

    def mutate(offer_id, chunk):
        nonlocal changed
        result = original(offer_id, chunk)
        if not changed:
            changed = True
            if change == "withdraw":
                permissions.prepare_change(
                    replicas["a"]["db"],
                    replicas["a"]["config"],
                    "b",
                    "personal",
                    "withdraw",
                )
            elif change == "forget":
                with ledger._write(replicas["b"]["db"]) as conn:
                    purge_session(conn, "codex_rollout-a-personal")
            else:
                cfg = json.loads(replicas["b"]["cfg"].read_text())
                cfg["memory"]["sync"]["peers"]["a"]["allowed_scopes"] = []
                replicas["b"]["cfg"].write_text(json.dumps(cfg))
        return result

    monkeypatch.setattr(b, "_stream_receive", mutate)
    with pytest.raises(ReplicaError):
        coordinator.synchronize(a, b, direction="push")
    assert changed and a.outgoing is None and b.incoming is None
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0
    with closing(sqlite3.connect(replicas["b"]["db"])) as conn:
        assert not conn.execute(
            "SELECT 1 FROM context_replica_offers WHERE receipt_json IS NOT NULL"
        ).fetchone()


@pytest.mark.parametrize("boundary", ["stream_receive", "stream_commit"])
def test_source_change_after_encoding_is_checked_before_pipe_write(
    replicas, monkeypatch, boundary
):
    a, _ = streamed_endpoints(replicas, monkeypatch)
    changed = False
    with closing(process(replicas["b"])) as b:

        def before_send(operation, arguments):
            nonlocal changed
            if operation == boundary and not changed:
                changed = True
                permissions.prepare_change(
                    replicas["a"]["db"],
                    replicas["a"]["config"],
                    "b",
                    "personal",
                    "withdraw",
                )
            a.before_remote_send(operation, arguments)

        b.before_send = before_send
        with pytest.raises(ReplicaError):
            coordinator.synchronize(a, b, direction="push")
    assert changed and a.outgoing is None
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_incomplete_stream_never_commits_and_cleans_both_stages(replicas, monkeypatch):
    a, b = streamed_endpoints(replicas, monkeypatch)
    original = a._stream_next

    def stop_after_first(offer_id, sequence):
        return None if sequence else original(offer_id, sequence)

    monkeypatch.setattr(a, "_stream_next", stop_after_first)
    with pytest.raises(ReplicaError, match="Incomplete stream"):
        coordinator.synchronize(a, b, direction="push")
    assert a.outgoing is None and b.incoming is None
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def test_live_old_protocol_refuses_before_binding_or_content(replicas):
    a, b = local(replicas["a"]), local(replicas["b"])
    old = b.call("hello", {})
    old["protocol"] = "session-replica/v1"
    with pytest.raises(ReplicaError, match="Incompatible replica protocol"):
        a.call("bind", {"remote": old})
    assert not a.bound


@pytest.mark.parametrize("corrupt", ["sequence", "body"])
def test_corrupted_stream_never_promotes_a_partial_copy(replicas, monkeypatch, corrupt):
    a, b = streamed_endpoints(replicas, monkeypatch)
    original = b._stream_receive

    def changed(offer_id, chunk):
        if corrupt == "sequence" and chunk["sequence"] == 1:
            chunk = {**chunk, "sequence": 0}
        elif corrupt == "body" and chunk["table"] == "sessions":
            chunk = {
                **chunk,
                "rows": [{**row, "source": "altered-source"} for row in chunk["rows"]],
            }
        return original(offer_id, chunk)

    monkeypatch.setattr(b, "_stream_receive", changed)
    with pytest.raises(ReplicaError, match="out-of-order|content binding"):
        coordinator.synchronize(a, b, direction="push")
    assert a.outgoing is None and b.incoming is None
    assert count(replicas["b"], "a_STAGE38_PERSONAL") == 0


def _header(node, session_id, value=None):
    with closing(records.connect(node["db"])) as conn:
        if value is not None:
            conn.execute(
                "UPDATE sessions SET metadata=? WHERE id=?",
                (json.dumps(value), session_id),
            )
            conn.commit()
        return conn.execute(
            "SELECT metadata FROM sessions WHERE id=?", (session_id,)
        ).fetchone()[0]


def test_shared_basis_keeps_receiver_update_then_reverse_transfer_advances(replicas):
    exchange(replicas, "sync")
    a, b = replicas["a"], replicas["b"]
    sid = "codex_rollout-a-personal"
    new = _header(b, sid, {"fixture": "receiver-local-update"})
    before = _header(a, sid)
    result = exchange(replicas, "push")
    assert _header(b, sid) == new and _header(a, sid) == before
    assert sum(t["retained_local_rows"] for t in result["transfers"]) == 1
    exchange(replicas, "pull")
    assert _header(a, sid) == new
    with closing(sqlite3.connect(b["db"])) as conn:
        # Keeping B's local update must not mislabel it as a new A contribution.
        from agent_session_tools.replication.retention import _binding

        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        binding = _binding(conn, "sessions", row)
        assert not conn.execute(
            "SELECT 1 FROM context_retention_origins WHERE table_name=? AND key_sha256=? AND row_sha256=? AND origin='peer_commit' AND contributor='a'",
            binding,
        ).fetchone()


def test_disjoint_native_header_changes_converge_in_one_bidirectional_run(replicas):
    exchange(replicas, "sync")
    a, b = replicas["a"], replicas["b"]
    sa, sb = "codex_rollout-a-personal", "codex_rollout-b-personal"
    va = _header(a, sa, {"fixture": "a changed"})
    vb = _header(b, sb, {"fixture": "b changed"})
    result = exchange(replicas, "sync")
    assert result["canonical_phase_completed"]
    assert _header(b, sa) == va and _header(a, sb) == vb
    assert count(a, "b_STAGE38_WORK") == 0 and count(b, "a_STAGE38_WORK") == 0


def _competing_headers(replicas):
    """Both sides edited one header after a shared basis; A also adds a fresh session."""
    exchange(replicas, "sync")
    a, b = replicas["a"], replicas["b"]
    sid = "codex_rollout-a-personal"
    left = _header(a, sid, {"fixture": "left"})
    right = _header(b, sid, {"fixture": "right"})
    with closing(records.connect(a["db"])) as conn:
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES ('later-row',?,'user','DO_NOT_PARTIALLY_COMMIT')",
            (sid,),
        )
        conn.execute(
            "INSERT INTO sessions(id,source,project_path) VALUES ('fresh','codex',?)",
            (a["config"]["memory"]["projects"]["personal"]["roots"][0],),
        )
        conn.execute(
            "INSERT INTO messages(id,session_id,role,content) VALUES ('fresh-row','fresh','user','COMMITS_ANYWAY')"
        )
        conn.commit()
        apply_policy(
            conn, ScopePolicy.from_config(a["config"]), actor="fixture", dry_run=False
        )
    return sid, left, right


def test_competing_native_header_updates_refuse_that_session_and_commit_the_rest(
    replicas,
):
    """Issues 0003/0004: one unresolved row no longer aborts the whole transfer."""
    a, b = replicas["a"], replicas["b"]
    sid, left, right = _competing_headers(replicas)
    with closing(sqlite3.connect(b["db"])) as conn:
        bases = conn.execute(
            "SELECT count(*) FROM context_replica_basis_sets"
        ).fetchone()[0]
    result = exchange(replicas, "push")
    (transfer,) = result["transfers"]
    assert transfer["committed"] and transfer["refused_sessions"] == 1
    # The remote receiver reports a count; identities stay in its own output.
    assert "refused" not in transfer
    assert _header(a, sid) == left and _header(b, sid) == right
    assert count(b, "DO_NOT_PARTIALLY_COMMIT") == 0
    assert count(b, "COMMITS_ANYWAY") == 1
    with closing(sqlite3.connect(b["db"])) as conn:
        assert (
            conn.execute("SELECT count(*) FROM context_replica_basis_sets").fetchone()[
                0
            ]
            == bases + 1
        )
        # The refused row is not claimed as shared knowledge for the next sync.
        from agent_session_tools.replication.reconcile import row_binding

        key = row_binding("sessions", {"id": sid})[0]
        assert (
            conn.execute(
                "SELECT count(*) FROM context_replica_row_bases WHERE offer_id=? AND direction='in' AND key_sha256=?",
                (transfer["offer_id"], key),
            ).fetchone()[0]
            == 0
        )
    # Nothing changed on either side: the refusal is still reported, not hidden.
    assert exchange(replicas, "push")["unchanged"] == [
        {"direction": "push", "scope": "personal", "refused_sessions": 1}
    ]
    assert _header(b, sid) == right


def test_local_receiver_lists_refused_identities_on_pull(replicas):
    a, b = replicas["a"], replicas["b"]
    sid, left, right = _competing_headers(replicas)
    with closing(local(b)) as receiver, closing(process(a)) as sender:
        result = coordinator.synchronize(receiver, sender, direction="pull")
    (transfer,) = result["transfers"]
    assert transfer["refused_sessions"] == 1
    assert transfer["refused"] == [
        {"id": sid, "table": "sessions", "reason": "Divergent sessions identity"}
    ]
    assert _header(a, sid) == left and _header(b, sid) == right
    assert count(b, "COMMITS_ANYWAY") == 1


def test_refused_row_is_refused_again_in_the_other_direction(replicas):
    """A refusal on push must not become a shared basis for the following pull.

    The sender recorded its outbound basis for every row it sent, the refused
    one included. Without the receipt naming the refused rows, the next pull
    offered that acknowledged push as the shared basis, the former sender found
    ``local == base`` and took the peer's copy: sender-wins by another route.
    """
    a, b = replicas["a"], replicas["b"]
    sid, left, right = _competing_headers(replicas)
    (pushed,) = exchange(replicas, "push")["transfers"]
    assert pushed["committed"] and pushed["refused_sessions"] == 1
    (pulled,) = exchange(replicas, "pull")["transfers"]
    assert pulled["committed"] and pulled["refused_sessions"] == 1
    assert _header(a, sid) == left and _header(b, sid) == right
    assert count(a, "DO_NOT_PARTIALLY_COMMIT") == 1
    assert count(b, "DO_NOT_PARTIALLY_COMMIT") == 0
    # Whatever the third exchange does in each direction, the row is judged
    # from no basis again: the receipt names the refused rows, so neither the
    # sender's 'out' basis nor the receiver's 'in' basis claims them.
    third = exchange(replicas, "sync")
    outcomes = third["transfers"] + third["unchanged"]
    assert len(outcomes) == 2
    assert [entry["refused_sessions"] for entry in outcomes] == [1, 1]
    assert _header(a, sid) == left and _header(b, sid) == right


def test_schema47_migration_rollback_and_retry_preserve_captured_rows(
    replicas, monkeypatch
):
    from agent_session_tools import migrations

    with closing(sqlite3.connect(replicas["a"]["db"])) as conn:
        conn.execute("DROP TABLE context_replica_row_bases")
        conn.execute("DROP TABLE context_replica_basis_sets")
        conn.execute("PRAGMA user_version=46")
        conn.commit()
        before = list(conn.iterdump())
        description, implementation = migrations.MIGRATIONS[47]

        def fail(connection):
            implementation(connection)
            raise RuntimeError("stage41 migration interruption")

        with monkeypatch.context() as fault:
            fault.setitem(migrations.MIGRATIONS, 47, (description, fail))
            with pytest.raises(RuntimeError, match="stage41 migration interruption"):
                migrations.migrate(conn)
        assert list(conn.iterdump()) == before
        migrations.migrate(conn)
        assert (
            conn.execute("PRAGMA user_version").fetchone()[0]
            == migrations.CURRENT_VERSION
        )
        assert (
            conn.execute("SELECT count(*) FROM context_replica_basis_sets").fetchone()[
                0
            ]
            == 0
        )
        assert (
            conn.execute("SELECT count(*) FROM context_replica_row_bases").fetchone()[0]
            == 0
        )
    assert count(replicas["a"], "a_STAGE38_PERSONAL") == 1
