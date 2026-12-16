"""Parity guard: the seven supported adapters agree at every layer.

Andy's 2026-09-10 ruling fixed the supported set at exactly kiro, claude,
codex, opencode, pi and grok (Grok Build) -- see
``docs/architecture/session-memory/receipts/adapter-scope-2026-09-10.md``.
Antigravity CLI (``antigravity``, binary ``agy``) joined 2026-12-07 as a
seventh, preview-tier harness (see ``docs/adr/`` and the adapter's own module
docstring for the live-probe evidence this rests on).

Before this guard, the set lived in six places that could each drift alone:
the harness contract, the doctor table, the installer links, the exporter
registry, the export CLI's ``--sources`` choices, and the extractor's source
filter. ``80d24e48`` dropped grok from the launch layers while the exporter
kept it, and nothing failed. This file holds the ONE literal; every layer
must equal it, so the next drift fails here with the layer named.

One deliberate asymmetry (2026-11-09): the two *export* layers also carry the
export-only sources (``EXPECTED_EXPORT_ONLY_SOURCES``), sessions that are
imported and searchable without a harness behind them. Every launch layer
still equals ``EXPECTED_HARNESSES`` exactly, and the admitted-source sets of
both packages are bound to the same literal below.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent_session_tools import sources as session_sources
from agent_session_tools.export_sessions import SOURCE_CHOICES
from agent_session_tools.exporters import EXPORTERS
from studyloop import installers
from studyloop.doctor import database as doctor_database
from studyloop.doctor.agents import TOOL_AGENTS
from studyloop.extractors.pipeline import STUDY_SOURCES
from studyloop.harnesses import (
    EXPORT_ONLY_SOURCES,
    HARNESSES,
    RELEASE_HARNESSES,
    SESSION_SOURCE_BY_HARNESS,
)
from studyloop.web.services.session_start import ACP_CAPABLE_AGENTS

#: The ruling. Harness ids as used by ``harnesses.py`` and the exporter registry.
#: Antigravity CLI (``antigravity``, binary ``agy``) joined 2026-12-07 as a
#: seventh, preview-tier harness.
EXPECTED_HARNESSES = frozenset({"kiro", "claude", "codex", "opencode", "pi", "grok", "antigravity"})

#: The ``sessions.source`` labels those seven harnesses write. Three differ
#: from the harness id (``kiro_cli``, ``claude_code``, ``antigravity_cli``);
#: the rest coincide.
EXPECTED_SOURCES = frozenset(
    {"kiro_cli", "claude_code", "codex", "opencode", "pi", "grok", "antigravity_cli"}
)

#: Export-only sources: an exporter and a ``--sources`` choice, but no harness.
#: KiroCrew (2026-11-09) is an autonomous agent built on kiro-cli, not a mentor
#: StudyLoop launches, so its sessions are imported and searchable while the
#: harness ruling above is unchanged. Antigravity Desktop (2026-12-07) joins
#: the same way: the owner's request named it explicitly, so it ships
#: export-only rather than being deferred, but with no adapter, installer,
#: doctor row or study extraction (see adapters/antigravity.py's module
#: docstring and the ADR for why it is untested against a real install).
#: Each registry key and source label coincide. This is the ONE literal for
#: that set too.
EXPECTED_EXPORT_ONLY_SOURCES = frozenset({"kirocrew", "antigravity_desktop"})

#: Every label a product read path admits: the seven, the export-only sources
#: and ``study_mentor`` (written live by ``tutor-checkpoint``, no exporter).
EXPECTED_ADMITTED_SOURCES = EXPECTED_SOURCES | EXPECTED_EXPORT_ONLY_SOURCES | {"study_mentor"}

REPO_ROOT = Path(__file__).resolve().parents[3]


def _layer_diff(name: str, actual: set[str], expected: frozenset[str] = EXPECTED_HARNESSES) -> str:
    return (
        f"{name} disagrees with the adapter-scope ruling: "
        f"missing {sorted(expected - actual)}, "
        f"unexpected {sorted(actual - expected)}"
    )


def test_release_contract_is_exactly_the_seven() -> None:
    assert len(RELEASE_HARNESSES) == len(set(RELEASE_HARNESSES)), "duplicate harness id"
    assert set(RELEASE_HARNESSES) == EXPECTED_HARNESSES, _layer_diff(
        "RELEASE_HARNESSES", set(RELEASE_HARNESSES)
    )


def test_launch_layers_enumerate_the_same_seven() -> None:
    layers = {
        "harnesses.HARNESSES": set(HARNESSES),
        "harnesses.SESSION_SOURCE_BY_HARNESS": set(SESSION_SOURCE_BY_HARNESS),
        "doctor.agents.TOOL_AGENTS": set(TOOL_AGENTS),
        "installers._TOOL_LINKS": set(installers._TOOL_LINKS),
    }
    for name, actual in layers.items():
        assert actual == EXPECTED_HARNESSES, _layer_diff(name, actual)


def test_session_export_layers_enumerate_the_seven_plus_export_only() -> None:
    """The exporter registry and ``--sources`` are the one place the export-only

    sources join the seven; no launch layer may follow them there.
    """
    expected = EXPECTED_HARNESSES | EXPECTED_EXPORT_ONLY_SOURCES
    assert set(EXPORTERS) == expected, _layer_diff("exporters.EXPORTERS", set(EXPORTERS), expected)
    assert set(SOURCE_CHOICES) == expected, _layer_diff(
        "export_sessions.SOURCE_CHOICES", set(SOURCE_CHOICES), expected
    )


def test_export_only_sources_agree_at_every_layer() -> None:
    """Both packages carry the export-only literal; neither may drift, and no

    export-only source may leak into a harness-only layer.
    """
    assert EXPORT_ONLY_SOURCES == EXPECTED_EXPORT_ONLY_SOURCES
    assert session_sources.EXPORT_ONLY_SOURCES == EXPECTED_EXPORT_ONLY_SOURCES
    assert not (EXPECTED_EXPORT_ONLY_SOURCES & EXPECTED_HARNESSES)
    assert not (EXPECTED_EXPORT_ONLY_SOURCES & set(SESSION_SOURCE_BY_HARNESS.values()))
    for key in EXPECTED_EXPORT_ONLY_SOURCES:
        assert EXPORTERS[key].source_name == key, "export-only key and source label must coincide"


def test_admitted_sources_agree_between_exporters_and_doctor() -> None:
    """``sources.SUPPORTED_SOURCES`` is derived from the exporters; the doctor's

    retired-source check derives its copy from the harness contract. The doctor
    module's comment promises this binding; this is it.
    """
    assert session_sources.SUPPORTED_SOURCES == EXPECTED_ADMITTED_SOURCES
    assert doctor_database._SUPPORTED_SOURCES == EXPECTED_ADMITTED_SOURCES
    assert doctor_database._SUPPORTED_SOURCES == session_sources.SUPPORTED_SOURCES


def test_source_labels_agree_between_contract_and_extractor() -> None:
    assert set(SESSION_SOURCE_BY_HARNESS.values()) == EXPECTED_SOURCES
    assert STUDY_SOURCES == EXPECTED_SOURCES, (
        "extractors.pipeline.STUDY_SOURCES must be derived from the harness contract "
        "(export-only sources are not study sessions): "
        f"missing {sorted(EXPECTED_SOURCES - STUDY_SOURCES)}, "
        f"unexpected {sorted(STUDY_SOURCES - EXPECTED_SOURCES)}"
    )


def test_acp_capable_set_is_a_subset_of_the_seven() -> None:
    assert ACP_CAPABLE_AGENTS <= EXPECTED_HARNESSES, sorted(ACP_CAPABLE_AGENTS - EXPECTED_HARNESSES)


def test_readme_names_every_supported_harness_by_its_label() -> None:
    """The README is the first thing a new user reads; it must name every one."""
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    missing = [
        harness.label
        for harness in HARNESSES.values()
        if not re.search(rf"\b{re.escape(harness.label)}\b", text)
    ]
    assert not missing, f"README.md does not name these supported harnesses: {missing}"


# ---------------------------------------------------------------------------
# Learning tier, item 1 (S1-RED): the writers are NAMED everywhere, GRANTED nowhere new
# ---------------------------------------------------------------------------
#
# Owner decision 2 (docs/architecture/learning-tier/plan-2026-09-19.md §7): the
# additive writers are named in every harness definition and stay prompt-per-call;
# no harness gains a pre-approval on this branch. Parity is of the instruction,
# never of approval -- codex, pi and grok cannot express approval in this repo.
# The S1-0 receipt (docs/architecture/learning-tier/receipts/s1-0-capability-lock.md)
# records the cells these tests pin.

#: The additive, learner-agreed writers (``record_teachback`` is the new one).
W_AUTO = ("log_topic", "log_struggle", "record_teachback", "record_plan_learning")

#: The mentor definition each harness INSTALLS (global steering / sub-agent).
#: Codex, Grok Build and Antigravity CLI install none (``None``): their
#: adapters write the persona the launcher builds into each session directory
#: as ``AGENTS.md``, and the tracked Codex definition that used to stand here
#: was retired (ADR-0013; remediation plan 4, item 2). The LIVE session
#: persona is a different document -- see ``LIVE_PERSONAS`` and
#: ``test_the_built_live_persona_names_each_writer``.
MENTOR_DEFINITIONS: dict[str, str | None] = {
    "kiro": "agents/kiro/study-mentor/persona.md",
    "claude": "agents/claude/socratic-mentor.md",
    "opencode": "agents/opencode/study-mentor.md",
    "codex": None,
    "pi": "agents/pi/AGENTS.md",
    "grok": None,
    "antigravity": None,
}

#: What ``studyloop study`` actually hands EVERY adapter's ``setup()`` (council review 9,
#: coordinator finding): ``agent_launcher.build_canonical_persona(mode, ...)`` renders
#: ``agents/shared/personas/<mode>.md``, not the installed definition above. A writer named
#: only in the installed files would be unnamed in every live session.
LIVE_PERSONAS = ("agents/shared/personas/study.md", "agents/shared/personas/co-study.md")


def _definition(harness: str) -> str:
    relative = MENTOR_DEFINITIONS[harness]
    assert relative is not None, f"{harness} installs no definition; test the live persona"
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_mentor_definitions_cover_exactly_the_seven() -> None:
    assert set(MENTOR_DEFINITIONS) == EXPECTED_HARNESSES


def test_every_mentor_definition_names_each_w_auto_writer() -> None:
    """A writer the definition never names is a writer the mentor never calls."""
    missing = {
        harness: [w for w in W_AUTO if not re.search(rf"\b{w}\b", _definition(harness))]
        for harness in sorted(MENTOR_DEFINITIONS)
        if MENTOR_DEFINITIONS[harness] is not None
    }
    missing = {h: ws for h, ws in missing.items() if ws}
    assert not missing, f"W_auto writers not named: {missing}"


def test_every_live_persona_names_each_writer_and_the_protocol() -> None:
    for rel in LIVE_PERSONAS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        missing = [w for w in W_AUTO if not re.search(rf"\b{w}\b", text)]
        assert not missing, f"{rel} does not name {missing}"
        assert "recording-protocol.md" in text, f"{rel} does not reference the protocol"


def test_the_built_live_persona_names_each_writer(monkeypatch) -> None:
    """Pin the projection, not the file: the string every adapter's ``setup()`` receives."""
    from studyloop import session_state
    from studyloop.agent_launcher import build_canonical_persona

    monkeypatch.setattr(session_state, "STATE_FILE", Path("/fixed/session-state.json"))
    monkeypatch.setattr(session_state, "TOPICS_FILE", Path("/fixed/session-topics.md"))
    monkeypatch.setattr(session_state, "PARKING_FILE", Path("/fixed/session-parking.md"))
    for mode in ("study", "co-study"):
        built = build_canonical_persona(mode, "window functions", 5)
        missing = [w for w in W_AUTO if not re.search(rf"\b{w}\b", built)]
        assert not missing, f"built {mode} persona does not name {missing}"
        assert "recording-protocol.md" in built


@pytest.mark.parametrize("harness", ["codex", "grok", "antigravity"])
def test_per_session_harnesses_have_no_installed_definition(harness: str) -> None:
    """Codex, Grok Build and Antigravity CLI read the per-session ``AGENTS.md``
    their adapter writes from the built persona, and nothing else; pin that so a
    tracked ``agents/codex/``, ``agents/grok/`` or ``agents/antigravity/``
    definition cannot reappear without joining the protocol tests
    (``MENTOR_DEFINITIONS`` and ``TestRecordingProtocol.DEFINITIONS``)."""
    header = (REPO_ROOT / f"packages/studyloop/src/studyloop/adapters/{harness}.py").read_text(
        encoding="utf-8"
    )
    assert "AGENTS.md" in header.split('"""')[1], f"{harness} adapter no longer documents AGENTS.md"
    assert MENTOR_DEFINITIONS[harness] is None
    assert not (REPO_ROOT / "agents" / harness).exists(), (
        f"agents/{harness}/ now exists: add it to MENTOR_DEFINITIONS and the protocol tests"
    )


def test_claude_mentor_tools_line_names_each_writer() -> None:
    """Claude's sub-agent frontmatter restricts tools to the ``tools:`` line;
    an unnamed MCP tool is unreachable there, whatever the permissions say."""
    text = _definition("claude")
    match = re.search(r"^tools:\s*(.+)$", text, flags=re.MULTILINE)
    assert match, "socratic-mentor.md has no frontmatter tools: line"
    named = {item.strip() for item in match.group(1).split(",")}
    missing = [w for w in W_AUTO if f"mcp__studyloop__{w}" not in named]
    assert not missing, f"tools: line does not name {missing}; it names {sorted(named)}"


def test_kiro_gains_no_pre_approval() -> None:
    """The one recorded asymmetry stays exactly one: ``log_topic`` -- and no wildcard
    (``@studyloop`` or ``@studyloop/*``) can grant the rest by another spelling."""
    import json

    spec = json.loads((REPO_ROOT / "agents/kiro/study-mentor.json").read_text(encoding="utf-8"))
    allowed = set(spec["allowedTools"])
    assert allowed & {f"@studyloop/{w}" for w in W_AUTO} == {"@studyloop/log_topic"}
    wildcards = {a for a in allowed if a in {"@studyloop", "@studyloop/*"} or a.endswith("*")}
    assert wildcards == set(), f"allowedTools carries a wildcard grant: {sorted(wildcards)}"


def test_claude_settings_grant_nothing() -> None:
    import json

    settings = json.loads((REPO_ROOT / "agents/claude/settings.json").read_text(encoding="utf-8"))
    assert "permissions" not in settings, "decision 2: no permissions block on Claude"


def test_opencode_permission_block_is_exactly_as_recorded() -> None:
    """Recorded as known and not least-privilege in the S1-0 receipt; unchanged here --
    parsed, not substring-matched, so an added allow rule fails too."""
    import yaml

    text = _definition("opencode")
    frontmatter = text.split("---")[1]
    permission = yaml.safe_load(frontmatter)["permission"]
    assert permission == {
        "edit": "allow",
        "bash": {
            "studyloop *": "allow",
            "session-* *": "allow",
            "uv run tutor-*": "allow",
            "*": "ask",
        },
    }, permission


# ---------------------------------------------------------------------------
# Launch commands are shell text: every built-in adapter quotes its binary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("harness", sorted(EXPECTED_HARNESSES))
def test_every_adapter_quotes_its_binary(
    harness: str, resume: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launch string runs under ``/bin/sh -c`` (web/routes/session/_transport.py)
    and is typed into a tmux pane, so a binary path with a space -- a home
    directory with one, an app bundle -- must arrive as ONE word. Only Claude
    quoted it (R-35); the other five split it in two (review F-CLI-23).
    """
    import shlex
    import shutil

    from studyloop.adapters.registry import get_all_adapters

    monkeypatch.setattr(shutil, "which", lambda name: f"/opt/my tools/{name}")
    adapter = get_all_adapters()[harness]

    argv = shlex.split(adapter.launch_cmd(tmp_path / "persona file.md", resume))

    assert argv[0] == f"/opt/my tools/{adapter.binary}"


def test_agent_launcher_reexports_the_kiro_launch_instead_of_redefining() -> None:
    """``agent_launcher`` kept its own body of the Kiro launch builder, and it had
    already drifted from the adapter's (it lacked the F-CLI-23 quoting). One
    body, re-exported, cannot drift (review F-CLI-20).

    The launcher's other copies (``_opencode_mcp``, ``_mcp_command``, the kiro
    wrappers, its own ``detect_agents``) were removed by remediation plan 4
    lane O; this pin stays as the contract that no copy comes back.
    """
    from studyloop import agent_launcher
    from studyloop.adapters import kiro

    assert agent_launcher._kiro_launch is kiro._kiro_launch


# ---------------------------------------------------------------------------
# Antigravity CLI adapter (2026-12-07): persona + trust-string contract
# ---------------------------------------------------------------------------
#
# Data-driven table over the mechanics the live probe
# (/tmp/agy-research/probe.md) settled: the exact fresh/resume launch
# strings, the settings JSON naming the UNRESOLVED session dir, and that a
# session dir with a space and a single quote survives real shell
# tokenisation -- verified by an actual ``shlex.split`` round trip, not by
# string-matching the quoted form.


class TestAntigravityAdapter:
    def test_setup_writes_agents_md_with_exact_content(self, tmp_path: Path) -> None:
        from studyloop.adapters.antigravity import ADAPTER

        persona = ADAPTER.setup("# StudyLoop mentor", tmp_path)

        assert persona == tmp_path / "AGENTS.md"
        assert persona.read_text(encoding="utf-8") == "# StudyLoop mentor"

    @pytest.mark.parametrize(
        ("dir_name", "resume"),
        [
            ("plain", False),
            ("plain", True),
            ("has space", False),
            ("has space", True),
            ("o'brien", False),
            ("o'brien", True),
            ("has space and o'brien", False),
            ("has space and o'brien", True),
        ],
    )
    def test_launch_cmd_names_the_exact_session_dir_for_every_path_shape(
        self, tmp_path: Path, dir_name: str, resume: bool
    ) -> None:
        import json
        import shlex
        from unittest.mock import patch

        from studyloop.adapters.antigravity import ADAPTER

        session_dir = tmp_path / dir_name
        session_dir.mkdir()
        persona = session_dir / "AGENTS.md"

        with patch(
            "studyloop.adapters.antigravity.shutil.which", return_value="/usr/local/bin/agy"
        ):
            cmd = ADAPTER.launch_cmd(persona, resume)

        expected_settings = json.dumps({"trustedWorkspaces": [str(session_dir)]})
        expected = f"/usr/local/bin/agy --settings {shlex.quote(expected_settings)}"
        if resume:
            expected += " --continue"
        assert cmd == expected

        # The settings blob must survive REAL shell tokenisation as one word
        # and parse back to the exact, unresolved session dir -- not just
        # match the string the code happens to build.
        tokens = shlex.split(cmd)
        assert tokens[0] == "/usr/local/bin/agy"
        assert tokens[1] == "--settings"
        parsed = json.loads(tokens[2])
        assert parsed == {"trustedWorkspaces": [str(session_dir)]}
        assert tokens[3:] == (["--continue"] if resume else [])

    def test_launch_cmd_never_resolves_a_symlinked_session_dir(self, tmp_path: Path) -> None:
        """Probe item 2: agy matches the cwd exactly as it will report it, not
        a symlink-resolved realpath. A session dir reached through a symlink
        must appear in the settings JSON by its literal, unresolved spelling."""
        import json
        import shlex
        from unittest.mock import patch

        from studyloop.adapters.antigravity import ADAPTER

        real_dir = tmp_path / "real"
        real_dir.mkdir()
        link_dir = tmp_path / "link"
        link_dir.symlink_to(real_dir)
        persona = link_dir / "AGENTS.md"

        with patch(
            "studyloop.adapters.antigravity.shutil.which", return_value="/usr/local/bin/agy"
        ):
            cmd = ADAPTER.launch_cmd(persona, False)

        parsed = json.loads(shlex.split(cmd)[2])
        assert parsed["trustedWorkspaces"] == [str(link_dir)]
        assert parsed["trustedWorkspaces"][0] != str(real_dir.resolve())

    def test_launch_cmd_falls_back_to_literal_agy_when_binary_missing(self, tmp_path: Path) -> None:
        """Binary-missing behaviour consistent with every other built-in
        adapter (grok, opencode, codex, ...): fail closed to the literal
        binary name, never raise."""
        from unittest.mock import patch

        from studyloop.adapters.antigravity import ADAPTER

        with patch("studyloop.adapters.antigravity.shutil.which", return_value=None):
            cmd = ADAPTER.launch_cmd(tmp_path / "AGENTS.md", False)

        assert cmd.startswith("agy ")

    def test_no_teardown_no_mcp_setup(self) -> None:
        """Nothing persistent is ever written (no global settings write, no
        trust file) -- unlike Grok Build, there is nothing to tear down and
        no per-session MCP mechanism to drive."""
        from studyloop.adapters.antigravity import ADAPTER

        assert ADAPTER.teardown is None
        assert ADAPTER.mcp_setup is None
