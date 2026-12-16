"""Typed install commands for tools and agent definitions."""

from __future__ import annotations

from pathlib import Path

import click

from studyloop.cli._shared import console
from studyloop.installers import (
    _AGENT_CHOICES,
    InstallError,
    install_agent_definitions,
    install_export_sweep,
    install_workspace_tools,
    require_repo_root,
)
from studyloop.mcp.inventory import LEARNING_RECORD_TOOL, PLAN_TOOL_NAMES
from studyloop.planning.boundaries import NOT_AUTOMATIC


@click.group(name="install")
def install_group() -> None:
    """Install studyloop tools and agent definitions."""


@install_group.command(name="tools")
@click.option(
    "--repo-root",
    type=click.Path(path_type=Path, file_okay=False, dir_okay=True),
    default=None,
    help="Repository root to install from (defaults to auto-detect).",
)
@click.option("--sync/--skip-sync", default=True, show_default=True, help="Run `uv sync` first.")
@click.option(
    "--force/--no-force",
    default=True,
    show_default=True,
    help="Force reinstall uv tools.",
)
def install_tools(repo_root: Path | None, sync: bool, force: bool) -> None:
    """Install editable workspace packages as uv tools."""
    try:
        root = require_repo_root(repo_root)
        installed = install_workspace_tools(root, sync_workspace=sync, force=force)
    except InstallError as exc:
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        raise click.ClickException(f"Tool installation failed: {exc}") from exc

    console.print("[green]Installed tools:[/green] " + ", ".join(installed))


@install_group.command(name="agents")
@click.option(
    "--repo-root",
    type=click.Path(path_type=Path, file_okay=False, dir_okay=True),
    default=None,
    help="Repository root to install from (defaults to auto-detect).",
)
@click.option(
    "--tool",
    "tools",
    multiple=True,
    type=click.Choice(_AGENT_CHOICES),
    help="Install for a specific AI tool. Repeat to install multiple.",
)
@click.option("--uninstall", is_flag=True, help="Remove installed agent definitions instead.")
def install_agents(repo_root: Path | None, tools: tuple[str, ...], uninstall: bool) -> None:
    """Install or remove agent definitions for supported AI tools."""
    try:
        root = require_repo_root(repo_root)
        summary = install_agent_definitions(root, tools=list(tools) or None, uninstall=uninstall)
    except InstallError as exc:
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        action = "Agent uninstall" if uninstall else "Agent install"
        raise click.ClickException(f"{action} failed: {exc}") from exc

    action_word = "Removed" if uninstall else "Updated"
    lines = [f"{name}: {count}" for name, count in summary.items()]
    console.print(f"[green]{action_word} agent definitions.[/green]")
    for line in lines:
        console.print(f"  {line}")
    if not uninstall:
        for line in _plan_capability_lines():
            console.print(line)


@install_group.command(name="sweep")
@click.option("--uninstall", is_flag=True, help="Remove the scheduled sweep instead.")
def install_sweep(uninstall: bool) -> None:
    """Install (or remove) the scheduled session-export sweep for this machine.

    macOS: a launchd agent, com.studyloop.export-sweep, every 2 h; a
    hand-made com.sessionweaver.export-sweep job is retired. Linux: a
    systemd user timer, studyloop-export-sweep, every 2 h. The stop hooks
    still export at session end; the sweep catches what they miss.
    """
    try:
        report = install_export_sweep(uninstall=uninstall)
    except InstallError as exc:
        raise click.ClickException(str(exc)) from exc

    if uninstall:
        verb = "Removed" if report.changed else "No"
        console.print(f"[green]{verb} {report.scheduler} export sweep.[/green]")
    else:
        state = "loaded" if report.activated else "not loaded"
        verb = "Installed" if report.changed else "Already current"
        console.print(f"[green]{verb}: {report.scheduler} export sweep ({state}).[/green]")
    for path in report.files:
        # soft_wrap: a path Rich has wrapped mid-word cannot be copied.
        console.print(f"  {path}", soft_wrap=True)
    for label in report.legacy_removed:
        console.print(f"  retired legacy sweep: {label}")
    for note in report.notes:
        console.print(f"  [yellow]{note}[/yellow]")


def _plan_capability_lines() -> list[str]:
    """What the installed definitions can do with study plans — and what stays manual.

    Built from the two constants the public docs are pinned to
    (``studyloop.mcp.inventory.PLAN_TOOL_NAMES`` + ``LEARNING_RECORD_TOOL``,
    ``studyloop.planning.boundaries.NOT_AUTOMATIC``), so this text cannot claim
    a tool the server lacks or an automation the product does not have. The
    nine are *lifecycle* tools; ``record_plan_learning`` is the tenth plan-named
    tool and is named separately, as the docs count it. Which harness
    definitions attach the ``studyloop`` server is a per-harness fact the doc
    section named here states; the installer says so and does not restate it.
    """
    tools = ", ".join(PLAN_TOOL_NAMES)
    *first, last = NOT_AUTOMATIC
    boundary = ", ".join(first) + f", or {last}"
    return [
        "",
        f"[bold]Study plans:[/bold] the [cyan]studyloop[/cyan] MCP server exposes "
        f"{len(PLAN_TOOL_NAMES)} plan lifecycle tools ({tools}) plus "
        f"{LEARNING_RECORD_TOOL} to any agent process it is registered with — whether "
        "a given harness definition registers that server is per-harness; the Web UI's "
        "[bold]Plan with architect[/bold] starts a planning-purpose session.",
        f"  An active plan gives plan-aware guidance with tested ranking rules; "
        f"it does not {boundary}.",
        '  See docs/agent-install.md, "Study-plan tools over MCP".',
    ]
