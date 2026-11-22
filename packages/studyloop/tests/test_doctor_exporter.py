"""The export hooks and the doctor checks that watch them (Stage 5, 2026-09-12).

Born of one incident: the learner's database was migrated by an unpinned
checkout that a hook reached through PATH, the pinned exporter then refused it,
and the hooks' ``|| true`` hid a day of failed exports.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from studyloop import installers
from studyloop.doctor import exporter
from studyloop.doctor.harness import _claude_hook_result, _kiro_hook_result


class TestHookCommand:
    def test_the_command_is_pinned_logged_and_non_blocking(self) -> None:
        cmd = installers.export_hook_command("--kiro-only")
        assert cmd.startswith("$HOME/.local/bin/session-export --kiro-only"), "pinned path first"
        assert "session-export --kiro-only" in cmd, "the doctor's sentinel survives"
        assert cmd.count(installers.EXPORT_HOOK_LOG) == 2, "stdout/stderr and the failure line"
        assert "FAILED exit=$rc" in cmd and "rc=$?" in cmd, "the exporter's own exit status"
        assert "|| true" not in cmd and "/dev/null" not in cmd

    def test_the_pin_follows_a_non_default_uv_tool_bin_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Found by the first-ever run of scripts/smoke-uv-tool-install.sh in
        `just release-check` (2026-09-14): with UV_TOOL_BIN_DIR pointing away
        from ~/.local/bin, the hooks and doctor's exporter_schema still assumed
        `$HOME/.local/bin/session-export`, so doctor reported fail and every hook
        would have called a path that does not exist."""
        bin_dir = tmp_path / "tools-bin"
        monkeypatch.setenv("UV_TOOL_BIN_DIR", str(bin_dir))
        cmd = installers.export_hook_command("--kiro-only")
        assert cmd.startswith(f"{bin_dir}/session-export --kiro-only"), cmd
        assert exporter.pinned_exporter_path() == bin_dir / "session-export"

    def test_the_pin_keeps_the_portable_home_form_for_uv_default_bin_dir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """uv's default tool bin dir is ~/.local/bin; hooks then embed `$HOME/...`
        so an installed hook survives a home directory that moves."""
        monkeypatch.delenv("UV_TOOL_BIN_DIR", raising=False)
        monkeypatch.setattr(
            installers, "_uv_tool_bin_dir_from_uv", lambda: installers._HOME / ".local/bin"
        )
        assert installers.export_hook_command("--kiro-only").startswith(
            "$HOME/.local/bin/session-export --kiro-only"
        )

    def test_a_broken_exporter_leaves_a_dated_line_and_the_hook_exits_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        home = tmp_path / "home"
        (home / ".local/bin").mkdir(parents=True)
        (home / ".config/studyloop").mkdir(parents=True)
        fake = home / ".local/bin/session-export"
        fake.write_text(
            "#!/bin/sh\necho 'RuntimeError: Database schema v99 is newer' >&2\nexit 1\n"
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        done = subprocess.run(  # the hook line, exactly as a harness would run it
            ["/bin/sh", "-c", installers.export_hook_command("--kiro-only")],
            env={**os.environ, "HOME": str(home)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, "a failing exporter must not block the session from closing"
        log = (home / ".config/studyloop/export-hook.log").read_text()
        assert "newer" in log and "session-export --kiro-only FAILED exit=1" in log

    def test_the_kiro_template_ships_the_canonical_command(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        data = json.loads((repo_root / "agents/kiro/study-mentor.json").read_text())
        commands = [h["command"] for h in data["hooks"]["stop"] if "session-export" in h["command"]]
        assert len(commands) == 1
        assert installers.hook_command_is_canonical(commands[0], "--kiro-only")

    @pytest.mark.parametrize(
        ("flag", "harness_timeout", "lock_timeout"),
        [
            ("--claude-only", installers.CLAUDE_HOOK_TIMEOUT, 25),
            ("--kiro-only", installers.KIRO_HOOK_TIMEOUT, 8),
            ("--codex-only", installers.CODEX_HOOK_TIMEOUT, 15),
        ],
    )
    def test_each_hook_gives_up_on_the_lock_before_its_harness_kills_it(
        self, flag: str, harness_timeout: int, lock_timeout: int
    ) -> None:
        """An export queued behind another ``session-export`` waits on the lock
        file for its ``--lock-timeout``; set under the harness's hook timeout,
        the exporter exits 1 with its one-line reason and the hook logs the
        dated FAILED line. Left at the 120 s default the harness would kill
        the hook first and the log would show nothing (how 13 Codex runs were
        left half-written under the old 3 s timeout)."""
        cmd = installers.export_hook_command(flag)
        assert f" {flag} --lock-timeout {lock_timeout} >>" in cmd
        assert lock_timeout < harness_timeout
        assert installers.HOOK_LOCK_TIMEOUTS[flag] == lock_timeout
        # The FAILED line keeps its shape: the doctor's and the log reader's
        # `session-export <flag> FAILED exit=` key is unchanged.
        assert f"session-export {flag} FAILED exit=$rc" in cmd

    def test_a_flag_without_a_harness_timeout_gets_no_lock_timeout(self) -> None:
        assert "--lock-timeout" not in installers.export_hook_command("--grok-only")

    def test_the_three_kiro_agents_share_the_command(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        for name in ("studyloop", "study-mentor", "study-plan-architect"):
            data = json.loads((repo_root / f"agents/kiro/{name}.json").read_text())
            [command] = [h["command"] for h in data["hooks"]["stop"]]
            assert command == installers.export_hook_command("--kiro-only"), name
            # kiro-cli's default stop-hook timeout applies (the template sets none);
            # the exporter's lock wait sits under it.
            assert " --lock-timeout 8 " in command


class TestClaudeMerge:
    def _settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hooks: dict) -> Path:
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True)
        path = home / ".claude/settings.json"
        path.write_text(json.dumps({"hooks": hooks}))
        monkeypatch.setattr(installers, "_HOME", home)
        return path

    def test_a_legacy_silent_hook_is_rewritten_in_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        legacy = "/Users/someone/.local/bin/session-export --claude-only >/dev/null 2>&1 || true"
        path = self._settings(
            tmp_path,
            monkeypatch,
            {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": legacy}]}]},
        )
        assert installers.install_claude_stop_hook() == 1
        data = json.loads(path.read_text())
        commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        assert commands == [installers.export_hook_command("--claude-only")]
        assert installers.install_claude_stop_hook() == 0, "idempotent once canonical"

    def test_the_doctor_flags_a_legacy_hook_and_passes_the_canonical_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        legacy = "session-export --claude-only >/dev/null 2>&1 || true"
        self._settings(
            tmp_path,
            monkeypatch,
            {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": legacy}]}]},
        )
        result = _claude_hook_result()
        assert result.status == "warn" and result.fix_auto is True
        assert "unpinned" in result.message
        installers.install_claude_stop_hook()
        assert _claude_hook_result().status == "pass"

    def test_the_logged_command_without_lock_timeout_is_legacy_until_fixed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The hook the 2026-09-12 release installed: pinned and logged, but its
        exporter waits the 120 s default on the lock file and Claude kills the
        hook at 30 s with nothing logged. The doctor flags it and ``--fix``'s
        merge rewrites the command in place."""
        canonical = installers.export_hook_command("--claude-only")
        older = canonical.replace(" --lock-timeout 25", "")
        path = self._settings(
            tmp_path,
            monkeypatch,
            {
                "Stop": [
                    {
                        "matcher": "",
                        "hooks": [
                            {"type": "command", "command": older, "timeout": 30, "async": True}
                        ],
                    }
                ]
            },
        )
        result = _claude_hook_result()
        assert result.status == "warn" and result.fix_auto is True
        assert "--lock-timeout" in result.message
        assert installers.install_claude_stop_hook() == 1
        assert _claude_hook_result().status == "pass"
        [hook] = json.loads(path.read_text())["hooks"]["Stop"][0]["hooks"]
        assert hook["command"] == canonical and hook["timeout"] == 30

    def test_a_hook_timeout_below_the_lock_timeout_is_legacy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A 10 s hook timeout would kill the exporter before its 25 s lock wait ends."""
        canonical = installers.export_hook_command("--claude-only")
        self._settings(
            tmp_path,
            monkeypatch,
            {
                "Stop": [
                    {
                        "matcher": "",
                        "hooks": [{"type": "command", "command": canonical, "timeout": 10}],
                    }
                ]
            },
        )
        assert _claude_hook_result().status == "warn"
        assert installers.install_claude_stop_hook() == 1
        assert _claude_hook_result().status == "pass"


class TestCodexHookCheck:
    def _hooks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: dict) -> Path:
        home = tmp_path / "home"
        (home / ".codex").mkdir(parents=True)
        path = home / ".codex/hooks.json"
        path.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [entry]}]}}))
        monkeypatch.setattr(installers, "_HOME", home)
        return path

    def test_the_three_second_dev_null_hook_is_legacy_until_fixed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from studyloop.doctor.harness import _codex_hook_result

        path = self._hooks(
            tmp_path,
            monkeypatch,
            {
                "command": "session-export --codex-only >/dev/null 2>&1 || true",
                "timeout": 3,
                "type": "command",
            },
        )
        result = _codex_hook_result()
        assert result.status == "warn" and result.fix_auto is True
        assert "unpinned" in result.message and "timeout" in result.message
        assert installers.install_codex_session_end_hook() == 1
        assert _codex_hook_result().status == "pass"
        [hook] = json.loads(path.read_text())["hooks"]["SessionEnd"][0]["hooks"]
        assert hook["command"] == installers.export_hook_command("--codex-only")
        assert hook["timeout"] == installers.CODEX_HOOK_TIMEOUT == 20

    def test_the_canonical_command_under_a_stale_timeout_is_legacy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from studyloop.doctor.harness import _codex_hook_result

        self._hooks(
            tmp_path,
            monkeypatch,
            {
                "command": installers.export_hook_command("--codex-only"),
                "timeout": 3,
                "type": "command",
            },
        )
        assert _codex_hook_result().status == "warn"

    def test_a_missing_hook_is_still_the_missing_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from studyloop.doctor.harness import _codex_hook_result

        monkeypatch.setattr(installers, "_HOME", tmp_path / "home")
        result = _codex_hook_result()
        assert result.status == "warn" and "missing" in result.message


class TestKiroHookCheck:
    def test_legacy_kiro_hook_warns_and_canonical_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        (home / ".kiro/agents").mkdir(parents=True)
        monkeypatch.setattr(installers, "_HOME", home)
        agent = home / ".kiro/agents/study-mentor.json"
        agent.write_text(
            json.dumps(
                {
                    "hooks": {
                        "stop": [{"command": "session-export --kiro-only >/dev/null 2>&1 || true"}]
                    }
                }
            )
        )
        assert _kiro_hook_result().status == "warn"
        agent.write_text(
            json.dumps(
                {"hooks": {"stop": [{"command": installers.export_hook_command("--kiro-only")}]}}
            )
        )
        assert _kiro_hook_result().status == "pass"

    def test_the_migrated_kiro_agent_schema_is_read_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Kiro CLI that migrated the file writes hooks as a list of trigger/action objects."""
        home = tmp_path / "home"
        (home / ".kiro/agents").mkdir(parents=True)
        monkeypatch.setattr(installers, "_HOME", home)
        agent = home / ".kiro/agents/study-mentor.json"
        agent.write_text(
            json.dumps(
                {
                    "hooks": [
                        {
                            "name": "stop-0",
                            "trigger": "stop",
                            "action": {
                                "type": "command",
                                "command": "session-export --kiro-only >/dev/null 2>&1 || true",
                            },
                            "timeout": 10,
                        }
                    ]
                }
            )
        )
        assert _kiro_hook_result().status == "warn", "legacy command in the new schema"
        agent.write_text(
            json.dumps(
                {
                    "hooks": [
                        {
                            "trigger": "stop",
                            "action": {
                                "type": "command",
                                "command": installers.export_hook_command("--kiro-only"),
                            },
                        }
                    ]
                }
            )
        )
        assert _kiro_hook_result().status == "pass"


def _fake_exporter(path: Path, version: int | None) -> Path:
    """A console script whose shebang runs THIS interpreter with a stub agent_session_tools."""
    stub = path.parent / "stub"
    (stub / "agent_session_tools").mkdir(parents=True, exist_ok=True)
    (stub / "agent_session_tools/__init__.py").write_text("")
    body = f"CURRENT_VERSION = {version}\n" if version is not None else "raise ImportError('x')\n"
    (stub / "agent_session_tools/migrations.py").write_text(body)
    # The shebang interpreter is a tiny wrapper that puts the stub first on sys.path.
    wrapper = path.parent / "python-with-stub"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -c "import sys; sys.path.insert(0, {str(stub)!r}); '
        'exec(sys.argv[1])" "$2"\n'
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    path.write_text(f"#!{wrapper}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _db(path: Path, user_version: int, newest: str | None) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages(id TEXT, timestamp TEXT)")
    if newest:
        conn.execute("INSERT INTO messages VALUES ('m', ?)", (newest,))
    conn.execute(f"PRAGMA user_version = {user_version}")
    conn.commit()
    conn.close()
    return path


class TestExporterSchema:
    def test_reads_the_version_the_hooks_interpreter_would_run(self, tmp_path: Path) -> None:
        exp = _fake_exporter(tmp_path / "session-export", 48)
        assert exporter.exporter_schema_version(exp) == 48

    @pytest.mark.parametrize(
        ("supported", "current", "status", "needle"),
        [
            (48, 48, "pass", "agree on schema v48"),
            (47, 48, "fail", "newer than supported"),
            (49, 48, "warn", "will migrate"),
        ],
    )
    def test_compares_exporter_and_database(
        self, tmp_path: Path, supported: int, current: int, status: str, needle: str
    ) -> None:
        exp = _fake_exporter(tmp_path / "session-export", supported)
        db = _db(tmp_path / "sessions.db", current, "2026-09-12T10:00:00Z")
        result = exporter.check_exporter_schema(exp, db)
        assert result.status == status, result.message
        assert needle in result.message

    def test_a_missing_pinned_exporter_fails_loudly(self, tmp_path: Path) -> None:
        db = _db(tmp_path / "sessions.db", 48, None)
        result = exporter.check_exporter_schema(tmp_path / "absent", db)
        assert result.status == "fail" and "install tools" in result.fix_hint

    def test_a_missing_pinned_exporter_on_a_fresh_install_is_a_warning(
        self, tmp_path: Path
    ) -> None:
        """No session database means nothing is being captured yet, so nothing is
        being lost: the incident this check was born of (hooks silently failing
        against real history) cannot be happening. ``fail`` here broke the
        release ``install-smoke`` on every fresh machine since 2026-09-12; the
        honest verdict is the same ``warn`` + ``studyloop install tools`` the
        ``session-export: not found on PATH`` row gives."""
        result = exporter.check_exporter_schema(tmp_path / "absent", tmp_path / "no-such.db")
        assert result.status == "warn", result.message
        assert "install tools" in result.fix_hint and result.fix_auto is True
        assert "not installed" in result.message.lower()
        assert "every export hook fails" not in result.message

    def test_an_unreadable_version_is_a_warning_not_a_crash(self, tmp_path: Path) -> None:
        exp = _fake_exporter(tmp_path / "session-export", None)
        db = _db(tmp_path / "sessions.db", 48, None)
        assert exporter.check_exporter_schema(exp, db).status == "warn"


class TestExportFreshness:
    def test_fresh_passes_and_stale_warns(self, tmp_path: Path) -> None:
        now = datetime(2026, 9, 12, 16, 0, tzinfo=UTC)
        fresh = _db(tmp_path / "fresh.db", 48, (now - timedelta(hours=3)).isoformat())
        stale = _db(tmp_path / "stale.db", 48, (now - timedelta(hours=21)).isoformat())
        assert exporter.check_export_freshness(fresh, now=now).status == "pass"
        result = exporter.check_export_freshness(stale, now=now, max_age_hours=2)
        assert result.status == "warn" and "21 h old" in result.message
        assert installers.EXPORT_HOOK_LOG in result.message

    def test_zulu_timestamps_parse(self, tmp_path: Path) -> None:
        db = _db(tmp_path / "z.db", 48, "2026-09-11T19:13:45.296Z")
        assert exporter.newest_message_at(db) == datetime(
            2026, 9, 11, 19, 13, 45, 296000, tzinfo=UTC
        )

    def test_an_empty_database_warns(self, tmp_path: Path) -> None:
        db = _db(tmp_path / "empty.db", 48, None)
        assert exporter.check_export_freshness(db).status == "warn"


def _db_by_source(path: Path, newest: dict[str, datetime]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions(id TEXT, source TEXT)")
    conn.execute("CREATE TABLE messages(id TEXT, session_id TEXT, timestamp TEXT)")
    for n, (source, stamp) in enumerate(newest.items()):
        conn.execute("INSERT INTO sessions VALUES (?, ?)", (f"s{n}", source))
        conn.execute("INSERT INTO messages VALUES (?, ?, ?)", (f"m{n}", f"s{n}", stamp.isoformat()))
    conn.execute("PRAGMA user_version = 48")
    conn.commit()
    conn.close()
    return path


class TestFreshnessNamesTheStaleHarness:
    """The row said "newest exported message is 48 h old": the newest across ALL
    harnesses. That hid that Kiro, the harness in daily use, had exported nothing
    for 22 days, because kiro-cli moved its sessions to ~/.kiro/sessions/cli/,
    which the exporter does not read (reported 2026-09-27)."""

    NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)

    def test_a_stale_row_lists_every_harness_newest_first(self, tmp_path: Path) -> None:
        db = _db_by_source(
            tmp_path / "s.db",
            {
                "kiro_cli": self.NOW - timedelta(days=22),
                "codex": self.NOW - timedelta(hours=48),
                "pi": self.NOW - timedelta(days=11),
            },
        )
        result = exporter.check_export_freshness(
            db, now=self.NOW, kiro_sessions_dir=tmp_path / "absent"
        )
        assert result.status == "warn"
        assert "codex 2 d, pi 11 d, kiro_cli 22 d" in result.message

    def test_kiro_sessions_the_exporter_cannot_read_warn_even_when_another_is_fresh(
        self, tmp_path: Path
    ) -> None:
        db = _db_by_source(
            tmp_path / "s.db",
            {"codex": self.NOW - timedelta(hours=1), "kiro_cli": self.NOW - timedelta(days=22)},
        )
        store = tmp_path / "cli"
        store.mkdir()
        (store / "a.jsonl").write_text("{}\n")
        stamp = (self.NOW - timedelta(hours=1)).timestamp()
        os.utime(store, (stamp, stamp))

        result = exporter.check_export_freshness(db, now=self.NOW, kiro_sessions_dir=store)
        assert result.status == "warn"
        assert str(store) in result.message
        assert "does not read" in result.message
        assert "kiro_cli 22 d" in result.message

    def test_a_kiro_store_older_than_the_last_kiro_export_says_nothing(
        self, tmp_path: Path
    ) -> None:
        db = _db_by_source(tmp_path / "s.db", {"kiro_cli": self.NOW - timedelta(hours=2)})
        store = tmp_path / "cli"
        store.mkdir()
        stamp = (self.NOW - timedelta(days=3)).timestamp()
        os.utime(store, (stamp, stamp))

        result = exporter.check_export_freshness(db, now=self.NOW, kiro_sessions_dir=store)
        assert result.status == "pass"
