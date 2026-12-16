"""`session-sync peer check` and `--debug` name the broken link of a peer's setup.

The checks run in order (grant, key, host key, address, local database,
connection, negotiation) and stop at the first failure. The one network step,
a single content-free hello over the real SSH argv, is replaced here by canned
OpenSSH outcomes; nothing in this file connects anywhere.
"""

from __future__ import annotations

import json
import struct
from importlib import import_module

import pytest
from typer.testing import CliRunner

from agent_session_tools import sync
from agent_session_tools.replication import coordinator, diagnose, peering, ssh
from agent_session_tools.replication.policy import PeerPolicy, ReplicaError, hello

# Resolved under both invocation styles; see test_replica_content.py.
two_replicas = import_module(
    f"{__package__}._replica_fixtures" if __package__ else "_replica_fixtures"
).two_replicas

KEY = (
    "ssh-ed25519",
    "AAAAC3NzaC1lZDI1NTE5AAAAIAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB",
)
HOST_KEY = (
    "ssh-ed25519",
    "AAAAC3NzaC1lZDI1NTE5AAAAIAICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgIC",
)


def frame(value) -> bytes:
    body = json.dumps(value).encode()
    return struct.pack("!I", len(body)) + body


@pytest.fixture
def link(tmp_path, monkeypatch):
    """Node ``a`` with a complete grant for ``b``; every check passes by default."""
    replicas = next(gen := two_replicas(tmp_path, monkeypatch))
    key, known = tmp_path / "replica_key", tmp_path / "known_hosts"
    key.write_text("private placeholder")
    key.chmod(0o600)
    known.write_text("placeholder")
    config = replicas["a"]["config"]
    config["memory"]["sync"]["username"] = "me"
    config["memory"]["sync"]["hosts"] = {"b": {"ip_address": {"primary": "10.0.0.2"}}}
    config["memory"]["sync"]["peers"]["b"]["ssh"] = {
        "identity_file": str(key),
        "known_hosts": str(known),
    }
    (tmp_path / "active.json").write_text(json.dumps(config))
    monkeypatch.setattr(sync, "_config", None)
    b = replicas["b"]
    b["conn"].rollback()
    theirs = hello(b["conn"], PeerPolicy.from_config(b["config"], "a"))
    state = {
        "config": config,
        "path": tmp_path / "active.json",
        "db": replicas["a"]["path"],
        "key": key,
        "theirs": theirs,
        "pinned": {HOST_KEY},
        "reachable": True,
        "exchange": (0, frame({"sequence": 1, "ok": True, "result": theirs}), ""),
        "argvs": [],
    }
    monkeypatch.setattr(peering, "public_key", lambda path: KEY)
    monkeypatch.setattr(peering, "known_keys", lambda name, file=None: state["pinned"])
    monkeypatch.setattr(ssh, "_reachable", lambda host, port: state["reachable"])

    def exchange(argv, timeout=45):
        state["argvs"].append(argv)
        return state["exchange"]

    monkeypatch.setattr(diagnose, "_exchange", exchange)
    yield state
    gen.close()


def check(link, **overrides):
    return diagnose.run("b", **{"db": link["db"], **overrides})


def statuses(report):
    return {c.name: c.status for c in report.checks}


def failed(report):
    (check,) = [c for c in report.checks if c.status == diagnose.FAIL]
    after = report.checks[report.checks.index(check) + 1 :]
    assert all(c.status == diagnose.SKIP for c in after), statuses(report)
    return check


def save(link):
    link["path"].write_text(json.dumps(link["config"]))


def test_a_healthy_peer_passes_every_check(link):
    report = check(link)
    assert report.ok and set(statuses(report).values()) == {diagnose.OK}
    assert [c.name for c in report.checks] == list(diagnose.STEPS)
    details = {c.name: c.detail for c in report.checks}
    assert details["grant"] == "a to b, scopes: personal"
    assert peering.fingerprint(KEY[1]) in details["key"]
    assert peering.fingerprint(HOST_KEY[1]) in details["host key"]
    assert details["address"] == "me@10.0.0.2 port 22"
    assert details["negotiation"] == "scopes: personal; shared projects: p"


def test_the_connection_check_uses_the_transfer_argv(link):
    check(link)
    assert link["argvs"] == [ssh.command(link["config"], "b")]


def test_a_host_without_a_grant_is_sent_to_peer_add(link):
    del link["config"]["memory"]["sync"]["peers"]["b"]
    link["config"]["memory"]["sync"]["peers"]["c"] = {"allowed_scopes": ["personal"]}
    save(link)
    problem = failed(check(link))
    assert problem.name == "grant" and "memory.sync.peers.b" in problem.detail
    assert problem.fix == "session-sync peer add b --scope SCOPE"
    assert not link["argvs"]


def test_a_grant_without_its_ssh_block_is_sent_to_peer_add(link):
    del link["config"]["memory"]["sync"]["peers"]["b"]["ssh"]
    save(link)
    problem = failed(check(link))
    assert problem.name == "grant" and "identity_file and known_hosts" in problem.detail
    assert problem.fix == "session-sync peer add b"


def test_a_machine_without_a_node_id_is_named(link):
    del link["config"]["memory"]["sync"]["node_id"]
    save(link)
    problem = failed(check(link))
    assert problem.name == "grant" and "node_id" in problem.detail


def test_a_missing_key_file_fails_the_key_check(link):
    link["key"].unlink()
    problem = failed(check(link))
    assert problem.name == "key" and "does not exist" in problem.detail


def test_a_key_others_can_read_is_named_with_its_fix(link):
    link["key"].chmod(0o644)
    problem = failed(check(link))
    assert problem.name == "key" and "mode 644" in problem.detail
    assert problem.fix == f"chmod 600 {link['key']}"


def test_a_key_with_a_passphrase_fails_the_key_check(link, monkeypatch):
    def locked(path):
        raise ReplicaError(f"{path} cannot be read without a passphrase.")

    monkeypatch.setattr(peering, "public_key", locked)
    problem = failed(check(link))
    assert problem.name == "key" and "passphrase" in problem.detail


def test_an_unpinned_host_fails_the_host_key_check(link):
    link["pinned"] = set()
    problem = failed(check(link))
    assert problem.name == "host key" and "no entry named b" in problem.detail
    assert not link["argvs"]


def test_an_unreachable_address_fails_before_ssh_is_tried(link):
    link["reachable"] = False
    problem = failed(check(link))
    assert problem.name == "address" and "10.0.0.2" in problem.detail
    assert not link["argvs"]


def test_an_unapplied_local_policy_fails_the_local_database_check(link):
    link["config"]["memory"]["projects"]["p"]["roots"].append("/somewhere/else")
    save(link)
    problem = failed(check(link))
    assert problem.name == "local database"
    assert problem.fix == "session-context policy apply"


CONNECTION_FAILURES = [
    (
        (
            255,
            b"",
            "debug1: Offering public key\nme@10.0.0.2: Permission denied (publickey).\n",
        ),
        ["rejected the key", peering.fingerprint(KEY[1]), "authorized_keys"],
        "session-sync peer accept a",
    ),
    (
        (
            255,
            b"",
            "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.\n",
        ),
        ["host key that differs from the pinned one"],
        "session-sync peer add b",
    ),
    (
        (255, b"", "@ WARNING: UNPROTECTED PRIVATE KEY FILE! @\nbad permissions\n"),
        ["because others can read it"],
        "chmod 600",
    ),
    (
        (
            255,
            b"",
            "debug1: connect\nssh: connect to host 10.0.0.2 port 22: Connection refused\n",
        ),
        ["SSH could not connect", "Connection refused"],
        None,
    ),
    (
        (127, b"", "zsh:1: command not found: session-replica-stdio-v1\n"),
        ["could not run its forced command", "command not found"],
        "session-sync peer accept a",
    ),
    (
        (1, b"Peer is not configured in memory.sync.peers\n", ""),
        ["no memory.sync.peers.a grant"],
        "session-sync peer accept a",
    ),
    (
        (1, b"Replica serve requires its dedicated SSH forced command\n", ""),
        ["lacks the command= prefix"],
        "session-sync peer accept a",
    ),
    (
        (1, b"Apply current project policy before replica negotiation\n", ""),
        ["b says: Apply current project policy"],
        "on b: session-context policy apply",
    ),
    (
        (
            1,
            frame(
                {
                    "sequence": 1,
                    "ok": False,
                    "result": {"refused": "Replica schema mismatch"},
                }
            ),
            "",
        ),
        ["refused the request: Replica schema mismatch"],
        None,
    ),
    ((0, b"", ""), ["closed the connection without answering"], "install.sh"),
    ((None, b"", ""), ["did not answer within the time limit"], None),
]


@pytest.mark.parametrize("outcome, expected, fix", CONNECTION_FAILURES)
def test_each_connection_failure_is_told_apart(link, outcome, expected, fix):
    link["exchange"] = outcome
    report = check(link)
    problem = failed(report)
    assert problem.name == "connection"
    for text in expected:
        assert text in problem.detail
    assert (problem.fix is None) if fix is None else (fix in (problem.fix or ""))
    assert report.ssh_log == outcome[2]


def test_heartbeat_frames_before_the_answer_are_skipped(link):
    code, reply, log = link["exchange"]
    link["exchange"] = (code, frame({"working": True}) * 2 + reply, log)
    assert check(link).ok


def test_projects_that_disagree_are_listed_for_both_machines(link):
    theirs = {**link["theirs"], "projects": {"q": "personal"}}
    link["exchange"] = (0, frame({"sequence": 1, "ok": True, "result": theirs}), "")
    problem = failed(check(link))
    assert problem.name == "negotiation"
    assert "here: p=personal; on b: q=personal" in problem.detail


def test_a_peer_that_names_this_machine_differently_fails_negotiation(link):
    theirs = {**link["theirs"], "peer": "someone-else"}
    link["exchange"] = (0, frame({"sequence": 1, "ok": True, "result": theirs}), "")
    problem = failed(check(link))
    assert problem.name == "negotiation" and "not reciprocal" in problem.detail


# -- CLI ----------------------------------------------------------------------


@pytest.fixture
def transfers(monkeypatch):
    calls = []

    def run(peer, *, direction, db=None, user=None, lock_timeout=None, **_kwargs):
        calls.append((peer, direction))
        return {"cleanup_pending": []}

    monkeypatch.setattr(coordinator, "run", run)
    return calls


def test_cli_check_prints_every_step_and_exits_zero(link):
    result = CliRunner().invoke(
        sync.app, ["peer", "check", "b", "--db", str(link["db"])]
    )
    assert result.exit_code == 0, result.output
    for step in diagnose.STEPS:
        assert f"ok    {step}" in result.output


def test_cli_check_exits_one_and_prints_the_fix(link):
    link["exchange"] = (255, b"", "debug1: trying\nPermission denied (publickey).\n")
    result = CliRunner().invoke(
        sync.app, ["peer", "check", "b", "--db", str(link["db"])]
    )
    assert result.exit_code == 1
    assert "FAIL  connection" in result.output and "fix: on b:" in result.output
    assert "skip  negotiation" in result.output
    assert "debug1: trying" not in result.output  # the ssh log needs --verbose


def test_cli_check_verbose_shows_the_openssh_log_on_failure(link):
    link["exchange"] = (255, b"", "debug1: trying\nPermission denied (publickey).\n")
    result = CliRunner().invoke(
        sync.app, ["peer", "check", "b", "--verbose", "--db", str(link["db"])]
    )
    assert result.exit_code == 1 and "debug1: trying" in result.output


@pytest.mark.parametrize("direction", ["push", "pull", "sync"])
def test_debug_checks_the_peer_and_then_transfers(link, transfers, direction):
    result = CliRunner().invoke(
        sync.app, [direction, "b", "--debug", "--db", str(link["db"])]
    )
    assert result.exit_code == 0, result.output
    assert "ok    negotiation" in result.output and transfers == [("b", direction)]


def test_debug_stops_before_the_transfer_when_a_check_fails(link, transfers):
    link["exchange"] = (255, b"", "debug1: trying\nPermission denied (publickey).\n")
    result = CliRunner().invoke(
        sync.app, ["push", "b", "--debug", "--db", str(link["db"])]
    )
    assert result.exit_code == 1 and not transfers
    assert "FAIL  connection" in result.output and "debug1: trying" in result.output


def test_without_debug_no_check_runs(link, transfers):
    result = CliRunner().invoke(sync.app, ["push", "b", "--db", str(link["db"])])
    assert result.exit_code == 0 and transfers == [("b", "push")]
    assert not link["argvs"]


def test_debug_without_memory_sync_is_refused(monkeypatch):
    monkeypatch.setattr(sync, "_config", None)
    result = CliRunner().invoke(sync.app, ["push", "somewhere", "--debug"])
    assert isinstance(result.exception, ReplicaError)
    assert "--debug checks a memory.sync peer" in str(result.exception)
