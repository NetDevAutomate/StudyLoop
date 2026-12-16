"""``studyloop uninstall`` removes StudyLoop from a machine, and only StudyLoop.

``test_uninstall_contract.py`` proves each remover returns a harness file to
the learner's bytes. This file covers what the single command adds on top:
links recognised by where they lead, named files moved and not deleted, data
kept unless a purge is asked for, a checked copy before a purge, and an exit
status that says whether anything was left.

Every test runs in a sandbox home with its own copy of ``agents/``, its own
config directory and no real ``uv``; the fixture refuses to run if any path the
command would touch is outside ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import CliRunner

import studyloop.installers as installers
import studyloop.uninstall as core
from studyloop.cli import cli
from studyloop.harnesses import RELEASE_HARNESSES

_USER_CLAUDE_SETTINGS = (
    json.dumps(
        {
            "theme": "dark",
            "hooks": {
                "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo mine"}]}]
            },
        },
        indent=2,
    )
    + "\n"
)
_USER_CLAUDE_JSON = '{\n  "mcpServers": {\n    "mine": {"command": "my-mcp", "args": []}\n  }\n}\n'


def _real_repo() -> Path:
    root = Path(__file__).resolve()
    while root != root.parent and not (root / "agents" / "manifest.json").exists():
        root = root.parent
    return root


@dataclass(frozen=True)
class Box:
    root: Path
    home: Path
    repo: Path
    config: Path
    folder: Path
    uv_log: Path

    @property
    def db(self) -> Path:
        return self.config / "sessions.db"

    def install(self) -> None:
        installers.install_agent_definitions(self.repo, tools=list(RELEASE_HARNESSES))

    def run(self, *args: str, input: str | None = None):  # noqa: A002 - CliRunner's name
        return CliRunner().invoke(
            cli, ["uninstall", "--backup-dir", str(self.folder), *args], input=input
        )

    def snapshot(self) -> dict[str, bytes | str]:
        state: dict[str, bytes | str] = {}
        for path in sorted(self.home.rglob("*")):
            rel = str(path.relative_to(self.home))
            if path.is_symlink():
                state[rel] = "-> " + os.readlink(path)
            elif path.is_file():
                state[rel] = path.read_bytes()
        return state


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    real_home = str(installers._HOME)
    home = tmp_path / "home"
    repo = tmp_path / "StudyLoop"
    config = home / ".config/studyloop"
    home.mkdir()
    shutil.copytree(_real_repo() / "agents", repo / "agents", symlinks=True)
    (repo / "packages/studyloop").mkdir(parents=True)

    def rebase(value: str) -> str:
        return str(home) + value[len(real_home) :] if value.startswith(real_home) else value

    def spec(old: installers.LinkSpec) -> installers.LinkSpec:
        return installers.LinkSpec(rebase(old.source), rebase(old.target), copy=old.copy)

    monkeypatch.setattr(installers, "_HOME", home)
    monkeypatch.setenv("GROK_HOME", str(home / ".grok"))
    monkeypatch.setattr(
        installers,
        "_TOOL_LINKS",
        {tool: tuple(spec(s) for s in specs) for tool, specs in installers._TOOL_LINKS.items()},
    )
    monkeypatch.setattr(
        installers, "_SHARED_LINKS", tuple(spec(s) for s in installers._SHARED_LINKS)
    )
    for table in ("XTILES_SKILL_LINKS", "SESSION_MEMORY_SKILL_LINKS"):
        rebased = {tool: spec(s) for tool, s in getattr(installers, table).items()}
        monkeypatch.setattr(installers, table, rebased)
    exports = {
        tool: installers._HarnessExport(Path(rebase(str(e.steering_path))), e.export_flag)
        for tool, e in installers._HARNESS_EXPORT.items()
    }
    exports["grok"] = installers._HarnessExport(home / ".grok/rules/session-db.md", "grok-only")
    monkeypatch.setattr(installers, "_HARNESS_EXPORT", exports)
    monkeypatch.setattr(installers, "uv_tool_bin_dir", lambda: None)
    monkeypatch.setattr(installers, "find_repo_root", lambda start=None: repo)

    # A stand-in `uv`: `tool list` names both tools until `tool uninstall` is logged.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f'log="{uv_log}"\n'
        'if [ "$2" = list ]; then\n'
        "  for t in studyloop agent-session-tools; do\n"
        '    grep -qx "uninstall $t" "$log" 2>/dev/null || echo "$t v0.0.0"\n'
        "  done\n"
        "  exit 0\n"
        "fi\n"
        'echo "$2 $3" >> "$log"\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    # launchctl/systemctl are never run here: the sandbox has no sweep files.
    monkeypatch.setattr(installers, "_run_capture", _refuse_schedulers)

    config.mkdir(parents=True)
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(config / "config.yaml"))
    monkeypatch.setenv("STUDYLOOP_DB", str(config / "sessions.db"))
    monkeypatch.setenv("STUDYLOOP_STATE_DIR", str(home / ".local/share/studyloop"))
    monkeypatch.setattr(core, "_state_dir", lambda: home / ".local/share/studyloop")
    (config / "config.yaml").write_text("obsidian_base: ~/Obsidian\n", encoding="utf-8")
    with closing(sqlite3.connect(config / "sessions.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO sessions VALUES (?)", [(f"s{i}",) for i in range(50)])
        conn.commit()

    for path, text in (
        (home / ".claude/settings.json", _USER_CLAUDE_SETTINGS),
        (home / ".claude.json", _USER_CLAUDE_JSON),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    touched = [Path(s.target) for s in core._link_specs()] + [config, tmp_path / "out"]
    escaping = [str(p) for p in touched if not p.resolve().is_relative_to(tmp_path)]
    assert escaping == [], f"the command would write outside the sandbox: {escaping}"
    return Box(tmp_path, home, repo, config, tmp_path / "out", uv_log)


def _refuse_schedulers(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    if Path(cmd[0]).name == "uv":
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    raise AssertionError(f"a test must not run {cmd}")


def _studyloop_links(box: Box) -> list[str]:
    return sorted(
        str(p.relative_to(box.home))
        for p in box.home.rglob("*")
        if p.is_symlink() and str(box.root) in os.readlink(p)
    )


# -- plan and consent ---------------------------------------------------------


def test_dry_run_prints_the_plan_and_changes_nothing(box: Box) -> None:
    box.install()
    before = box.snapshot()

    result = box.run("--dry-run", "--purge-data")

    assert result.exit_code == 0, result.output
    assert "Dry run: nothing was changed." in result.output
    assert str(box.home / ".agents/skills/studyloop-session-memory") in result.output
    assert "MCP server session-db" in result.output
    assert box.snapshot() == before
    assert not box.folder.exists() and not box.uv_log.exists()


def test_a_declined_prompt_changes_nothing(box: Box) -> None:
    box.install()
    before = box.snapshot()

    result = box.run(input="n\n")

    assert result.exit_code != 0
    assert box.snapshot() == before
    assert not box.uv_log.exists()


def test_purge_backups_needs_purge_data(box: Box) -> None:
    result = box.run("--purge-backups", "--yes")

    assert result.exit_code == 2
    assert "--purge-backups needs --purge-data" in result.output


# -- integrations -------------------------------------------------------------


def test_default_run_removes_integrations_and_tools_and_keeps_data(box: Box) -> None:
    box.install()
    db_before = box.db.read_bytes()

    result = box.run("--yes")

    assert result.exit_code == 0, result.output
    assert _studyloop_links(box) == []
    assert (box.home / ".claude/settings.json").read_text() == _USER_CLAUDE_SETTINGS
    assert (box.home / ".claude.json").read_text() == _USER_CLAUDE_JSON
    assert not (box.home / ".kiro/agents/study-mentor.json").exists()
    assert not (box.home / ".kiro/steering/session-db.md").exists()
    assert box.db.read_bytes() == db_before
    assert (box.config / "config.yaml").exists()
    assert box.uv_log.read_text().split("\n")[:2] == [
        "uninstall studyloop",
        "uninstall agent-session-tools",
    ]


def test_a_second_run_finds_nothing(box: Box) -> None:
    box.install()
    assert box.run("--yes").exit_code == 0

    result = box.run("--dry-run")

    assert result.exit_code == 0
    assert "Nothing of StudyLoop's is installed here." in result.output


def test_integrations_are_removed_without_a_checkout(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.install()
    monkeypatch.setattr(installers, "find_repo_root", lambda start=None: None)

    result = box.run("--yes")

    assert result.exit_code == 0, result.output
    assert _studyloop_links(box) == []
    assert (box.home / ".claude/settings.json").read_text() == _USER_CLAUDE_SETTINGS
    # Unedited mandates cannot be compared without the template, so they are kept aside.
    assert (box.folder / "kept/.kiro/steering/session-db.md").is_file()
    assert not (box.home / ".kiro/steering/session-db.md").exists()


# -- links by ownership -------------------------------------------------------


def test_a_link_from_another_checkout_is_removed(box: Box) -> None:
    other = box.root / "studyloop-hub"
    shutil.copytree(box.repo, other, symlinks=True)
    link = box.home / ".claude/agents/shared"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other / "agents/shared")

    assert box.run("--yes").exit_code == 0
    assert not link.is_symlink()


def test_a_dangling_link_into_a_deleted_checkout_is_removed(box: Box) -> None:
    link = box.home / ".kiro/skills/tutor-progress-tracker"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(box.root / "StudyLoop-old/agents/kiro/skills/tutor-progress-tracker")

    assert box.run("--yes").exit_code == 0
    assert not link.is_symlink()


def test_a_learners_own_link_and_skill_are_kept(box: Box) -> None:
    box.install()
    mine = box.root / "my-skills/note-taker"
    mine.mkdir(parents=True)
    link = box.home / ".kiro/skills/note-taker"
    link.symlink_to(mine)
    own = box.home / ".agents/skills/git-helper"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine\n", encoding="utf-8")

    assert box.run("--yes").exit_code == 0
    assert link.is_symlink() and os.readlink(link) == str(mine)
    assert (own / "SKILL.md").read_text() == "mine\n"


# -- named files are moved, not deleted ----------------------------------------


def test_a_real_skill_directory_is_moved_and_links_to_it_are_removed(box: Box) -> None:
    skill = box.home / ".agents/skills/study-mentor"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("hand made\n", encoding="utf-8")
    link = box.home / ".grok/skills/study-mentor"
    link.parent.mkdir(parents=True)
    link.symlink_to(skill)

    result = box.run("--yes")

    assert result.exit_code == 0, result.output
    assert not skill.exists() and not link.is_symlink()
    assert (box.folder / "kept/.agents/skills/study-mentor/SKILL.md").read_text() == "hand made\n"


def test_installer_backup_and_lock_files_are_moved(box: Box) -> None:
    box.install()
    agents = box.home / ".kiro/agents"
    for name in ("study-mentor.json.bak", "study-mentor.json.bak.2", "studyloop.lock"):
        (agents / name).write_text("{}", encoding="utf-8")
    (agents / "my-agent.json").write_text("{}", encoding="utf-8")

    assert box.run("--yes").exit_code == 0
    kept = sorted(p.name for p in (box.folder / "kept/.kiro/agents").iterdir())
    assert kept == ["study-mentor.json.bak", "study-mentor.json.bak.2", "studyloop.lock"]
    assert sorted(p.name for p in agents.iterdir() if p.is_file()) == ["my-agent.json"]


# -- data ----------------------------------------------------------------------


def test_purge_copies_checks_then_removes_the_data_and_keeps_earlier_backups(box: Box) -> None:
    box.install()
    (box.config / "backups").mkdir()
    (box.config / "backups/old.db").write_text("old", encoding="utf-8")
    writer = sqlite3.connect(box.db)  # held open: its row sits in the WAL
    writer.execute("INSERT INTO sessions VALUES ('in-wal')")
    writer.commit()
    try:
        result = box.run("--purge-data", "--yes")
    finally:
        writer.close()

    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(box.folder / "data/sessions.db")) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 51
    assert (box.folder / "data/config.yaml").is_file()
    assert sorted(p.name for p in box.config.iterdir()) == ["backups"]
    assert (box.config / "backups/old.db").read_text() == "old"


def test_purge_backups_removes_the_whole_config_directory(box: Box) -> None:
    (box.config / "backups").mkdir()

    assert box.run("--purge-data", "--purge-backups", "--no-backup-db", "--yes").exit_code == 0
    assert not box.config.exists() and not box.folder.exists()


def test_a_failed_copy_stops_before_anything_is_removed(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.install()
    before = box.snapshot()
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(10, 10, 0))

    result = box.run("--purge-data", "--yes")

    assert result.exit_code == 1
    assert "Nothing was removed." in result.output
    assert box.snapshot() == before
    assert not box.uv_log.exists()


def test_a_damaged_copy_is_refused(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = sqlite3.connect

    class Damaged:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str):
            assert "quick_check" in sql
            return iter([("*** in database main ***",), ("Page 3 is never used",)])

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

    def connect(target, *args, **kwargs):
        conn = real_connect(target, *args, **kwargs)
        return (
            Damaged(conn) if str(box.folder) in str(target) and "mode=ro" in str(target) else conn
        )

    monkeypatch.setattr(core.sqlite3, "connect", connect)

    with pytest.raises(core.UninstallError, match="failed its check"):
        core.backup_data(box.folder)


def test_backup_db_alone_copies_and_keeps_the_data(box: Box) -> None:
    assert box.run("--backup-db", "--yes").exit_code == 0
    assert (box.folder / "data/sessions.db").is_file() and box.db.is_file()


def test_a_config_file_in_a_shared_directory_does_not_take_the_directory(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = box.home / "dotfiles"
    shared.mkdir()
    (shared / "config.yaml").write_text("obsidian_base: ~/Obsidian\n", encoding="utf-8")
    (shared / "unrelated.txt").write_text("keep me\n", encoding="utf-8")
    monkeypatch.setenv("STUDYLOOP_CONFIG", str(shared / "config.yaml"))

    assert box.run("--purge-data", "--no-backup-db", "--yes").exit_code == 0
    assert sorted(p.name for p in shared.iterdir()) == ["unrelated.txt"]
    assert not box.db.exists()


# -- the result is checked ------------------------------------------------------


def test_a_hook_that_cannot_be_removed_is_named_and_the_rest_still_goes(box: Box) -> None:
    box.install()
    codex_hooks = installers._codex_hooks_path()
    codex_hooks.write_text('{"hooks": session-export --codex-only', encoding="utf-8")

    result = box.run("--yes")

    assert result.exit_code == 1
    assert "StudyLoop was not fully removed." in result.output
    assert f"still present: Codex SessionEnd hook in {codex_hooks}" in result.output
    assert _studyloop_links(box) == []
    assert "uninstall studyloop" in box.uv_log.read_text()


def test_a_tool_uv_cannot_remove_is_reported(box: Box) -> None:
    (box.root / "bin/uv").write_text(
        '#!/bin/sh\n[ "$2" = list ] && { echo "studyloop v0.0.0"; exit 0; }\n'
        'echo "locked" >&2; exit 1\n',
        encoding="utf-8",
    )

    result = box.run("--yes")

    assert result.exit_code == 1
    assert "uv tool uninstall studyloop: locked" in result.output
