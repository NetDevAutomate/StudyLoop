"""Remove StudyLoop from one machine: the logic behind ``studyloop uninstall``.

``studyloop install agents --uninstall`` undoes one install step, for the
harnesses it detects, from the checkout it is run in. This module removes
StudyLoop: every release harness, with or without a source checkout, then the
learner's data when asked, then the two uv tools.

The work is split so the command can show a plan first and check the result
last: :func:`build_plan` reads and changes nothing, :func:`backup_data` writes
only into the uninstall folder, :func:`apply` does the removal, and a second
:func:`build_plan` is the check (see :meth:`Plan.owned`).

Every path is read through :mod:`studyloop.installers` at call time, never
copied at import, so the installer's tables stay the one description of what
StudyLoop writes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from studyloop import installers, settings

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable, Iterable

    CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]

#: The uv tools `scripts/install.sh` installs, in the order they are removed.
TOOLS = ("studyloop", "agent-session-tools")

#: Suffixes the installer (``.bak``, ``.bak.N``) and kiro-cli (``.lock``) put
#: beside a managed file.
_SIDE_SUFFIX = re.compile(r"(\.bak(\.\d+)?|\.lock)$")

#: Harness directories an older layout or a hand install linked into, beyond
#: the parents of today's link targets. Relative to the home directory.
_EXTRA_DIRS = (
    ".agents",
    ".agents/skills",
    ".claude/agents",
    ".claude/skills",
    ".codex/skills",
    ".config/opencode/agents",
    ".config/opencode/plugins",
    ".config/opencode/skills",
    ".kiro/agents",
    ".kiro/skills",
    ".pi/agent/skills",
)


class UninstallError(RuntimeError):
    """The uninstall cannot go on; nothing after the failing step was done."""


@dataclass(frozen=True, slots=True)
class Plan:
    """What is on this machine and what a run would do with it."""

    links: tuple[Path, ...]  # deleted: they lead into a StudyLoop agents tree
    files: tuple[Path, ...]  # deleted: written by StudyLoop and unedited
    set_aside: tuple[Path, ...]  # moved to <folder>/kept: a StudyLoop name is not proof
    config_entries: tuple[str, ...]  # hooks, MCP servers and the status line, in harness files
    schedulers: tuple[Path, ...]  # the export sweep's launchd or systemd files
    data: tuple[Path, ...]  # removed only by a purge
    backups: Path | None  # earlier backups; removed only with --purge-backups
    tools: tuple[str, ...]
    untouched: tuple[str, ...]  # StudyLoop-related things this command never removes

    def owned(self, *, data: bool = False, backups: bool = False) -> list[str]:
        """Everything a run removes, as printable lines; empty after a clean run."""
        paths: list[Path] = [*self.links, *self.files, *self.set_aside, *self.schedulers]
        if data:
            paths += self.data
        if backups and self.backups is not None:
            paths.append(self.backups)
        return [str(p) for p in paths] + [
            *self.config_entries,
            *(f"uv tool {t}" for t in self.tools),
        ]


# ---------------------------------------------------------------------------
# Links and files in the harness directories
# ---------------------------------------------------------------------------


def home() -> Path:
    """The home directory the installer writes under."""
    return installers._HOME


def _link_specs() -> list[installers.LinkSpec]:
    specs = [*installers._SHARED_LINKS]
    for tool_specs in installers._TOOL_LINKS.values():
        specs += tool_specs
    specs += installers.XTILES_SKILL_LINKS.values()
    specs += installers.SESSION_MEMORY_SKILL_LINKS.values()
    return specs


def _entry(path: Path) -> Path:
    """*path* with its directory resolved and its own name kept.

    ``~/.claude/skills`` can itself be a link to the hub, so one entry is
    reachable under two spellings; this gives both the same key without
    following the entry, which may be the link under inspection.
    """
    return path.parent.resolve() / path.name


def _scan_dirs() -> list[Path]:
    base = home()
    grok = installers._grok_home()
    candidates = {Path(spec.target).expanduser().parent for spec in _link_specs()}
    candidates |= {base / rel for rel in _EXTRA_DIRS}
    candidates |= {grok / "skills"}
    candidates |= {spec.steering_path.parent for spec in installers._HARNESS_EXPORT.values()}
    return sorted({d.resolve() for d in candidates if d.is_dir()})


def _link_target(link: Path) -> Path:
    """Where *link* points, one hop, absolute and normalised, links not followed."""
    target = Path(os.readlink(link))
    if not target.is_absolute():
        target = link.parent / target
    return Path(os.path.normpath(target))


def _in_studyloop_tree(path: Path) -> bool:
    """True when *path* lies in the ``agents/`` tree of a StudyLoop checkout.

    *path* itself need not exist: a definition a later release deleted leaves a
    dangling link into a checkout that is still there. When the checkout is
    gone too, its directory name is the only evidence left.
    """
    parts = path.parts
    for index in range(1, len(parts)):
        if parts[index] != "agents":
            continue
        root = Path(*parts[:index])
        if (root / "agents/manifest.json").is_file() and (root / "packages/studyloop").is_dir():
            return True
        if not root.exists() and root.name.lower().startswith("studyloop"):
            return True
    return False


def _is_mandate(path: Path) -> bool:
    try:
        return installers._MANDATE_SENTINEL in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _unedited_mandate(path: Path, repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    for spec in installers._HARNESS_EXPORT.values():
        if _entry(spec.steering_path) != path:
            continue
        try:
            return path.read_text(encoding="utf-8") == installers._render_mandate(
                repo_root, spec.export_flag
            )
        except OSError:
            return False
    return False


def _classify(repo_root: Path | None) -> tuple[list[Path], list[Path], list[Path]]:
    """``(links, files, set_aside)`` found in the harness directories."""
    specs = _link_specs()
    managed = {_entry(Path(spec.target).expanduser()) for spec in specs}
    copies = {_entry(Path(spec.target).expanduser()) for spec in specs if spec.copy}
    names = {p.name for p in managed if "study" in p.name.lower() or "socratic" in p.name.lower()}
    mandate_names = {spec.steering_path.name for spec in installers._HARNESS_EXPORT.values()}
    # kiro-cli keeps `<agent>.lock` beside `<agent>.json`.
    lock_stems = {Path(name).stem for name in names if name.endswith(".json")}

    entries = [entry for directory in _scan_dirs() for entry in sorted(directory.iterdir())]
    files: list[Path] = []
    set_aside: list[Path] = []
    for entry in entries:
        if entry.is_symlink():
            continue
        base = _SIDE_SUFFIX.sub("", entry.name)
        if base in mandate_names and entry.is_file() and _is_mandate(entry):
            (files if _unedited_mandate(entry, repo_root) else set_aside).append(entry)
        elif base in names or (entry.suffix == ".lock" and base in lock_stems):
            ours = (
                entry in copies and entry.is_file() and installers._agent_name(entry) == entry.stem
            )
            (files if ours else set_aside).append(entry)

    # The status-line script sits in ~/.claude itself, which is not scanned.
    claude = home() / ".claude"
    shipped = repo_root / "agents/claude/study-statusline.sh" if repo_root else None
    for script in sorted(claude.glob("study-statusline.sh*")) if claude.is_dir() else []:
        if script.is_symlink() or not script.is_file():
            continue
        same = (
            script.name == "study-statusline.sh"
            and shipped is not None
            and shipped.is_file()
            and script.read_bytes() == shipped.read_bytes()
        )
        (files if same else set_aside).append(script)

    # A link is ours by where it leads; a link to something this run takes away
    # goes with it, so repeat until no more are found.
    going = set(files) | set(set_aside)
    pending = [entry for entry in entries if entry.is_symlink()]
    links: list[Path] = []
    found = True
    while found:
        found = False
        for link in list(pending):
            target = _link_target(link)
            dangling_ours = not link.exists() and link in managed
            if _in_studyloop_tree(target) or _entry(target) in going or dangling_ours:
                links.append(link)
                going.add(link)
                pending.remove(link)
                found = True
    return sorted(links), sorted(files), sorted(set_aside)


# ---------------------------------------------------------------------------
# Entries inside harness configuration files
# ---------------------------------------------------------------------------


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _servers(path: Path, key: str) -> Iterable[str]:
    raw = _read(path)
    if not raw:
        return ()
    try:
        data = tomllib.loads(raw) if path.suffix == ".toml" else json.loads(raw)
    except ValueError:
        # Unparseable: fall back to the text, so a leftover is still reported.
        return [name for name in installers._MCP_SERVERS if name in raw]
    servers = data.get(key) if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else ()


def _config_entries() -> list[str]:
    base = home()
    settings_json = base / ".claude/settings.json"
    found: list[str] = []
    hooks = (
        ("Claude Stop hook", settings_json, installers._HOOK_SENTINEL),
        ("Codex SessionEnd hook", installers._codex_hooks_path(), installers._CODEX_HOOK_SENTINEL),
        ("Grok SessionEnd hook", installers._grok_hooks_path(), installers._GROK_HOOK_SENTINEL),
    )
    found += [f"{label} in {path}" for label, path, sentinel in hooks if sentinel in _read(path)]

    try:
        status_line = json.loads(_read(settings_json) or "{}").get("statusLine")
    except (ValueError, AttributeError):
        status_line = None
    if isinstance(status_line, dict) and installers._claude_statusline_is_ours(
        status_line.get("command"), base / ".claude/study-statusline.sh"
    ):
        found.append(f"Claude status line in {settings_json}")

    sections = {"claude": "mcpServers", "kiro": "mcpServers", "opencode": "mcp"}
    sections["codex"] = "mcp_servers"
    for tool, key in sections.items():
        path = installers._mcp_config_path(tool)
        present = _servers(path, key)
        found += [
            f"MCP server {name} in {path}" for name in installers._MCP_SERVERS if name in present
        ]

    grok = shutil.which("grok")
    for item in (installers._grok_mcp_list(grok) or []) if grok else []:
        name = item.get("name") if isinstance(item, dict) else None
        if name in installers._MCP_SERVERS:
            found.append(f"MCP server {name} registered with grok")
    antigravity = installers._antigravity_registered_servers()
    found += [
        f"MCP server {name} registered with agy"
        for name in installers._MCP_SERVERS
        if installers._antigravity_owned_entry(name, antigravity)
    ]
    return found


def _scheduler_files() -> tuple[list[Path], list[str]]:
    """The sweep's own files, and StudyLoop-named units this command leaves alone."""
    state = installers.export_sweep_state()
    files = [path for path in state.files if path.exists()]
    files += [installers._launchd_plist_path(label) for label in state.legacy_present]
    owned = set(state.files) | set(files)
    others: list[str] = []
    for directory in (installers._launchd_plist_path().parent, installers._systemd_unit_dir()):
        if directory.is_dir():
            others += [
                f"{unit} (not installed by StudyLoop's installer)"
                for unit in sorted(directory.glob("*studyloop*"))
                if unit not in owned
            ]
    return files, others


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


def config_dir() -> Path:
    return settings.get_config_dir()


def _state_dir() -> Path:
    try:
        return settings.get_state_dir()
    except Exception:  # a broken config must not stop an uninstall
        return settings.DEFAULT_STATE_DIR


def _database_files() -> list[Path]:
    """``sessions.db`` and the files SQLite and the exporter keep beside it."""
    database = settings.get_db_path()
    if not database.parent.is_dir():
        return []
    return sorted(database.parent.glob(f"{database.name}*")) + sorted(
        database.parent.glob(f"{database.stem}.vec.db*")
    )


def _data_paths(*, purge_backups: bool) -> tuple[list[Path], Path | None]:
    """What a purge removes, and the earlier-backups directory when there is one.

    A whole directory goes only when it is named ``studyloop``:
    ``STUDYLOOP_CONFIG`` can point the config file at any directory, a home
    directory included.
    """
    paths: list[Path] = []
    config = config_dir()
    backups = config / "backups"
    if config.name == "studyloop" and config.is_dir():
        if purge_backups or not backups.exists():
            paths.append(config)
        else:
            paths += sorted(child for child in config.iterdir() if child != backups)
    else:
        config_file = settings.get_config_path()
        paths += [path for path in (config_file, config / "review.db") if path.exists()]
    paths += [db for db in _database_files() if not any(db.is_relative_to(p) for p in paths)]
    for directory in (_state_dir(), home() / ".cache/studyloop"):
        if directory.name == "studyloop" and directory.is_dir():
            paths.append(directory)
    return paths, backups if backups.is_dir() else None


def size_of(path: Path) -> int:
    """Bytes held by *path*: a file, or everything under a directory."""
    if path.is_symlink() or not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def backup_data(folder: Path) -> list[Path]:
    """Copy the databases and the config into ``<folder>/data`` and check the copy.

    Raises :class:`UninstallError`, having changed nothing outside *folder*,
    when free space is short, a copy fails or SQLite reports damage. A
    database is copied through SQLite's backup API so committed pages still in
    the WAL are included; ``quick_check`` reports damage as rows, so the rows
    are read.
    """
    config = config_dir()
    sources = [settings.get_db_path(), config / "review.db", settings.get_config_path()]
    sources = [path for path in dict.fromkeys(sources) if path.is_file()]
    if not sources:
        return []
    if folder.resolve().is_relative_to(config.resolve()):
        raise UninstallError(
            f"The backup folder {folder} is inside {config}, which a purge removes"
        )
    needed = sum(size_of(p) + size_of(p.with_name(p.name + "-wal")) for p in sources)
    existing = next(p for p in (folder, *folder.parents) if p.exists())
    free = shutil.disk_usage(existing).free
    if free < needed * 1.1:
        raise UninstallError(
            f"The backup needs about {needed / 1e9:.1f} GB and {existing} has "
            f"{free / 1e9:.1f} GB free; pass --backup-dir on a larger disk"
        )
    target = folder / "data"
    target.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)  # the copy holds conversation text
    written: list[Path] = []
    for source in sources:
        copy = target / source.name
        try:
            if _is_sqlite(source):
                uri = source.resolve().as_uri() + "?mode=ro"
                with (
                    closing(sqlite3.connect(uri, uri=True)) as src,
                    closing(sqlite3.connect(copy)) as dst,
                ):
                    src.backup(dst)
                with closing(
                    sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True)
                ) as conn:
                    rows = [row[0] for row in conn.execute("PRAGMA quick_check")]
                if rows != ["ok"]:
                    raise UninstallError(f"The copy of {source} failed its check: {rows[:3]}")
            else:
                shutil.copy2(source, copy)
        except (OSError, sqlite3.Error) as exc:
            raise UninstallError(f"Could not copy {source} to {copy}: {exc}") from exc
        written.append(copy)
    return written


# ---------------------------------------------------------------------------
# Plan and apply
# ---------------------------------------------------------------------------


def installed_tools(run: CommandRunner) -> list[str]:
    uv = shutil.which("uv")
    if uv is None:
        return []
    listed = {
        line.split()[0]
        for line in run([uv, "tool", "list"]).stdout.splitlines()
        if line[:1].isalnum()
    }
    return [tool for tool in TOOLS if tool in listed]


def build_plan(*, purge_backups: bool = False, run: CommandRunner | None = None) -> Plan:
    """Read this machine and say what a run would do. Changes nothing."""
    repo_root = installers.find_repo_root()
    links, files, set_aside = _classify(repo_root)
    schedulers, other_units = _scheduler_files()
    data, backups = _data_paths(purge_backups=purge_backups)
    untouched = [
        "your Obsidian vault and study notes",
        "the session hub's PostgreSQL data, if you run a hub",
        *([f"the source checkout at {repo_root}"] if repo_root else []),
        *other_units,
    ]
    return Plan(
        links=tuple(links),
        files=tuple(files),
        set_aside=tuple(set_aside),
        config_entries=tuple(_config_entries()),
        schedulers=tuple(schedulers),
        data=tuple(data),
        backups=backups,
        tools=tuple(installed_tools(run or installers._run_capture)),
        untouched=tuple(untouched),
    )


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _set_aside(path: Path, folder: Path) -> None:
    base = home().resolve()
    below = path.relative_to(base) if path.is_relative_to(base) else Path(*path.parts[1:])
    destination = folder / "kept" / below
    destination.parent.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    shutil.move(
        str(path),
        str(installers._backup_path(destination) if destination.exists() else destination),
    )


def remove_integrations(plan: Plan, folder: Path, *, run: CommandRunner | None = None) -> list[str]:
    """Remove hooks, MCP entries, the status line, the sweep, links and files.

    Each step is tried even when an earlier one failed; the failures are
    returned, and whatever they left behind shows up in the next plan.
    """
    base = home()
    steps: list[Callable[[], object]] = [
        lambda: installers.install_claude_stop_hook(uninstall=True),
        lambda: installers.install_codex_session_end_hook(uninstall=True),
        lambda: installers.install_grok_session_end_hook(uninstall=True),
        lambda: installers._remove_claude_statusline(
            base / ".claude/settings.json", base / ".claude/study-statusline.sh"
        ),
        *(
            (lambda tool=tool: installers.unregister_mcp_servers([tool]))
            for tool in installers._MCP_HARNESSES
        ),
    ]
    if plan.schedulers:
        steps.append(lambda: installers.install_export_sweep(uninstall=True, runner=run))
    steps += [
        (lambda path=path: _remove(path)) for path in (*plan.schedulers, *plan.links, *plan.files)
    ]
    steps += [(lambda path=path: _set_aside(path, folder)) for path in plan.set_aside]
    failures: list[str] = []
    for step in steps:
        try:
            step()
        except (installers.InstallError, OSError) as exc:
            failures.append(str(exc))
    return failures


def purge_data(plan: Plan, *, purge_backups: bool) -> list[str]:
    failures: list[str] = []
    targets = [*plan.data, *([plan.backups] if purge_backups and plan.backups else [])]
    for path in targets:
        try:
            _remove(path)
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    return failures


def remove_tools(plan: Plan, run: CommandRunner | None = None) -> list[str]:
    """``uv tool uninstall`` for each installed tool. Call it last: it deletes
    the environment this process runs from."""
    uv = shutil.which("uv")
    if not plan.tools or uv is None:
        return []
    runner = run or installers._run_capture
    failures: list[str] = []
    for tool in plan.tools:
        done = runner([uv, "tool", "uninstall", tool])
        if done.returncode != 0:
            failures.append(f"uv tool uninstall {tool}: {done.stderr.strip() or done.returncode}")
    return failures


__all__ = [
    "TOOLS",
    "Plan",
    "UninstallError",
    "backup_data",
    "build_plan",
    "config_dir",
    "home",
    "installed_tools",
    "purge_data",
    "remove_integrations",
    "remove_tools",
    "size_of",
]
