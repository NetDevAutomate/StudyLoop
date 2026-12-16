"""CLI contracts for the export source surface.

Covers the ``--sources`` / ``--<source>-only`` CLI surface for the seven
supported harness sources (antigravity, claude, codex, grok, kiro, opencode,
pi) plus the two export-only sources (antigravity_desktop, kirocrew), and the
rejection of out-of-scope ones.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import typer.main
from typer.testing import CliRunner

import agent_session_tools.exporters as exporters_module
from agent_session_tools.export_sessions import SOURCE_CHOICES, app, export

runner = CliRunner()


def _write_minimal_antigravity_transcript(root: Path, conversation_id: str) -> None:
    """One real, minimal conversation under ``<root>/brain/<id>/...`` -- no
    ``conversation_summaries.db`` needed, since a missing one degrades
    project_path/title to ``None`` rather than blocking the import.
    """
    transcript = (
        root
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    steps = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-11-01T09:00:00Z",
            "content": "<USER_REQUEST>hello</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-11-01T09:00:01Z",
            "model": "gemini-4-neon-high",
            "input_tokens": 1,
            "output_tokens": 1,
            "cache_read_tokens": 0,
            "content": "hi there",
        },
    ]
    transcript.write_text(
        "".join(json.dumps(s) + "\n" for s in steps), encoding="utf-8"
    )


@pytest.fixture
def isolated_antigravity_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Path]:
    """Point both registered Antigravity exporters at fresh, injected roots.

    ``EXPORTERS["antigravity"]``/``["antigravity_desktop"]`` are built once at
    import time from the real ``Path.home()`` (see ``exporters/__init__.py``),
    so a CLI-level test that never injects a root exercises the developer's
    real ``~/.gemini`` store as a side effect -- final-rulings.md R4 ("Tests
    never invoke the real `agy` binary and never read the real `~/.gemini`;
    roots are injected") and judge.md section G point 6 both forbid this.
    """
    cli_root = tmp_path / "cli-root"
    desktop_root = tmp_path / "desktop-root"
    monkeypatch.setattr(exporters_module.EXPORTERS["antigravity"], "_root", cli_root)
    monkeypatch.setattr(
        exporters_module.EXPORTERS["antigravity_desktop"], "_root", desktop_root
    )
    return {"cli": cli_root, "desktop": desktop_root}


class TestExportDocstringNamesEverySource:
    """L2-harness-scope: the export() docstring is what --help renders."""

    def test_every_source_choice_named_in_docstring(self) -> None:
        doc = export.__doc__ or ""
        missing = [s for s in SOURCE_CHOICES if s not in doc]
        assert not missing, f"export() docstring is missing source(s): {missing}"


class TestReleaseSourceChoices:
    def test_pi_in_source_choices(self) -> None:
        assert "pi" in SOURCE_CHOICES

    def test_exact_release_sources(self) -> None:
        # Seven harnesses plus the export-only ``antigravity_desktop`` and
        # ``kirocrew`` sources.
        assert SOURCE_CHOICES == [
            "antigravity",
            "antigravity_desktop",
            "claude",
            "codex",
            "grok",
            "kiro",
            "kirocrew",
            "opencode",
            "pi",
        ]

    def test_source_choices_sorted(self) -> None:
        assert SOURCE_CHOICES == sorted(SOURCE_CHOICES), (
            "SOURCE_CHOICES must be alphabetically sorted"
        )


class TestAntigravityOnlyFlag:
    def test_antigravity_only_flag_accepted(
        self, tmp_path: Path, isolated_antigravity_roots: dict[str, Path]
    ) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--antigravity-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--antigravity-only was rejected as invalid: {result.output}"
        )

    def test_antigravity_only_in_help(self) -> None:
        # The test reads the command's options, not the rendered panel: under
        # GitHub Actions Typer forces a terminal and Rich then ignores COLUMNS.
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        listed = {
            opt
            for param in typer.main.get_command(app).params
            if not getattr(param, "hidden", False)
            for opt in param.opts
        }
        assert "--antigravity-only" in listed
        assert "--antigravity-desktop-only" in listed

    def test_antigravity_only_exports_only_antigravity_cli_source(
        self, tmp_path: Path, isolated_antigravity_roots: dict[str, Path]
    ) -> None:
        # Both sources have real, available data: the subset assertion below
        # is only meaningful if the OTHER source could have been written but
        # wasn't -- an empty `sources_in_db` would otherwise satisfy any
        # subset trivially (see the vacuous-pass defect this test fixes).
        _write_minimal_antigravity_transcript(
            isolated_antigravity_roots["cli"], "11111111-1111-1111-1111-111111111111"
        )
        _write_minimal_antigravity_transcript(
            isolated_antigravity_roots["desktop"],
            "22222222-2222-2222-2222-222222222222",
        )
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--antigravity-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--antigravity-only flagged as bad parameter: {result.output}"
        )
        assert db.exists(), "--antigravity-only produced no database at all"
        conn = sqlite3.connect(db)
        sources_in_db = {
            row[0]
            for row in conn.execute("SELECT DISTINCT source FROM sessions").fetchall()
        }
        conn.close()
        assert sources_in_db == {"antigravity_cli"}, (
            f"--antigravity-only wrote unexpected sources: {sources_in_db}"
        )


class TestAntigravityDesktopOnlyFlag:
    def test_antigravity_desktop_only_flag_accepted(
        self, tmp_path: Path, isolated_antigravity_roots: dict[str, Path]
    ) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--antigravity-desktop-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--antigravity-desktop-only was rejected as invalid: {result.output}"
        )

    def test_antigravity_desktop_only_exports_only_that_source(
        self, tmp_path: Path, isolated_antigravity_roots: dict[str, Path]
    ) -> None:
        _write_minimal_antigravity_transcript(
            isolated_antigravity_roots["cli"], "33333333-3333-3333-3333-333333333333"
        )
        _write_minimal_antigravity_transcript(
            isolated_antigravity_roots["desktop"],
            "44444444-4444-4444-4444-444444444444",
        )
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--antigravity-desktop-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--antigravity-desktop-only flagged as bad parameter: {result.output}"
        )
        assert db.exists(), "--antigravity-desktop-only produced no database at all"
        conn = sqlite3.connect(db)
        sources_in_db = {
            row[0]
            for row in conn.execute("SELECT DISTINCT source FROM sessions").fetchall()
        }
        conn.close()
        assert sources_in_db == {"antigravity_desktop"}, (
            f"--antigravity-desktop-only wrote unexpected sources: {sources_in_db}"
        )


class TestPiOnlyFlag:
    def test_pi_only_flag_accepted(self, tmp_path: Path) -> None:
        """--pi-only must be accepted without 'invalid choice' / exit-code 2."""
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--pi-only", "--output", str(db)])
        # Exit code 2 means arg-parse error (Bad Parameter); any other outcome is fine.
        assert result.exit_code != 2, (
            f"--pi-only was rejected as invalid: {result.output}"
        )

    def test_pi_only_in_help(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "--pi-only" in result.output

    def test_pi_only_exports_only_pi_source(self, tmp_path: Path) -> None:
        """When --pi-only is given, only the 'pi' source is queried."""
        db = tmp_path / "sessions.db"
        # Invoke with a non-existent pi dir — the exporter should attempt pi only.
        # We verify by checking DB stats: no other source rows should be present.
        result = runner.invoke(app, ["--pi-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--pi-only flagged as bad parameter: {result.output}"
        )
        if db.exists():
            conn = sqlite3.connect(db)
            sources_in_db = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source FROM sessions"
                ).fetchall()
            }
            conn.close()
            # If anything was written, it must only be 'pi'.
            assert sources_in_db <= {"pi"}, (
                f"--pi-only wrote unexpected sources: {sources_in_db}"
            )


class TestOpenCodeOnlyFlag:
    def test_opencode_only_flag_accepted(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--opencode-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--opencode-only was rejected as invalid: {result.output}"
        )

    def test_opencode_only_in_help(self) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "--opencode-only" in result.output
        assert "--omp-only" not in result.output
        assert "--gemini-only" not in result.output
        assert "--grok-only" in result.output

    def test_opencode_only_exports_only_opencode_source(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--opencode-only", "--output", str(db)])
        assert result.exit_code != 2, (
            f"--opencode-only flagged as bad parameter: {result.output}"
        )
        if db.exists():
            conn = sqlite3.connect(db)
            sources_in_db = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source FROM sessions"
                ).fetchall()
            }
            conn.close()
            assert sources_in_db <= {"opencode"}, (
                f"--opencode-only wrote unexpected sources: {sources_in_db}"
            )


class TestMutualExclusivity:
    def test_pi_and_opencode_together_rejected(self, tmp_path: Path) -> None:
        """Specifying two --*-only flags simultaneously must be rejected."""
        db = tmp_path / "sessions.db"
        result = runner.invoke(
            app, ["--pi-only", "--opencode-only", "--output", str(db)]
        )
        # The code raises BadParameter when more than one *_only flag is active.
        assert result.exit_code != 0, (
            "Expected non-zero exit when two --*-only flags are combined"
        )

    def test_pi_and_claude_together_rejected(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--pi-only", "--claude-only", "--output", str(db)])
        assert result.exit_code != 0, (
            "Expected non-zero exit when --pi-only and --claude-only are combined"
        )


class TestSourcesArgument:
    def test_sources_pi_accepted(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--sources", "pi", "--output", str(db)])
        assert result.exit_code != 2, (
            f"'pi' rejected as invalid --sources value: {result.output}"
        )

    def test_out_of_scope_source_rejected(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        result = runner.invoke(app, ["--sources", "gemini", "--output", str(db)])
        assert result.exit_code != 0
