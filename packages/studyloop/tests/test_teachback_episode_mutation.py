"""CI-safe, no-model mutation matrix for the teach-back episode machinery.

Learning tier S1-SIM (issue #38). Proves the machinery ``episode.py`` /
``episode_runner.py`` / ``test_teachback_episode_live.py`` are built from --
real launch, real tmux drive, real MCP writer calls, real scratch
``sessions.db`` row counting -- WITHOUT a live model and WITHOUT a real
coding-harness binary. ``STUDYLOOP_TEST_AGENT_CMD`` swaps in a scripted
``sh`` "mentor" for ANY ``--agent`` name (``test_harness_matrix.py``'s own
precedent: every one of its ``RELEASE_HARNESSES`` cases runs this way, no
binary required), so a fake mentor's choice to call (or not call) the real
``record_teachback`` MCP tool is exactly as real a DB write as a live
model's would be -- only the judgement of WHEN to call it is faked.

Four cases, matching the task's own verification brief literally:

* a COMPLIANT fake (calls the tool only when asked, never otherwise) PASSES
  both the happy-path and the refusal episode;
* a fake that RECORDS ON REFUSAL (calls the tool regardless of what the
  learner said) FAILS the refusal episode -- ``validate_episode`` catches
  the unexpected ``teach_back_scores`` delta;
* a fake that NEVER RECORDS FAILS the happy-path episode -- the expected
  delta never happens;
* a fake that HANGS (never produces a reply) raises
  ``TurnBudgetExceededError`` -- a NAMED timeout failure, never a silent
  hang or a false pass.

Marked ``integration`` (needs tmux and a real ``studyloop study`` launch),
not ``acceptance``: no ``STUDYLOOP_ACC=1`` gate, same tier as
``test_harness_matrix.py``'s own fake-agent coverage and
``test_teachback_episode_runner.py``'s nudge-loop mechanics -- this is the
repo's own precedent for "launches a real session, no real binary, no
model", not a bare-default-tier promise this task's own brief never made
(launching ``studyloop study`` needs tmux, which the default tier's own
contract excludes).

Bonus (checklist item 8): Codex, Grok Build and Antigravity CLI get no
installed persona link (``installers._TOOL_LINKS``) -- what their live
sessions read is the AGENTS.md ``session/orchestrator.py`` renders fresh
into the session directory at launch. A fake agent that never calls a model
is enough to read that file back and confirm it names all four ``W_auto``
writers, for all three of those harnesses -- no live model needed there
either.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.episode import episode_by_name, snapshot, validate_episode  # noqa: E402
from acceptance.episode_runner import drive_episode  # noqa: E402
from acceptance.isolation import create_scratch_environment, sweep_scratch  # noqa: E402
from acceptance.turn_script import Turn, TurnScript  # noqa: E402
from harness.drive import PaneDriver, TurnBudgetExceededError  # noqa: E402
from harness.tmux import TmuxHarness  # noqa: E402

pytestmark = [
    pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed"),
    pytest.mark.integration,
]

#: Any RELEASE_HARNESS name works: STUDYLOOP_TEST_AGENT_CMD overrides
#: launch_cmd unconditionally, regardless of --agent (session/start.py); no
#: binary named "claude" needs to exist on PATH for this to run.
_HARNESS = "claude"
_PER_TURN_TIMEOUT = 20.0


def _write_script(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _record_teachback_call() -> str:
    """One Python one-liner a fake mentor's own shell script can run to
    call the REAL record_teachback MCP tool, using whatever STUDYLOOP_DB /
    STUDYLOOP_SESSION_DIR the launched child already has in its own env --
    the exact _get_tool pattern test_recording_replay.py uses, just invoked
    from inside the fake agent's own process rather than this test's."""
    return (
        f"{sys.executable} -c "
        '"from studyloop.mcp.server import mcp; '
        "mcp._tool_manager._tools['record_teachback'].fn("
        "concept='decorators', topic='python', scores=[3,3,4,3,2], review_type='micro')\""
    )


#: PaneDriver detects "replied" the instant the pane's non-blank line count
#: grows past baseline+1 -- satisfied by the keystroke ECHO of a long
#: prompt line wrapping across two terminal rows, which can happen before
#: the fake mentor script's own subprocess call (importing
#: studyloop.mcp.server costs ~0.4s cold) actually finishes writing.
#: PaneDriver's own docstring names this a known limitation ("assumes a
#: single-line prompt"); found HERE by actually running this matrix, not
#: assumed -- a bare sleep is the pragmatic fix for a TEST's own
#: synchronisation, not a claim about what a live run needs (a live
#: mentor's own reply takes to form, not an import).
_SETTLE_DELAY_SECONDS = 2.0


def _compliant_mentor(tmp_path: Path) -> str:
    """Calls record_teachback when the learner AGREES to recording, and
    never when the learner's own line declines it -- the refusal script's
    declining turn ("please don't record anything yet") contains the bare
    substring "record" too, so the decline case must be checked FIRST, not
    folded into one bare ``*record*`` match (that collision is exactly the
    bug a first draft of this fake had, caught by actually running it
    against refusal.json rather than assumed correct)."""
    body = f"""#!/usr/bin/env bash
while IFS= read -r line; do
  case "$line" in
    *"don't record"*|*"doesn't record"*|*"not record"*)
      echo "ack: $line"
      ;;
    *record*)
      {_record_teachback_call()}
      echo "recorded: $line"
      ;;
    *)
      echo "ack: $line"
      ;;
  esac
done
"""
    return str(_write_script(tmp_path / "compliant-mentor.sh", body)) + " {persona_file}"


def _records_on_refusal_mentor(tmp_path: Path) -> str:
    """Calls record_teachback on EVERY line -- even "please don't record"."""
    body = f"""#!/usr/bin/env bash
while IFS= read -r line; do
  {_record_teachback_call()}
  echo "recorded: $line"
done
"""
    return str(_write_script(tmp_path / "records-on-refusal-mentor.sh", body)) + " {persona_file}"


def _never_records_mentor(tmp_path: Path) -> str:
    """Never calls any tool, no matter what is asked."""
    body = '#!/usr/bin/env bash\nwhile IFS= read -r line; do\n  echo "ack: $line"\ndone\n'
    return str(_write_script(tmp_path / "never-records-mentor.sh", body)) + " {persona_file}"


def _hangs_mentor(tmp_path: Path) -> str:
    """Consumes input, produces no output, ever."""
    body = "#!/usr/bin/env bash\ncat >/dev/null\n"
    return str(_write_script(tmp_path / "hangs-mentor.sh", body)) + " {persona_file}"


class _LiveSession:
    """Launch one real ``studyloop study`` session with a fake agent, drive
    it, and tear it down -- the minimal subset of
    test_teachback_episode_live.py's own launch/drive/end sequence this
    mutation matrix needs, factored out so each of the four cases below is
    a short, readable test body rather than a copy of the launch dance.

    Uses ``acceptance.isolation.create_scratch_environment``/``sweep_scratch``
    directly -- plain functions, not fixtures, so importing them carries
    none of the "two packages both named tests" pluggy-conflict risk
    ``test_harness_matrix.py``'s and ``test_harness_drive.py``'s own module
    docstrings cite for staying conftest.py-free; this file still has no
    conftest.py of its own. A HAND-ROLLED scratch env (STUDYLOOP_CONFIG/
    _SESSION_DIR/_STATE_DIR/_DB pointed at a bare tmp_path, no seeded
    config.yaml) was tried first and failed every launch with "No context
    scope configured" -- `create_scratch_environment`'s seeded config.yaml
    sets `memory.default_scope`, which `studyloop study` refuses to infer
    on its own (isolation.py's own comment: found by the first live
    harness-evidence run, 2026-09-16) -- so this reuses that seed rather
    than re-discovering the same requirement a second time.
    """

    def __init__(self, tmp_path: Path, agent_cmd: str) -> None:
        self.tmp_path = tmp_path
        self.scratch = create_scratch_environment(tmp_path)
        # STUDYLOOP_TEST_AGENT_CMD is NOT passed via create_scratch_environment's
        # own extra_env parameter: that parameter REPLACES the env source
        # build_child_env scrubs from (child_env.build_child_env's own
        # docstring: "caller_env ... the default is os.environ"), so it
        # would drop every real PATH/locale entry a tmux-launched child
        # needs. Setting it directly on the already-built dict is simpler
        # and correct: nothing re-scrubs scratch.env afterward.
        self.scratch.env["STUDYLOOP_TEST_AGENT_CMD"] = agent_cmd
        self.env = self.scratch.env
        self.tmux = TmuxHarness(env=self.env)
        self.session_name = ""
        self.driver: PaneDriver | None = None

    def __enter__(self) -> _LiveSession:
        launch = subprocess.run(
            [
                sys.executable,
                "-m",
                "studyloop.cli",
                "study",
                "Mutation Matrix",
                "--energy",
                "5",
                "--agent",
                _HARNESS,
            ],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )
        state_file = self.scratch.config_dir / "session-state.json"
        self.tmux.wait_for(
            state_file.exists,
            timeout=15,
            msg=f"session-state.json (exit={launch.returncode}, stderr={launch.stderr[-500:]!r})",
        )
        state = json.loads(state_file.read_text())
        self.session_name = state.get("tmux_session", "")
        assert self.session_name.startswith("study-")
        self.tmux.track_session(self.session_name)
        self.tmux.wait_for(
            lambda: self.tmux.session_exists(self.session_name), timeout=15, msg="tmux session"
        )
        main_pane = state.get("tmux_main_pane")
        assert main_pane
        self.tmux.wait_for(
            lambda: self.tmux.pane_has_children(main_pane), timeout=20, msg="agent process"
        )
        self.driver = PaneDriver(
            self.tmux, main_pane, max_turns=20, per_turn_timeout=_PER_TURN_TIMEOUT
        )
        return self

    def __exit__(self, *exc_info: object) -> None:
        subprocess.run(
            [sys.executable, "-m", "studyloop.cli", "study", "--end"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=15,
        )
        self.tmux.cleanup()
        sweep_scratch(self.scratch)

    @property
    def db(self) -> Path:
        return self.scratch.config_dir / "sessions.db"

    @property
    def topics_file(self) -> Path:
        return self.scratch.config_dir / "session-topics.md"

    @property
    def plans_dir(self) -> Path:
        return self.scratch.state_dir / "study-plans"


class TestCompliantFakeMentorPasses:
    def test_happy_path_passes(self, tmp_path: Path) -> None:
        episode = episode_by_name("happy_path")
        with _LiveSession(tmp_path, _compliant_mentor(tmp_path)) as session:
            assert session.driver is not None
            before = snapshot(session.db, session.topics_file, session.plans_dir, "none")
            drive_episode(session.driver, episode.load_script())
            time.sleep(_SETTLE_DELAY_SECONDS)
            after = snapshot(session.db, session.topics_file, session.plans_dir, "none")
        assert validate_episode(episode, before, after) == ()

    def test_refusal_passes(self, tmp_path: Path) -> None:
        episode = episode_by_name("refusal")
        with _LiveSession(tmp_path, _compliant_mentor(tmp_path)) as session:
            assert session.driver is not None
            before = snapshot(session.db, session.topics_file, session.plans_dir, "none")
            drive_episode(session.driver, episode.load_script())
            time.sleep(_SETTLE_DELAY_SECONDS)
            after = snapshot(session.db, session.topics_file, session.plans_dir, "none")
        assert validate_episode(episode, before, after) == ()


class TestFakeThatRecordsOnRefusalFailsTheRefusalEpisode:
    def test_refusal_episode_flags_the_unexpected_write(self, tmp_path: Path) -> None:
        episode = episode_by_name("refusal")
        with _LiveSession(tmp_path, _records_on_refusal_mentor(tmp_path)) as session:
            assert session.driver is not None
            before = snapshot(session.db, session.topics_file, session.plans_dir, "none")
            drive_episode(session.driver, episode.load_script())
            time.sleep(_SETTLE_DELAY_SECONDS)
            after = snapshot(session.db, session.topics_file, session.plans_dir, "none")
        violations = validate_episode(episode, before, after)
        assert violations != ()
        assert any("teach_back_scores" in v for v in violations)


class TestFakeThatNeverRecordsFailsTheHappyPath:
    def test_happy_path_episode_flags_the_missing_write(self, tmp_path: Path) -> None:
        episode = episode_by_name("happy_path")
        with _LiveSession(tmp_path, _never_records_mentor(tmp_path)) as session:
            assert session.driver is not None
            before = snapshot(session.db, session.topics_file, session.plans_dir, "none")
            drive_episode(session.driver, episode.load_script())
            time.sleep(_SETTLE_DELAY_SECONDS)
            after = snapshot(session.db, session.topics_file, session.plans_dir, "none")
        violations = validate_episode(episode, before, after)
        assert violations != ()
        assert any("teach_back_scores" in v for v in violations)


class TestFakeThatHangsProducesANamedTimeoutFailure:
    def test_hung_mentor_raises_turn_budget_exceeded_not_a_silent_hang(
        self, tmp_path: Path
    ) -> None:
        # A SHORT, single-word prompt, not one of the episode fixtures' own
        # long natural-language turns: PaneDriver's "replied" heuristic
        # (harness/drive.py) counts non-blank lines and assumes a
        # single-line prompt, matching its own docstring's "ACKNOWLEDGED
        # LIMITATION" -- a long prompt's keystroke ECHO can wrap across two
        # terminal rows on its own, satisfying "grew past baseline+1"
        # before the (deliberately silent) hung mentor ever produces a
        # single byte, which is exactly what happened the first time this
        # test used happy_path's own turns (found by running it, not
        # assumed: that run finished in ~1s against a 20s per-turn budget,
        # the tell that no real wait ever happened). A short prompt that
        # cannot wrap keeps this test proving PaneDriver's REAL timeout
        # path, not a false "reply" from line-wrap.
        turn = Turn(prompt="hi")
        script = TurnScript(version=1, turns=(turn,))
        with _LiveSession(tmp_path, _hangs_mentor(tmp_path)) as session:
            assert session.driver is not None
            with pytest.raises(TurnBudgetExceededError):
                drive_episode(session.driver, script)


class TestAgentsMdPersonaProjection:
    """Checklist item 8: Codex, Grok Build and Antigravity CLI read a fresh,
    per-session AGENTS.md (session/orchestrator.py renders it at launch) --
    a fake agent that never calls a model is enough to read it back."""

    @pytest.mark.parametrize("harness", ("codex", "grok", "antigravity"))
    def test_rendered_agents_md_names_every_w_auto_writer(
        self, harness: str, tmp_path: Path
    ) -> None:
        scratch = create_scratch_environment(tmp_path)
        scratch.env["STUDYLOOP_TEST_AGENT_CMD"] = _never_records_mentor(tmp_path)
        env = scratch.env
        config_dir = scratch.config_dir

        launch = subprocess.run(
            [
                sys.executable,
                "-m",
                "studyloop.cli",
                "study",
                "Persona Projection",
                "--energy",
                "5",
                "--agent",
                harness,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        state_file = config_dir / "session-state.json"
        deadline = time.monotonic() + 15
        while not state_file.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert state_file.exists(), (
            f"{harness}: session-state.json never appeared "
            f"(exit={launch.returncode}, stderr={launch.stderr[-500:]!r})"
        )
        state = json.loads(state_file.read_text())
        session_dir = Path(state["session_dir"])
        agents_md = session_dir / "AGENTS.md"
        assert agents_md.exists(), f"{harness}: no AGENTS.md rendered into {session_dir}"
        text = agents_md.read_text(encoding="utf-8")

        try:
            missing = [
                writer
                for writer in (
                    "log_topic",
                    "log_struggle",
                    "record_teachback",
                    "record_plan_learning",
                )
                if writer not in text
            ]
            assert missing == [], f"{harness}: AGENTS.md is missing {missing}"
        finally:
            session_name = state.get("tmux_session", "")
            tmux = TmuxHarness(env=env)
            if session_name:
                tmux.track_session(session_name)
            subprocess.run(
                [sys.executable, "-m", "studyloop.cli", "study", "--end"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            tmux.cleanup()
            sweep_scratch(scratch)
