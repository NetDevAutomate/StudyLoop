"""Tests for built-in adapter modules."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

# Registry order is RELEASE_HARNESSES order (core tier first): pi moved into
# the core tier on 2026-09-16, ahead of the preview trio (antigravity joined
# 2026-12-07, last in PREVIEW_HARNESSES).
BUILTIN_ADAPTERS = ["kiro", "codex", "claude", "pi", "opencode", "grok", "antigravity"]


class TestBuiltinAdapters:
    @pytest.mark.parametrize("name", BUILTIN_ADAPTERS)
    def test_module_exports_adapter(self, name):
        import importlib

        mod = importlib.import_module(f"studyloop.adapters.{name}")
        adapter = getattr(mod, "ADAPTER", None)
        assert adapter is not None, f"adapters/{name}.py missing ADAPTER"
        assert adapter.name == name

    @pytest.mark.parametrize("name", BUILTIN_ADAPTERS)
    def test_adapter_has_required_fields(self, name):
        import importlib

        mod = importlib.import_module(f"studyloop.adapters.{name}")
        adapter = mod.ADAPTER
        assert adapter.binary, f"{name} has no binary"
        assert callable(adapter.setup)
        assert callable(adapter.launch_cmd)

    @pytest.mark.parametrize("name", ["codex", "opencode", "pi", "grok", "antigravity"])
    def test_setup_creates_file_in_session_dir(self, name, tmp_path):
        import importlib

        mod = importlib.import_module(f"studyloop.adapters.{name}")
        path = mod.ADAPTER.setup("# test content", tmp_path)
        assert path.exists()
        assert "test content" in path.read_text()

    @pytest.mark.parametrize("name", ["claude"])
    def test_cli_flag_setup_creates_temp_file(self, name, tmp_path):
        import importlib

        mod = importlib.import_module(f"studyloop.adapters.{name}")
        path = mod.ADAPTER.setup("# test content", tmp_path)
        assert path.exists()
        assert "test content" in path.read_text()

    def test_kiro_has_teardown(self):
        from studyloop.adapters.kiro import ADAPTER

        assert ADAPTER.teardown is not None

    def test_opencode_has_mcp_setup(self):
        from studyloop.adapters.opencode import ADAPTER

        assert ADAPTER.mcp_setup is not None

    def test_claude_no_teardown(self):
        from studyloop.adapters.claude import ADAPTER

        assert ADAPTER.teardown is None
        assert ADAPTER.mcp_setup is None

    def test_registry_discovers_all_builtins(self):
        from studyloop.adapters.registry import get_all_adapters, reset_registry

        reset_registry()
        adapters = get_all_adapters()
        assert tuple(adapters) == tuple(BUILTIN_ADAPTERS)


class TestCodexAdapter:
    def test_codex_setup_writes_agents_md(self, tmp_path):
        from studyloop.adapters.codex import _codex_setup

        path = _codex_setup("# Codex Persona", tmp_path)
        assert path == tmp_path / "AGENTS.md"
        assert path.exists()
        assert path.read_text() == "# Codex Persona"

    def test_codex_launch_new_session(self):
        from studyloop.adapters.codex import _codex_launch

        cmd = _codex_launch(Path("/tmp/AGENTS.md"), resume=False)
        assert cmd.endswith("codex")

    def test_codex_launch_resume(self):
        from studyloop.adapters.codex import _codex_launch

        cmd = _codex_launch(Path("/tmp/AGENTS.md"), resume=True)
        # `codex resume`, the subcommand: Codex has no --resume flag (F-CLI-01).
        assert cmd.endswith("codex resume --last")


class TestGrokAdapter:
    def test_grok_setup_writes_agents_md(self, tmp_path):
        from studyloop.adapters.grok import _grok_setup

        path = _grok_setup("# Grok Persona", tmp_path)
        assert path == tmp_path / "AGENTS.md"
        assert path.exists()
        assert path.read_text(encoding="utf-8") == "# Grok Persona"

    def test_grok_launch_new_session(self):
        from studyloop.adapters.grok import _grok_launch

        cmd = _grok_launch(Path("/tmp/AGENTS.md"), resume=False)
        assert cmd.endswith("grok")

    def test_grok_launch_resume(self):
        from studyloop.adapters.grok import _grok_launch

        cmd = _grok_launch(Path("/tmp/AGENTS.md"), resume=True)
        assert cmd.endswith("grok --resume")


class TestGrokFolderTrust:
    """Grok Build asks "Do you trust the contents of this directory?" for a
    fresh session dir -- a modal y/n that swallows every typed prompt. Seen
    on the first real-auth live run (2026-09-16): both scripted turns timed
    out on that dialog. Grok persists the answer in
    ``$GROK_HOME/trusted_folders.toml`` (``[folders."<path>"] trusted = true``),
    so setup pre-trusts the session dir in Grok's own file, never by
    weakening any of its other permissions.
    """

    @pytest.fixture()
    def grok_home(self, tmp_path, monkeypatch):
        home = tmp_path / "grok-home"
        home.mkdir()
        monkeypatch.setenv("GROK_HOME", str(home))
        # The pre-write is opt-in (council review 2026-09-16): every test in
        # this class except the opt-out one runs with it enabled.
        monkeypatch.setenv("STUDYLOOP_GROK_TRUST_SESSION_DIR", "1")
        return home

    def test_without_the_opt_in_nothing_is_written(self, tmp_path, grok_home, monkeypatch):
        """Default behaviour: Grok asks its own trust question; StudyLoop
        never silently edits the learner's Grok security state."""
        from studyloop.adapters.grok import _grok_setup

        monkeypatch.delenv("STUDYLOOP_GROK_TRUST_SESSION_DIR")
        session_dir = tmp_path / "sessions" / "study-topic-abcd1234"
        session_dir.mkdir(parents=True)
        path = _grok_setup("# Grok Persona", session_dir)
        assert path.exists()
        assert not (grok_home / "trusted_folders.toml").exists()

    def _trusted(self, grok_home: Path) -> dict:
        import tomllib

        path = grok_home / "trusted_folders.toml"
        return tomllib.loads(path.read_text(encoding="utf-8"))["folders"] if path.exists() else {}

    def test_setup_pre_trusts_the_session_dir_and_its_parent(self, tmp_path, grok_home):
        from studyloop.adapters.grok import _grok_setup

        session_dir = tmp_path / "sessions" / "study-topic-abcd1234"
        session_dir.mkdir(parents=True)
        _grok_setup("# Grok Persona", session_dir)
        folders = self._trusted(grok_home)
        assert folders[str(session_dir)]["trusted"] is True
        assert folders[str(session_dir.parent)]["trusted"] is True
        assert isinstance(folders[str(session_dir)]["decided_at"], int)

    def test_existing_entries_and_other_tables_survive(self, tmp_path, grok_home):
        import tomllib

        from studyloop.adapters.grok import _grok_setup

        existing = (
            '[folders."/Users/learner/code/project"]\n'
            "trusted = true\n"
            "decided_at = 1700000000\n"
            "\n"
            "[other]\n"
            'note = "keep me"\n'
        )
        (grok_home / "trusted_folders.toml").write_text(existing, encoding="utf-8")
        session_dir = tmp_path / "sessions" / "study-topic-abcd1234"
        session_dir.mkdir(parents=True)
        _grok_setup("# Grok Persona", session_dir)
        data = tomllib.loads((grok_home / "trusted_folders.toml").read_text(encoding="utf-8"))
        assert data["folders"]["/Users/learner/code/project"]["decided_at"] == 1700000000
        assert data["other"]["note"] == "keep me"
        assert data["folders"][str(session_dir)]["trusted"] is True

    def test_setup_is_idempotent(self, tmp_path, grok_home):
        from studyloop.adapters.grok import _grok_setup

        session_dir = tmp_path / "sessions" / "study-topic-abcd1234"
        session_dir.mkdir(parents=True)
        _grok_setup("# Grok Persona", session_dir)
        first = (grok_home / "trusted_folders.toml").read_text(encoding="utf-8")
        _grok_setup("# Grok Persona", session_dir)
        assert (grok_home / "trusted_folders.toml").read_text(encoding="utf-8") == first

    def test_no_grok_home_means_no_trust_file_is_invented(self, tmp_path, monkeypatch):
        """A machine without Grok Build installed must not grow a ~/.grok."""
        from studyloop.adapters.grok import _grok_setup

        monkeypatch.setenv("GROK_HOME", str(tmp_path / "absent"))
        session_dir = tmp_path / "sessions" / "study-topic-abcd1234"
        session_dir.mkdir(parents=True)
        _grok_setup("# Grok Persona", session_dir)
        assert not (tmp_path / "absent").exists()


class TestAntigravityAdapter:
    """Antigravity CLI (``agy``) adapter: AGENTS.md persona, trust suppressed
    by a per-session ``--settings`` blob naming the session dir -- never a
    global write (no ``trusted_folders.toml``-style persistent file at all,
    unlike Grok Build above)."""

    def test_antigravity_setup_writes_agents_md(self, tmp_path):
        from studyloop.adapters.antigravity import _antigravity_setup

        path = _antigravity_setup("# Antigravity Persona", tmp_path)
        assert path == tmp_path / "AGENTS.md"
        assert path.exists()
        assert path.read_text(encoding="utf-8") == "# Antigravity Persona"

    def test_antigravity_launch_new_session(self, tmp_path):
        import json
        import shlex

        from studyloop.adapters.antigravity import _antigravity_launch

        persona = tmp_path / "AGENTS.md"
        cmd = _antigravity_launch(persona, resume=False)

        assert "--continue" not in cmd
        tokens = shlex.split(cmd)
        assert tokens[1] == "--settings"
        assert json.loads(tokens[2]) == {"trustedWorkspaces": [str(tmp_path)]}

    def test_antigravity_launch_resume(self, tmp_path):
        from studyloop.adapters.antigravity import _antigravity_launch

        persona = tmp_path / "AGENTS.md"
        cmd = _antigravity_launch(persona, resume=True)
        assert cmd.endswith("--continue")

    def test_antigravity_has_no_teardown_and_no_mcp_setup(self):
        from studyloop.adapters.antigravity import ADAPTER

        assert ADAPTER.teardown is None
        assert ADAPTER.mcp_setup is None


class TestKiroAdapter:
    """Direct tests for studyloop.adapters.kiro functions."""

    def _patch_kiro_dir(self, monkeypatch, tmp_path):
        """Point KIRO_AGENTS_DIR at a temp directory for test isolation."""
        kiro_agents = tmp_path / "kiro-agents"
        import studyloop.adapters.kiro as kiro_mod

        monkeypatch.setattr(kiro_mod, "KIRO_AGENTS_DIR", kiro_agents)
        return kiro_agents

    def _patch_no_template(self, monkeypatch):
        """Make _KIRO_TEMPLATE point to a non-existent path so fallback is used."""
        import studyloop.adapters.kiro as kiro_mod

        monkeypatch.setattr(
            kiro_mod,
            "_KIRO_TEMPLATE",
            kiro_mod._KIRO_TEMPLATE.parent / "__nonexistent__.json",
        )

    # ------------------------------------------------------------------
    # _kiro_setup tests
    # ------------------------------------------------------------------

    def test_kiro_setup_creates_persona_file(self, monkeypatch, tmp_path):
        """_kiro_setup writes canonical_content to a temp persona .md file."""
        self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _kiro_setup

        persona_path = _kiro_setup("# Hello World", tmp_path / "session")

        assert persona_path.exists()
        assert persona_path.suffix == ".md"
        assert "# Hello World" in persona_path.read_text()

    def test_kiro_setup_writes_agent_json(self, monkeypatch, tmp_path):
        """_kiro_setup creates the agent JSON with a file:// prompt reference."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_setup

        persona_path = _kiro_setup("# Mentor content", tmp_path / "session")

        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        assert target.exists()

        data = json.loads(target.read_text())
        assert data["prompt"] == f"file://{persona_path}"
        assert data["name"] == KIRO_AGENT_NAME

    def test_kiro_setup_uses_fallback_template_when_missing(self, monkeypatch, tmp_path):
        """When _KIRO_TEMPLATE does not exist, fallback dict is used."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_setup

        _kiro_setup("content", tmp_path / "session")

        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        data = json.loads(target.read_text())
        assert data["description"] == "Socratic study mentor"

    def test_kiro_setup_uses_real_template_when_present(self, monkeypatch, tmp_path):
        """When _KIRO_TEMPLATE exists, its content is used as the base dict."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)

        # Write a fake template file
        fake_template = tmp_path / "study-mentor.json"
        fake_template.write_text(json.dumps({"name": "kiro-test", "extra": "value"}))

        import studyloop.adapters.kiro as kiro_mod

        monkeypatch.setattr(kiro_mod, "_KIRO_TEMPLATE", fake_template)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_setup

        _kiro_setup("content", tmp_path / "session")

        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        data = json.loads(target.read_text())
        # Template field preserved
        assert data["extra"] == "value"

    def test_kiro_setup_honours_explicit_template_path(self, monkeypatch, tmp_path):
        """Capture and deployment tooling can select a real alternate profile."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        template = tmp_path / "capture-agent.json"
        template.write_text(json.dumps({"name": "study-mentor", "tools": [], "allowedTools": []}))
        monkeypatch.setenv("STUDYLOOP_KIRO_AGENT_TEMPLATE", str(template))

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_setup

        _kiro_setup("content", tmp_path / "session")

        data = json.loads((kiro_agents / f"{KIRO_AGENT_NAME}.json").read_text())
        assert data["tools"] == []
        assert data["allowedTools"] == []

    def test_kiro_setup_backs_up_existing_json(self, monkeypatch, tmp_path):
        """If agent JSON already exists, it is copied to a .studyloop-backup file."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, KIRO_AGENT_NAME, _kiro_setup

        # Pre-create an existing agent JSON
        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        original_data = {"name": KIRO_AGENT_NAME, "prompt": "original-prompt"}
        target.write_text(json.dumps(original_data))

        _kiro_setup("new content", tmp_path / "session")

        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)
        assert backup.exists()
        backed_up = json.loads(backup.read_text())
        assert backed_up["prompt"] == "original-prompt"

    def test_kiro_setup_crash_recovery_restores_stale_backup(self, monkeypatch, tmp_path):
        """If a stale backup exists (crashed session), it is restored before setup proceeds."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, KIRO_AGENT_NAME, _kiro_setup

        # Simulate a stale backup from a previous crashed session.
        # No current target JSON — backup exists alone.
        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)

        stale_original = {"name": KIRO_AGENT_NAME, "prompt": "user-original"}
        backup.write_text(json.dumps(stale_original))

        _kiro_setup("new content", tmp_path / "session")

        # After setup: backup is gone (it was consumed by crash-recovery then
        # re-created because the restored target was backed up again)
        # The new target must have the studyloop-managed file:// prompt
        assert target.exists()
        data = json.loads(target.read_text())
        assert data["prompt"].startswith("file://")

        # The stale backup should now hold the restored original (re-backed-up)
        assert backup.exists()
        re_backed = json.loads(backup.read_text())
        assert re_backed["prompt"] == "user-original"

    def test_kiro_setup_no_backup_when_no_existing_target(self, monkeypatch, tmp_path):
        """Fresh install: no existing agent JSON means no backup file is created."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, KIRO_AGENT_NAME, _kiro_setup

        _kiro_setup("content", tmp_path / "session")

        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)
        # Target must exist; backup must NOT (nothing to back up)
        assert target.exists()
        assert not backup.exists()

    def test_kiro_setup_creates_agents_dir_if_missing(self, monkeypatch, tmp_path):
        """_kiro_setup creates KIRO_AGENTS_DIR if it doesn't exist."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _kiro_setup

        assert not kiro_agents.exists()
        _kiro_setup("content", tmp_path / "session")
        assert kiro_agents.exists()

    # ------------------------------------------------------------------
    # _kiro_teardown tests
    # ------------------------------------------------------------------

    def test_kiro_teardown_restores_backup(self, monkeypatch, tmp_path):
        """teardown() moves the backup file back over the target JSON."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, KIRO_AGENT_NAME, _kiro_teardown

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)

        # Set up: current (studyloop) JSON + backup (user's original)
        target.write_text(json.dumps({"prompt": "file:///tmp/studyloop-persona.md"}))
        original_data = {"name": KIRO_AGENT_NAME, "prompt": "user-original"}
        backup.write_text(json.dumps(original_data))

        _kiro_teardown(tmp_path / "session")

        # Backup consumed, target restored to original
        assert not backup.exists()
        assert target.exists()
        restored = json.loads(target.read_text())
        assert restored["prompt"] == "user-original"

    def test_kiro_teardown_leaves_a_target_it_did_not_swap_alone(self, monkeypatch, tmp_path):
        """A backup only has meaning while StudyLoop's own file sits on the target.

        Teardown runs for every Kiro session end, including ACP sessions that
        never ran this adapter's setup (they launch the separate ``studyloop``
        agent). With a stale backup left by a crashed session weeks earlier,
        the old code restored it over whatever the learner had since installed
        (2026-10-12: a 17 Sep backup over an 11 Oct installer symlink). The
        backup is discarded instead and the target is not touched.
        """
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, KIRO_AGENT_NAME, _kiro_teardown

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)
        installed = tmp_path / "repo" / "agents" / "kiro" / f"{KIRO_AGENT_NAME}.json"
        installed.parent.mkdir(parents=True)
        installed.write_text(json.dumps({"name": KIRO_AGENT_NAME, "prompt": "current"}))
        target.symlink_to(installed)
        backup.write_text(json.dumps({"name": KIRO_AGENT_NAME, "prompt": "weeks-old"}))

        _kiro_teardown(tmp_path / "session")

        assert target.is_symlink() and target.resolve() == installed.resolve()
        assert json.loads(target.read_text())["prompt"] == "current"
        assert not backup.exists(), "an obsolete backup must not linger to be restored later"

    def test_kiro_setup_and_teardown_preserve_the_installers_symlink(self, monkeypatch, tmp_path):
        """``studyloop install agents`` places study-mentor.json as a symlink into
        the repo. A session swaps a generated file in and must hand the
        *symlink* back, not a regular-file copy of what it pointed at."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_setup, _kiro_teardown

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        installed = tmp_path / "repo" / "agents" / "kiro" / f"{KIRO_AGENT_NAME}.json"
        installed.parent.mkdir(parents=True)
        installed.write_text(json.dumps({"name": KIRO_AGENT_NAME, "prompt": "installed"}))
        target.symlink_to(installed)

        persona = _kiro_setup("persona", tmp_path / "session")
        try:
            assert not target.is_symlink(), "the session's generated agent is a regular file"
            assert json.loads(target.read_text())["prompt"] == f"file://{persona}"
            _kiro_teardown(tmp_path / "session")
        finally:
            persona.unlink(missing_ok=True)

        assert target.is_symlink() and target.resolve() == installed.resolve()
        assert json.loads(target.read_text())["prompt"] == "installed"

    def test_kiro_setup_discards_a_stale_backup_when_the_target_was_reinstalled(
        self, monkeypatch, tmp_path
    ):
        """Crash recovery restores a stale backup only over StudyLoop's own
        leftover file (or an empty slot). A target the learner has since
        reinstalled is kept, and the obsolete backup is dropped."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import (
            _KIRO_BACKUP_SUFFIX,
            KIRO_AGENT_NAME,
            _kiro_setup,
            _kiro_teardown,
        )

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)
        installed = tmp_path / "repo" / "agents" / "kiro" / f"{KIRO_AGENT_NAME}.json"
        installed.parent.mkdir(parents=True)
        installed.write_text(json.dumps({"name": KIRO_AGENT_NAME, "prompt": "reinstalled"}))
        target.symlink_to(installed)
        backup.write_text(json.dumps({"name": KIRO_AGENT_NAME, "prompt": "weeks-old"}))

        persona = _kiro_setup("persona", tmp_path / "session")
        try:
            # The new backup is the reinstalled symlink, not the weeks-old file.
            assert backup.is_symlink() and backup.resolve() == installed.resolve()
            _kiro_teardown(tmp_path / "session")
        finally:
            persona.unlink(missing_ok=True)

        assert target.is_symlink() and target.resolve() == installed.resolve()
        assert json.loads(target.read_text())["prompt"] == "reinstalled"
        assert not backup.exists()

    def test_kiro_teardown_idempotent_no_backup(self, monkeypatch, tmp_path):
        """teardown() is safe when no backup exists — no error raised."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _kiro_teardown

        kiro_agents.mkdir(parents=True, exist_ok=True)
        # No backup and no target — should not raise
        _kiro_teardown(tmp_path / "session")

    def test_kiro_teardown_idempotent_with_target_no_backup(self, monkeypatch, tmp_path):
        """teardown() leaves existing target untouched when there's no backup."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_teardown

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        target.write_text(json.dumps({"prompt": "file:///tmp/persona.md"}))

        _kiro_teardown(tmp_path / "session")

        # Target unchanged, no error
        assert target.exists()
        assert "file://" in target.read_text()

    # ------------------------------------------------------------------
    # _kiro_launch tests
    # ------------------------------------------------------------------

    def test_kiro_launch_cmd_no_resume(self, monkeypatch, tmp_path):
        """launch_cmd builds a kiro command without --resume by default."""
        import shutil as shutil_mod

        def _which(name):
            return f"/usr/local/bin/{name}" if name == "kiro-cli" else None

        monkeypatch.setattr(shutil_mod, "which", _which)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_launch

        cmd = _kiro_launch(tmp_path / "persona.md", resume=False)

        assert cmd == f"/usr/local/bin/kiro-cli chat --agent {KIRO_AGENT_NAME}"
        assert "--resume" not in cmd

    def test_kiro_launch_cmd_with_resume(self, monkeypatch, tmp_path):
        """launch_cmd includes --resume when resume=True."""
        import shutil as shutil_mod

        def _which(name):
            return f"/usr/local/bin/{name}" if name == "kiro-cli" else None

        monkeypatch.setattr(shutil_mod, "which", _which)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_launch

        cmd = _kiro_launch(tmp_path / "persona.md", resume=True)

        assert cmd == f"/usr/local/bin/kiro-cli chat --agent {KIRO_AGENT_NAME} --resume"

    def test_kiro_launch_cmd_falls_back_to_kiro(self, monkeypatch, tmp_path):
        """When kiro-cli is not found, falls back to kiro binary."""
        import shutil as shutil_mod

        def _which(name):
            return "/usr/local/bin/kiro" if name == "kiro" else None

        monkeypatch.setattr(shutil_mod, "which", _which)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_launch

        cmd = _kiro_launch(tmp_path / "persona.md", resume=False)

        assert cmd.startswith("/usr/local/bin/kiro ")
        assert f"--agent {KIRO_AGENT_NAME}" in cmd

    def test_kiro_launch_cmd_falls_back_to_literal_kiro_cli(self, monkeypatch, tmp_path):
        """When neither kiro-cli nor kiro is on PATH, literal 'kiro-cli' is used."""
        import shutil as shutil_mod

        monkeypatch.setattr(shutil_mod, "which", lambda _name: None)

        from studyloop.adapters.kiro import KIRO_AGENT_NAME, _kiro_launch

        cmd = _kiro_launch(tmp_path / "persona.md", resume=False)

        assert cmd.startswith("kiro-cli ")
        assert f"--agent {KIRO_AGENT_NAME}" in cmd

    def test_kiro_adapter_setup_delegates_to_setup_fn(self, monkeypatch, tmp_path):
        """ADAPTER.setup() calls through to _kiro_setup correctly."""
        self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import ADAPTER

        persona_path = ADAPTER.setup("# Mentor", tmp_path / "session")
        assert persona_path.exists()
        assert "# Mentor" in persona_path.read_text()

    def test_kiro_adapter_teardown_delegates_to_teardown_fn(self, monkeypatch, tmp_path):
        """ADAPTER.teardown() calls through to _kiro_teardown correctly."""
        kiro_agents = self._patch_kiro_dir(monkeypatch, tmp_path)
        self._patch_no_template(monkeypatch)

        from studyloop.adapters.kiro import _KIRO_BACKUP_SUFFIX, ADAPTER, KIRO_AGENT_NAME

        kiro_agents.mkdir(parents=True, exist_ok=True)
        target = kiro_agents / f"{KIRO_AGENT_NAME}.json"
        backup = target.with_suffix(target.suffix + _KIRO_BACKUP_SUFFIX)
        backup.write_text(json.dumps({"prompt": "restored"}))
        target.write_text(json.dumps({"prompt": "file:///tmp/studyloop-kiro-persona-managed.md"}))

        assert ADAPTER.teardown is not None
        ADAPTER.teardown(tmp_path / "session")

        assert not backup.exists()
        restored = json.loads(target.read_text())
        assert restored["prompt"] == "restored"


class TestLaunchCommands:
    """Verify launch_cmd output for all built-in adapters."""

    def test_opencode_launch(self, tmp_path):
        from studyloop.adapters.opencode import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.opencode.shutil.which", return_value="/usr/bin/opencode"):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert "study-mentor" in cmd

    def test_opencode_launch_resume(self, tmp_path):
        from studyloop.adapters.opencode import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.opencode.shutil.which", return_value="/usr/bin/opencode"):
            cmd = ADAPTER.launch_cmd(persona, True)
        assert "-c" in cmd

    def test_opencode_launch_binary_in_cmd(self, tmp_path):
        from studyloop.adapters.opencode import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.opencode.shutil.which", return_value="/usr/bin/opencode"):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert cmd.startswith("/usr/bin/opencode")

    def test_opencode_launch_fallback_binary(self, tmp_path):
        from studyloop.adapters.opencode import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.opencode.shutil.which", return_value=None):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert "opencode" in cmd

    def test_claude_launch_absolute_path(self, tmp_path):
        from studyloop.adapters.claude import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert cmd.startswith("/usr/local/bin/claude")
        assert "--append-system-prompt-file" in cmd

    def test_claude_launch_resume(self, tmp_path):
        from studyloop.adapters.claude import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = ADAPTER.launch_cmd(persona, True)
        assert "-r" in cmd

    def test_claude_launch_includes_persona_path(self, tmp_path):
        from studyloop.adapters.claude import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert str(persona) in cmd

    def test_claude_launch_no_resume_no_r_flag(self, tmp_path):
        from studyloop.adapters.claude import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = ADAPTER.launch_cmd(persona, False)
        parts = cmd.split()
        assert "-r" not in parts

    def test_claude_launch_fallback_binary(self, tmp_path):
        from studyloop.adapters.claude import ADAPTER

        persona = tmp_path / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value=None):
            cmd = ADAPTER.launch_cmd(persona, False)
        assert "claude" in cmd

    def test_claude_launch_quotes_a_persona_path_with_a_space(self, tmp_path):
        """R-35: the launch string is executed via `/bin/sh -c`

        (`web/routes/session/_transport.py:68-69`) with no `shlex.quote()`.
        `persona_path` comes from `tempfile.mkstemp()` under `$TMPDIR`, which
        can contain a space (a custom `$TMPDIR`, or a home directory with
        one). Without quoting, the shell splits the path into two argv
        words and the command breaks or misparses.
        """
        import shlex

        from studyloop.adapters.claude import ADAPTER

        weird_dir = tmp_path / "path with spaces"
        weird_dir.mkdir()
        persona = weird_dir / "p.md"
        persona.touch()
        with patch("studyloop.adapters.claude.shutil.which", return_value="/usr/local/bin/claude"):
            cmd = ADAPTER.launch_cmd(persona, False)

        tokens = shlex.split(cmd)
        assert str(persona) in tokens, (
            f"persona path did not survive shell tokenisation as one word: {cmd!r} -> {tokens}"
        )
