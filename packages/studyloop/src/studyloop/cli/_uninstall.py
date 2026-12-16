"""``studyloop uninstall``: remove StudyLoop from this machine.

Prints with ``click.echo`` only. The last step deletes the environment this
process runs from, and Rich imports modules on first use.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import click

from studyloop import uninstall as core


def _section(title: str, lines: list[str]) -> None:
    if not lines:
        return
    click.secho(f"\n{title} ({len(lines)})", bold=True)
    for line in lines:
        click.echo(f"  {line}")


def _sized(path: Path) -> str:
    return f"{path}  ({core.size_of(path) / 1e6:,.1f} MB)"


def _print_plan(
    plan: core.Plan, *, folder: Path, backup: bool, purge: bool, purge_backups: bool
) -> None:
    _section("Remove: links into a StudyLoop agents tree", [str(p) for p in plan.links])
    _section("Remove: files StudyLoop wrote", [str(p) for p in plan.files])
    _section(f"Move to {folder / 'kept'}", [str(p) for p in plan.set_aside])
    _section("Remove from harness settings", list(plan.config_entries))
    _section("Remove: scheduled export sweep", [str(p) for p in plan.schedulers])
    if backup:
        _section(f"Copy first, into {folder / 'data'}", ["sessions.db, review.db, config.yaml"])
    data = [_sized(p) for p in plan.data]
    _section("Remove: your data" if purge else "Keep: your data (--purge-data removes it)", data)
    if plan.backups is not None:
        keep = "Remove: earlier backups" if purge_backups else "Keep: earlier backups"
        _section(keep, [_sized(plan.backups)])
    _section("Remove last: uv tools", list(plan.tools))
    _section("Never touched", list(plan.untouched))


@click.command()
@click.option("--dry-run", is_flag=True, help="Print the plan and change nothing.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@click.option(
    "--purge-data",
    is_flag=True,
    help="Also remove the config, the session database and StudyLoop's state.",
)
@click.option(
    "--purge-backups",
    is_flag=True,
    help="With --purge-data: also remove the earlier backups in the config directory.",
)
@click.option(
    "--backup-db/--no-backup-db",
    default=None,
    help="Copy the databases and config before removing anything. Default with --purge-data.",
)
@click.option(
    "--backup-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Folder for the copy and for files moved aside. Default: ~/studyloop-uninstall-<time>.",
)
def uninstall(
    dry_run: bool,
    yes: bool,
    purge_data: bool,
    purge_backups: bool,
    backup_db: bool | None,
    backup_dir: Path | None,
) -> None:
    """Remove StudyLoop from this machine.

    Removes StudyLoop's agent definitions, skills, hooks, MCP servers, status
    line and scheduled export from every supported harness, then the two uv
    tools. Your data stays unless you pass --purge-data, which first writes a
    checked copy of the session database.
    """
    if purge_backups and not purge_data:
        raise click.UsageError("--purge-backups needs --purge-data")
    backup = purge_data if backup_db is None else backup_db
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = (backup_dir or core.home() / f"studyloop-uninstall-{stamp}").expanduser()

    plan = core.build_plan(purge_backups=purge_backups)
    _print_plan(plan, folder=folder, backup=backup, purge=purge_data, purge_backups=purge_backups)
    todo = plan.owned(data=purge_data, backups=purge_backups)
    if not todo and not backup:
        click.echo("\nNothing of StudyLoop's is installed here.")
        return
    if dry_run:
        click.echo("\nDry run: nothing was changed.")
        return
    if not yes:
        click.confirm("\nRemove StudyLoop as listed above?", abort=True)

    if backup:
        click.echo("\nCopying and checking the databases (a large database takes minutes)...")
        try:
            copies = core.backup_data(folder)
        except core.UninstallError as exc:
            raise click.ClickException(f"{exc}\nNothing was removed.") from exc
        for copy in copies:
            click.echo(f"  {copy}")

    failures = core.remove_integrations(plan, folder)
    if purge_data:
        failures += core.purge_data(plan, purge_backups=purge_backups)
    # The check runs before the tools go: it needs this environment.
    left = core.build_plan(purge_backups=purge_backups)
    remaining = [
        line
        for line in left.owned(data=purge_data, backups=purge_backups)
        if not line.startswith("uv tool ")
    ]
    failures += core.remove_tools(plan)

    if plan.set_aside:
        click.echo(f"\nMoved aside, not deleted: {folder / 'kept'}")
    if failures or remaining:
        click.secho("\nStudyLoop was not fully removed.", bold=True, err=True)
        for line in (*failures, *(f"still present: {item}" for item in remaining)):
            click.echo(f"  {line}", err=True)
        raise SystemExit(1)
    click.echo("\nStudyLoop is removed. Restart any open coding-agent sessions.")
