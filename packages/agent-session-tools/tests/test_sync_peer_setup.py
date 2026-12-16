"""`session-sync peer add` and `peer accept` set both sides of a replica peer up.

`add` runs on the machine that starts transfers: key, host-key pin, grant, then
`accept` on the peer over the learner's ordinary SSH login. `accept` edits only
the machine it runs on. No test here opens a network connection or runs a real
OpenSSH tool: `peering._run` is replaced by a small stand-in.
"""

from __future__ import annotations

import base64
import json
import shlex
import stat
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from agent_session_tools import sync
from agent_session_tools.context import records
from agent_session_tools.context.scope import ScopePolicy, apply_policy
from agent_session_tools.replication import peering
from agent_session_tools.replication.policy import (
    PeerPolicy,
    ReplicaError,
    hello,
    negotiate,
)


def make_key(seed: int, kind: str = "ssh-ed25519") -> tuple[str, str]:
    name = kind.encode()
    body = len(name).to_bytes(4, "big") + name + (32).to_bytes(4, "big")
    return kind, base64.b64encode(body + bytes([seed]) * 32).decode()


REPLICA = make_key(1)
HOST = make_key(2)
OTHER_HOST = make_key(3)


class Tools:
    """Stands in for ssh-keygen, ssh-keyscan and ssh."""

    def __init__(self, home: Path):
        self.home = home
        self.calls: list[list[str]] = []
        #: What the peer's SSH port presents, and what the learner already trusts.
        self.presented: tuple[str, str] | None = HOST
        self.user_known: dict[str, tuple[str, str]] = {"192.168.1.15": HOST}
        self.passphrase = False
        self.remote = subprocess.CompletedProcess([], 0, "{}", "")

    def __call__(self, argv, *, timeout=30, input=None):
        self.calls.append(list(argv))
        tool = argv[0]
        if tool == "ssh-keygen" and "-t" in argv:
            Path(argv[argv.index("-f") + 1]).write_text("private placeholder")
            return self._done()
        if tool == "ssh-keygen" and "-y" in argv:
            if self.passphrase:
                return self._done(1, "", "incorrect passphrase")
            return self._done(0, f"{REPLICA[0]} {REPLICA[1]} comment\n")
        if tool == "ssh-keygen" and "-F" in argv:
            name = argv[argv.index("-F") + 1]
            if "-f" in argv:
                lines = Path(argv[argv.index("-f") + 1]).read_text().splitlines()
                found = [line for line in lines if line.split()[0] == name]
            else:
                key = self.user_known.get(name)
                found = [f"{name} {key[0]} {key[1]}"] if key else []
            head = [f"# Host {name} found: line 1"] if found else []
            return self._done(0 if found else 1, "\n".join(head + found) + "\n")
        if tool == "ssh-keyscan":
            kind = argv[argv.index("-t") + 1]
            if self.presented and self.presented[0] == kind:
                return self._done(0, f"{argv[-1]} {kind} {self.presented[1]}\n")
            return self._done()
        if tool == "ssh":
            return self.remote
        raise AssertionError(f"unexpected tool {argv}")

    @staticmethod
    def _done(code=0, out="", err=""):
        return subprocess.CompletedProcess([], code, out, err)

    def ran(self, tool):
        return [argv for argv in self.calls if argv[0] == tool]


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture
def tools(home, monkeypatch):
    stand_in = Tools(home)
    monkeypatch.setattr(peering, "_run", stand_in)
    return stand_in


def write_config(tmp_path, monkeypatch, data, name="config.yaml"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(path))
    monkeypatch.setattr(sync, "_config", None)
    return path


@pytest.fixture
def config(tmp_path, monkeypatch, home):
    return write_config(
        tmp_path,
        monkeypatch,
        {
            "memory": {
                "projects": {
                    "personal": {
                        "scope": "personal",
                        "roots": [str(home / "code/personal"), "/elsewhere/personal"],
                    },
                    "job": {"scope": "work", "roots": [str(home / "code/work")]},
                },
                "sync": {
                    "node_id": "macmini",
                    "username": "me",
                    "hosts": {"laptop": {"ip_address": {"primary": "192.168.1.15"}}},
                },
            }
        },
    )


def grant(path, name="laptop"):
    return yaml.safe_load(path.read_text())["memory"]["sync"]["peers"][name]


# -- add ----------------------------------------------------------------------


def test_add_creates_the_key_pins_the_host_and_writes_the_grant(config, tools, home):
    result = peering.add("laptop", scopes=["personal"], remote=False)
    assert grant(config) == {
        "allowed_scopes": ["personal"],
        "ssh": {
            "identity_file": "~/.ssh/studyloop_replica",
            "known_hosts": "~/.ssh/studyloop_known_hosts",
        },
    }
    assert result["key"]["created"] and (home / ".ssh/studyloop_replica").is_file()
    assert result["key"]["fingerprint"] == peering.fingerprint(REPLICA[1])
    # Pinned under the peer name, which is what HostKeyAlias looks up.
    assert (home / ".ssh/studyloop_known_hosts").read_text() == (
        f"laptop {HOST[0]} {HOST[1]}\n"
    )
    assert result["host_key"] == {
        "status": "pinned",
        "fingerprints": [peering.fingerprint(HOST[1])],
        "trusted_by": "your SSH known_hosts",
    }
    assert result["address"] == "me@192.168.1.15" and result["remote"] is None


def test_add_twice_changes_nothing_the_second_time(config, tools):
    peering.add("laptop", scopes=["personal"], remote=False)
    before = config.read_text()
    tools.calls.clear()
    result = peering.add("laptop", remote=False)
    assert config.read_text() == before and not result["config_changed"]
    assert not result["key"]["created"] and result["host_key"]["status"] == "present"
    assert not tools.ran("ssh-keyscan")


def test_a_new_grant_needs_an_explicit_scope(config, tools):
    with pytest.raises(ReplicaError, match="--scope personal"):
        peering.add("laptop", remote=False)
    assert "peers" not in yaml.safe_load(config.read_text())["memory"]["sync"]


def test_an_existing_grants_scopes_are_not_changed_by_setup(config, tools):
    peering.add("laptop", scopes=["personal"], remote=False)
    with pytest.raises(ReplicaError, match="session-sync permission"):
        peering.add("laptop", scopes=["work"], remote=False)
    assert grant(config)["allowed_scopes"] == ["personal"]


def test_a_grant_that_has_only_scopes_gains_the_ssh_block(
    config, tools, tmp_path, monkeypatch
):
    data = yaml.safe_load(config.read_text())
    data["memory"]["sync"]["peers"] = {"laptop": {"allowed_scopes": ["personal"]}}
    config.write_text(yaml.safe_dump(data, sort_keys=False))
    peering.add("laptop", remote=False)
    assert set(grant(config)["ssh"]) == {"identity_file", "known_hosts"}


def test_an_unknown_host_key_is_pinned_only_after_confirmation(config, tools, home):
    tools.user_known.clear()
    shown = []
    with pytest.raises(ReplicaError, match="not confirmed"):
        peering.add(
            "laptop",
            scopes=["personal"],
            remote=False,
            confirm=lambda printed: shown.append(printed) or False,
        )
    assert shown == [peering.fingerprint(HOST[1])]
    assert not (home / ".ssh/studyloop_known_hosts").exists()
    assert "peers" not in yaml.safe_load(config.read_text())["memory"]["sync"]
    result = peering.add(
        "laptop", scopes=["personal"], remote=False, confirm=lambda _printed: True
    )
    assert result["host_key"]["trusted_by"] == "your confirmation"


def test_a_host_key_that_differs_from_the_trusted_one_is_not_pinned_silently(
    config, tools, home
):
    tools.presented = OTHER_HOST  # not what the learner's known_hosts holds
    with pytest.raises(ReplicaError, match="not confirmed"):
        peering.add("laptop", scopes=["personal"], remote=False)
    assert not (home / ".ssh/studyloop_known_hosts").exists()


def test_a_passed_fingerprint_must_match_what_the_host_presents(config, tools, home):
    tools.user_known.clear()
    with pytest.raises(ReplicaError, match="not the fingerprint you passed"):
        peering.add(
            "laptop",
            scopes=["personal"],
            remote=False,
            expected_fingerprint=peering.fingerprint(OTHER_HOST[1]),
        )
    result = peering.add(
        "laptop",
        scopes=["personal"],
        remote=False,
        expected_fingerprint=peering.fingerprint(HOST[1]),
    )
    assert result["host_key"]["trusted_by"] == "the fingerprint you passed"


def test_an_unreachable_host_is_reported_before_anything_is_written(config, tools):
    tools.presented = None
    with pytest.raises(ReplicaError, match="returned no SSH host key"):
        peering.add("laptop", scopes=["personal"], remote=False)
    assert "peers" not in yaml.safe_load(config.read_text())["memory"]["sync"]


def test_a_key_with_a_passphrase_is_refused(config, tools, home):
    (home / ".ssh").mkdir()
    (home / ".ssh/studyloop_replica").write_text("private placeholder")
    tools.passphrase = True
    with pytest.raises(ReplicaError, match="must not have one"):
        peering.add("laptop", scopes=["personal"], remote=False)


def test_a_peer_outside_the_inventory_needs_an_address(config, tools):
    with pytest.raises(ReplicaError, match="--host ADDRESS"):
        peering.add("nuc", scopes=["personal"], remote=False)
    tools.user_known["10.0.0.9"] = HOST
    result = peering.add("nuc", scopes=["personal"], host="10.0.0.9", remote=False)
    hosts = yaml.safe_load(config.read_text())["memory"]["sync"]["hosts"]
    assert hosts["nuc"] == {"ip_address": {"primary": "10.0.0.9"}}
    assert result["address"] == "me@10.0.0.9"


def test_a_port_other_than_22_is_recorded_and_used(config, tools):
    tools.user_known["[192.168.1.15]:2222"] = HOST
    peering.add("laptop", scopes=["personal"], port=2222, remote=False)
    assert grant(config)["ssh"]["port"] == 2222
    assert "2222" in tools.ran("ssh-keyscan")[0]


def test_a_machine_without_a_node_id_is_named_by_the_option(
    tmp_path, monkeypatch, tools
):
    path = write_config(tmp_path, monkeypatch, {"memory": {"sync": {"username": "me"}}})
    with pytest.raises(ReplicaError, match="--node-id NAME"):
        peering.add("laptop", scopes=["personal"], host="192.168.1.15", remote=False)
    peering.add(
        "laptop",
        scopes=["personal"],
        host="192.168.1.15",
        node_id="macmini",
        remote=False,
    )
    assert yaml.safe_load(path.read_text())["memory"]["sync"]["node_id"] == "macmini"


def test_a_peer_cannot_be_this_machine(config, tools):
    with pytest.raises(ReplicaError, match="cannot sync to itself"):
        peering.add("macmini", scopes=["personal"], remote=False)


def test_the_accept_command_carries_granted_projects_and_home_relative_roots(
    config, tools
):
    result = peering.add("laptop", scopes=["personal"], remote=False)
    words = shlex.split(result["accept_command"])
    assert words[:6] == [
        "session-sync",
        "peer",
        "accept",
        "macmini",
        "--node-id",
        "laptop",
    ]
    assert words[words.index("--key") + 1] == f"{REPLICA[0]} {REPLICA[1]}"
    assert words[words.index("--scope") + 1] == "personal"
    # The work project is outside the grant; the root outside home stays here.
    assert [w for w in words if "=" in w and not w.startswith("ssh-")] == [
        "personal=personal",
        "personal=~/code/personal",
    ]
    # Quoted, so the peer's shell does not expand ~ before session-sync sees it.
    assert "'personal=~/code/personal'" in result["accept_command"]


def test_add_runs_accept_on_the_peer_over_the_ordinary_login(config, tools):
    tools.remote = subprocess.CompletedProcess(
        [], 0, json.dumps({"authorized_keys": {"status": "added"}}), ""
    )
    result = peering.add("laptop", scopes=["personal"])
    argv = tools.ran("ssh")[0]
    assert argv[argv.index("-l") + 1] == "me" and argv[-2] == "192.168.1.15"
    assert argv[-1].startswith('PATH="$HOME/.local/bin:$PATH" session-sync peer accept')
    # The ordinary login: neither the replica key nor a private config is forced.
    assert "-i" not in argv and "-F" not in argv
    assert result["remote"] == {"ok": True, "authorized_keys": {"status": "added"}}


@pytest.mark.parametrize(
    "process, reason",
    [
        (
            subprocess.CompletedProcess([], 2, "", "Error: No such command 'peer'.\n"),
            "update StudyLoop there",
        ),
        (
            subprocess.CompletedProcess(
                [], 255, "", "Permission denied (publickey).\n"
            ),
            "Permission denied (publickey).",
        ),
        (
            subprocess.CompletedProcess(
                [], 1, "This machine is already named dell\n", ""
            ),
            "already named dell",
        ),
    ],
)
def test_a_failed_remote_step_keeps_the_local_grant_and_says_why(
    config, tools, process, reason
):
    tools.remote = process
    result = peering.add("laptop", scopes=["personal"])
    assert result["remote"]["ok"] is False and reason in result["remote"]["reason"]
    assert grant(config)["allowed_scopes"] == ["personal"]


# -- accept -------------------------------------------------------------------


@pytest.fixture
def receiver(tmp_path, monkeypatch, home):
    """A machine with a database and no memory.sync yet."""
    db = tmp_path / "receiver.db"
    records.connect(db).close()
    path = write_config(
        tmp_path, monkeypatch, {"database": {"path": str(db)}}, "receiver.yaml"
    )
    serve = home / ".local/bin/session-sync"
    serve.parent.mkdir(parents=True)
    serve.write_text("#!/bin/sh\n")
    monkeypatch.setattr(peering, "serve_path", lambda: str(serve))
    return {"config": path, "db": db, "serve": str(serve), "home": home}


def accept(**overrides):
    arguments = {
        "node_id": "laptop",
        "key": f"{REPLICA[0]} {REPLICA[1]} studyloop-replica@macmini",
        "scopes": ["personal"],
        "projects": ["personal=personal"],
        "roots": ["personal=~/code/personal", "personal=~/missing"],
    }
    return peering.accept("macmini", **{**arguments, **overrides})


def test_accept_names_the_machine_grants_the_peer_and_binds_the_key(receiver):
    (receiver["home"] / "code/personal").mkdir(parents=True)
    result = accept()
    memory = yaml.safe_load(receiver["config"].read_text())["memory"]
    assert memory["sync"] == {
        "node_id": "laptop",
        "peers": {"macmini": {"allowed_scopes": ["personal"]}},
    }
    # Only the root that exists on this machine is adopted.
    assert memory["projects"] == {
        "personal": {
            "scope": "personal",
            "roots": [str(receiver["home"] / "code/personal")],
        }
    }
    keys = receiver["home"] / ".ssh/authorized_keys"
    assert keys.read_text() == (
        f'command="{receiver["serve"]} serve --peer macmini",restrict '
        f"{REPLICA[0]} {REPLICA[1]} studyloop-replica@macmini\n"
    )
    assert stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert result["authorized_keys"]["status"] == "added"
    assert result["policy"] == "applied" and result["config_changed"]


def test_accept_twice_changes_nothing_the_second_time(receiver):
    accept()
    config = receiver["config"].read_text()
    keys = (receiver["home"] / ".ssh/authorized_keys").read_text()
    result = accept()
    assert receiver["config"].read_text() == config
    assert (receiver["home"] / ".ssh/authorized_keys").read_text() == keys
    assert result["authorized_keys"]["status"] == "present"
    assert not result["config_changed"] and result["policy"] == "current"


def test_accept_keeps_other_authorized_keys(receiver):
    keys = receiver["home"] / ".ssh/authorized_keys"
    keys.parent.mkdir()
    keys.write_text("ssh-ed25519 AAAAexisting me@laptop")  # no trailing newline
    accept()
    lines = keys.read_text().splitlines()
    assert lines[0] == "ssh-ed25519 AAAAexisting me@laptop" and len(lines) == 2


def test_a_key_already_authorised_for_a_shell_is_not_restricted_behind_your_back(
    receiver,
):
    keys = receiver["home"] / ".ssh/authorized_keys"
    keys.parent.mkdir()
    keys.write_text(f"{REPLICA[0]} {REPLICA[1]} me@macmini\n")
    with pytest.raises(ReplicaError, match="line 1 already authorises this key"):
        accept()
    assert keys.read_text() == f"{REPLICA[0]} {REPLICA[1]} me@macmini\n"


def test_accept_refuses_a_machine_already_named_differently(
    receiver, tmp_path, monkeypatch
):
    write_config(
        tmp_path, monkeypatch, {"memory": {"sync": {"node_id": "dell"}}}, "named.yaml"
    )
    with pytest.raises(ReplicaError, match="session-sync peer add dell"):
        accept()
    assert not (receiver["home"] / ".ssh/authorized_keys").exists()


def test_accept_refuses_a_project_whose_scope_disagrees(
    receiver, tmp_path, monkeypatch
):
    write_config(
        tmp_path,
        monkeypatch,
        {"memory": {"projects": {"personal": {"scope": "work", "roots": []}}}},
        "disagrees.yaml",
    )
    with pytest.raises(ReplicaError, match="different scope"):
        accept()


def test_accept_leaves_an_existing_matching_project_and_its_roots_alone(
    receiver, tmp_path, monkeypatch
):
    path = write_config(
        tmp_path,
        monkeypatch,
        {
            "database": {"path": str(receiver["db"])},
            "memory": {
                "projects": {"personal": {"scope": "personal", "roots": ["/x"]}}
            },
        },
        "has-project.yaml",
    )
    result = accept()
    assert yaml.safe_load(path.read_text())["memory"]["projects"]["personal"] == {
        "scope": "personal",
        "roots": ["/x"],
    }
    assert result["projects_created"] == {}
    # The owner's own unapplied edit is theirs to review; it is named, not applied.
    assert result["policy"] == "stale: run `session-context policy apply`"


@pytest.mark.parametrize(
    "key",
    [
        "not-a-key",
        "ssh-ed25519 !!!notbase64",
        f"ssh-rsa {REPLICA[1]}",  # the blob says ed25519
        f"{REPLICA[0]} {REPLICA[1]}\nssh-ed25519 AAAA second-line",
    ],
)
def test_accept_refuses_a_malformed_key(receiver, key):
    with pytest.raises(ReplicaError, match="public key"):
        accept(key=key)
    assert not (receiver["home"] / ".ssh/authorized_keys").exists()


def test_accept_refuses_a_project_outside_the_grant(receiver):
    with pytest.raises(ReplicaError, match="not granted"):
        accept(projects=["job=work"])


def test_after_accept_the_two_machines_negotiate(receiver, tmp_path, monkeypatch):
    """The point of the command: the peer's hello now matches the initiator's."""
    (receiver["home"] / "code/personal").mkdir(parents=True)
    accept()
    theirs_config = yaml.safe_load(receiver["config"].read_text())
    initiator = {
        "memory": {
            "projects": {"personal": {"scope": "personal", "roots": ["/a/personal"]}},
            "sync": {
                "node_id": "macmini",
                "peers": {"laptop": {"allowed_scopes": ["personal"]}},
            },
        }
    }
    with closing(records.connect(tmp_path / "initiator.db")) as mine:
        apply_policy(
            mine, ScopePolicy.from_config(initiator), actor="test", dry_run=False
        )
        mine_hello = hello(mine, PeerPolicy.from_config(initiator, "laptop"))
    with closing(records.connect(receiver["db"])) as theirs:
        theirs_hello = hello(theirs, PeerPolicy.from_config(theirs_config, "macmini"))
    plan = negotiate(mine_hello, theirs_hello)
    assert plan["scopes"] == ["personal"] and plan["projects"] == {
        "personal": "personal"
    }


# -- CLI ----------------------------------------------------------------------


def test_cli_add_without_remote_prints_the_command_for_the_peer(config, tools):
    result = CliRunner().invoke(
        sync.app, ["peer", "add", "laptop", "--scope", "personal", "--no-remote"]
    )
    assert result.exit_code == 0, result.output
    assert "session-sync peer accept macmini --node-id laptop" in result.output
    assert "session-sync peer check laptop" in result.output
    assert not tools.ran("ssh")


def test_cli_add_reports_a_remote_step_that_failed(config, tools):
    tools.remote = subprocess.CompletedProcess([], 255, "", "Permission denied.\n")
    result = CliRunner().invoke(
        sync.app, ["peer", "add", "laptop", "--scope", "personal"]
    )
    assert result.exit_code == 1
    assert "not set up (Permission denied.)" in result.output
    assert "session-sync peer accept macmini" in result.output


def test_cli_accept_prints_one_json_object(receiver):
    result = CliRunner().invoke(
        sync.app,
        [
            "peer",
            "accept",
            "macmini",
            "--node-id",
            "laptop",
            "--key",
            f"{REPLICA[0]} {REPLICA[1]}",
            "--scope",
            "personal",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["authorized_keys"]["status"] == "added"


def test_a_host_without_a_grant_is_told_how_to_create_one(config, tmp_path):
    data = yaml.safe_load(config.read_text())
    data["memory"]["sync"]["peers"] = {"other": {"allowed_scopes": ["personal"]}}
    config.write_text(yaml.safe_dump(data, sort_keys=False))
    result = CliRunner().invoke(sync.app, ["push", "laptop"])
    assert isinstance(result.exception, ReplicaError)
    assert "session-sync peer add laptop --scope SCOPE" in str(result.exception)
