"""`session-sync push <hostname>` resolves the host from the memory.sync inventory.

The inventory lives under memory.sync next to the peer grants:

    memory:
      sync:
        node_id: macbook
        username: ataylor                       # default SSH user
        db_path: ~/.config/studyloop/sessions.db  # this machine's own database
        hosts:
          macmini: {ip_address: {primary: ..., secondary: ...}}
        peers:
          macmini: {allowed_scopes: [...], ssh: {identity_file: ..., known_hosts: ...}}

The grant (scopes, key, known_hosts) stays explicit; only ssh.host and ssh.user
may come from the inventory.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from agent_session_tools import sync
from agent_session_tools.replication import coordinator, inventory, ssh
from agent_session_tools.replication.policy import ReplicaError
from agent_session_tools.replication.wire import MARKER

HOSTS = {
    "macbook": {
        "ip_address": {"primary": "192.168.125.11", "secondary": "192.168.125.21"}
    },
    "macmini": {
        "ip_address": {"primary": "192.168.125.12", "secondary": "192.168.125.22"}
    },
    "nuc12wshi701": {
        "ip_address": {"primary": "192.168.125.9", "secondary": "192.168.125.19"}
    },
    "nuc12wshi702": {
        "ip_address": {"primary": "192.168.125.10", "secondary": "192.168.125.20"}
    },
    "xps9510": {"ip_address": {"primary": "192.168.125.15"}},
}


@pytest.fixture
def config(tmp_path):
    key, known = tmp_path / "key", tmp_path / "known_hosts"
    key.write_text("fixture placeholder")
    known.write_text("fixture placeholder")
    grant = {
        "allowed_scopes": ["personal"],
        "ssh": {"identity_file": str(key), "known_hosts": str(known)},
    }
    return {
        "memory": {
            "sync": {
                "node_id": "macbook",
                "username": "ataylor",
                "db_path": str(tmp_path / "sessions.db"),
                "hosts": json.loads(json.dumps(HOSTS)),
                "peers": {
                    name: json.loads(json.dumps(grant))
                    for name in HOSTS
                    if name != "macbook"
                },
            }
        }
    }


@pytest.fixture
def probes(monkeypatch):
    """Record reachability probes; every address answers unless listed as down."""
    seen: list[tuple[str, int]] = []
    down: set[str] = set()

    def reachable(host, port):
        seen.append((host, port))
        return host not in down

    monkeypatch.setattr(ssh, "_reachable", reachable)
    return seen, down


def target(argv):
    """(user, host) from an ssh argv."""
    return argv[argv.index("-l") + 1], argv[-2]


@pytest.mark.parametrize(
    ("peer", "address"),
    [
        ("macmini", "192.168.125.12"),
        ("nuc12wshi701", "192.168.125.9"),
        ("nuc12wshi702", "192.168.125.10"),
        ("xps9510", "192.168.125.15"),
    ],
)
def test_every_inventory_host_resolves_to_its_primary_address(
    config, probes, peer, address
):
    argv = ssh.command(config, peer)
    assert target(argv) == ("ataylor", address)
    assert argv[-1] == MARKER and argv[-3] == "--"
    assert "StrictHostKeyChecking=yes" in argv and "IdentityAgent=none" in argv


def test_secondary_is_used_when_primary_is_unreachable(config, probes, capsys):
    seen, down = probes
    down.add("192.168.125.12")
    argv = ssh.command(config, "macmini")
    assert target(argv)[1] == "192.168.125.22"
    assert seen == [("192.168.125.12", 22), ("192.168.125.22", 22)]
    assert "192.168.125.22" in capsys.readouterr().err


def test_inventory_hosts_pin_the_host_key_under_the_peer_name(config, probes):
    """One known_hosts entry keyed by the peer name covers both addresses."""
    _, down = probes
    primary = ssh.command(config, "macmini")
    down.add("192.168.125.12")
    secondary = ssh.command(config, "macmini")
    for argv in (primary, secondary, ssh.command(config, "xps9510")):
        assert argv[argv.index("--") - 1].startswith("HostKeyAlias=")
    assert "HostKeyAlias=macmini" in primary and "HostKeyAlias=macmini" in secondary
    assert "HostKeyAlias=xps9510" in ssh.command(config, "xps9510")


@pytest.mark.skipif(not os.access("/usr/bin/ssh", os.X_OK), reason="needs OpenSSH")
def test_openssh_looks_up_the_secondary_address_under_the_peer_name(config, probes):
    """`ssh -G` resolves the real argv: the key lookup is keyed by peer name."""
    _, down = probes
    down.add("192.168.125.12")
    argv = ssh.command(config, "macmini")
    resolved = subprocess.run(
        [argv[0], "-G", *argv[1:-1]],  # -G prints the config and never connects.
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "hostname 192.168.125.22" in resolved
    assert "hostkeyalias macmini" in resolved
    assert "stricthostkeychecking true" in resolved


def test_explicit_ssh_host_keeps_its_existing_known_hosts_lookup(config, probes):
    config["memory"]["sync"]["peers"]["macmini"]["ssh"]["host"] = "10.0.0.5"
    argv = ssh.command(config, "macmini")
    assert not any(a.startswith("HostKeyAlias=") for a in argv)


def test_primary_reachable_is_never_followed_by_a_secondary_probe(config, probes):
    seen, _ = probes
    ssh.command(config, "macmini")
    assert seen == [("192.168.125.12", 22)]


def test_probe_uses_the_configured_ssh_port(config, probes):
    seen, _ = probes
    config["memory"]["sync"]["peers"]["macmini"]["ssh"]["port"] = 2222
    argv = ssh.command(config, "macmini")
    assert seen == [("192.168.125.12", 2222)]
    assert argv[argv.index("-p") + 1] == "2222"


def test_all_addresses_unreachable_is_refused(config, probes):
    _, down = probes
    down.update({"192.168.125.12", "192.168.125.22"})
    with pytest.raises(ReplicaError, match="unreachable"):
        ssh.command(config, "macmini")


def test_single_address_is_handed_to_ssh_without_a_probe(config, probes):
    seen, _ = probes
    assert target(ssh.command(config, "xps9510"))[1] == "192.168.125.15"
    assert seen == []


def test_explicit_ssh_host_wins_over_the_inventory(config, probes):
    seen, _ = probes
    config["memory"]["sync"]["peers"]["macmini"]["ssh"]["host"] = "10.0.0.5"
    assert target(ssh.command(config, "macmini"))[1] == "10.0.0.5"
    assert seen == []


def test_username_precedence_top_level_then_host_then_ssh_then_cli(config, probes):
    sync_cfg = config["memory"]["sync"]
    assert target(ssh.command(config, "macmini"))[0] == "ataylor"
    sync_cfg["hosts"]["macmini"]["username"] = "hostuser"
    assert target(ssh.command(config, "macmini"))[0] == "hostuser"
    sync_cfg["peers"]["macmini"]["ssh"]["user"] = "sshuser"
    assert target(ssh.command(config, "macmini"))[0] == "sshuser"
    assert target(ssh.command(config, "macmini", user="cliuser"))[0] == "cliuser"


def test_missing_username_everywhere_is_refused(config, probes):
    del config["memory"]["sync"]["username"]
    with pytest.raises(ReplicaError, match="user"):
        ssh.command(config, "macmini")


def test_host_without_inventory_or_ssh_host_is_refused(config, probes):
    del config["memory"]["sync"]["hosts"]["macmini"]
    with pytest.raises(ReplicaError, match="ip_address"):
        ssh.command(config, "macmini")


def test_grant_still_requires_dedicated_key_and_known_hosts(config, probes):
    del config["memory"]["sync"]["peers"]["macmini"]["ssh"]["known_hosts"]
    with pytest.raises(ReplicaError, match="identity_file and known_hosts"):
        ssh.command(config, "macmini")


def test_resolved_address_is_validated_like_a_configured_host(config, probes):
    config["memory"]["sync"]["hosts"]["xps9510"]["ip_address"]["primary"] = (
        "-oProxyCommand=unexpected"
    )
    with pytest.raises(ReplicaError, match="host"):
        ssh.command(config, "xps9510")


def test_cli_user_is_validated(config, probes):
    with pytest.raises(ReplicaError, match="user"):
        ssh.command(config, "macmini", user="-oProxyCommand=x")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(hosts=["macmini"]),
        lambda s: s["hosts"].update(macmini={"ip_address": "192.168.125.12"}),
        lambda s: s["hosts"].update(macmini={"ip_address": {"secondary": "10.0.0.1"}}),
        lambda s: s["hosts"].update(macmini={"ip_address": {"primary": 7}}),
        lambda s: s["hosts"]["macmini"].update(base_dir="~/x.db"),
        lambda s: s["hosts"]["macmini"]["ip_address"].update(tertiary="10.0.0.1"),
        lambda s: s.update(username=5),
        lambda s: s.update(db_path=["x"]),
        lambda s: s["hosts"].update({"bad name": {"ip_address": {"primary": "x"}}}),
    ],
)
def test_malformed_inventory_is_refused(config, probes, mutate):
    mutate(config["memory"]["sync"])
    with pytest.raises(ReplicaError):
        ssh.command(config, "macmini")


# -- own db_path -----------------------------------------------------------


def test_own_db_path_top_level_matching_the_live_db_is_accepted(config, tmp_path):
    inventory.check_own_db(config, tmp_path / "sessions.db")


def test_own_db_path_disagreeing_with_the_live_db_is_refused(config, tmp_path):
    with pytest.raises(ReplicaError, match="db_path"):
        inventory.check_own_db(config, tmp_path / "other.db")


def test_own_host_entry_db_path_overrides_the_top_level(config, tmp_path):
    config["memory"]["sync"]["hosts"]["macbook"]["db_path"] = str(tmp_path / "own.db")
    inventory.check_own_db(config, tmp_path / "own.db")
    with pytest.raises(ReplicaError, match="db_path"):
        inventory.check_own_db(config, tmp_path / "sessions.db")


def test_a_peers_db_path_never_applies_to_this_machine(config, tmp_path):
    config["memory"]["sync"]["hosts"]["macmini"]["db_path"] = str(tmp_path / "x.db")
    inventory.check_own_db(config, tmp_path / "sessions.db")


def test_db_path_is_tilde_expanded(config, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config["memory"]["sync"]["db_path"] = "~/sessions.db"
    inventory.check_own_db(config, tmp_path / "sessions.db")


def test_no_db_path_anywhere_is_no_constraint(config, tmp_path):
    del config["memory"]["sync"]["db_path"]
    inventory.check_own_db(config, tmp_path / "anything.db")


# -- handshake hint --------------------------------------------------------


@pytest.fixture
def hung_up(monkeypatch):
    """ssh.connect builds its real argv, then a local process that exits at once
    stands in for a remote that ends the connection; no network is used."""
    import sys

    from agent_session_tools.replication import wire

    argvs = []

    def connection(argv):
        argvs.append(argv)
        return wire.ProcessConnection([sys.executable, "-I", "-c", "pass"])

    monkeypatch.setattr(ssh, "ProcessConnection", connection)
    return argvs


def test_remote_hang_up_before_the_handshake_names_the_host_and_checks(
    config, probes, hung_up
):
    peer = ssh.connect(config, "macmini")
    try:
        with pytest.raises(ReplicaError) as raised:
            peer.call("hello", {})
    finally:
        peer.close()
    message = str(raised.value)
    assert hung_up and target(hung_up[0]) == ("ataylor", "192.168.125.12")
    assert "macmini (ataylor@192.168.125.12)" in message
    assert "before completing the handshake" in message
    assert "structured replication protocol" in message
    assert "authorized_keys" in message
    assert "session-sync serve --peer macbook" in message
    assert "memory.sync.peers.macbook" in message
    assert "db_path" in message


def test_handshake_hint_uses_the_resolved_user_and_secondary_address(
    config, probes, hung_up
):
    probes[1].add("192.168.125.12")
    peer = ssh.connect(config, "macmini", user="other")
    try:
        with pytest.raises(ReplicaError, match=r"macmini \(other@192\.168\.125\.22\)"):
            peer.call("hello", {})
    finally:
        peer.close()


# -- CLI -------------------------------------------------------------------


@pytest.fixture
def cli(config, tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(path))
    monkeypatch.setattr(sync, "_config", None)
    calls = []

    def run(peer, *, direction, db=None, user=None):
        calls.append({"peer": peer, "direction": direction, "db": db, "user": user})
        return {"cleanup_pending": []}

    monkeypatch.setattr(coordinator, "run", run)
    monkeypatch.setattr(sync.legacy_guard, "check_path", _no_legacy)
    monkeypatch.setattr(sync, "_resolve_remote", _no_legacy)
    return calls


def _no_legacy(*args, **kwargs):
    pytest.fail("an inventory host reached the legacy SQL path")


@pytest.mark.parametrize("peer", ["macmini", "nuc12wshi701", "nuc12wshi702", "xps9510"])
def test_push_hostname_runs_the_structured_protocol(cli, peer):
    result = CliRunner().invoke(sync.app, ["push", peer])
    assert result.exit_code == 0, result.output
    assert cli == [{"peer": peer, "direction": "push", "db": None, "user": None}]


def test_push_user_option_reaches_the_transport(cli):
    result = CliRunner().invoke(sync.app, ["push", "macmini", "--user", "other"])
    assert result.exit_code == 0, result.output
    assert cli[0]["user"] == "other"


@pytest.mark.parametrize("direction", ["pull", "sync"])
def test_pull_and_sync_user_option_reaches_the_transport(cli, direction):
    result = CliRunner().invoke(sync.app, [direction, "macmini", "--user", "other"])
    assert result.exit_code == 0, result.output
    assert cli == [
        {"peer": "macmini", "direction": direction, "db": None, "user": "other"}
    ]


@pytest.mark.parametrize("direction", ["pull", "sync"])
def test_pull_and_sync_short_user_option_matches_push(cli, direction):
    result = CliRunner().invoke(sync.app, [direction, "macmini", "-u", "other"])
    assert result.exit_code == 0, result.output
    assert cli[0]["user"] == "other"


@pytest.mark.parametrize("direction", ["pull", "sync"])
def test_pull_and_sync_without_user_keep_the_inventory_user(cli, direction):
    result = CliRunner().invoke(sync.app, [direction, "macmini"])
    assert result.exit_code == 0, result.output
    assert cli[0]["user"] is None


def test_push_db_option_stays_local(cli, tmp_path):
    result = CliRunner().invoke(
        sync.app, ["push", "macmini", "--db", str(tmp_path / "local.db")]
    )
    assert result.exit_code == 0, result.output
    assert cli[0]["db"] == tmp_path / "local.db" and cli[0]["user"] is None


def test_inventory_host_without_a_grant_names_the_missing_grant(cli, config, tmp_path):
    del config["memory"]["sync"]["peers"]["xps9510"]
    (tmp_path / "config.json").write_text(json.dumps(config))
    result = CliRunner().invoke(sync.app, ["push", "xps9510"])
    assert result.exit_code != 0 and not cli
    assert isinstance(result.exception, ReplicaError)
    assert "memory.sync.peers.xps9510" in str(result.exception)


def test_remote_path_form_is_still_refused_with_an_inventory(cli):
    result = CliRunner().invoke(
        sync.app, ["push", "ataylor@192.168.125.12:/Users/ataylor/sessions.db"]
    )
    assert result.exit_code != 0 and not cli
    assert isinstance(result.exception, ReplicaError)
    assert "remote paths are not accepted" in str(result.exception)


def test_user_option_without_memory_sync_is_refused(monkeypatch):
    monkeypatch.setattr(sync, "_resolve_remote", _no_legacy)
    result = CliRunner().invoke(
        sync.app, ["push", "fixture@192.0.2.1:/x.db", "--user", "other"]
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ReplicaError)
    assert "--user" in str(result.exception)


@pytest.mark.parametrize("direction", ["pull", "sync"])
def test_pull_and_sync_user_option_without_memory_sync_is_refused(
    monkeypatch, direction
):
    monkeypatch.setattr(sync, "_resolve_remote", _no_legacy)
    result = CliRunner().invoke(
        sync.app, [direction, "fixture@192.0.2.1:/x.db", "--user", "other"]
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ReplicaError)
    assert "--user" in str(result.exception)


def test_endpoints_lists_inventory_addresses_and_user(cli, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    result = CliRunner().invoke(sync.app, ["endpoints"])
    assert result.exit_code == 0, result.output
    assert "192.168.125.12" in result.output and "192.168.125.22" in result.output
    assert "ataylor" in result.output


def test_refused_sessions_are_reported_after_the_result(cli, monkeypatch):
    def run(peer, *, direction, db=None, user=None):
        return {
            "cleanup_pending": [],
            "transfers": [
                {
                    "direction": "pull",
                    "scope": "personal",
                    "refused_sessions": 2,
                    "refused": [
                        {
                            "id": "fork-a",
                            "table": "sessions",
                            "reason": "Divergent sessions identity",
                        },
                        {
                            "id": "fork-b",
                            "table": "sessions",
                            "reason": "Divergent messages identity",
                        },
                    ],
                },
                {"direction": "push", "scope": "personal", "refused_sessions": 1},
            ],
        }

    monkeypatch.setattr(coordinator, "run", run)
    result = CliRunner().invoke(sync.app, ["sync", "macmini"])
    assert result.exit_code == 0, result.output
    assert "3 session(s) left untouched on both sides" in result.output
    assert "fork-a (Divergent sessions identity)" in result.output
    assert "pull personal: 2 refused" in result.output
    assert "push personal: 1 refused" in result.output
