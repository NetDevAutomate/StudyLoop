"""``studyloop install sweep``: one repo-owned scheduled export per machine (EXPFOLLOW F-3).

Every test injects a ``runner`` that records the scheduler commands and answers
with canned exit codes, so ``launchctl`` and ``systemctl`` are never run, and
``_HOME`` is a tmp dir so nothing under the developer's ``~/Library`` or
``~/.config/systemd`` is read or written.
"""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import studyloop.installers as installers
from studyloop.doctor.harness import _sweep_result
from studyloop.installers import InstallError, SweepReport, install_export_sweep


class FakeScheduler:
    """Records every command; ``rc`` maps a command prefix to its exit status (default 0)."""

    def __init__(self, rc: dict[str, int] | None = None) -> None:
        self.rc = rc or {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        joined = " ".join(cmd)
        for prefix, status in self.rc.items():
            if joined.startswith(prefix):
                return subprocess.CompletedProcess(cmd, status, "", f"fake: {prefix} -> {status}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("UV_TOOL_BIN_DIR", raising=False)
    with (
        patch.object(installers, "_HOME", tmp_path),
        patch.object(installers, "_uv_tool_bin_dir_from_uv", lambda: Path.home() / ".local/bin"),
    ):
        yield tmp_path


PLIST = "Library/LaunchAgents/com.studyloop.export-sweep.plist"
UID = 501


def _mac(home: Path, runner: FakeScheduler, **kw) -> SweepReport:
    return install_export_sweep(runner=runner, platform="darwin", uid=UID, **kw)


def _linux(home: Path, runner: FakeScheduler, **kw) -> SweepReport:
    return install_export_sweep(runner=runner, platform="linux", **kw)


# ---------------------------------------------------------------------------
# macOS / launchd
# ---------------------------------------------------------------------------


class TestLaunchd:
    def test_fresh_install_writes_the_agent_and_bootstraps_it(self, home: Path):
        runner = FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3})

        report = _mac(home, runner)

        plist = home / PLIST
        assert report == SweepReport("launchd", (plist,), 1, True, (), ())
        data = plistlib.loads(plist.read_bytes())
        assert data["Label"] == "com.studyloop.export-sweep"
        assert data["ProgramArguments"] == [
            str(home / ".local/bin/session-export"),
            "--lock-timeout",
            "600",
        ]
        assert data["StartInterval"] == 7200
        assert data["RunAtLoad"] is False, "hooks export at session end; a login burst collides"
        assert data["EnvironmentVariables"]["PATH"].split(":")[0] == str(home / ".local/bin")
        assert "/opt/homebrew/bin" in data["EnvironmentVariables"]["PATH"]
        logs = home / ".local/share/studyloop/logs"
        assert data["StandardOutPath"] == str(logs / "export-sweep.log")
        assert data["StandardErrorPath"] == str(logs / "export-sweep.err")
        assert logs.is_dir(), "launchd opens the log files but does not create the directory"
        assert runner.ran("launchctl", "bootstrap") == [
            ["launchctl", "bootstrap", f"gui/{UID}", str(plist)]
        ]
        assert not runner.ran("launchctl", "load")

    def test_a_current_loaded_agent_costs_nothing(self, home: Path):
        _mac(home, FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3}))
        runner = FakeScheduler(rc={"launchctl bootout": 3})  # `print` answers 0: loaded

        report = _mac(home, runner)

        assert report.changed == 0 and report.activated is True
        assert not runner.ran("launchctl", "bootstrap") and not runner.ran("launchctl", "load")
        assert not runner.ran("launchctl", "bootout", f"gui/{UID}/com.studyloop.export-sweep")

    def test_a_changed_definition_is_booted_out_before_bootstrap(self, home: Path):
        plist = home / PLIST
        plist.parent.mkdir(parents=True)
        plist.write_bytes(b"<plist/>")  # an older release's definition, loaded
        runner = FakeScheduler(rc={"launchctl bootout gui/501/com.sessionweaver": 3})

        report = _mac(home, runner)

        assert report.changed == 1
        own = f"gui/{UID}/com.studyloop.export-sweep"
        order = [c[1] for c in runner.calls if c[2] in (own, f"gui/{UID}") or c[1] == "print"]
        assert order == ["print", "bootout", "bootstrap"], runner.calls
        assert plist.read_bytes() == installers.sweep_launchd_plist()

    def test_bootstrap_failure_falls_back_to_load(self, home: Path):
        runner = FakeScheduler(
            rc={"launchctl print": 113, "launchctl bootout": 3, "launchctl bootstrap": 5}
        )

        report = _mac(home, runner)

        assert report.activated is True
        assert runner.ran("launchctl", "load") == [["launchctl", "load", str(home / PLIST)]]
        assert any("bootstrap failed" in note for note in report.notes)
        assert any("launchctl load" in note for note in report.notes)

    def test_both_loaders_failing_is_an_install_error_with_the_plist_kept(self, home: Path):
        runner = FakeScheduler(
            rc={
                "launchctl print": 113,
                "launchctl bootout": 3,
                "launchctl bootstrap": 5,
                "launchctl load": 1,
            }
        )
        with pytest.raises(InstallError, match="neither"):
            _mac(home, runner)
        assert (home / PLIST).exists()

    def test_the_hand_made_sweep_is_retired_first_and_reported(self, home: Path):
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "com.sessionweaver.export-sweep.plist").write_bytes(b"<plist/>")
        (agents / "com.example.other.plist").write_bytes(b"<plist/>")
        runner = FakeScheduler(rc={"launchctl print": 113})

        report = _mac(home, runner)

        assert report.legacy_removed == ("com.sessionweaver.export-sweep",)
        for label in report.legacy_removed:
            assert not (agents / f"{label}.plist").exists()
            assert runner.ran("launchctl", "bootout", f"gui/{UID}/{label}")
        assert (agents / "com.example.other.plist").exists(), "not ours"
        # The legacy job goes before our bootstrap, so two sweeps never run at once.
        bootouts = [i for i, c in enumerate(runner.calls) if c[1] == "bootout"]
        [bootstrap] = [i for i, c in enumerate(runner.calls) if c[1] == "bootstrap"]
        assert max(bootouts) < bootstrap

    def test_a_legacy_plist_whose_job_is_not_loaded_is_removed_without_a_note(self, home: Path):
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "com.sessionweaver.export-sweep.plist").write_bytes(b"<plist/>")
        runner = FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3})

        report = _mac(home, runner)

        assert report.legacy_removed == ("com.sessionweaver.export-sweep",)
        assert report.notes == ()

    def test_a_legacy_job_loaded_without_its_plist_is_unloaded_and_noted(self, home: Path):
        runner = FakeScheduler(rc={"launchctl print": 113})  # every bootout answers 0

        report = _mac(home, runner)

        assert report.legacy_removed == ("com.sessionweaver.export-sweep",)
        assert any("without a plist" in note for note in report.notes)

    def test_uninstall_boots_out_and_removes_then_is_a_no_op(self, home: Path):
        _mac(home, FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3}))
        runner = FakeScheduler()

        report = _mac(home, runner, uninstall=True)

        plist = home / PLIST
        assert report == SweepReport("launchd", (plist,), 1, None, (), ())
        assert runner.calls == [["launchctl", "bootout", f"gui/{UID}/com.studyloop.export-sweep"]]
        assert not plist.exists()
        assert _mac(home, FakeScheduler(rc={"launchctl bootout": 3}), uninstall=True).changed == 0

    def test_uninstall_falls_back_to_unload_when_bootout_refuses(self, home: Path):
        _mac(home, FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3}))
        runner = FakeScheduler(rc={"launchctl bootout": 3})

        _mac(home, runner, uninstall=True)

        assert runner.ran("launchctl", "unload") == [["launchctl", "unload", str(home / PLIST)]]

    def test_the_pin_follows_a_non_default_uv_tool_bin_dir(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("UV_TOOL_BIN_DIR", str(home / "tools-bin"))
        _mac(home, FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3}))
        data = plistlib.loads((home / PLIST).read_bytes())
        assert data["ProgramArguments"][0] == str(home / "tools-bin/session-export")
        assert data["EnvironmentVariables"]["PATH"].startswith(str(home / "tools-bin") + ":")


# ---------------------------------------------------------------------------
# Linux / systemd user timer
# ---------------------------------------------------------------------------


class TestSystemd:
    def test_fresh_install_writes_service_and_timer_and_enables_now(self, home: Path):
        runner = FakeScheduler(
            rc={"systemctl --user is-enabled": 1, "systemctl --user is-active": 3}
        )

        report = _linux(home, runner)

        unit_dir = home / ".config/systemd/user"
        service = unit_dir / "studyloop-export-sweep.service"
        timer = unit_dir / "studyloop-export-sweep.timer"
        assert report == SweepReport("systemd", (service, timer), 2, True, (), ())
        text = service.read_text()
        assert "Type=oneshot" in text
        assert f"ExecStart={home / '.local/bin/session-export'} --lock-timeout 600\n" in text
        assert f"Environment=PATH={home / '.local/bin'}:/usr/local/bin:/usr/bin:/bin\n" in text
        logs = home / ".local/share/studyloop/logs"
        assert f"StandardOutput=append:{logs / 'export-sweep.log'}\n" in text
        assert f"StandardError=append:{logs / 'export-sweep.err'}\n" in text
        assert logs.is_dir()
        timer_text = timer.read_text()
        for line in (
            "OnBootSec=15min",
            "OnUnitActiveSec=2h",
            "Persistent=true",
            "WantedBy=timers.target",
        ):
            assert f"{line}\n" in timer_text
        assert [c[2:] for c in runner.calls] == [
            ["daemon-reload"],
            ["is-enabled", "studyloop-export-sweep.timer"],
            ["is-active", "studyloop-export-sweep.timer"],
            ["enable", "--now", "studyloop-export-sweep.timer"],
        ]

    def test_a_current_enabled_timer_costs_no_reload(self, home: Path):
        _linux(home, FakeScheduler(rc={"systemctl --user is-enabled": 1}))
        runner = FakeScheduler()

        report = _linux(home, runner)

        assert report.changed == 0 and report.activated is True
        assert [c[2] for c in runner.calls] == ["is-enabled", "is-active"]

    def test_an_inactive_timer_is_enabled_again_without_a_rewrite(self, home: Path):
        _linux(home, FakeScheduler(rc={"systemctl --user is-enabled": 1}))
        runner = FakeScheduler(rc={"systemctl --user is-active": 3})

        report = _linux(home, runner)

        assert report.changed == 0
        assert runner.ran("systemctl", "--user", "enable", "--now")

    def test_enable_failure_is_an_install_error(self, home: Path):
        runner = FakeScheduler(rc={"systemctl --user is-enabled": 1, "systemctl --user enable": 1})
        with pytest.raises(InstallError, match="enable --now"):
            _linux(home, runner)

    def test_uninstall_disables_removes_and_reloads(self, home: Path):
        _linux(home, FakeScheduler(rc={"systemctl --user is-enabled": 1}))
        runner = FakeScheduler()

        report = _linux(home, runner, uninstall=True)

        assert report.changed == 2 and report.activated is None
        assert [c[2:] for c in runner.calls] == [
            ["disable", "--now", "studyloop-export-sweep.timer"],
            ["daemon-reload"],
        ]
        assert not any(p.exists() for p in report.files)
        again = _linux(home, FakeScheduler(), uninstall=True)
        assert again.changed == 0


def test_an_unsupported_platform_is_refused(home: Path):
    with pytest.raises(InstallError, match="No scheduler"):
        install_export_sweep(runner=FakeScheduler(), platform="win32")


def test_the_definition_is_regenerable_from_the_module(home: Path):
    """The plist and units are functions of the module's constants, so a reader
    can diff what a machine has against what the release would write."""
    assert plistlib.loads(installers.sweep_launchd_plist())["StartInterval"] == 7200
    units = installers.sweep_systemd_units()
    assert {p.name for p in units} == {
        "studyloop-export-sweep.service",
        "studyloop-export-sweep.timer",
    }


# ---------------------------------------------------------------------------
# doctor row
# ---------------------------------------------------------------------------


class TestDoctorRow:
    def test_absent_is_info_with_the_install_command(self, home: Path):
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: "launchd"):
            row = _sweep_result()
        assert row is not None
        assert row.status == "info" and row.fix_auto is False
        assert row.fix_command == "studyloop install sweep"

    def test_current_is_pass(self, home: Path):
        _mac(home, FakeScheduler(rc={"launchctl print": 113, "launchctl bootout": 3}))
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: "launchd"):
            row = _sweep_result()
        assert row is not None and row.status == "pass"
        assert "com.studyloop.export-sweep" in row.message

    def test_a_hand_made_sweep_is_a_warning_the_fix_does_not_apply_itself(self, home: Path):
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "com.sessionweaver.export-sweep.plist").write_bytes(b"<plist/>")
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: "launchd"):
            row = _sweep_result()
        assert row is not None
        assert row.status == "warn" and row.fix_auto is False
        assert "com.sessionweaver.export-sweep" in row.message
        assert row.fix_command == "studyloop install sweep"

    def test_a_stale_definition_is_a_warning(self, home: Path):
        plist = home / PLIST
        plist.parent.mkdir(parents=True)
        plist.write_bytes(b"<plist/>")
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: "launchd"):
            row = _sweep_result()
        assert row is not None and row.status == "warn" and "differs" in row.message

    def test_systemd_current_is_pass(self, home: Path):
        _linux(home, FakeScheduler(rc={"systemctl --user is-enabled": 1}))
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: "systemd"):
            row = _sweep_result()
        assert row is not None and row.status == "pass"

    def test_no_row_without_a_scheduler(self, home: Path):
        with patch.object(installers, "_sweep_scheduler", lambda platform=None: None):
            assert _sweep_result() is None

    def test_check_harness_export_carries_the_row(self, home: Path):
        from studyloop.doctor.harness import check_harness_export

        with (
            patch.object(installers, "detect_available_agent_tools", return_value=[]),
            patch("studyloop.doctor.harness.shutil.which", return_value="/usr/bin/tool"),
            patch.object(installers, "_sweep_scheduler", lambda platform=None: "launchd"),
        ):
            names = {r.name: r for r in check_harness_export()}
        assert names["export_sweep"].status == "info"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_install_prints_the_report(self, home: Path, monkeypatch):
        from studyloop.cli import _install

        # A fixed width, narrower than the path below and wide enough for the
        # prose, so the result does not depend on the terminal running the
        # suite. The shared console read COLUMNS when it was built, so the
        # width is set on the console itself.
        monkeypatch.setattr(_install.console, "_width", 80)

        report = SweepReport(
            "launchd",
            (home / PLIST,),
            1,
            True,
            ("com.sessionweaver.export-sweep",),
            ("note",),
        )
        with patch.object(_install, "install_export_sweep", return_value=report) as fake:
            result = CliRunner().invoke(_install.install_group, ["sweep"])
        assert result.exit_code == 0, result.output
        fake.assert_called_once_with(uninstall=False)
        assert "Installed: launchd export sweep (loaded)" in result.output
        # The whole path on one line, however narrow the terminal: a path
        # wrapped mid-word is not one the learner can copy.
        assert f"  {home / PLIST}\n" in result.output
        assert "retired legacy sweep: com.sessionweaver.export-sweep" in result.output
        assert "note" in result.output

    def test_uninstall_passes_through(self, home: Path):
        from studyloop.cli import _install

        report = SweepReport("systemd", (), 2, None, (), ())
        with patch.object(_install, "install_export_sweep", return_value=report) as fake:
            result = CliRunner().invoke(_install.install_group, ["sweep", "--uninstall"])
        assert result.exit_code == 0, result.output
        fake.assert_called_once_with(uninstall=True)
        assert "Removed systemd export sweep" in result.output

    def test_an_install_error_is_a_click_error(self, home: Path):
        from studyloop.cli import _install

        with patch.object(_install, "install_export_sweep", side_effect=InstallError("no way")):
            result = CliRunner().invoke(_install.install_group, ["sweep"])
        assert result.exit_code != 0 and "no way" in result.output
