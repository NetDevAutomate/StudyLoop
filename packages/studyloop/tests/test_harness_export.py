"""Tests for cross-harness session-export wiring (W4).

Covers the installer functions (steering mandate + Claude Stop-hook merge)
and the doctor ``harness`` category check. Everything is exercised against a
tmp HOME so the user's real ~/.claude / ~/.kiro are never touched.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import studyloop.installers as installers
from studyloop.installers import _HarnessExport


@pytest.fixture
def repo_root() -> Path:
    # The real repo root — we need the actual agents/shared template.
    root = Path(__file__).resolve()
    while root != root.parent and not (root / "agents/shared/session-db-mandate.md").exists():
        root = root.parent
    assert (root / "agents/shared/session-db-mandate.md").exists(), "template not found"
    return root


@pytest.fixture
def home(tmp_path: Path):
    """Patch the installer's harness map + HOME to a sandbox tmp dir."""
    claude_rules = tmp_path / ".claude/rules/session-db.md"
    kiro_steer = tmp_path / ".kiro/steering/session-db.md"
    harness_map = {
        "claude": _HarnessExport(claude_rules, "claude-only"),
        "kiro": _HarnessExport(kiro_steer, "kiro-only"),
    }
    skill_hub = tmp_path / ".agents/skills/studyloop-session-memory"
    skill_links = {
        "claude": installers.LinkSpec(
            str(skill_hub), str(tmp_path / ".claude/skills/studyloop-session-memory")
        ),
        "kiro": installers.LinkSpec(
            str(skill_hub), str(tmp_path / ".kiro/skills/studyloop-session-memory")
        ),
    }
    with (
        patch.object(installers, "_HOME", tmp_path),
        patch.object(installers, "_HARNESS_EXPORT", harness_map),
        patch.object(installers, "SESSION_MEMORY_SKILL_HUB", skill_hub),
        patch.object(installers, "SESSION_MEMORY_SKILL_LINKS", skill_links),
    ):
        yield tmp_path


# ---------------------------------------------------------------------------
# install_session_db_mandate
# ---------------------------------------------------------------------------


class TestMandate:
    def test_writes_mandate_with_correct_flags(self, repo_root: Path, home: Path):
        result = installers.install_session_db_mandate(repo_root, tools=["claude", "kiro"])
        assert result == {"claude": 1, "kiro": 1}
        claude_text = (home / ".claude/rules/session-db.md").read_text()
        kiro_text = (home / ".kiro/steering/session-db.md").read_text()
        assert "session-export --claude-only" in claude_text
        assert "session-export --kiro-only" in kiro_text
        assert installers._MANDATE_SENTINEL in claude_text

    def test_idempotent(self, repo_root: Path, home: Path):
        installers.install_session_db_mandate(repo_root, tools=["claude"])
        again = installers.install_session_db_mandate(repo_root, tools=["claude"])
        assert again == {"claude": 0}  # sentinel present → not rewritten

    def test_skips_unknown_harness(self, repo_root: Path, home: Path):
        # codex has no exporter / no entry in the map.
        result = installers.install_session_db_mandate(repo_root, tools=["codex"])
        assert result == {}


# ---------------------------------------------------------------------------
# install_claude_stop_hook
# ---------------------------------------------------------------------------


class TestClaudeStopHook:
    def _write_settings(self, home: Path, hooks: dict) -> Path:
        p = home / ".claude/settings.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"hooks": hooks}))
        return p

    def test_adds_hook_preserving_existing(self, home: Path):
        p = self._write_settings(
            home,
            {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "claude-voice"}]}]},
        )
        assert installers.install_claude_stop_hook() == 1
        data = json.loads(p.read_text())
        cmds = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        assert any("claude-voice" in c for c in cmds)  # preserved
        assert sum("session-export --claude-only" in c for c in cmds) == 1

    def test_idempotent(self, home: Path):
        self._write_settings(home, {"Stop": []})
        assert installers.install_claude_stop_hook() == 1
        assert installers.install_claude_stop_hook() == 0  # already present

    def test_creates_settings_when_absent(self, home: Path):
        assert installers.install_claude_stop_hook() == 1
        data = json.loads((home / ".claude/settings.json").read_text())
        commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        assert any("session-export --claude-only" in command for command in commands)

    def test_creates_stop_array_when_absent(self, home: Path):
        self._write_settings(home, {})  # hooks dict with no Stop key
        assert installers.install_claude_stop_hook() == 1
        data = json.loads((home / ".claude/settings.json").read_text())
        assert len(data["hooks"]["Stop"]) == 1


class TestHookWritersPreserveBytes:
    """Lane B #2: the hook merges and the remover edit bytes, never reserialise.

    ``~/.claude/settings.json`` and ``~/.codex/hooks.json`` belong to the
    learner. Each case plants a hand-formatted file (4-space indent, one-line
    groups, a non-ASCII value) and checks that install leaves every planted
    line in place and that uninstall gives the exact bytes back. The planted
    shapes cover each branch of the writer: no ``hooks`` member, ``hooks``
    with no event list, an event list with a learner's group, and a legacy
    StudyLoop command to rewrite in place.
    """

    NO_HOOKS = '{\n    "theme": "caf\u00e9",\n    "model": "opus"\n}\n'
    HOOKS_NO_STOP = (
        '{\n    "theme": "caf\u00e9",\n    "hooks": {\n        "PreToolUse": []\n    }\n}\n'
    )
    LEARNER_GROUP = (
        '{"matcher": "", "hooks": [{"type": "command", "command": "say \u00abfertig\u00bb"}]}'
    )
    STOP_WITH_LEARNER_GROUP = (
        "{\n"
        '    "theme": "caf\u00e9",\n'
        '    "hooks": {\n'
        '        "Stop": [\n'
        f"            {LEARNER_GROUP}\n"
        "        ]\n"
        "    }\n"
        "}\n"
    )

    def _plant(self, home: Path, text: str) -> Path:
        path = home / ".claude/settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def _assert_every_planted_line_survives(planted: str, text: str) -> None:
        """Each planted line is still in ``text`` -- at most with a ``,`` appended,
        which is what joining a new sibling after it costs. Brackets are skipped:
        they are structure, not the learner's content."""
        survivors = {line.rstrip(",") for line in text.splitlines()}
        for line in planted.splitlines():
            if line.strip() in ("{", "}", "},", "[", "]", "],"):
                continue
            assert line.rstrip(",") in survivors, f"reflowed or escaped: {line!r}"

    @pytest.mark.parametrize(
        "planted",
        [NO_HOOKS, HOOKS_NO_STOP, STOP_WITH_LEARNER_GROUP],
        ids=["no-hooks", "hooks-no-stop", "stop-with-learner-group"],
    )
    def test_install_keeps_every_planted_line_and_uninstall_restores_the_bytes(
        self, home: Path, planted: str
    ):
        path = self._plant(home, planted)

        assert installers.install_claude_stop_hook() == 1

        text = path.read_text(encoding="utf-8")
        self._assert_every_planted_line_survives(planted, text)
        data = json.loads(text)
        commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        assert sum("session-export --claude-only" in c for c in commands) == 1
        assert installers.install_claude_stop_hook() == 0
        assert path.read_text(encoding="utf-8") == text

        assert installers.install_claude_stop_hook(uninstall=True) == 1

        assert path.read_text(encoding="utf-8") == planted

    def test_a_legacy_command_is_rewritten_in_place_without_reflowing(self, home: Path):
        """The work Mac's form: the older inline command, hook timeout and ``async`` present.

        Only the command's string value changes, JSON-encoded as the file holds
        it (the canonical line contains quotes of its own); the members the
        installer would write are already there with the installer's values,
        so nothing is appended.
        """
        legacy = "/Users/someone/.local/bin/session-export --claude-only >/dev/null 2>&1 || true"
        entry = '{"type": "command", "command": LEGACY, "timeout": 30, "async": true}'
        planted = (
            "{\n"
            '    "theme": "caf\u00e9",\n'
            '    "hooks": {\n'
            '        "Stop": [\n'
            f"            {self.LEARNER_GROUP},\n"
            f'            {{"matcher": "", "hooks": [{entry}]}}\n'
            "        ]\n"
            "    }\n"
            "}\n"
        ).replace("LEGACY", json.dumps(legacy))
        path = self._plant(home, planted)

        assert installers.install_claude_stop_hook() == 1

        canonical = json.dumps(installers.export_hook_command("--claude-only"))
        assert path.read_text(encoding="utf-8") == planted.replace(json.dumps(legacy), canonical)
        assert installers.install_claude_stop_hook() == 0

    def test_a_bare_legacy_entry_gains_the_timeout_and_async_members(self, home: Path):
        """An owned entry with only ``type`` and ``command``: the command is
        rewritten in place and the two members the installer writes are appended
        to that entry, in the entry's own one-line layout; no other byte moves."""
        legacy = "/Users/someone/.local/bin/session-export --claude-only >/dev/null 2>&1 || true"
        planted = (
            "{\n"
            '    "theme": "caf\u00e9",\n'
            '    "hooks": {\n'
            '        "Stop": [\n'
            f"            {self.LEARNER_GROUP},\n"
            '            {"matcher": "", "hooks": [{"type": "command", "command": LEGACY}]}\n'
            "        ]\n"
            "    }\n"
            "}\n"
        ).replace("LEGACY", json.dumps(legacy))
        path = self._plant(home, planted)

        assert installers.install_claude_stop_hook() == 1

        canonical = json.dumps(installers.export_hook_command("--claude-only"))
        expected = planted.replace(json.dumps(legacy), canonical + ', "timeout": 30, "async": true')
        assert path.read_text(encoding="utf-8") == expected
        assert installers.install_claude_stop_hook() == 0

    def test_the_logged_command_without_lock_timeout_is_rewritten_in_place(self, home: Path):
        """The macbook's form (installed by the 2026-09-12 release): pinned and
        logged but without ``--lock-timeout``. The merge keys on the sentinel,
        finds the command non-canonical and replaces only its string value."""
        pinned = installers.export_hook_command("--claude-only")
        without_lock = pinned.replace(" --lock-timeout 25", "")
        assert without_lock != pinned and "session-export --claude-only" in without_lock
        entry = '{"type": "command", "command": OLD, "timeout": 30, "async": true}'
        planted = (
            "{\n"
            '    "hooks": {\n'
            '        "Stop": [\n'
            f'            {{"matcher": "", "hooks": [{entry}]}},\n'
            f"            {self.LEARNER_GROUP}\n"
            "        ]\n"
            "    }\n"
            "}\n"
        ).replace("OLD", json.dumps(without_lock))
        path = self._plant(home, planted)

        assert installers.install_claude_stop_hook() == 1
        assert path.read_text(encoding="utf-8") == planted.replace(
            json.dumps(without_lock), json.dumps(pinned)
        )
        assert installers.install_claude_stop_hook() == 0
        assert installers.install_claude_stop_hook(uninstall=True) == 1
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data == {"hooks": {"Stop": [json.loads(self.LEARNER_GROUP)]}}

    def test_removal_refuses_an_edit_it_cannot_verify(self, home: Path):
        """Duplicate ``hooks`` keys: JSON keeps the last, the byte walk finds the first."""
        ours = installers.export_hook_command("--claude-only")
        mine = {"hooks": {"Stop": [{"matcher": "", "hooks": [{"command": "mine"}]}]}}
        theirs = {"hooks": {"Stop": [{"matcher": "", "hooks": [{"command": ours}]}]}}
        planted = json.dumps(mine)[:-1] + ", " + json.dumps(theirs)[1:] + "\n"
        path = self._plant(home, planted)

        with pytest.raises(installers.InstallError, match="without rewriting"):
            installers.install_claude_stop_hook(uninstall=True)

        assert path.read_text(encoding="utf-8") == planted

    def test_codex_merge_and_removal_preserve_a_hand_formatted_hooks_file(self, home: Path):
        group = (
            '{"hooks": [{"type": "command", "command": "say \u00abfertig\u00bb", "timeout": 5}]}'
        )
        planted = (
            "{\n"
            '    "hooks": {\n'
            '        "SessionEnd": [\n'
            f"            {group}\n"
            "        ]\n"
            "    }\n"
            "}\n"
        )
        path = home / ".codex/hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text(planted, encoding="utf-8")

        assert installers.install_codex_session_end_hook() == 1
        self._assert_every_planted_line_survives(planted, path.read_text(encoding="utf-8"))
        assert installers.install_codex_session_end_hook() == 0

        assert installers.install_codex_session_end_hook(uninstall=True) == 1
        assert path.read_text(encoding="utf-8") == planted


# ---------------------------------------------------------------------------
# install_codex_session_end_hook
# ---------------------------------------------------------------------------


class TestCodexSessionEndHook:
    def test_adds_hook_preserving_existing(self, home: Path):
        path = home / ".codex/hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionEnd": [{"hooks": [{"type": "command", "command": "existing-hook"}]}]
                    }
                }
            )
        )

        assert installers.install_codex_session_end_hook() == 1
        data = json.loads(path.read_text())
        commands = [
            hook["command"] for group in data["hooks"]["SessionEnd"] for hook in group["hooks"]
        ]
        assert "existing-hook" in commands
        assert sum("session-export --codex-only" in command for command in commands) == 1
        assert installers.install_codex_session_end_hook() == 0

    def test_creates_global_hooks_file(self, home: Path):
        assert installers.install_codex_session_end_hook() == 1
        path = home / ".codex/hooks.json"
        data = json.loads(path.read_text())
        [group] = data["hooks"]["SessionEnd"]
        [hook] = group["hooks"]
        assert hook == {
            "type": "command",
            "command": installers.export_hook_command("--codex-only"),
            "timeout": installers.CODEX_HOOK_TIMEOUT,
        }
        # Pinned and logged like the Claude and Kiro hooks; the exporter gives
        # up 5 s before Codex would kill it (observed runs max at 5.1 s, so the
        # old 3 s timeout killed them mid-write).
        assert installers.CODEX_HOOK_TIMEOUT == 20
        assert " --lock-timeout 15 " in hook["command"]
        assert "/dev/null" not in hook["command"] and "|| true" not in hook["command"]

    def test_the_installed_three_second_hook_is_brought_up_to_date_in_place(self, home: Path):
        """What every machine had before 2026-11-22: the PATH command with its
        output discarded under a 3 s timeout, beside the learner's own hooks.
        The command and the timeout are rewritten in place; every other byte
        -- the SessionStart groups, the 4-space layout, the key order Codex
        wrote -- stays, and the merge is then a no-op."""
        planted = (
            "{\n"
            '    "hooks": {\n'
            '        "SessionEnd": [\n'
            "            {\n"
            '                "hooks": [\n'
            "                    {\n"
            '                        "command": '
            '"session-export --codex-only >/dev/null 2>&1 || true",\n'
            '                        "timeout": 3,\n'
            '                        "type": "command"\n'
            "                    }\n"
            "                ]\n"
            "            }\n"
            "        ],\n"
            '        "SessionStart": [\n'
            "            {\n"
            '                "hooks": [\n'
            "                    {\n"
            '                        "command": '
            "\"'/Users/someone/.local/bin/jcode' setup-hotkey\",\n"
            '                        "timeout": 5,\n'
            '                        "type": "command"\n'
            "                    }\n"
            "                ],\n"
            '                "matcher": "startup|resume"\n'
            "            }\n"
            "        ]\n"
            "    }\n"
            "}\n"
        )
        path = home / ".codex/hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text(planted, encoding="utf-8")

        assert installers.install_codex_session_end_hook() == 1

        canonical = json.dumps(installers.export_hook_command("--codex-only"))
        expected = planted.replace(
            '"session-export --codex-only >/dev/null 2>&1 || true"', canonical
        ).replace('"timeout": 3,', '"timeout": 20,')
        assert path.read_text(encoding="utf-8") == expected
        assert installers.install_codex_session_end_hook() == 0
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] == 5, "not ours, untouched"

        assert installers.install_codex_session_end_hook(uninstall=True) == 1
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "SessionEnd" not in data["hooks"] and "SessionStart" in data["hooks"]

    def test_an_owned_entry_without_a_timeout_gains_one(self, home: Path):
        path = home / ".codex/hooks.json"
        path.parent.mkdir(parents=True)
        planted = (
            '{"hooks": {"SessionEnd": [{"hooks": [{"type": "command", '
            '"command": "session-export --codex-only >/dev/null 2>&1 || true"}]}]}}\n'
        )
        path.write_text(planted, encoding="utf-8")

        assert installers.install_codex_session_end_hook() == 1

        canonical = json.dumps(installers.export_hook_command("--codex-only"))
        assert path.read_text(encoding="utf-8") == planted.replace(
            '"session-export --codex-only >/dev/null 2>&1 || true"',
            canonical + ', "timeout": 20',
        )
        assert installers.install_codex_session_end_hook() == 0

    def test_a_learner_timeout_above_ours_is_still_reset_but_other_members_stay(self, home: Path):
        """The installer owns ``command`` and ``timeout``; a member it never
        writes (``statusMessage`` here) is the learner's and survives."""
        path = home / ".codex/hooks.json"
        path.parent.mkdir(parents=True)
        entry = {
            "type": "command",
            "command": installers.export_hook_command("--codex-only"),
            "timeout": 60,
            "statusMessage": "exporting",
        }
        path.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [entry]}]}}, indent=2))

        assert installers.install_codex_session_end_hook() == 1
        [hook] = json.loads(path.read_text())["hooks"]["SessionEnd"][0]["hooks"]
        assert hook == {**entry, "timeout": installers.CODEX_HOOK_TIMEOUT}


# ---------------------------------------------------------------------------
# install_grok_session_end_hook
# ---------------------------------------------------------------------------


class TestGrokSessionEndHook:
    @pytest.fixture(autouse=True)
    def _no_grok_home_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A developer's own GROK_HOME must not redirect the sandboxed writes.
        monkeypatch.delenv("GROK_HOME", raising=False)

    def test_adds_hook_preserving_existing(self, home: Path):
        path = home / ".grok/hooks/studyloop.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionEnd": [{"hooks": [{"type": "command", "command": "existing-hook"}]}]
                    }
                }
            )
        )

        assert installers.install_grok_session_end_hook() == 1
        data = json.loads(path.read_text())
        commands = [
            hook["command"] for group in data["hooks"]["SessionEnd"] for hook in group["hooks"]
        ]
        assert "existing-hook" in commands
        assert sum("session-export --grok-only" in command for command in commands) == 1
        assert installers.install_grok_session_end_hook() == 0

    def test_creates_own_hooks_file(self, home: Path):
        assert installers.install_grok_session_end_hook() == 1
        path = home / ".grok/hooks/studyloop.json"
        data = json.loads(path.read_text())
        [group] = data["hooks"]["SessionEnd"]
        [hook] = group["hooks"]
        assert hook["type"] == "command"
        assert "session-export --grok-only" in hook["command"]
        # Above Grok's 5 s default (cold session-export start), below its 10 s
        # SessionEnd exit budget.
        assert 5 < hook["timeout"] <= 10

    def test_honours_grok_home(self, home: Path, monkeypatch: pytest.MonkeyPatch):
        # The exporter reads sessions from $GROK_HOME; the hook must land where
        # that same Grok looks, not under a ~/.grok it never reads.
        monkeypatch.setenv("GROK_HOME", str(home / "elsewhere"))
        assert installers.install_grok_session_end_hook() == 1
        assert (home / "elsewhere/hooks/studyloop.json").exists()
        assert not (home / ".grok").exists()

    def test_detection_follows_grok_home(self, home: Path, monkeypatch: pytest.MonkeyPatch):
        # Detection and installation must agree on where Grok lives, or doctor
        # would offer to fix a harness it then installs somewhere Grok never reads.
        elsewhere = home / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv("GROK_HOME", str(elsewhere))
        with patch.object(installers.shutil, "which", return_value=None):
            assert "grok" in installers.detect_available_agent_tools()
        monkeypatch.delenv("GROK_HOME")
        with patch.object(installers.shutil, "which", return_value=None):
            assert "grok" not in installers.detect_available_agent_tools()

    def test_command_skips_subagent_teardown_and_never_fails(self, home: Path):
        """Run the installed line under /bin/sh exactly as Grok would.

        Grok hands the SessionEnd event to the command as JSON on stdin and
        includes ``subagentType`` only for a child session's teardown. A fake
        ``session-export`` on PATH records each invocation, so this proves the
        skip and the exit-0 contract instead of asserting on the string.
        """
        installers.install_grok_session_end_hook()
        data = json.loads((home / ".grok/hooks/studyloop.json").read_text())
        command = data["hooks"]["SessionEnd"][0]["hooks"][0]["command"]

        bin_dir = home / "bin"
        bin_dir.mkdir()
        log = home / "calls.log"
        fake = bin_dir / "session-export"
        fake.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexit "${{FAKE_EXIT:-0}}"\n')
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

        def run(payload: dict, **extra_env: str) -> int:
            proc = subprocess.run(
                ["/bin/sh", "-c", command],
                input=json.dumps(payload),
                text=True,
                env={**env, **extra_env},
                capture_output=True,
            )
            return proc.returncode

        session = {"hookEventName": "session_end", "sessionId": "abc-123", "cwd": str(home)}
        assert run(session) == 0
        assert log.read_text().splitlines() == ["--grok-only"]

        # A subagent's SessionEnd carries subagentType: not the session's end.
        assert run({**session, "subagentType": "explore"}) == 0
        assert log.read_text().splitlines() == ["--grok-only"]

        # Negative control: the word as a string VALUE is not the key, so the
        # session's own end must still export (the filter matches the key).
        assert run({**session, "sessionId": "subagentType"}) == 0
        assert log.read_text().splitlines() == ["--grok-only", "--grok-only"]

        # An export failure must not surface as a Grok hook error.
        assert run(session, FAKE_EXIT="1") == 0
        assert log.read_text().splitlines() == ["--grok-only"] * 3


# ---------------------------------------------------------------------------
# doctor harness check
# ---------------------------------------------------------------------------


class TestHarnessDoctorCheck:
    def test_warns_when_unwired_then_passes_after_fix(self, repo_root: Path, home: Path):
        from studyloop.doctor.harness import check_harness_export

        with (
            patch.object(installers, "detect_available_agent_tools", return_value=["claude"]),
            patch("studyloop.doctor.harness.shutil.which", return_value="/usr/bin/tool"),
        ):
            before_rows = {r.name: r for r in check_harness_export()}
        before = {name: r.status for name, r in before_rows.items()}
        assert before["export_mandate_claude"] == "warn"
        assert before["session_memory_skill_claude"] == "warn"
        assert before["session_export_hook_claude"] == "warn"
        # The repair is an exact command plus a note, not one line of mixed prose
        # (review 5, larger #4b); `fix_hint` is the two joined for older readers.
        skill_row = before_rows["session_memory_skill_claude"]
        assert skill_row.fix_command == "studyloop doctor --fix"
        assert skill_row.fix_note == "installs agent skills"
        assert skill_row.fix_hint == "studyloop doctor --fix  (installs agent skills)"
        assert skill_row.fix_auto is True

        # Apply the same three capability layers the top-level installer owns.
        installers.install_session_db_mandate(repo_root, tools=["claude"])
        installers.install_claude_stop_hook()
        skill = home / ".claude/skills/studyloop-session-memory/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: studyloop-session-memory\n---\n")

        with (
            patch.object(installers, "detect_available_agent_tools", return_value=["claude"]),
            patch("studyloop.doctor.harness.shutil.which", return_value="/usr/bin/tool"),
        ):
            after_rows = {r.name: r for r in check_harness_export()}
        after = {name: r.status for name, r in after_rows.items()}
        assert after["export_mandate_claude"] == "pass"
        assert after["session_memory_skill_claude"] == "pass"
        assert after["session_export_hook_claude"] == "pass"
        passed = after_rows["session_memory_skill_claude"]
        assert passed.fix_command is None and passed.fix_note is None and passed.fix_hint == ""

    def test_all_release_harnesses_get_skill_and_hook_results(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from studyloop.doctor.harness import check_harness_export

        monkeypatch.delenv("GROK_HOME", raising=False)

        skill_text = "---\nname: studyloop-session-memory\n---\n"
        hub = home / ".agents/skills/studyloop-session-memory/SKILL.md"
        hub.parent.mkdir(parents=True)
        hub.write_text(skill_text)
        for tool in ("claude", "kiro"):
            native = home / f".{tool}/skills/studyloop-session-memory/SKILL.md"
            native.parent.mkdir(parents=True)
            native.write_text(skill_text)

        kiro = home / ".kiro/agents/study-mentor.json"
        kiro.parent.mkdir(parents=True, exist_ok=True)
        kiro.write_text(
            json.dumps(
                {"hooks": {"stop": [{"command": installers.export_hook_command("--kiro-only")}]}}
            )
        )
        opencode = home / ".config/opencode/plugins/studyloop-session-export.js"
        opencode.parent.mkdir(parents=True)
        opencode.write_text("// studyloop:session-export-hook\nsession-export --opencode-only")
        pi = home / ".pi/agent/extensions/studyloop-session-export.ts"
        pi.parent.mkdir(parents=True)
        pi.write_text('// studyloop:session-export-hook\n["--pi-only"]')
        installers.install_claude_stop_hook()
        installers.install_codex_session_end_hook()
        installers.install_grok_session_end_hook()

        with (
            patch.object(
                installers,
                "detect_available_agent_tools",
                return_value=["kiro", "codex", "claude", "opencode", "pi", "grok"],
            ),
            patch("studyloop.doctor.harness.shutil.which", return_value="/usr/bin/tool"),
        ):
            results = {result.name: result.status for result in check_harness_export()}

        for tool in ("kiro", "codex", "claude", "opencode", "pi", "grok"):
            assert results[f"session_memory_skill_{tool}"] == "pass"
            assert results[f"session_export_hook_{tool}"] == "pass"

    def test_antigravity_gets_a_documented_na_row_not_a_silent_gap(self, home: Path):
        """ADR-0022 and the harness-session-memory delta spec both require
        doctor to name Antigravity's missing lifecycle-hook surface as a
        documented N/A, with `studyloop install sweep` as the mitigation --
        never a generic "missing" warning, and never silence."""
        from studyloop.doctor.harness import check_harness_export

        with (
            patch.object(installers, "detect_available_agent_tools", return_value=["antigravity"]),
            patch("studyloop.doctor.harness.shutil.which", return_value="/usr/bin/agy"),
        ):
            results = {r.name: r for r in check_harness_export()}
        row = results["session_export_hook_antigravity"]
        assert row.status == "info"
        assert row.fix_command == "studyloop install sweep"
        assert "agy" in row.message
        assert "no" in row.message.lower()

    def test_results_are_auto_fixable_warnings(self, home: Path):
        from studyloop.doctor.harness import check_harness_export

        # harness.py reads installers._HARNESS_EXPORT / detect_… through the
        # module, so the `home` fixture's patch of installers is seen here.
        with patch.object(installers, "detect_available_agent_tools", return_value=["kiro"]):
            results = check_harness_export()
        assert results, "expected at least one harness result"
        assert all(r.category == "harness" for r in results)
        warn = [r for r in results if r.status == "warn"]
        assert warn and all(r.fix_auto for r in warn)
