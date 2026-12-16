"""Modular session exporters for different AI tools."""

from pathlib import Path

from .antigravity import AntigravityExporter
from .base import ExportStats, SessionExporter, commit_batch
from .claude import ClaudeCodeExporter
from .codex import CodexExporter
from .grok import GrokExporter
from .kiro import KiroCliExporter
from .kirocrew import KiroCrewExporter
from .opencode import OpenCodeExporter
from .pi import PiExporter, PiFamilyExporter

__all__ = [
    "ExportStats",
    "SessionExporter",
    "commit_batch",
    "AntigravityExporter",
    "ClaudeCodeExporter",
    "CodexExporter",
    "GrokExporter",
    "KiroCliExporter",
    "KiroCrewExporter",
    "OpenCodeExporter",
    "PiFamilyExporter",
    "PiExporter",
]

# Registry of available exporters. Keys are the ``--sources`` names; every key
# is a release harness except ``kirocrew`` and ``antigravity_desktop``, both
# export-only sources (see ``sources.EXPORT_ONLY_SOURCES``).
EXPORTERS = {
    "antigravity": AntigravityExporter(
        "antigravity_cli", Path.home() / ".gemini" / "antigravity-cli"
    ),
    "antigravity_desktop": AntigravityExporter(
        "antigravity_desktop", Path.home() / ".gemini" / "antigravity"
    ),
    "claude": ClaudeCodeExporter(),
    "codex": CodexExporter(),
    "grok": GrokExporter(),
    "kiro": KiroCliExporter(),
    "kirocrew": KiroCrewExporter(),
    "opencode": OpenCodeExporter(),
    "pi": PiExporter,
}


def get_exporter(source_key: str) -> SessionExporter:
    """Get exporter by source key."""
    if source_key not in EXPORTERS:
        raise ValueError(f"Unknown exporter: {source_key}")
    return EXPORTERS[source_key]


def get_all_exporters() -> dict[str, SessionExporter]:
    """Get all available exporters."""
    return EXPORTERS.copy()
