"""The hub client's transport rule and the shipped hub deployment (no server needed)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from typer.testing import CliRunner

from agent_session_tools.hub.sync import _connect_pg
from agent_session_tools.hub.transport import HubTransportRefused, check_hub_transport
from agent_session_tools.sync import app as sync_app

REMOTE_HOST = "hub.example.invalid"
REMOTE_URL = f"postgresql://hubuser@{REMOTE_HOST}:5436/studyloop"
COMPOSE_FILE = Path(__file__).resolve().parents[3] / "docker/hub/docker-compose.yml"


@pytest.fixture(autouse=True)
def _no_libpq_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGSSLMODE", "STUDYLOOP_HUB_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def connect_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_connect(conninfo: str, **_kwargs: Any) -> object:
        calls.append(conninfo)
        return object()

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    return calls


@pytest.fixture
def connect_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_connect(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("psycopg.connect was reached for a refused hub URL")

    monkeypatch.setattr(psycopg, "connect", fail_connect)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://hubuser@127.0.0.1:5436/studyloop",
        "postgresql://hubuser@[::1]:5436/studyloop",
        "postgresql://hubuser@localhost:5436/studyloop",
        "postgresql://hubuser@%2Fvar%2Frun%2Fpostgresql/studyloop",
        "postgresql:///studyloop",
        "postgresql://hubuser@127.0.0.1:5436/studyloop?sslmode=disable",
    ],
)
def test_loopback_hosts_reach_connect(url: str, connect_calls: list[str]):
    _connect_pg(url)
    assert connect_calls == [url]


@pytest.mark.parametrize("sslmode", ["require", "verify-ca", "verify-full"])
def test_remote_host_requiring_tls_reaches_connect(
    sslmode: str, connect_calls: list[str]
):
    url = f"{REMOTE_URL}?sslmode={sslmode}"
    _connect_pg(url)
    assert connect_calls == [url]


@pytest.mark.parametrize(
    "suffix", ["", "?sslmode=prefer", "?sslmode=allow", "?sslmode=disable"]
)
@pytest.mark.usefixtures("connect_forbidden")
def test_remote_host_without_required_tls_is_refused_before_connect(suffix: str):
    with pytest.raises(HubTransportRefused):
        _connect_pg(f"{REMOTE_URL}{suffix}")


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://hubuser@127.0.0.1,{REMOTE_HOST}/studyloop",
        f"postgresql://hubuser@localhost/studyloop?hostaddr={'192.0.2.10'}",
        f"host={REMOTE_HOST} dbname=studyloop",
    ],
)
@pytest.mark.usefixtures("connect_forbidden")
def test_any_remote_host_or_hostaddr_is_refused(url: str):
    with pytest.raises(HubTransportRefused):
        _connect_pg(url)


@pytest.mark.usefixtures("connect_forbidden")
def test_pgsslmode_environment_does_not_satisfy_the_rule(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("PGSSLMODE", "require")
    with pytest.raises(HubTransportRefused):
        _connect_pg(REMOTE_URL)


@pytest.mark.parametrize("variable", ["PGHOST", "PGHOSTADDR"])
@pytest.mark.parametrize(
    ("value", "refused"),
    [("127.0.0.1", False), ("192.0.2.10", True)],
)
def test_host_from_environment_is_judged_like_a_url_host(
    variable: str, value: str, refused: bool, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(variable, value)
    url = "postgresql:///studyloop"
    if refused:
        with pytest.raises(HubTransportRefused, match=re.escape(value)):
            check_hub_transport(url)
        check_hub_transport(f"{url}?sslmode=require")
    else:
        check_hub_transport(url)


def test_pghostaddr_overrides_a_loopback_host_in_the_url(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.10")
    with pytest.raises(HubTransportRefused):
        check_hub_transport("postgresql://hubuser@localhost/studyloop")


def test_service_counts_as_non_loopback(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(HubTransportRefused, match="service"):
        check_hub_transport("service=studyloop-hub")
    check_hub_transport("service=studyloop-hub sslmode=verify-full")

    monkeypatch.setenv("PGSERVICE", "studyloop-hub")
    with pytest.raises(HubTransportRefused, match="service"):
        check_hub_transport("postgresql://hubuser@127.0.0.1/studyloop")


def test_refusal_names_the_host_and_both_remedies_without_user_info():
    with pytest.raises(HubTransportRefused) as excinfo:
        check_hub_transport(REMOTE_URL)
    message = str(excinfo.value)
    assert REMOTE_HOST in message
    assert "ssh -N -L 127.0.0.1:" in message
    assert "sslmode=require" in message
    assert "hubuser" not in message
    assert REMOTE_URL not in message


def test_unparseable_url_is_refused_without_echoing_it():
    url = f"{REMOTE_URL}?not_a_libpq_option=1"
    with pytest.raises(HubTransportRefused) as excinfo:
        check_hub_transport(url)
    assert "hubuser" not in str(excinfo.value)


@pytest.mark.usefixtures("connect_forbidden")
def test_hub_cli_prints_the_refusal_and_exits_1():
    result = CliRunner().invoke(sync_app, ["hub", "status", "--hub-url", REMOTE_URL])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    output = " ".join(result.output.split())
    assert "sslmode=require" in output
    assert "hubuser" not in output


def test_compose_publishes_on_loopback_with_a_fail_fast_password():
    compose = yaml.safe_load(COMPOSE_FILE.read_text())
    assert compose["name"] == "studyloop-hub"
    services = compose["services"]
    assert list(services) == ["hub"]

    published = [
        str(port) for svc in services.values() for port in svc.get("ports", [])
    ]
    assert published, "the hub publishes one port for host-local clients"
    for port in published:
        assert port.startswith("127.0.0.1:"), port

    hub = services["hub"]
    assert "container_name" not in hub
    assert hub.get("network_mode") != "host"
    password = hub["environment"]["POSTGRES_PASSWORD"]
    assert re.fullmatch(r"\$\{STUDYLOOP_HUB_PASSWORD:\?[^}]+\}", password), password
    assert "name" not in (compose["volumes"]["studyloop_pg_hub_data"] or {})


@pytest.mark.parametrize(
    "addresses",
    [["192.0.2.10"], ["127.0.0.1", "192.0.2.10"], []],
    ids=["remote", "mixed", "unresolvable"],
)
@pytest.mark.usefixtures("connect_forbidden")
def test_localhost_counts_as_loopback_only_when_it_resolves_to_loopback(
    addresses: list[str], monkeypatch: pytest.MonkeyPatch
):
    """The name is what libpq resolves: a hosts file or resolver that points
    ``localhost`` at another machine must not get the loopback exemption."""
    import socket

    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        assert host == "localhost"
        if not addresses:
            raise socket.gaierror("no such host")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(HubTransportRefused):
        _connect_pg("postgresql://hubuser@localhost:5436/studyloop")
