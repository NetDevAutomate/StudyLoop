"""``setup_session_dir`` never writes to Claude Code's user settings.

Until 2026-11 it added ``projects[<dir>].hasTrustDialogAccepted`` to
``~/.claude/settings.json`` so a Claude Code mentor would not block on the
workspace-trust prompt in an automated session. Claude Code keeps workspace
trust in ``~/.claude.json`` and ignores a ``projects`` map in settings.json,
so the entries did nothing and the file grew without bound (4,039 entries,
602 KiB on one host; 2,810 entries on another by 2026-10-12). The write is
gone for every harness, named or not; these tests pin that.

No conftest.py (pluggy conflict with agent-session-tools). Fixtures inline.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from studyloop.session import orchestrator

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture()
def claude_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake home with a Claude settings file, so any stray write is visible."""
    from pathlib import Path as _Path

    home = tmp_path / "claude-home"
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"theme": "dark"}\n')
    monkeypatch.setattr(_Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    return home


class TestSessionDirNeverTouchesClaudeSettings:
    @pytest.mark.parametrize("agent", [None, "claude", "pi", "opencode", "grok", "codex", "kiro"])
    def test_settings_json_is_byte_identical_after_setup(
        self, agent: str | None, tmp_path: Path, claude_home: Path
    ) -> None:
        settings = claude_home / ".claude" / "settings.json"
        before = settings.read_bytes()

        session_dir = tmp_path / "sessions" / f"study-topic-{agent or 'unnamed'}"
        wrapper = orchestrator.setup_session_dir(session_dir, "Topic", agent=agent)

        assert settings.read_bytes() == before
        # No temp file left behind from an atomic-replace attempt either.
        assert sorted(p.name for p in settings.parent.iterdir()) == ["settings.json"]
        # The rest of the directory setup is unchanged for every harness.
        assert (session_dir / "CLAUDE.md").exists()
        assert wrapper.exists()
