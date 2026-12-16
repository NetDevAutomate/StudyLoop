"""Doctor checks for cross-harness session-memory wiring.

For every detected release harness StudyLoop requires three independent layers:

1. ``session-query`` and ``session-export`` executables on PATH.
2. The canonical ``studyloop-session-memory`` skill reachable from that harness
   (MCP-first query with a deterministic CLI fallback).
3. A real native lifecycle hook that automatically exports that harness's
   transcript at session end. Prompt mandates are checked too, but do not count
   as hooks.

Every warning is repaired by the same top-level installer used by
``studyloop install agents`` so doctor and install cannot drift.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from studyloop import installers
from studyloop.doctor.models import CheckResult

if TYPE_CHECKING:
    from collections.abc import Callable

# Reference installer symbols through the module (not by direct import) so a
# test patching ``studyloop.installers._HARNESS_EXPORT`` / ``_HOME`` is seen
# here too, and so production always reads the live values.


def _steering_result(tool: str) -> CheckResult:
    spec = installers._HARNESS_EXPORT[tool]
    path = spec.steering_path
    present = path.exists() and installers._MANDATE_SENTINEL in path.read_text(encoding="utf-8")
    if present:
        return CheckResult(
            category="harness",
            name=f"export_mandate_{tool}",
            status="pass",
            message=f"{tool}: session-export mandate present in {path.name}",
        )
    return CheckResult(
        category="harness",
        name=f"export_mandate_{tool}",
        status="warn",
        message=f"{tool}: no session-export mandate in {path} — sessions/struggles "
        f"won't be persisted to the session DB at session end",
        fix_command="studyloop doctor --fix",
        fix_note="writes the session-export steering mandate",
        fix_auto=True,
    )


def _legacy_hook_result(tool: str, name: str) -> CheckResult:
    """A hook that exports, but not with the command the installer writes today.

    Unpinned (through PATH), output discarded, without the ``--lock-timeout``
    that makes a queued export give up before the harness kills it, or with a
    stale hook timeout. The first two shapes are how the live database was
    migrated by an unpinned checkout and how the resulting export failures
    stayed invisible (Stage 4 record, incident addendum); the last two are how
    13 Codex runs were killed half-written under a 3 s timeout (2026-11-22).
    ``--fix`` rewrites the entry to :func:`installers.export_hook_command`
    and the installer's timeout.
    """
    return CheckResult(
        category="harness",
        name=name,
        status="warn",
        message=f"{tool}: session-export hook runs an unpinned command, discards its output, "
        f"lacks --lock-timeout or has a stale hook timeout; a failing or queued export would "
        f"be silent",
        fix_command="studyloop doctor --fix",
        fix_note="rewrites the hook to the pinned, logged command with its timeouts",
        fix_auto=True,
    )


def _claude_hook_result() -> CheckResult:
    settings_path = installers._HOME / ".claude/settings.json"
    present = False
    canonical = False
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            stop = (data.get("hooks", {}) or {}).get("Stop", []) or []
            for group in stop:
                if not isinstance(group, dict):
                    continue
                for h in group.get("hooks", []):
                    command = str(h.get("command", ""))
                    if installers._HOOK_SENTINEL in command:
                        present = True
                        canonical = (
                            installers.hook_command_is_canonical(command, "--claude-only")
                            and h.get("timeout") == installers.CLAUDE_HOOK_TIMEOUT
                        )
        except (OSError, json.JSONDecodeError):
            present = False
    if present and canonical:
        return CheckResult(
            category="harness",
            name="session_export_hook_claude",
            status="pass",
            message="claude: session-export Stop hook registered (pinned, logged)",
        )
    if present:
        return _legacy_hook_result("claude", "session_export_hook_claude")
    return CheckResult(
        category="harness",
        name="session_export_hook_claude",
        status="warn",
        message="claude: no session-export Stop hook in ~/.claude/settings.json — "
        "Claude sessions won't auto-export to the session DB",
        fix_command="studyloop doctor --fix",
        fix_note="merges a session-export Stop hook",
        fix_auto=True,
    )


def _skill_path(tool: str):
    if link := installers.SESSION_MEMORY_SKILL_LINKS.get(tool):
        return link.target
    return installers.SESSION_MEMORY_SKILL_HUB


def _session_memory_skill_result(tool: str) -> CheckResult:
    path = Path(_skill_path(tool)).expanduser() / "SKILL.md"
    present = path.exists() and "name: studyloop-session-memory" in path.read_text(encoding="utf-8")
    return CheckResult(
        category="harness",
        name=f"session_memory_skill_{tool}",
        status="pass" if present else "warn",
        message=(
            f"{tool}: session-memory query skill installed"
            if present
            else f"{tool}: missing session-memory query skill at {path}"
        ),
        fix_command=None if present else "studyloop doctor --fix",
        fix_note=None if present else "installs agent skills",
        fix_auto=not present,
    )


def _text_hook_result(tool: str, path, command: str) -> CheckResult:
    present = path.exists()
    text = path.read_text(encoding="utf-8") if present else ""
    present = present and installers._SESSION_HOOK_SENTINEL in text and command in text
    return CheckResult(
        category="harness",
        name=f"session_export_hook_{tool}",
        status="pass" if present else "warn",
        message=(
            f"{tool}: automatic session-export hook installed"
            if present
            else f"{tool}: missing automatic session-export hook at {path}"
        ),
        fix_command=None if present else "studyloop doctor --fix",
        fix_note=None if present else "installs session-end hook",
        fix_auto=not present,
    )


def _antigravity_hook_result() -> CheckResult:
    """Antigravity has no lifecycle-hook surface at all (``agy`` exposes none
    to install into), unlike every other detected harness. This is a
    documented N/A, not a silent gap: the row says so explicitly and names
    ``studyloop install sweep`` as the scheduled-export mitigation.
    """
    return CheckResult(
        category="harness",
        name="session_export_hook_antigravity",
        status="info",
        message=(
            "antigravity: no automatic session-export hook is possible "
            "(agy exposes no lifecycle-hook surface); use "
            "`studyloop install sweep` for scheduled export instead"
        ),
        fix_command="studyloop install sweep",
        fix_note="schedules session-export so antigravity sessions are still captured",
    )


def _kiro_stop_commands(data: object) -> list[str]:
    """Stop-hook command strings from either Kiro agent schema.

    The shipped template uses ``{"hooks": {"stop": [{"command": ...}]}}``; a
    Kiro CLI that has migrated the file writes ``{"hooks": [{"trigger": "stop",
    "action": {"type": "command", "command": ...}}]}``. The doctor used to
    assume the first and crash on the second.
    """
    if not isinstance(data, dict):
        return []
    hooks = data.get("hooks")
    commands: list[str] = []
    if isinstance(hooks, dict):
        for hook in hooks.get("stop", []) or []:
            if isinstance(hook, dict):
                commands.append(str(hook.get("command", "")))
    elif isinstance(hooks, list):
        for hook in hooks:
            if not isinstance(hook, dict) or hook.get("trigger") != "stop":
                continue
            action = hook.get("action")
            if isinstance(action, dict):
                commands.append(str(action.get("command", "")))
    return commands


def _kiro_hook_result() -> CheckResult:
    path = installers._kiro_agent_path()
    present = False
    canonical = False
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for command in _kiro_stop_commands(data):
                if "session-export --kiro-only" in command:
                    present = True
                    canonical = installers.hook_command_is_canonical(command, "--kiro-only")
        except (OSError, json.JSONDecodeError):
            present = False
    if present and not canonical:
        return _legacy_hook_result("kiro", "session_export_hook_kiro")
    return CheckResult(
        category="harness",
        name="session_export_hook_kiro",
        status="pass" if present else "warn",
        message=(
            "kiro: automatic session-export stop hook installed in study-mentor agent"
            if present
            else "kiro: study-mentor agent has no automatic session-export stop hook"
        ),
        fix_command=None if present else "studyloop doctor --fix",
        fix_note=None if present else "reinstalls Kiro agent",
        fix_auto=not present,
    )


def _json_session_end_hook_result(
    tool: str,
    path: Path,
    sentinel: str,
    *,
    label: str,
    fix_verb: str,
    canonical: Callable[[dict], bool] | None = None,
) -> CheckResult:
    """Check a ``{"hooks": {"SessionEnd": [...]}}`` file for the export command.

    With ``canonical``, an owned entry it rejects is reported as a legacy hook
    (:func:`_legacy_hook_result`) rather than a pass.
    """
    present = False
    current = True
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            groups = (data.get("hooks", {}) or {}).get("SessionEnd", []) or []
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for hook in group.get("hooks", []):
                    if isinstance(hook, dict) and sentinel in str(hook.get("command", "")):
                        present = True
                        current = canonical(hook) if canonical else True
        except (OSError, json.JSONDecodeError, AttributeError):
            present = False
    if present and not current:
        return _legacy_hook_result(tool, f"session_export_hook_{tool}")
    return CheckResult(
        category="harness",
        name=f"session_export_hook_{tool}",
        status="pass" if present else "warn",
        message=(
            f"{tool}: automatic SessionEnd export hook installed"
            if present
            else f"{tool}: missing SessionEnd export hook in {path}"
        ),
        fix_command=None if present else "studyloop doctor --fix",
        fix_note=None if present else f"{fix_verb} {label} SessionEnd hook",
        fix_auto=not present,
    )


def _codex_hook_is_current(hook: dict) -> bool:
    """The pinned, logged ``--codex-only`` command under the installer's timeout."""
    return (
        installers.hook_command_is_canonical(str(hook.get("command", "")), "--codex-only")
        and hook.get("timeout") == installers.CODEX_HOOK_TIMEOUT
    )


def _codex_hook_result() -> CheckResult:
    return _json_session_end_hook_result(
        "codex",
        installers._codex_hooks_path(),
        installers._CODEX_HOOK_SENTINEL,
        label="Codex",
        fix_verb="merges",
        canonical=_codex_hook_is_current,
    )


def _grok_hook_result() -> CheckResult:
    return _json_session_end_hook_result(
        "grok",
        installers._grok_hooks_path(),
        installers._GROK_HOOK_SENTINEL,
        label="Grok",
        fix_verb="writes",
    )


def _sweep_result() -> CheckResult | None:
    """The scheduled export sweep (``studyloop install sweep``), read from disk only.

    ``pass`` when this machine carries the repo-owned definition as the
    installer writes it; ``warn`` when a hand-made launchd sweep is still
    installed or the definition is out of date (``fix_auto`` stays False: a
    background job is installed by an explicit ``studyloop install sweep``,
    not as a side effect of ``--fix``); ``info`` when there is no sweep at
    all -- the stop hooks export at session end, so it is optional. No row on
    a platform without a supported scheduler.
    """
    state = installers.export_sweep_state()
    if state.scheduler is None:
        return None
    if state.current and not state.legacy_present:
        return CheckResult(
            category="harness",
            name="export_sweep",
            status="pass",
            message=f"export sweep: {state.scheduler} {installers.SWEEP_LABEL} installed "
            f"(every {installers.SWEEP_INTERVAL_SECONDS // 3600} h)",
        )
    if state.legacy_present:
        labels = ", ".join(state.legacy_present)
        return CheckResult(
            category="harness",
            name="export_sweep",
            status="warn",
            message=f"export sweep: hand-made launchd job(s) {labels} still installed"
            + ("" if state.current else f"; the repo-owned {installers.SWEEP_LABEL} is not"),
            fix_command="studyloop install sweep",
            fix_note="installs the repo-owned sweep and retires the hand-made jobs",
        )
    if state.installed:
        return CheckResult(
            category="harness",
            name="export_sweep",
            status="warn",
            message="export sweep: definition differs from what this release installs",
            fix_command="studyloop install sweep",
            fix_note="rewrites and reloads the sweep definition",
        )
    return CheckResult(
        category="harness",
        name="export_sweep",
        status="info",
        message="export sweep: not installed; stop hooks still export at session end",
        fix_command="studyloop install sweep",
        fix_note=f"schedules session-export every {installers.SWEEP_INTERVAL_SECONDS // 3600} h "
        f"({state.scheduler})",
    )


def _executable_result(command: str) -> CheckResult:
    present = shutil.which(command) is not None
    purpose = {
        "session-query": "prior sessions cannot be queried",
        "session-export": "current sessions cannot be exported",
        "session-db-mcp": "session_search cannot be provided over MCP",
    }.get(command, "session-memory capability unavailable")
    return CheckResult(
        category="harness",
        name=f"session_memory_executable_{command}",
        status="pass" if present else "warn",
        message=f"{command}: installed" if present else f"{command}: not found on PATH; {purpose}",
        fix_command=None if present else "studyloop install tools",
        fix_auto=not present,
    )


def check_harness_export() -> list[CheckResult]:
    """Verify detected harnesses have query skill + automatic export hook."""
    from studyloop.doctor.exporter import check_export_freshness, check_exporter_schema

    results: list[CheckResult] = [
        _executable_result("session-query"),
        _executable_result("session-export"),
        _executable_result("session-db-mcp"),
        check_exporter_schema(),
        check_export_freshness(),
    ]
    detected = installers.detect_available_agent_tools()
    for tool in detected:
        results.append(_session_memory_skill_result(tool))
        if tool in installers._HARNESS_EXPORT:
            results.append(_steering_result(tool))
        if tool == "claude":
            results.append(_claude_hook_result())
        elif tool == "codex":
            results.append(_codex_hook_result())
        elif tool == "grok":
            results.append(_grok_hook_result())
        elif tool == "kiro":
            results.append(_kiro_hook_result())
        elif tool == "opencode":
            results.append(
                _text_hook_result(
                    tool,
                    installers._opencode_hook_path(),
                    "session-export --opencode-only",
                )
            )
        elif tool == "pi":
            results.append(
                _text_hook_result(
                    tool,
                    installers._pi_hook_path(),
                    '"--pi-only"',
                )
            )
        elif tool == "antigravity":
            results.append(_antigravity_hook_result())
    if (sweep := _sweep_result()) is not None:
        results.append(sweep)
    return results
