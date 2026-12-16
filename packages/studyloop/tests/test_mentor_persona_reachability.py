"""astra Y3 (council review 9's S1-SIM checklist, issue #38): does a mentor
launched OUTSIDE the StudyLoop repo checkout resolve its own
``agents/shared/...`` references? Also item 7: Claude's ``tools:`` line.

Read-only and static: never calls ``install_agent_definitions``. Every
``installers._TOOL_LINKS``/``_SHARED_LINKS`` target string is pre-rendered
against the module's own ``_HOME`` constant (bound to the real
``Path.home()``) AT IMPORT TIME, not a lazily-expanded template --
monkeypatching ``HOME`` after import cannot redirect it, so calling the real
installer here would write into the DEVELOPER'S REAL ``~/.claude/...``.
``test_install_agent_contracts.py``'s own
``test_all_installer_agent_sources_exist`` inspects the same ``LinkSpec``
data the identical read-only way, never installing; this file follows that
precedent.

The mechanical fact under test:
``studyloop.session.orchestrator.create_tmux_environment`` launches EVERY
harness's agent process with ``cwd=str(session_dir)`` -- a directory under
``STUDYLOOP_SESSION_DIR / "sessions" / <name>``, never the repository
checkout (pinned below via ``inspect.getsource`` rather than by actually
starting a tmux session, since this file stays tmux-free and default-tier).
A reference written as plain prose inside an INSTALLED, repo-symlinked
definition file -- claude's native persona, opencode's mentor file -- like
`` `agents/shared/recording-protocol.md` `` (no leading ``~`` or ``/``) is a
RELATIVE path and therefore cannot resolve by a literal Read from that cwd.

SCOPE, deliberately narrower than "every installed persona": this check
covers ``claude``, ``opencode`` and ``pi`` only.  Codex, Grok Build and
Antigravity CLI are out on purpose -- ``installers._TOOL_LINKS`` gives them
no persona link at all ("All three read AGENTS.md from the session
directory the launcher writes it into" -- that file is rendered FRESH per
session, not the installed/symlinked kind this check is about; see this
repo's own ``AGENTS.md``, "The learner persona is not here"). kiro is ALSO
out, for a different and more interesting reason, read directly off
``installers.py`` rather than assumed: kiro's agent files are a mix of
*copies* (`study-mentor.json`, rewritten in place by kiro-cli itself) and
directory links, and ``study-plan-architect.json`` "declares `file://
shared/*.md` resources, which Kiro resolves relative to the AGENT FILE'S
OWN DIRECTORY" (installers.py's own comment) -- a genuinely different
resolution mechanism than "a bare relative path, resolved against the
process's cwd", which this check does not attempt to model. Kiro also gets
its OWN additional shared-hub link (`~/.kiro/agents/shared`, a sibling of
`~/.kiro/agents/study-mentor/`), so the reachability question for kiro is
"does `file://shared/recording-protocol.md`, resolved relative to the agent
file's directory, reach that sibling hub" -- a real question, left
deliberately unanswered here rather than guessed at, tracked as a narrower
follow-up than this check's own scope.

FINDING (not invented, read directly off the tracked files): pi's installed
``agents/pi/AGENTS.md`` already writes these same references as
`` `~/.agents/shared/recording-protocol.md` `` -- a HOME-anchored absolute
path, which DOES resolve, because ``_SHARED_LINKS`` installs the whole
``agents/shared`` tree as a hub at ``~/.agents/shared`` for every harness,
unconditionally. claude's and opencode's installed personas use the bare
relative form instead, and so do NOT resolve that way from a live session's
actual cwd. This is a real, pre-existing inconsistency between the two
forms, not a hypothetical one -- tracked here so the gap has a name and a
test, not a silent assumption either way. Whether it is operationally
blocking for S1-SIM is answered separately below: the recording-protocol
reference's own sentence, on both affected harnesses, already restates the
one fact that matters (the four ``W_auto`` tool names) inline, so a mentor
that can act on this persona at all is not functionally blind to the one
fact it would otherwise have had to fetch by following the link.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

import studyloop.installers as installers
from studyloop.session import orchestrator

#: The four W_auto writers (agents/shared/recording-protocol.md's trigger
#: table) -- mirrors test_recording_replay.py's W_AUTO literal.
W_AUTO = ("log_topic", "log_struggle", "record_teachback", "record_plan_learning")

#: Harnesses this check covers -- see the module docstring's SCOPE section
#: for why kiro (a different, file://-relative-to-agent-dir resolution
#: mechanism) and codex/grok/antigravity (no installed persona link at all)
#: are deliberately excluded rather than silently assumed to behave the same.
_INSTALLED_PERSONA_HARNESSES = ("claude", "opencode", "pi")

#: Harnesses installers._TOOL_LINKS gives no persona-file link at all.
_NO_INSTALLED_DEFINITION = ("codex", "grok", "antigravity")

#: Has an installed definition, but outside this check's modelled mechanism
#: (see the module docstring's SCOPE section).
_OUT_OF_SCOPE_BUT_INSTALLED = ("kiro",)

#: Matches both the bare relative form (``agents/shared/x.md``) and pi's
#: HOME-anchored form (``~/.agents/shared/x.md`` -- note the literal
#: ``.agents``, the hub directory name ``_SHARED_LINKS`` actually installs
#: under, not a plain ``agents``).
_SHARED_REF_PATTERN = re.compile(r"`(~/\.agents/shared/[\w./-]+\.md|agents/shared/[\w./-]+\.md)`")


def _repo_root() -> Path:
    root = Path(__file__).resolve()
    while root != root.parent and not (root / "agents/manifest.json").exists():
        root = root.parent
    assert (root / "agents/manifest.json").exists()
    return root


def _persona_definition_sources(tool: str) -> list[str]:
    """The non-skill, non-extension definition file(s) installers.py links for ``tool``.

    Mirrors test_install_agent_contracts.py's ``_definition_sources_by_tool``
    filter (persona/definition file names only), scoped to one tool, so this
    file does not have to re-derive that filter from scratch.
    """
    names = {
        "AGENTS.md",
        "socratic-mentor.md",
        "study-mentor.md",
        "study-plan-architect.md",
        "persona.md",
    }
    return [
        spec.source
        for spec in installers._TOOL_LINKS[tool]
        if Path(spec.source).name in names and "/skills/" not in spec.source
    ]


def _shared_refs(text: str) -> list[str]:
    return _SHARED_REF_PATTERN.findall(text)


def _repo_relative(ref: str) -> str:
    """Map one matched reference to its repo-tree equivalent.

    ``agents/shared/x.md`` is already repo-relative. ``~/.agents/shared/x.md``
    names the installed HUB (``_SHARED_LINKS`` links the whole ``agents/shared``
    tree there), so its repo equivalent is ``agents/shared/x.md`` with the
    ``~/.agents/`` prefix swapped for plain ``agents/``, not a literal
    ``.agents`` directory in the repo (there is none).
    """
    if ref.startswith("~/.agents/shared/"):
        return "agents/shared/" + ref.removeprefix("~/.agents/shared/")
    return ref


class TestScopeMatchesTheRealInstallerData:
    def test_the_filename_heuristic_finds_nothing_for_codex_grok_antigravity_and_kiro(
        self,
    ) -> None:
        """``_persona_definition_sources`` only recognises a persona by a
        flat FILENAME (``AGENTS.md``, ``socratic-mentor.md``, ...). kiro's
        own persona is a DIRECTORY link (``agents/kiro/study-mentor`` ->
        ``~/.kiro/agents/study-mentor``, with ``persona.md`` living inside
        it, never itself a ``LinkSpec.source``), so this heuristic correctly
        finds nothing for kiro too -- not because kiro has no definition
        (see test_kiro_does_have_an_installed_definition_despite_being_out_of_this_checks_scope,
        which checks ``_TOOL_LINKS`` directly instead), but because this
        narrow heuristic cannot see a directory link's contents, exactly the
        same practical reason kiro is out of this file's modelled scope."""
        no_link = {
            tool for tool in installers._AGENT_CHOICES if not _persona_definition_sources(tool)
        }
        assert no_link == set(_NO_INSTALLED_DEFINITION) | set(_OUT_OF_SCOPE_BUT_INSTALLED)

    def test_kiro_does_have_an_installed_definition_despite_being_out_of_this_checks_scope(
        self,
    ) -> None:
        """Pins WHY kiro is excluded (a different mechanism), not just THAT
        it is: if kiro ever lost its persona link entirely, it would belong
        with _NO_INSTALLED_DEFINITION instead, and this test would catch
        that drift rather than letting the exclusion go stale."""
        for tool in _OUT_OF_SCOPE_BUT_INSTALLED:
            assert installers._TOOL_LINKS[tool], f"{tool}: expected a non-empty link tuple"

    def test_every_covered_harness_has_at_least_one_persona_source(self) -> None:
        for tool in _INSTALLED_PERSONA_HARNESSES:
            assert _persona_definition_sources(tool), f"{tool}: no persona source found"

    def test_covered_plus_excluded_harnesses_account_for_every_release_harness(self) -> None:
        accounted = (
            set(_INSTALLED_PERSONA_HARNESSES)
            | set(_NO_INSTALLED_DEFINITION)
            | set(_OUT_OF_SCOPE_BUT_INSTALLED)
        )
        assert accounted == set(installers._AGENT_CHOICES)


class TestAgentsSharedReferencesExistAndAreNotDeadLinks:
    def test_every_bare_or_home_anchored_reference_resolves_to_a_real_repo_file(self) -> None:
        repo_root = _repo_root()
        missing: list[str] = []
        for tool in _INSTALLED_PERSONA_HARNESSES:
            for source in _persona_definition_sources(tool):
                text = (repo_root / source).read_text(encoding="utf-8")
                for ref in _shared_refs(text):
                    if not (repo_root / _repo_relative(ref)).exists():
                        missing.append(f"{tool}:{source} -> {ref}")
        assert missing == [], f"dead agents/shared reference(s): {missing}"


class TestBareRelativeReferencesDoNotResolveFromASessionCwd:
    """The mechanical reproduction of the gap: a session_dir-shaped cwd, with
    no agents/ subtree at all (exactly what a real one looks like --
    session/orchestrator.setup_session_dir writes only CLAUDE.md and a
    `studyloop` wrapper, never a copy of agents/shared), never contains the
    bare relative path a reference names."""

    @pytest.mark.parametrize("tool", ("claude", "opencode"))
    def test_bare_references_do_not_resolve_under_a_representative_session_dir(
        self, tool: str, tmp_path: Path
    ) -> None:
        repo_root = _repo_root()
        session_dir_shaped_cwd = tmp_path / "sessions" / "study-example"
        session_dir_shaped_cwd.mkdir(parents=True)

        found_any_bare_ref = False
        for source in _persona_definition_sources(tool):
            text = (repo_root / source).read_text(encoding="utf-8")
            for ref in _shared_refs(text):
                if ref.startswith("~") or ref.startswith("/"):
                    continue  # pi's form; not this test's claim
                found_any_bare_ref = True
                assert not (session_dir_shaped_cwd / ref).exists(), (
                    f"{tool}:{source} -> {ref} unexpectedly resolved under a session-shaped cwd"
                )
        assert found_any_bare_ref, f"{tool}: expected at least one bare agents/shared reference"

    def test_pis_home_anchored_references_use_a_different_form_that_the_hub_install_satisfies(
        self,
    ) -> None:
        """FINDING: pi already writes the resolvable form. Confirmed two ways:
        the reference string itself starts with ``~/``, and the hub it names
        (``~/.agents/shared``) is exactly what ``_SHARED_LINKS`` installs for
        every harness, unconditionally."""
        repo_root = _repo_root()
        refs: list[str] = []
        for source in _persona_definition_sources("pi"):
            text = (repo_root / source).read_text(encoding="utf-8")
            refs.extend(_shared_refs(text))

        assert refs, "pi: expected at least one agents/shared reference"
        assert all(ref.startswith("~/.agents/shared/") for ref in refs), (
            f"pi: expected every reference to be `~/.agents/shared/...`, got {refs}"
        )

        shared_hub_targets = {
            Path(spec.target.format(repo_root=repo_root)).expanduser()
            for spec in installers._SHARED_LINKS
            if Path(spec.source) == Path("agents/shared")
        }
        assert shared_hub_targets == {Path.home() / ".agents" / "shared"}


class TestSessionCwdIsNeverTheRepoCheckout:
    def test_create_tmux_environment_launches_the_agent_with_cwd_set_to_the_session_dir(
        self,
    ) -> None:
        """Pinned via source inspection, not a real tmux launch (this file
        stays tmux-free): a future edit that stops passing ``cwd`` (or starts
        passing the repo root, or the process's own cwd) must fail this test
        rather than silently invalidate the reachability claim above."""
        source = inspect.getsource(orchestrator.create_tmux_environment)
        assert "cwd=str(session_dir)" in source

    def test_setup_session_dir_never_copies_agents_shared_into_the_session(self) -> None:
        """The other half of the same claim: nothing on the way in plants a
        local agents/shared/ next to the session, which would have made the
        bare relative references resolve by accident."""
        source = inspect.getsource(orchestrator.setup_session_dir)
        assert "agents/shared" not in source
        # The precise, non-brittle claim: only these two files are written.
        assert "CLAUDE.md" in source
        assert '"studyloop"' in source or "'studyloop'" in source


class TestTheGapIsTrackedNotSilent:
    """Checklist item 7 and the non-blocking half of item 4 (astra Y3): even
    though the cross-file link cannot be followed from a live session's cwd,
    the one fact S1-SIM cares about (the four W_auto tool names) is already
    restated inline, on the SAME line as the reference, for every affected
    harness -- so a mentor that can read its own persona at all is not
    functionally blind to it."""

    @pytest.mark.parametrize("tool", ("claude", "opencode"))
    def test_the_recording_protocol_reference_line_names_every_w_auto_writer_inline(
        self, tool: str
    ) -> None:
        repo_root = _repo_root()
        lines_naming_every_writer = []
        for source in _persona_definition_sources(tool):
            text = (repo_root / source).read_text(encoding="utf-8")
            for line in text.splitlines():
                if "agents/shared/recording-protocol.md" in line and all(
                    writer in line for writer in W_AUTO
                ):
                    lines_naming_every_writer.append(line)
        assert lines_naming_every_writer, (
            f"{tool}: no recording-protocol.md reference line names all of {W_AUTO} inline"
        )

    def test_claudes_tools_frontmatter_line_names_every_w_auto_mcp_tool(self) -> None:
        repo_root = _repo_root()
        text = (repo_root / "agents/claude/socratic-mentor.md").read_text(encoding="utf-8")
        tools_lines = [line for line in text.splitlines() if line.startswith("tools:")]
        assert len(tools_lines) == 1, f"expected exactly one tools: line, got {tools_lines}"
        tools_line = tools_lines[0]
        missing = [writer for writer in W_AUTO if f"mcp__studyloop__{writer}" not in tools_line]
        assert missing == [], f"tools: line is missing {missing}: {tools_line}"
