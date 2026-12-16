#!/usr/bin/env python3
"""Query exported sessions from SQLite database — CLI entry points only."""

import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from agent_session_tools.context.scope import visibility_sql, ScopeError

from agent_session_tools.profiles import (
    BUILTIN_PROFILES,
    create_profile,
    delete_profile,
    get_profiles_dir,
    list_profiles,
    load_profile,
)
from agent_session_tools.query_logic import (
    check_size,
    continue_session,
    export_context,
    get_connection,
    get_default_db_path,
    list_sessions,
    search,
    show_session,
    stats,
)

# Create Typer app with completion support
app = typer.Typer(
    name="session-query",
    help="Query and search session database.",
    add_completion=True,
    rich_markup_mode="rich",
)

# Sub-app for profiles
profiles_app = typer.Typer(help="Manage export profiles/templates")
app.add_typer(profiles_app, name="profiles")

# Global database path option
db_option = typer.Option("-d", "--db", help="Database path (default: from config)")


def _resolve_write_session_id(conn, session_id: str) -> str:
    """Resolve a session ID for write commands without allowing ambiguous matches."""
    visible, params = visibility_sql(conn, "s.id")
    exact = conn.execute(
        "SELECT id FROM sessions s WHERE id = ? AND " + visible, (session_id, *params)
    ).fetchone()
    if exact:
        return exact[0]

    matches = conn.execute(
        "SELECT id FROM sessions s WHERE id LIKE ? AND "
        + visible
        + " ORDER BY id LIMIT 11",
        (f"{session_id}%", *params),
    ).fetchall()

    if not matches:
        print(f"❌ Session not found: {session_id}")
        raise typer.Exit(1)

    if len(matches) > 1:
        print(f"❌ Ambiguous session ID: {session_id}")
        print("   Matches:")
        for row in matches[:10]:
            print(f"   - {row[0]}")
        if len(matches) > 10:
            print("   - ...")
        print("   Use a longer prefix or the full session ID.")
        raise typer.Exit(1)

    return matches[0][0]


# ==================== Main Commands ====================


@app.command("search")
@app.command("search-cmd", hidden=True)
def search_cmd(
    query: Annotated[
        str,
        typer.Argument(
            help=(
                "Search query: a plain sentence, or explicit FTS5 via uppercase "
                "AND/OR/NOT/NEAR or an 'fts:' prefix"
            )
        ),
    ],
    db: Annotated[Path | None, db_option] = None,
    limit: Annotated[int, typer.Option("-n", "--limit", help="Max results")] = 10,
    since: Annotated[
        str | None,
        typer.Option(help="Filter by date (YYYY-MM-DD or last-week/last-month)"),
    ] = None,
    before: Annotated[
        str | None, typer.Option(help="Filter by date (YYYY-MM-DD)")
    ] = None,
    output_format: Annotated[
        str, typer.Option("--output-format", help="Output format")
    ] = "table",
    project: Annotated[
        str | None,
        typer.Option(
            "--project", help="Project name or full path with configured aliases"
        ),
    ] = None,
    local_only: Annotated[
        bool,
        typer.Option(
            "--local-only",
            help="Search only the local DB (skip the full-history DB)",
        ),
    ] = False,
) -> None:
    """Full-text search across message content.

    A plain sentence is safe: lowercase words -- including "and", "or", "not" --
    are searched as words, and punctuation cannot break the query. FTS5 syntax
    is explicit only: an uppercase AND / OR / NOT / NEAR, or an "fts:" prefix
    (fts:docker NEAR/5 build). Double-quoted spans stay phrases.

    Every run reports how it searched (plan, terms, whether it widened), so an
    empty result says why. --output-format json emits the same rows as the MCP
    session_search tool, plus rank and tier, under a "rows" key.

    Federated by default: when a full-history DB is configured
    (database.full_db_path) and reachable, results include pruned history,
    tagged [full]. Falls back to local-only when the volume is unmounted.
    """
    conn = get_connection(db)
    search(
        conn,
        query,
        limit,
        since,
        before,
        output_format,
        include_full=not local_only,
        project=project,
    )
    conn.close()


@app.command("list")
def list_cmd(
    db: Annotated[Path | None, db_option] = None,
    source: Annotated[
        str | None,
        typer.Option(
            "-s",
            "--source",
            help=(
                "Filter by source (kiro_cli, codex, claude_code, opencode, pi, "
                "grok, or antigravity_cli); a retired source is hidden unless "
                "named here"
            ),
        ),
    ] = None,
    limit: Annotated[int, typer.Option("-n", "--limit", help="Max results")] = 20,
    full: Annotated[
        bool, typer.Option("-f", "--full", help="Show full session IDs")
    ] = False,
    since: Annotated[
        str | None,
        typer.Option(help="Filter by date (YYYY-MM-DD or last-week/last-month)"),
    ] = None,
    before: Annotated[
        str | None, typer.Option(help="Filter by date (YYYY-MM-DD)")
    ] = None,
    output_format: Annotated[
        str, typer.Option("--output-format", help="Output format")
    ] = "table",
) -> None:
    """List recent sessions."""
    conn = get_connection(db)
    list_sessions(conn, source, limit, since, before, output_format, full)
    conn.close()


@app.command()
def show(
    session_id: Annotated[str, typer.Argument(help="Session ID to show")],
    db: Annotated[Path | None, db_option] = None,
) -> None:
    """Show full session conversation."""
    conn = get_connection(db)
    show_session(conn, session_id)
    conn.close()


@app.command()
def stats_cmd(
    db: Annotated[Path | None, db_option] = None,
    tui: Annotated[bool, typer.Option("--tui", help="Use Rich TUI formatting")] = False,
) -> None:
    """Show database statistics."""
    conn = get_connection(db)
    stats(conn, tui)
    conn.close()


@app.command()
def context(
    session_id: Annotated[str, typer.Argument(help="Session ID to export")],
    db: Annotated[Path | None, db_option] = None,
    profile: Annotated[
        str | None,
        typer.Option(help="Use an export profile (e.g., quick-resume, code-focused)"),
    ] = None,
    format_type: Annotated[
        str | None,
        typer.Option(
            "--format",
            help="Output format (markdown, xml, compressed, summary, context-only)",
        ),
    ] = None,
    max_tokens: Annotated[
        int | None, typer.Option("--max-tokens", help="Limit output to N tokens")
    ] = None,
    last: Annotated[
        int | None, typer.Option("--last", help="Only export last N messages")
    ] = None,
    include_tools: Annotated[
        bool, typer.Option("--include-tools", help="Include tool use/results")
    ] = False,
    only_code: Annotated[
        bool, typer.Option("--only-code", help="Only messages with code blocks")
    ] = False,
) -> None:
    """Export session context for reuse."""
    conn = get_connection(db)
    export_context(
        conn,
        session_id,
        format_type or "compressed",
        max_tokens,
        last,
        include_tools,
        only_code,
        profile,
    )
    conn.close()


@app.command("continue")
def continue_cmd(
    session_id: Annotated[str, typer.Argument(help="Session ID to continue")],
    db: Annotated[Path | None, db_option] = None,
    continuation_type: Annotated[
        str,
        typer.Option("--type", help="Continuation type (resume, branch, summarize)"),
    ] = "resume",
    max_tokens: Annotated[
        int, typer.Option("--max-tokens", help="Max tokens for context")
    ] = 8000,
    copy: Annotated[
        bool, typer.Option("--copy", help="Copy to clipboard (requires pyperclip)")
    ] = False,
) -> None:
    """Generate continuation context for resuming work."""
    conn = get_connection(db)
    continue_session(conn, session_id, continuation_type, max_tokens, copy)
    conn.close()


def _annotation_connection(db, *, write=False):
    if write:
        from agent_session_tools.context.records import connect

        return connect(db or get_default_db_path())
    return get_connection(db)


def _annotation_error(exc):
    print(f"❌ {exc}")
    raise typer.Exit(1) from exc


@app.command()
def tag(
    session_id: Annotated[str, typer.Argument(help="Session ID")],
    db: Annotated[Path | None, db_option] = None,
    add: Annotated[list[str] | None, typer.Option("--add", help="Tags to add")] = None,
    remove: Annotated[
        list[str] | None, typer.Option("--remove", help="Tags to remove")
    ] = None,
) -> None:
    """Manage versioned tag reports owned by the native session."""
    from agent_session_tools.context import annotations
    from agent_session_tools.context.records import policy_guard
    from agent_session_tools.context.response import read_boundary
    from agent_session_tools.context.scope import ScopeError
    from agent_session_tools.context.store import ContextStore

    conn = _annotation_connection(db, write=bool(add or remove))
    try:
        if add or remove:
            with ContextStore(conn)._atomic(), policy_guard(conn):
                resolved = _resolve_write_session_id(conn, session_id)
                state = annotations.snapshot(
                    conn, resolved, "tags", include_history=False
                )
                tags = {t for value in annotations.values(state) for t in value["tags"]}
                tags.update(add or [])
                tags.difference_update(remove or [])
                annotations.write(
                    conn, resolved, "tags", {"tags": sorted(tags)}, expected=state
                )
            print(f"✅ Tags saved for {resolved[:20]}...")
            print(f"🏷️  Current tags: {', '.join(sorted(tags)) or '(none)'}")
        else:
            with read_boundary():
                resolved = _resolve_write_session_id(conn, session_id)
                state = annotations.snapshot(
                    conn, resolved, "tags", include_history=False
                )
                variants = annotations.values(state)
                lines = [", ".join(value["tags"]) or "(none)" for value in variants]
                output = "\n".join(lines) or "No tags set"
                if len(variants) > 1:
                    output = (
                        "Conflicting current tag reports (no automatic winner):\n"
                        + output
                    )
            print(output)
    except (ScopeError, ValueError, sqlite3.Error) as exc:
        _annotation_error(exc)
    finally:
        conn.rollback()
        conn.close()


@app.command()
def note(
    session_id: Annotated[str, typer.Argument(help="Session ID")],
    db: Annotated[Path | None, db_option] = None,
    text: Annotated[
        str | None, typer.Option("--text", help="New reported note text")
    ] = None,
    edit: Annotated[bool, typer.Option("--edit", help="Edit note in $EDITOR")] = False,
    history: Annotated[
        bool, typer.Option("--history", help="Inspect bounded version history")
    ] = False,
) -> None:
    """Read or correct session notes; source ownership is not native evidence."""
    from agent_session_tools.context import annotations
    from agent_session_tools.context.records import policy_guard
    from agent_session_tools.context.response import read_boundary
    from agent_session_tools.context.scope import ScopeError
    from agent_session_tools.context.store import ContextStore, _json

    if sum((text is not None, edit, history)) > 1:
        raise typer.BadParameter("Choose one of --text, --edit or --history")
    conn = _annotation_connection(db, write=text is not None or edit)
    temporary = None
    try:
        expected = None
        if edit:
            with read_boundary():
                resolved = _resolve_write_session_id(conn, session_id)
                expected = annotations.snapshot(conn, resolved, include_history=False)
                variants = annotations.values(expected)
                if len(variants) > 1:
                    raise ScopeError(
                        "Conflicting notes: inspect --history and use --text to record a correction"
                    )
                original = variants[0]["notes"] if variants else ""
            # No database lock is held while the external editor is open.
            conn.rollback()
            conn.close()
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".md", delete=False
            ) as tmp:
                temporary = tmp.name
                tmp.write(original)
            import shlex

            subprocess.run(
                [*shlex.split(os.environ.get("EDITOR") or "nano"), temporary],
                check=True,
            )
            text = Path(temporary).read_text().strip()
            conn = _annotation_connection(db, write=True)
        if text is not None:
            with ContextStore(conn)._atomic(), policy_guard(conn):
                resolved = _resolve_write_session_id(conn, session_id)
                annotations.write(
                    conn, resolved, "note", {"notes": text}, expected=expected
                )
            print(f"✅ Note saved for {resolved[:20]}...")
        else:
            with read_boundary():
                resolved = _resolve_write_session_id(conn, session_id)
                if history:
                    output = _json(annotations.view(conn, resolved))
                else:
                    variants = annotations.values(
                        annotations.snapshot(conn, resolved, include_history=False)
                    )
                    output = (
                        "\n\n---\n\n".join(value["notes"] for value in variants)
                        or "No note found"
                    )
                    if len(variants) > 1:
                        output = (
                            "Conflicting current note reports (no automatic winner):\n"
                            + output
                        )
            print(output)
    except (
        ScopeError,
        ValueError,
        sqlite3.Error,
        subprocess.CalledProcessError,
        OSError,
    ) as exc:
        _annotation_error(exc)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
        # An editor exception may occur after the original connection closed.
        try:
            conn.rollback()
        except sqlite3.ProgrammingError:
            pass
        conn.close()


@app.command("check-size")
def check_size_cmd(
    db: Annotated[Path | None, db_option] = None,
) -> None:
    """Check database size against thresholds."""
    db_path = db if db else get_default_db_path()
    exit_code = check_size(db_path)
    raise typer.Exit(exit_code)


# ==================== Profiles Sub-App ====================


@profiles_app.command("list")
def profiles_list() -> None:
    """List available profiles."""
    items = list_profiles()
    if not items:
        print("No profiles found.")
        return

    print("Available profiles:")
    for p in items:
        name = p.get("name", "")
        origin = p.get("origin", "unknown")
        desc = p.get("description", "")
        suffix = f" ({origin})"
        print(f"  - {name}{suffix}: {desc}")


@profiles_app.command()
def show_profile(
    name: Annotated[str, typer.Argument(help="Profile name")],
) -> None:
    """Show a profile (expanded)."""
    try:
        p = load_profile(name)
    except Exception as e:
        print(f"❌ {e}")
        raise typer.Exit(1) from None

    print(f"Name: {p.get('name')}")
    print(f"Description: {p.get('description', '')}")
    print(f"Format: {p.get('format', 'template')}")
    print(f"Defaults: {json.dumps(p.get('defaults', {}), indent=2)}")
    print("\nTemplate:\n")
    print(p.get("template", ""))


@profiles_app.command()
def create(
    name: Annotated[str, typer.Argument(help="New profile name")],
    from_profile: Annotated[
        str | None, typer.Option("--from", help="Base profile to copy from")
    ] = None,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Overwrite if exists")
    ] = False,
    edit: Annotated[
        bool, typer.Option("--edit", help="Open the profile in $EDITOR after creation")
    ] = False,
) -> None:
    """Create a new custom profile."""
    try:
        path = create_profile(name, base=from_profile, overwrite=overwrite)
    except Exception as e:
        print(f"❌ Failed to create profile: {e}")
        raise typer.Exit(1) from None

    print(f"✅ Created profile: {path}")

    if edit:
        editor = os.environ.get("EDITOR", "nano")
        try:
            subprocess.run([editor, str(path)], check=True)
        except subprocess.CalledProcessError:
            print("❌ Editor cancelled or failed")
            raise typer.Exit(1) from None


@profiles_app.command()
def delete(
    name: Annotated[str, typer.Argument(help="Profile name")],
) -> None:
    """Delete a custom profile."""
    try:
        delete_profile(name)
    except Exception as e:
        print(f"❌ Failed to delete profile: {e}")
        raise typer.Exit(1) from None
    print(f"✅ Deleted profile: {name}")


@profiles_app.command()
def edit_profile(
    name: Annotated[str, typer.Argument(help="Profile name")],
) -> None:
    """Edit an existing custom profile in $EDITOR."""
    if name in BUILTIN_PROFILES:
        print(f"❌ Cannot edit built-in profile '{name}'. Create a custom one instead:")
        print(f"   session-query profiles create {name}-custom --from {name} --edit")
        raise typer.Exit(1)

    path = get_profiles_dir() / f"{name}.yaml"
    if not path.exists():
        print(f"❌ Profile not found: {name}")
        print("Create it first:")
        print(f"   session-query profiles create {name} --edit")
        raise typer.Exit(1)

    editor = os.environ.get("EDITOR", "nano")
    try:
        subprocess.run([editor, str(path)], check=True)
    except subprocess.CalledProcessError:
        print("❌ Editor cancelled or failed")
        raise typer.Exit(1) from None

    print(f"✅ Updated profile: {path}")


@profiles_app.command()
def path() -> None:
    """Print the profiles directory path."""
    print(str(get_profiles_dir()))


# ==================== Main Entry Point ====================


def main() -> int:
    """CLI entry point for session query."""
    try:
        app()
    except ScopeError as exc:
        typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
