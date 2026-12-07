"""Authoritative coding-harness scope for the initial pre-release.

Every user-facing harness surface imports this module.  Keeping the contract
closed by default prevents experimental or out-of-scope adapters from being
accidentally advertised by filesystem discovery.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Harness:
    """Stable product metadata for one supported coding harness."""

    name: str
    label: str
    binary: str
    core: bool


#: pi joined the core tier on 2026-09-16 with all five of issue #21's evidence
#: items green on a real install (docs/architecture/plan-integration/receipts/
#: harness-evidence-2026-09-16.md). OpenCode and Grok Build stay preview until
#: their own receipts are green -- the reasons are named in that receipt.
#: Antigravity CLI joins as preview too (2026-12-07): the live probe
#: (/tmp/agy-research/probe.md) is strong direct evidence for launch/trust/
#: resume, but it is one run on one machine/account, not the five-item
#: harness-evidence.py receipt the other tiers were promoted against.
CORE_HARNESSES = ("kiro", "codex", "claude", "pi")
PREVIEW_HARNESSES = ("opencode", "grok", "antigravity")
#: The release SET is unchanged by a tier move; only the core/preview split is.
RELEASE_HARNESSES = (*CORE_HARNESSES, *PREVIEW_HARNESSES)

SESSION_SOURCE_BY_HARNESS: dict[str, str] = {
    "kiro": "kiro_cli",
    "codex": "codex",
    "claude": "claude_code",
    "opencode": "opencode",
    "pi": "pi",
    "grok": "grok",
    "antigravity": "antigravity_cli",
}

#: ``sessions.source`` labels with an exporter but no harness. KiroCrew is an
#: autonomous agent built on kiro-cli, not a mentor StudyLoop launches: its
#: sessions are imported and searchable, and it joins none of the launch layers
#: (adapters, installers, doctor's agent table, study extraction). Antigravity
#: Desktop (2026-12-07) is the same shape: the owner's request named it
#: explicitly, so it ships as export-only rather than being deferred -- but it
#: is built to Google's documented on-disk layout and tested only against
#: fixtures of that shape, never against a real Desktop install (none is
#: reachable from this change; see adapters/antigravity.py and the ADR). Same
#: literals as ``agent_session_tools.sources.EXPORT_ONLY_SOURCES``; the parity
#: test binds the two.
EXPORT_ONLY_SOURCES: frozenset[str] = frozenset({"kirocrew", "antigravity_desktop"})

HARNESSES: dict[str, Harness] = {
    "kiro": Harness("kiro", "Kiro CLI", "kiro-cli", True),
    "codex": Harness("codex", "Codex", "codex", True),
    "claude": Harness("claude", "Claude Code", "claude", True),
    "opencode": Harness("opencode", "OpenCode", "opencode", False),
    "pi": Harness("pi", "pi", "pi", True),
    # "Grok Build" is the product's own name for the `grok` binary (its user
    # guide and TUI header both use it); "Grok"/"Grok Builder" are not.
    "grok": Harness("grok", "Grok Build", "grok", False),
    # "Antigravity CLI" is Google's own product name for the `agy` binary
    # (antigravity.google/docs); "Antigravity" alone is ambiguous with the
    # Desktop app and the IDE, neither of which this harness id covers.
    "antigravity": Harness("antigravity", "Antigravity CLI", "agy", False),
}


def get_harness(name: str) -> Harness:
    """Return supported harness metadata, failing closed for unknown names."""
    try:
        return HARNESSES[name]
    except KeyError as exc:
        raise ValueError(f"Unsupported StudyLoop harness: {name}") from exc


__all__ = [
    "CORE_HARNESSES",
    "EXPORT_ONLY_SOURCES",
    "HARNESSES",
    "PREVIEW_HARNESSES",
    "RELEASE_HARNESSES",
    "SESSION_SOURCE_BY_HARNESS",
    "Harness",
    "get_harness",
]
