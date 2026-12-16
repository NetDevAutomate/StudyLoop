"""Contracts that keep installer, doctor, manifest, and docs in sync."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

import studyloop.doctor.agents as doctor_agents
import studyloop.installers as installers


def _repo_root() -> Path:
    root = Path(__file__).resolve()
    while root != root.parent and not (root / "agents/manifest.json").exists():
        root = root.parent
    assert (root / "agents/manifest.json").exists()
    return root


# ---------------------------------------------------------------------------
# The xTiles wind-down skill (T5 C5)
# ---------------------------------------------------------------------------
#
# One body, one hub, several views of it. The skill is installed ONCE into
# ~/.agents/skills/ and each harness's own skills directory is a symlink to that
# hub, so an edit lands everywhere at once and a rule that must not vary cannot.
#
# ~/.agents/skills is not a StudyLoop invention: Codex reads it as its USER scope
# and OpenCode lists it as a global search path, which is why the hub is there
# rather than under ~/.studyloop -- Codex is served by the hub with no link at all.

#: The skill directory in the repository. ``SKILL.md`` is the procedure;
#: ``references/harnesses.md`` records what genuinely differs per harness.
_XTILES_SKILL_DIR = "agents/skills/studyloop-xtiles-wind-down"
_XTILES_BODY = f"{_XTILES_SKILL_DIR}/SKILL.md"
_XTILES_REFERENCES = f"{_XTILES_SKILL_DIR}/references/harnesses.md"

#: Harnesses whose skills directory is DOCUMENTED, and therefore linked.
#: pi is absent deliberately: no pi skills directory is documented anywhere, so it
#: gets a self-gated paragraph rather than a link to a guessed path.
#: opencode moved to the hub-served set (2026-09-04 review, Q2): the hub is on its
#: global search path, so a per-harness link was redundant at best.
_XTILES_LINKED_HARNESSES = ("kiro", "claude")

#: Codex, OpenCode, pi, Grok Build and Antigravity CLI need no link of their own
#: -- all discover the hub as a user/global skills directory. Grok Build's skill
#: discovery "also scans ``.agents/skills/`` (and ``commands/``) at each tier"
#: (Grok CLI 1.0.13 user guide, 08-skills.md:29), which includes ``~/.agents/``;
#: re-admitted 2026-09-10 (receipts/adapter-scope-2026-09-10.md). Antigravity
#: CLI's evidence is weaker -- a single secondary web source (not an official
#: doc, never live-probed) reports cross-tool skill discovery at
#: ``~/.agents/skills/`` since agy v1.5.16 (/tmp/agy-research/agy-web-docs.md
#: SS13) -- but it is specific and plausible, names the exact hub path this
#: change already uses, and costs nothing extra to rely on: if it is wrong, agy
#: simply does not see the skill, the same failure mode as pi's paragraph.
_XTILES_HUB_SERVED_HARNESSES = ("codex", "opencode", "pi", "grok", "antigravity")

#: The two personas the launcher serves to EVERY harness's live session (Codex
#: and Grok Build read nothing else). Where a contract applies to "what the
#: mentor is told", it applies to these.
_SERVED_PERSONAS = (
    "agents/shared/personas/study.md",
    "agents/shared/personas/co-study.md",
)

#: Harnesses whose definition file carries a self-gated paragraph as well.
#: Codex and Grok Build have no installed definition; what their sessions (and
#: every other harness's launched session) read is the served persona, so the
#: two personas carry the gate too (council pass 5, Q4).
_XTILES_PARAGRAPH_FILES = (
    "agents/pi/AGENTS.md",
    "agents/opencode/study-mentor.md",
    *_SERVED_PERSONAS,
)

#: Paragraphs name the installed skill, which every harness reaches through the hub.
_XTILES_POINTER = "studyloop-xtiles-wind-down"

#: The gate. Without both halves the skill would talk about xTiles to learners
#: who have never heard of it, at the end of every session.
_XTILES_GATES = ("studyloop brain status --json", "provider: xtiles", "xtiles")


def _installer_sources_by_tool() -> dict[str, set[str]]:
    return {
        tool: {spec.source for spec in installers._TOOL_LINKS[tool]}
        for tool in installers._AGENT_CHOICES
    }


def _is_installed_source(source: str, installer_sources: set[str]) -> bool:
    return source in installer_sources or any(
        source.startswith(f"{installer_source}/") for installer_source in installer_sources
    )


def _definition_sources_by_tool() -> dict[str, set[str]]:
    definition_names = {
        "AGENTS.md",
        "socratic-mentor.md",
        "study-mentor.json",
        "study-mentor.md",
        "study-plan-architect.json",
        "study-plan-architect.md",
        "studyloop.json",
    }
    result: dict[str, set[str]] = {}
    for tool, sources in _installer_sources_by_tool().items():
        result[tool] = {
            source
            for source in sources
            if Path(source).name in definition_names and "/skills/" not in source
        }
    return result


def test_all_installer_agent_sources_exist() -> None:
    repo_root = _repo_root()
    missing = sorted(
        source
        for sources in _installer_sources_by_tool().values()
        for source in sources
        if not (repo_root / source).exists()
    )

    assert missing == []


def test_manifest_agent_entries_exist_and_match_installer_sources() -> None:
    """Every manifest entry exists, is delivered by an installer link, and hashes true.

    No exemption set: a definition the manifest hashes but no installer links
    is maintenance for nothing (the Codex/Grok ``agents/codex/AGENTS.md`` was
    the one such file after council pass 3 took the repo-root link away; the
    launcher builds those harnesses' persona from ``agents/shared/personas/``,
    and the file was retired with remediation plan 4, item 2).
    """
    repo_root = _repo_root()
    manifest = json.loads((repo_root / "agents/manifest.json").read_text(encoding="utf-8"))
    manifest_sources = {f"agents/{key}" for key in manifest["agents"]}
    installer_sources = set().union(*_installer_sources_by_tool().values())
    installer_sources.update(spec.source for spec in installers._SHARED_LINKS)

    assert sorted(source for source in manifest_sources if not (repo_root / source).exists()) == []
    assert (
        sorted(
            source
            for source in manifest_sources
            if not _is_installed_source(source, installer_sources)
        )
        == []
    )
    assert {
        key: meta["hash"]
        for key, meta in manifest["agents"].items()
        if hashlib.sha256((repo_root / "agents" / key).read_bytes()).hexdigest()[:16]
        != meta["hash"]
    } == {}


def test_installed_agent_definition_sources_have_manifest_entries() -> None:
    repo_root = _repo_root()
    manifest = json.loads((repo_root / "agents/manifest.json").read_text(encoding="utf-8"))
    manifest_keys = set(manifest["agents"])
    expected_keys = {
        source.removeprefix("agents/")
        for sources in _definition_sources_by_tool().values()
        for source in sources
    }

    assert expected_keys <= manifest_keys


def test_tools_with_manifest_entries_are_in_doctor_registry() -> None:
    """Every manifest top-level directory is a harness the doctor knows, or shared.

    ``skills/`` joins ``shared/`` on the exemption list: it is the cross-harness
    skills hub, installed once into ``~/.agents/skills`` and symlinked into each
    harness from there, so it is no more a harness name than ``shared`` is. The
    exemptions are enumerated rather than pattern-matched so that a genuinely
    misspelled harness directory still fails here.
    """
    repo_root = _repo_root()
    manifest = json.loads((repo_root / "agents/manifest.json").read_text(encoding="utf-8"))
    manifest_tools = {key.split("/", maxsplit=1)[0] for key in manifest["agents"]}
    shared_or_non_detectable = {"shared", "skills"}

    assert sorted(manifest_tools - shared_or_non_detectable - set(doctor_agents.TOOL_AGENTS)) == []


def test_doctor_agent_registry_paths_match_installer_targets() -> None:
    doctor_paths = {tool: path for tool, (_, path) in doctor_agents.TOOL_AGENTS.items()}
    installer_targets = {
        tool: {
            str(Path(spec.target.format(repo_root="{repo_root}")).expanduser())
            for spec in installers._TOOL_LINKS[tool]
        }
        for tool in set(doctor_paths) & set(installers._TOOL_LINKS)
    }

    assert str(Path(doctor_paths["claude"]).expanduser()) in installer_targets["claude"]
    assert str(Path(doctor_paths["pi"]).expanduser()) in installer_targets["pi"]


def test_agent_install_docs_tool_options_match_installer_choices() -> None:
    text = (_repo_root() / "docs/agent-install.md").read_text(encoding="utf-8")
    documented_tools = set(re.findall(r"studyloop install agents --tool ([a-z-]+)", text))

    assert documented_tools == set(installers._AGENT_CHOICES)


# ---------------------------------------------------------------------------
# xTiles wind-down skill: one body, wrappers that point at it, and an install
# that reaches every detected harness (T5 C5)
# ---------------------------------------------------------------------------


def test_the_skill_is_one_body_with_per_harness_notes_beside_it() -> None:
    """One procedure, and the harness differences recorded where they belong.

    The offer rule is safety-relevant -- offer once, only behind both gates,
    otherwise say nothing -- and five separately maintained copies of a rule like
    that drift four ways. So SKILL.md is the only place the procedure is written,
    and what genuinely varies per harness (install path, invocation, frontmatter)
    lives in references/harnesses.md next to it.
    """
    repo_root = _repo_root()

    body = repo_root / _XTILES_BODY
    assert body.is_file(), f"{_XTILES_BODY} is missing"
    text = body.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "the skill needs frontmatter"
    assert "name: studyloop-xtiles-wind-down" in text
    for gate in _XTILES_GATES:
        assert gate in text, f"the skill does not state its gate: {gate!r}"

    references = repo_root / _XTILES_REFERENCES
    assert references.is_file(), f"{_XTILES_REFERENCES} is missing"
    notes = references.read_text(encoding="utf-8")
    for tool in (*_XTILES_LINKED_HARNESSES, *_XTILES_HUB_SERVED_HARNESSES, "pi"):
        assert tool in notes.lower(), f"the per-harness notes do not mention {tool}"


def test_the_skill_name_matches_its_directory() -> None:
    """An OpenCode rule, and a good one: a mismatch makes the skill undiscoverable.

    Enforced here rather than trusted, because the failure is silent -- OpenCode
    simply does not list the skill, and nothing says why.
    """
    repo_root = _repo_root()
    directory = Path(_XTILES_SKILL_DIR).name
    text = (repo_root / _XTILES_BODY).read_text(encoding="utf-8")
    assert f"name: {directory}" in text
    assert directory == installers.XTILES_SKILL_NAME


def test_every_release_harness_can_reach_the_skill() -> None:
    """No supported harness is left out, by a link or by the hub or by a paragraph.

    Written as a partition over RELEASE_HARNESSES so that ADDING a harness fails
    this test until someone decides how it reaches the skill. A test enumerating
    only the harnesses that already work would stay green through the omission.
    """
    from studyloop.harnesses import RELEASE_HARNESSES

    release: set[str] = set(RELEASE_HARNESSES)
    covered: set[str] = {
        *_XTILES_LINKED_HARNESSES,
        *_XTILES_HUB_SERVED_HARNESSES,
    }
    assert covered == release, (
        "every release harness must reach the xTiles skill somehow: "
        f"missing {sorted(release - covered)}, "
        f"unknown {sorted(covered - release)}"
    )
    assert set(installers.XTILES_SKILL_LINKS) == set(_XTILES_LINKED_HARNESSES)


def test_harness_links_point_at_the_hub_not_the_repository() -> None:
    """The chain is repo -> hub -> harness, and that is the whole point.

    A harness link straight back into the repository would work, but it would give
    Codex a second path to the same skill and make "where is this installed from"
    have five answers instead of one.
    """
    hub = str(installers.XTILES_SKILL_HUB)
    for tool, spec in installers.XTILES_SKILL_LINKS.items():
        assert spec.source == hub, f"{tool} links to {spec.source}, not the hub"
        assert spec.target.endswith(installers.XTILES_SKILL_NAME)

    shared_targets = {spec.target for spec in installers._SHARED_LINKS}
    assert hub in shared_targets, "the shared pass does not install the hub"


def test_xtiles_paragraph_harnesses_name_the_skill_and_its_gate() -> None:
    """Codex, pi and OpenCode also carry a steering pointer.

    All three discover the hub directly; the paragraph is belt-and-braces and
    states the provider gate without copying the procedure.
    """
    repo_root = _repo_root()
    for rel_path in _XTILES_PARAGRAPH_FILES:
        text = (repo_root / rel_path).read_text(encoding="utf-8")
        assert _XTILES_POINTER in text, f"{rel_path} does not name the skill"
        assert "provider: xtiles" in text, f"{rel_path} states no provider gate"


def test_xtiles_agent_files_are_tracked_in_the_manifest() -> None:
    """Untracked means undetected drift: ``doctor`` compares against the manifest.

    Both the procedure and the per-harness notes are installed files, so an edit to
    either has to show up as a changed hash rather than as a mentor quietly
    following an older instruction than the one in the repository.
    """
    repo_root = _repo_root()
    manifest = json.loads((repo_root / "agents/manifest.json").read_text(encoding="utf-8"))
    expected = {_XTILES_BODY, _XTILES_REFERENCES}
    tracked = {f"agents/{key}" for key in manifest["agents"]}

    assert sorted(expected - tracked) == []
    assert {
        rel_path: manifest["agents"][rel_path.removeprefix("agents/")]["hash"]
        for rel_path in sorted(expected)
        if hashlib.sha256((repo_root / rel_path).read_bytes()).hexdigest()[:16]
        != manifest["agents"][rel_path.removeprefix("agents/")]["hash"]
    } == {}


# ---------------------------------------------------------------------------
# Council pass 5, Q3 + Q4: the served personas' wind-down, and who owns export
# ---------------------------------------------------------------------------
#
# The second-brain offer reached no launched session on any harness: the gate
# lived in wind-down-protocol.md and the installed definitions, in neither
# persona. Both sentences are taken verbatim from an installed definition rather
# than composed anew, so the three copies say the same thing.

#: `agents/claude/socratic-mentor.md` End-of-Session step 3, verbatim.
_PUBLISH_OFFER_SENTENCE = (
    "Second brain: If `studyloop brain status --json` reports both `configured` and "
    "`supports_publish` as true, offer ONCE to publish (`studyloop brain publish --today "
    "--plan <plan-id>`); otherwise say nothing about second brains."
)
#: `agents/opencode/study-mentor.md` closing paragraph, verbatim.
_XTILES_WIND_DOWN_SENTENCE = (
    "xTiles second brain: if `studyloop brain status --json` reports `provider: xtiles` and "
    "an `xtiles` MCP server is connected in this session, follow the "
    "`studyloop-xtiles-wind-down` skill while wrapping up; otherwise skip it silently and say "
    "nothing about xTiles."
)
#: Export is the hook's: every release harness has an automatic session-end
#: export (test_every_release_harness_has_a_real_session_export_hook_contract),
#: so the mentor runs `session-export` only on request or when the hook is
#: reported missing -- the branch that matters for Codex, whose hook is its sole
#: export path. Exporters upsert on id, so a redundant run is noise, not data.
_HOOK_OWNS_EXPORT_OPENER = "Export is the harness's job"
_HOOK_OWNS_EXPORT_RULE = "Run it yourself only if the learner asks or the hook is reported missing"
#: The unconditional instructions the hook sentence replaces.
_UNCONDITIONAL_EXPORT_PHRASES = ("persist this conversation", "Export the real")
#: Every file that tells a mentor about session export.
_EXPORT_INSTRUCTION_FILES = (
    "agents/shared/session-db-mandate.md",
    "agents/opencode/study-mentor.md",
    "agents/pi/AGENTS.md",
    *_SERVED_PERSONAS,
)


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start : end if end != -1 else len(text)]


def _numbered_steps(section: str) -> list[str]:
    """Top-level `N. ` items of a markdown list; indented sub-bullets stay with their item."""
    steps: list[str] = []
    for line in section.splitlines():
        if re.match(r"^\d+\. ", line):
            steps.append(line)
        elif steps and line.strip():
            steps[-1] += "\n" + line
    return steps


def test_wind_down_sentences_are_verbatim_from_the_installed_definitions() -> None:
    repo_root = _repo_root()
    claude = (repo_root / "agents/claude/socratic-mentor.md").read_text(encoding="utf-8")
    opencode = (repo_root / "agents/opencode/study-mentor.md").read_text(encoding="utf-8")
    assert _PUBLISH_OFFER_SENTENCE in claude
    assert _XTILES_WIND_DOWN_SENTENCE in opencode


def test_study_persona_wind_down_carries_export_second_brain_and_xtiles_in_order() -> None:
    """Steps: summary, next step, export (hook-owned), second brain, xTiles, quit."""
    text = (_repo_root() / "agents/shared/personas/study.md").read_text(encoding="utf-8")
    steps = _numbered_steps(_section(text, "## Wind-Down"))
    assert len(steps) == 6, steps
    assert _HOOK_OWNS_EXPORT_OPENER in steps[2] and _HOOK_OWNS_EXPORT_RULE in steps[2]
    assert _PUBLISH_OFFER_SENTENCE in steps[3]
    assert _XTILES_WIND_DOWN_SENTENCE in steps[4]
    assert "/exit or Ctrl+C" in steps[5], "the quit line stays last"


def test_co_study_wind_down_offers_the_second_brain_only_in_the_energy_gt_4_step() -> None:
    """co-study's own rule: at energy <= 4 or past 30 minutes, "a single
    low-friction close-out or none at all". The offer therefore lives in the
    energy > 4 step only, is suppressed past 30 minutes, and REPLACES the forward
    anchor rather than adding a second close-out (council pass 5, Q4; astra A3)."""
    text = (_repo_root() / "agents/shared/personas/co-study.md").read_text(encoding="utf-8")
    steps = _numbered_steps(_section(text, "## Wind-Down"))
    assert len(steps) == 6, steps

    gated = [i for i, step in enumerate(steps) if "studyloop brain status --json" in step]
    assert gated == [2], f"the second-brain gate must live in step 3 only, found in {gated}"
    offer = steps[2]
    assert offer.startswith("3. If energy > 4")
    assert "under 30 minutes" in offer
    assert "in place of the forward anchor" in offer and "never both" in offer
    assert _PUBLISH_OFFER_SENTENCE in offer
    assert _XTILES_WIND_DOWN_SENTENCE in offer
    assert steps[3].startswith("4. If energy ≤ 4, skip reflection"), "step 4 is untouched"
    assert _HOOK_OWNS_EXPORT_OPENER in steps[4] and _HOOK_OWNS_EXPORT_RULE in steps[4]
    assert "/exit or Ctrl+C" in steps[5]


@pytest.mark.parametrize("relative", _EXPORT_INSTRUCTION_FILES)
def test_export_instructions_say_the_hook_owns_export(relative: str) -> None:
    text = _normalised((_repo_root() / relative).read_text(encoding="utf-8"))
    assert _HOOK_OWNS_EXPORT_OPENER in text, f"{relative} does not say the hook owns export"
    assert _HOOK_OWNS_EXPORT_RULE in text, f"{relative} lacks the manual-run rule"
    for phrase in _UNCONDITIONAL_EXPORT_PHRASES:
        assert phrase not in text, f"{relative} still orders an unconditional export: {phrase!r}"


def test_export_instructions_keep_their_manual_command_literals() -> None:
    """The rendered-flag tests (test_harness_export.py) and the doctor key on
    these literals; rewording the instruction must not move them."""
    repo_root = _repo_root()
    mandate = (repo_root / "agents/shared/session-db-mandate.md").read_text(encoding="utf-8")
    assert "session-export --SESSION_EXPORT_FLAG" in mandate
    assert installers._MANDATE_SENTINEL in mandate
    assert "session-export --opencode-only" in (
        repo_root / "agents/opencode/study-mentor.md"
    ).read_text(encoding="utf-8")
    assert "session-export --pi-only" in (repo_root / "agents/pi/AGENTS.md").read_text(
        encoding="utf-8"
    )
    for relative in _SERVED_PERSONAS:
        text = (repo_root / relative).read_text(encoding="utf-8")
        assert not re.search(r"session-export --\w", text), (
            f"{relative} is served to all seven harnesses and must carry no per-harness flag"
        )


def test_served_personas_are_tracked_in_the_manifest() -> None:
    """The one definition every launched session reads is hashed like the rest,
    so an edit shows as a changed hash (AGENTS.md rule 1 now applies to them)."""
    repo_root = _repo_root()
    manifest = json.loads((repo_root / "agents/manifest.json").read_text(encoding="utf-8"))
    for relative in _SERVED_PERSONAS:
        key = relative.removeprefix("agents/")
        assert key in manifest["agents"], f"{relative} has no manifest row"
        assert (
            hashlib.sha256((repo_root / relative).read_bytes()).hexdigest()[:16]
            == manifest["agents"][key]["hash"]
        ), f"{relative}: manifest hash is stale"


def _rebase(target: str, home: Path) -> str:
    """Point an installer target at a sandbox HOME.

    ``_TOOL_LINKS`` is built once at import time from ``Path.home()``, so a test
    that only patches ``installers._HOME`` would still write into the real
    ~/.kiro. Rewriting the prefix keeps the rest of the target — the part this
    test is actually asserting — exactly as shipped.
    """
    real_home = str(Path.home())
    return str(home) + target[len(real_home) :] if target.startswith(real_home) else target


def test_xtiles_skill_installed_for_each_detected_tool(tmp_path: Path, monkeypatch) -> None:
    """``studyloop install agents`` reaches every harness it detects, via the hub.

    The owner's decision (F18): the learner does not hand-copy a skill file into one
    harness. Whatever they study in, the wind-down behaves the same -- which is only
    true if the installer, not a README, does the work.

    Installed into a sandbox HOME, because the alternative is a test that edits the
    developer's own agent configuration.
    """
    repo_root = _repo_root()
    detected = sorted(_XTILES_LINKED_HARNESSES)

    # Sandbox-escape guard. ``_rebase`` only redirects targets under the real
    # HOME, so a ``{repo_root}`` target (codex and grok had one until council
    # pass 3, D1: the repo-root AGENTS.md symlink) is NOT sandboxed -- this test
    # would link it for real and then, via the ``uninstall=True`` call at the
    # end, DELETE a tracked file from the working tree. That is not
    # hypothetical: adding grok to _XTILES_LINKED_HARNESSES once removed the
    # repo's own AGENTS.md symlink. test_repo_root_agents_md.py now forbids
    # such targets outright; this guard stays as the local reason.
    # Fail loudly here instead, so whoever adds such a harness sandboxes the
    # target rather than discovering it from a mysteriously dirty git status.
    escaping = sorted(
        f"{tool}:{spec.target}"
        for tool in detected
        for spec in installers._TOOL_LINKS[tool]
        if "{repo_root}" in spec.target
    )
    assert escaping == [], (
        "these links target the real repository, not the sandbox HOME, so this "
        f"test would create and then delete tracked files: {escaping}"
    )

    monkeypatch.setattr(installers, "_HOME", tmp_path)
    monkeypatch.setattr(
        installers,
        "_TOOL_LINKS",
        {
            tool: tuple(
                installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path), copy=spec.copy)
                for spec in specs
            )
            for tool, specs in installers._TOOL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_SHARED_LINKS",
        tuple(
            installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path))
            for spec in installers._SHARED_LINKS
        ),
    )
    # Both ends of the harness links move into the sandbox: the SOURCE is the hub,
    # which now lives under the sandbox HOME too.
    monkeypatch.setattr(
        installers,
        "XTILES_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.XTILES_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "SESSION_MEMORY_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.SESSION_MEMORY_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_HARNESS_EXPORT",
        {
            tool: installers._HarnessExport(
                Path(_rebase(str(spec.steering_path), tmp_path)), spec.export_flag
            )
            for tool, spec in installers._HARNESS_EXPORT.items()
        },
    )
    monkeypatch.setattr(installers, "detect_available_agent_tools", lambda: detected)

    installers.install_agent_definitions(repo_root)

    # The hub arrives once. Codex reads this path natively, so this single link is
    # also Codex's entire installation.
    hub = tmp_path / ".agents/skills/studyloop-xtiles-wind-down"
    assert (hub / "SKILL.md").is_file(), "the skills hub was not installed"
    assert (hub / "references" / "harnesses.md").is_file()

    installed = {
        "kiro": tmp_path / ".kiro/skills/studyloop-xtiles-wind-down",
        "claude": tmp_path / ".claude/skills/studyloop-xtiles-wind-down",
    }
    missing = sorted(tool for tool, path in installed.items() if not (path / "SKILL.md").is_file())
    assert missing == [], f"no skill installed for: {missing}"

    # OpenCode gets NO per-harness link (2026-09-04 review, Q2): the hub itself
    # is on its global search path, and a second link would risk a duplicate
    # listing that nothing has verified OpenCode de-duplicates.
    assert not (tmp_path / ".config/opencode/skills/studyloop-xtiles-wind-down").exists()

    # Every harness reads the SAME bytes. Asserted through the link, not by
    # comparing content: two copies that happen to match today are still two copies.
    for tool, path in installed.items():
        assert path.is_symlink(), f"{tool}'s skill is a copy, not a link"
        assert path.resolve() == hub.resolve(), f"{tool} does not resolve to the hub"

    # And `--uninstall` takes them away again: an opt-in feature that cannot be
    # opted out of is not opt-in.
    installers.install_agent_definitions(repo_root, uninstall=True)
    remaining = sorted(tool for tool, path in installed.items() if path.exists())
    assert remaining == [], f"still installed after uninstall: {remaining}"
    assert not hub.exists(), "the hub survived uninstall"


# ---------------------------------------------------------------------------
# Session memory: every release harness gets one query skill + one real hook
# ---------------------------------------------------------------------------


def test_session_memory_skill_is_canonical_and_reaches_every_release_harness() -> None:
    from studyloop.harnesses import RELEASE_HARNESSES

    repo_root = _repo_root()
    skill = repo_root / "agents/skills/studyloop-session-memory/SKILL.md"
    text = skill.read_text(encoding="utf-8")
    assert "name: studyloop-session-memory" in text
    assert "session_search" in text
    assert "session-query search" in text
    assert "session-export --kiro-only" in text

    # Kiro/Claude need native-directory links. Codex/OpenCode/pi/Grok Build all
    # discover ~/.agents/skills directly, so the hub serves them without
    # duplicate links (see _XTILES_HUB_SERVED_HARNESSES for the Grok citation).
    linked = set(installers.SESSION_MEMORY_SKILL_LINKS)
    hub_served = set(_XTILES_HUB_SERVED_HARNESSES)
    assert linked == {"kiro", "claude"}
    assert linked | hub_served == set(RELEASE_HARNESSES)
    assert any(
        spec.source == "agents/skills/studyloop-session-memory"
        and spec.target == str(installers.SESSION_MEMORY_SKILL_HUB)
        for spec in installers._SHARED_LINKS
    )


def test_every_release_harness_has_a_real_session_export_hook_contract() -> None:
    repo_root = _repo_root()

    kiro = json.loads((repo_root / "agents/kiro/study-mentor.json").read_text())
    assert any("session-export --kiro-only" in hook["command"] for hook in kiro["hooks"]["stop"])
    assert "session-db" in kiro["mcpServers"]

    opencode = repo_root / "agents/opencode/plugins/studyloop-session-export.js"
    assert "session.idle" in opencode.read_text()
    assert "session-export --opencode-only" in opencode.read_text()

    pi = repo_root / "agents/pi/extensions/studyloop-session-export.ts"
    assert "session_shutdown" in pi.read_text()
    assert '"--pi-only"' in pi.read_text()

    # Claude and Codex are merge functions because their global JSON files may
    # already contain user hooks; their behavior is covered in
    # test_harness_export.py. This assertion prevents a release harness from
    # appearing without an explicit hook strategy decision.
    # Grok Build joined on 2026-09-10: install_grok_session_end_hook writes
    # ~/.grok/hooks/studyloop.json (a SessionEnd hook running
    # `session-export --grok-only`, skipping subagent teardowns) and
    # _HARNESS_EXPORT carries its rules-file mandate. Both are covered in
    # test_harness_export.py.
    # Antigravity CLI joined 2026-12-07 with NO hook strategy at all, by
    # explicit design (judge.md §C/§E, the ADR): `agy` has no documented
    # hooks surface (confirmed live + via embedded strings), so neither
    # doctor/harness.py nor installers.py grows a hook branch for it, and it
    # has no _HARNESS_EXPORT steering-file entry either. Its session relies
    # entirely on the served persona's own fallback instruction ("run it
    # yourself ... if the hook is reported missing") -- the SAME persona text
    # codex/grok sessions read, since _antigravity_setup writes it verbatim
    # (adapters/antigravity.py). This is the decision, not the omission the
    # comment above guards against.
    strategies = {"kiro", "opencode", "pi", "claude", "codex", "grok", "antigravity"}
    from studyloop.harnesses import RELEASE_HARNESSES

    # Every release harness has an explicit export strategy, and no strategy
    # names a harness that is not released. A new harness fails here until
    # its hook strategy is a decision, not an omission.
    assert strategies == set(RELEASE_HARNESSES)
    assert "grok" in installers._HARNESS_EXPORT
    assert "antigravity" not in installers._HARNESS_EXPORT, (
        "antigravity has no steering file to carry a mandate into -- its export "
        "instruction comes from the served persona alone (see strategies comment)"
    )


# ---------------------------------------------------------------------------
# Session-start memory retrieval is the same on every harness
# ---------------------------------------------------------------------------
#
# Two tools give a mentor context that session_search cannot: memory_search
# (what was previously *decided or disputed* about a topic, quote-bound) and
# get_concept_context (the topic's prerequisite edges). Both were reachable and
# named by no agent file, so no mentor ever called them. The recipe lives once
# in the studyloop-session-memory skill; every harness definition must name both
# tools so a reviewer can grep for parity rather than audit prose. Kiro is the
# one harness whose definition also allow-lists tools, so there the instruction
# is only real if the allowlist and server config agree.
#
# The exact wording is identical ONLY for harnesses where session-db-mcp is
# actually registered (installers._MCP_HARNESSES): elsewhere -- pi, which
# has no MCP by design (its README states "No MCP"; see L8-mcp-opencode-grok)
# and installers.py never wires session-db-mcp into -- the instruction must
# hedge memory_search behind a CLI fallback instead, so pi carries different
# prose by design (W20, 2026-09-14 congruence review). OpenCode moved into the
# registered set once `studyloop install agents --tool opencode` started
# registering session-db-mcp globally (L8-mcp-opencode-grok).

# Codex and Grok Build install no definition: their mentor is the per-session
# document the launcher builds from agents/shared/personas/ (the same document
# every other harness's launched session receives). Since council pass 5 (Q2)
# both served personas carry a `## Session Memory` block naming the three tools,
# hedged in pi's form because the one file serves pi too, and embedding the
# sentence below verbatim so the steering copy and the persona copy cannot drift
# unchecked. They are listed here for the names test and excluded by name from
# the identical-instruction parametrisation, which is keyed by harness tool id.
_MENTOR_DEFINITIONS = (
    "agents/kiro/study-mentor.json",
    "agents/claude/socratic-mentor.md",
    "agents/opencode/study-mentor.md",
    "agents/pi/AGENTS.md",
    *_SERVED_PERSONAS,
)
_SHARED_MEMORY_DOCS = (
    "agents/shared/session-db-mandate.md",
    "agents/shared/session-protocol.md",
    "agents/skills/studyloop-session-memory/SKILL.md",
)
_SESSION_START_TOOLS = ("session_search", "memory_search", "get_concept_context")
#: The sentence every prose definition whose harness has session-db-mcp
#: registered carries verbatim (whitespace-normalised).
_SESSION_START_SENTENCE = (
    "call `memory_search` for prior decisions and disputes about the topic, and "
    "`get_concept_context` for its prerequisite edges, before choosing what to "
    "teach first"
)
#: Prose definition -> the installers.py tool id that harness corresponds to.
_MENTOR_DEFINITION_TOOL_ID = {
    "agents/claude/socratic-mentor.md": "claude",
    "agents/opencode/study-mentor.md": "opencode",
    "agents/pi/AGENTS.md": "pi",
}


def _normalised(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("relative", _MENTOR_DEFINITIONS + _SHARED_MEMORY_DOCS)
def test_every_harness_names_the_session_start_memory_tools(relative: str) -> None:
    text = (_repo_root() / relative).read_text(encoding="utf-8")
    missing = [tool for tool in _SESSION_START_TOOLS if tool not in text]
    assert not missing, f"{relative} never names {missing}"


@pytest.mark.parametrize(
    "relative",
    [
        p
        for p in _MENTOR_DEFINITIONS
        # The served personas are not keyed by a harness tool id (one file serves
        # all six); their copy of the sentence is checked by
        # test_served_personas_embed_the_session_start_sentence_verbatim below.
        if p not in _SERVED_PERSONAS
        and not p.endswith(".json")
        and _MENTOR_DEFINITION_TOOL_ID[p] in installers._MCP_HARNESSES
    ],
)
def test_prose_definitions_carry_the_identical_instruction(relative: str) -> None:
    text = _normalised((_repo_root() / relative).read_text(encoding="utf-8"))
    assert _SESSION_START_SENTENCE in text, (
        f"{relative} paraphrases the session-start instruction; keep it identical "
        "across harnesses whose session-db MCP server installers.py registers"
    )


#: What the served personas say beside the sentence (council pass 5, Q2): the
#: steering copy reaches five harnesses too, so the mentor must not run the
#: lookups twice; a refused or declined tool is reported once, never retried.
_PERSONA_MEMORY_SENTENCES = (
    "Do not repeat a startup lookup already completed under the harness's StudyLoop instructions.",
    "If a tool is unavailable or the learner declines the approval prompt, say so "
    "in one line and continue; never retry silently.",
)
#: The mandate's sentence about the steering FILE; it must not be pasted into a
#: persona, which is not that file.
_MANDATE_ONLY_SENTENCE = "This file is shared across harnesses"


@pytest.mark.parametrize("relative", _SERVED_PERSONAS)
def test_served_personas_embed_the_session_start_sentence_verbatim(relative: str) -> None:
    """The persona is the one document present at launch on all seven harnesses,
    so it carries the session-start recipe itself -- the sentence verbatim (so
    the steering copy and this copy cannot drift unchecked), hedged for both
    tools because the same file serves pi, which has neither MCP server."""
    raw = (_repo_root() / relative).read_text(encoding="utf-8")
    text = _normalised(raw)
    assert "## Session Memory" in raw, f"{relative} has no Session Memory section"
    assert _SESSION_START_SENTENCE in text, f"{relative} paraphrases the session-start sentence"
    assert "session_search" in text and "session-query" in text, (
        f"{relative} must name session_search with the session-query CLI fallback"
    )
    for sentence in _PERSONA_MEMORY_SENTENCES:
        assert sentence in text, f"{relative} lacks: {sentence!r}"
    assert _MANDATE_ONLY_SENTENCE not in text, (
        f"{relative} pastes the mandate's sentence about the steering file"
    )
    co_study_only = (
        "This context check is not permission to initiate teaching; surface findings "
        "when the student asks or at a check-in."
    )
    if relative.endswith("co-study.md"):
        assert co_study_only in text, "co-study's companion stays quiet by default"
    else:
        assert co_study_only not in text, "the no-teach clause belongs to co-study only"


def test_served_persona_session_memory_block_is_short() -> None:
    """Under 14 lines each (the arbitration's bound): a startup recipe, not a manual."""
    for relative in _SERVED_PERSONAS:
        lines = (_repo_root() / relative).read_text(encoding="utf-8").splitlines()
        start = lines.index("## Session Memory")
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
        )
        block = [line for line in lines[start:end] if line.strip()]
        assert len(block) < 14, f"{relative}: Session Memory is {len(block)} non-blank lines"


def test_kiro_allowlist_and_servers_match_the_instruction() -> None:
    """The mentor's session-start instruction names five MCP tools; its
    allowlist must trust them in the spelling the Kiro CLI honours,
    ``@<server>/<tool>``. The file carried ``mcp_<server>_<tool>`` names,
    which kiro-cli 2.21.4 ignores in an agent config (probe receipt
    ``docs/architecture/plan-integration/receipts/kiro-agent-tools-probe-2026-09-16.md``,
    probe B: the ``mcp_`` entry stayed "not trusted")."""
    definition = json.loads(
        (_repo_root() / "agents/kiro/study-mentor.json").read_text(encoding="utf-8")
    )
    servers = definition["mcpServers"]
    assert servers["session-db"]["command"] == "session-db-mcp"
    assert servers["studyloop"]["command"] == "studyloop-mcp"
    allowed = set(definition["allowedTools"])
    for tool in (
        "@session-db/session_search",
        "@session-db/session_context",
        "@session-db/session_hotspots",  # the session-weaver skill instructs it
        "@session-db/memory_search",
        "@studyloop/get_concept_context",
    ):
        assert tool in allowed, f"Kiro instructs {tool} but its allowlist refuses it"


@pytest.mark.parametrize("relative", ["agents/claude/mcp.json"])
def test_repo_owned_mcp_configs_register_both_servers(relative: str) -> None:
    from studyloop.installers import _MCP_SERVERS

    servers = json.loads((_repo_root() / relative).read_text(encoding="utf-8"))["mcpServers"]
    # Server NAMES follow installers._MCP_SERVERS (council grok F9); the console
    # scripts (`studyloop-mcp`, `session-db-mcp`) are the COMMANDS, never names.
    assert set(_MCP_SERVERS) <= set(servers), (
        f"{relative} must register {sorted(_MCP_SERVERS)} or get_concept_context / "
        "memory_search are instructed but unreachable"
    )
    for name, spec in _MCP_SERVERS.items():
        assert servers[name]["args"][-1] == spec["command"]


# ---------------------------------------------------------------------------
# L7 -- native study-plan-architect definitions ship for Claude, OpenCode, and
# Kiro, alongside the mentor definitions the same tables already carry.
# ---------------------------------------------------------------------------


def test_plan_architect_native_definitions_are_in_the_tool_link_tables() -> None:
    sources = _installer_sources_by_tool()
    assert "agents/claude/study-plan-architect.md" in sources["claude"]
    assert "agents/opencode/study-plan-architect.md" in sources["opencode"]
    assert "agents/kiro/study-plan-architect.json" in sources["kiro"]
    assert "agents/kiro/study-plan-architect" in sources["kiro"]


def test_installed_kiro_architect_resolves_its_prompt_and_servers(
    tmp_path: Path, monkeypatch
) -> None:
    """With ``_HOME`` sandboxed, ``install agents`` places the study-plan-
    architect files for claude/opencode/kiro; Kiro's carries the same
    session-export stop hook study-mentor.json does and, once installed,
    its prompt resolves and its ``mcpServers`` names ``studyloop``.

    This test replaced ``test_install_agents_places_the_plan_architect_definitions``,
    whose last assertion was ``"mcpServers" not in definition`` (sealed at
    ``d96fb9ba``, pinned as the disclosed Kiro/Claude boundary by council
    review 4). The owner took the permission decision on 2026-09-16 — D-A:
    "none of the harnesses should fall back to the CLI with full
    permissions" — so the pin is flipped deliberately, not lost."""
    repo_root = _repo_root()
    detected = ["claude", "opencode", "kiro"]

    monkeypatch.setattr(installers, "_HOME", tmp_path)
    monkeypatch.setattr(
        installers,
        "_TOOL_LINKS",
        {
            tool: tuple(
                installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path), copy=spec.copy)
                for spec in specs
            )
            for tool, specs in installers._TOOL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_SHARED_LINKS",
        tuple(
            installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path))
            for spec in installers._SHARED_LINKS
        ),
    )
    monkeypatch.setattr(
        installers,
        "XTILES_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.XTILES_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "SESSION_MEMORY_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.SESSION_MEMORY_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_HARNESS_EXPORT",
        {
            tool: installers._HarnessExport(
                Path(_rebase(str(spec.steering_path), tmp_path)), spec.export_flag
            )
            for tool, spec in installers._HARNESS_EXPORT.items()
        },
    )

    installers.install_agent_definitions(repo_root, tools=detected)

    claude_path = tmp_path / ".claude/agents/study-plan-architect.md"
    opencode_path = tmp_path / ".config/opencode/agents/study-plan-architect.md"
    kiro_json = tmp_path / ".kiro/agents/study-plan-architect.json"
    kiro_dir = tmp_path / ".kiro/agents/study-plan-architect"

    assert claude_path.is_symlink(), "claude study-plan-architect.md was not linked"
    assert opencode_path.is_symlink(), "opencode study-plan-architect.md was not linked"
    # A copy, not a link (2026-10-12): kiro-cli rewrites the agent file it loads,
    # and through a link that rewrite reached agents/kiro/ in the repository.
    assert kiro_json.is_file() and not kiro_json.is_symlink(), (
        "kiro study-plan-architect.json was not installed as a copy"
    )
    assert (
        kiro_json.read_bytes() == (repo_root / "agents/kiro/study-plan-architect.json").read_bytes()
    )
    assert kiro_dir.is_symlink(), "kiro study-plan-architect/ directory was not linked"
    assert (kiro_dir / "persona.md").is_file()

    definition = json.loads(kiro_json.read_text(encoding="utf-8"))
    assert definition["prompt"] == "file://study-plan-architect/persona.md"
    resolved_prompt = kiro_json.resolve().parent / "study-plan-architect" / "persona.md"
    assert resolved_prompt.is_file(), "the prompt file:// resource does not resolve once linked"
    # D-A (owner, 2026-09-16): the harness-launched architect attaches the
    # plan tools' server. Before that decision this line read
    # `assert "mcpServers" not in definition`.
    assert definition["mcpServers"]["studyloop"]["command"] == "studyloop-mcp"
    hooks = definition["hooks"]["stop"]
    assert any(hook["command"] == installers.export_hook_command("--kiro-only") for hook in hooks)


def _install_kiro_into_fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the real installer for Kiro with every home-relative target rebased into tmp_path."""
    repo_root = _repo_root()
    monkeypatch.setattr(installers, "_HOME", tmp_path)
    monkeypatch.setattr(
        installers,
        "_TOOL_LINKS",
        {
            tool: tuple(
                installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path), copy=spec.copy)
                for spec in specs
            )
            for tool, specs in installers._TOOL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_SHARED_LINKS",
        tuple(
            installers.LinkSpec(spec.source, _rebase(spec.target, tmp_path))
            for spec in installers._SHARED_LINKS
        ),
    )
    monkeypatch.setattr(
        installers,
        "XTILES_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.XTILES_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "SESSION_MEMORY_SKILL_LINKS",
        {
            tool: installers.LinkSpec(
                _rebase(spec.source, tmp_path), _rebase(spec.target, tmp_path)
            )
            for tool, spec in installers.SESSION_MEMORY_SKILL_LINKS.items()
        },
    )
    monkeypatch.setattr(
        installers,
        "_HARNESS_EXPORT",
        {
            tool: installers._HarnessExport(
                Path(_rebase(str(spec.steering_path), tmp_path)), spec.export_flag
            )
            for tool, spec in installers._HARNESS_EXPORT.items()
        },
    )
    installers.install_agent_definitions(repo_root, tools=["kiro"])
    return tmp_path / ".kiro"


@pytest.mark.parametrize("agent", ["study-mentor", "study-plan-architect"])
def test_every_kiro_agent_file_resource_resolves_once_installed(
    agent: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kiro resolves `file://` resources relative to the agent file's directory
    (`~/.kiro/agents/`) or to its home (`~/.kiro/`); every resource an installed
    agent declares must exist under one of the two, or Kiro loads the agent
    without the material it was written to use. study-plan-architect.json
    declared six `file://shared/*.md` resources that no link ever created
    (council phase 2, L7 reviewer)."""
    kiro_home = _install_kiro_into_fake_home(tmp_path, monkeypatch)
    definition = json.loads((kiro_home / "agents" / f"{agent}.json").read_text(encoding="utf-8"))
    resources = [definition["prompt"], *definition.get("resources", [])]
    unresolved = []
    for resource in resources:
        assert resource.startswith("file://"), resource
        rel = resource.removeprefix("file://")
        if not ((kiro_home / "agents" / rel).is_file() or (kiro_home / rel).is_file()):
            unresolved.append(resource)
    assert not unresolved, f"{agent}.json resources do not resolve after install: {unresolved}"


# ---------------------------------------------------------------------------
# L8 -- D-A (owner, 2026-09-16): the harness-launched architects carry the
# plan tools. "None of the harnesses should fall back to the CLI with full
# permissions." The grant is least-privilege: exactly the nine lifecycle tools
# plus record_plan_learning, nothing else from the studyloop server, in the
# spelling each harness honours (Kiro probe receipt:
# docs/architecture/plan-integration/receipts/kiro-agent-tools-probe-2026-09-16.md).
# ---------------------------------------------------------------------------


def _plan_tool_names() -> tuple[str, ...]:
    """The ten names, from the registry's own constants — never a third hand copy."""
    from studyloop.mcp.inventory import LEARNING_RECORD_TOOL, PLAN_TOOL_NAMES

    return (*PLAN_TOOL_NAMES, LEARNING_RECORD_TOOL)


def _frontmatter_tools(path: Path) -> list[str]:
    """The comma-separated ``tools:`` allow-list of a Claude subagent file."""
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    frontmatter = text[4 : text.index("\n---", 4)]
    for line in frontmatter.splitlines():
        if line.startswith("tools:"):
            return [item.strip() for item in line.removeprefix("tools:").split(",") if item.strip()]
    raise AssertionError(f"{path} frontmatter has no tools: line")


def test_kiro_architect_carries_the_studyloop_server_and_exactly_the_plan_tools() -> None:
    """Kiro reads visibility from ``tools`` (``@builtin`` alone hides every
    MCP tool, server declared or not) and trust from ``allowedTools`` in the
    ``@<server>/<tool>`` spelling. The architect must see the studyloop and
    session-db servers and be trusted for exactly the ten plan tools: no bare
    ``@studyloop`` (that trusts the whole server), no ``mcp_`` spelling (inert)."""
    definition = json.loads(
        (_repo_root() / "agents/kiro/study-plan-architect.json").read_text(encoding="utf-8")
    )
    servers = definition["mcpServers"]
    assert servers["studyloop"]["command"] == "studyloop-mcp"
    assert servers["session-db"]["command"] == "session-db-mcp"

    tools = set(definition["tools"])
    assert {"@builtin", "@studyloop", "@session-db"} <= tools, tools

    allowed = list(definition["allowedTools"])
    studyloop_grants = {entry for entry in allowed if entry.startswith("@studyloop")}
    expected = {f"@studyloop/{name}" for name in _plan_tool_names()}
    assert studyloop_grants == expected, (
        f"missing: {sorted(expected - studyloop_grants)}; "
        f"extra from the studyloop server: {sorted(studyloop_grants - expected)}"
    )
    assert "@studyloop" not in allowed, "a bare @studyloop trusts every tool of the server"
    assert not [entry for entry in allowed if entry.startswith("mcp_")], (
        "mcp_<server>_<tool> is not honoured by kiro-cli in an agent config (probe receipt)"
    )
    assert len(allowed) == len(set(allowed)), "duplicate allowedTools entries"


def test_claude_architect_allowlists_exactly_the_plan_tools() -> None:
    """Claude Code's ``tools:`` frontmatter is an allow-list; MCP tools are
    ``mcp__<server>__<tool>`` and a built-ins-only list excludes them all
    (the boundary the install doc disclosed until D-A). The architect's list
    carries exactly the ten plan tools and no other MCP tool."""
    tools = _frontmatter_tools(_repo_root() / "agents/claude/study-plan-architect.md")
    mcp_grants = {entry for entry in tools if entry.startswith("mcp__")}
    expected = {f"mcp__studyloop__{name}" for name in _plan_tool_names()}
    assert mcp_grants == expected, (
        f"missing: {sorted(expected - mcp_grants)}; extra: {sorted(mcp_grants - expected)}"
    )
    assert "mcp__studyloop" not in tools and "mcp__studyloop__*" not in tools, (
        "a server-level grant trusts every tool of the server"
    )
    assert len(tools) == len(set(tools)), "duplicate tools entries"


def test_kiro_mentor_grants_use_the_spelling_the_cli_honours() -> None:
    """The mentor is the file D-A says to mirror, and the probe showed its
    grants were inert: no ``@studyloop`` in ``tools`` (its studyloop tools were
    invisible) and every MCP grant in the ``mcp_<server>_<tool>`` spelling
    (never trusted). Every grant must name a server the file declares."""
    definition = json.loads(
        (_repo_root() / "agents/kiro/study-mentor.json").read_text(encoding="utf-8")
    )
    servers = set(definition["mcpServers"])
    assert "@studyloop" in definition["tools"], "the mentor's studyloop tools are invisible"
    allowed = list(definition["allowedTools"])
    assert not [entry for entry in allowed if entry.startswith("mcp_")], (
        "mcp_<server>_<tool> is not honoured by kiro-cli in an agent config (probe receipt)"
    )
    mcp_grants = [entry for entry in allowed if entry.startswith("@")]
    assert mcp_grants, "the mentor grants no MCP tool at all"
    for entry in mcp_grants:
        server, _, tool = entry.removeprefix("@").partition("/")
        assert server in servers, f"{entry} names a server the mentor does not declare"
        assert tool, f"{entry} trusts a whole server; grant tools one by one"
