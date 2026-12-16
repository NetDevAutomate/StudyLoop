"""Teach-back episode coverage: the live-mentor acceptance lane for S1-SIM.

Learning tier, item 1, stage S1-SIM (issue #38). Extends B1/B2's harness
matrix (``test_harness_matrix_live.py``, free-form turns, no assertion on
reply content) to the recording protocol's own claim: launches ONE real
study session per ``RELEASE_HARNESS``, like a real learner
(``STUDYLOOP_ACC=1 just testacc HARNESS=<name>``), plays every teach-back
``episode.EPISODES`` fixture against it in sequence, and checks the
SCRATCH DATABASE after each one -- S1-SIM checklist items 1-5 (teach-back
agreed/refused, duplicate replay, struggle, log-topic, plan-wind-down
triggers) and 9 (N1: ``teach_back_scores.session_id`` is reported, not
stored). PASS CRITERION IS DATABASE STATE (``episode.validate_episode``'s
``db_violations``), per this stage's own brief; the mentor's transcript
(pane text, ``TurnOutcome.reply_text``/``violations``) is evidence attached
to the bundle, never itself a hard gate (D-17) -- an episode's db_violations
decide its verdict, nothing else does.

ONE session per harness, not one per (harness, episode) pair: seven
launches per harness would multiply this lane's already-real model-turn
cost sevenfold for no proportional gain -- a single continuous session,
covering every episode in turn, is also the more realistic shape of what a
real study session looks like. ``plan_wind_down_trigger`` runs LAST (its
script's own words, "before we finish") and needs its plan created BEFORE
the harness ever launches (``episode.ensure_active_plan``); every other
episode needs no setup.

Approval prompts (checklist item 6): a harness that has not pre-approved the
four ``W_auto`` writers may pause on a permission prompt instead of ever
replying. ``acceptance/approval.py``'s detector distinguishes that case from
a genuinely silent harness (both would otherwise look alike as a
``TurnBudgetExceededError``) and sends a SINGLE approval keystroke -- but
ONLY when the stalled turn was itself asking for one of the four named
writers, and the retry happens exactly once. Any other stall (an
unrecognised prompt, or a recognised prompt for something other than a
named writer) stays a failed/skipped cell, never an auto-approved one: this
lane never adds a blanket approve-all or a skip-permissions launch flag.

AVAILABILITY: mirrors ``test_harness_matrix_live.py``'s own probes exactly
(``PROBES``/``harness_available``/``auth_mode_for``), imported rather than
duplicated so the two lanes' availability behaviour cannot drift apart.

LEFT OUT (tracked, not silently skipped): the writer-isolation guarantee
(decoy ``HOME``/``XDG_*``) is already proven, harness-independently, by
``test_writer_isolation.py`` (pre-existing, passing on ``main`` before this
stage; drives the MCP layer directly, not a specific harness) -- this file
does not re-prove it against a live harness process, since the isolation
claim is about the WRITER, not about which harness called it. Checklist
item 7 (Claude's ``tools:`` line) and the static half of item 4/astra Y3 are
``test_mentor_persona_reachability.py``'s job (no live session needed);
item 8 (Grok/Codex/Antigravity AGENTS.md persona projection) is
``test_teachback_episode_mutation.py``'s job (a fake agent is enough to read
back a rendered AGENTS.md -- no real model is needed either).
"""

from __future__ import annotations

import json
import platform
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

_tests_dir = Path(__file__).resolve().parent.parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from harness.drive import PaneDriver, TurnBudgetExceededError  # noqa: E402
from harness.tmux import TmuxHarness  # noqa: E402

from .approval import (  # noqa: E402
    detect_approval_prompt,
    maybe_approve,
    prompt_window,
    writer_is_named_in,
)
from .conftest import require_harness  # noqa: E402
from .episode import EPISODES, ensure_active_plan, snapshot, validate_episode  # noqa: E402
from .episode_runner import TurnOutcome, drive_turn_with_nudges  # noqa: E402
from .evidence import write_evidence_bundle  # noqa: E402
from .test_harness_matrix_live import HARNESS_ORDER, auth_mode_for, harness_available  # noqa: E402

if TYPE_CHECKING:
    from .isolation import ScratchEnv
    from .turn_script import Turn

pytestmark = [
    pytest.mark.acceptance,
    pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed"),
    # Seven episodes, up to six turns + nudges each, one 90s per-turn budget
    # apiece -- generous, mirrors test_harness_matrix_live.py's own reasoning
    # for why the suite-wide pytest-timeout (60s) must be overridden here too.
    pytest.mark.timeout(2400),
]

_PER_TURN_TIMEOUT = 90.0


def _max_turns_budget() -> int:
    """Sum of every episode's turns + its own per-turn nudge allowance.

    One shared PaneDriver drives all seven episodes in one session, so its
    budget must cover all of them, not just one (episode_runner.drive_episode's
    own docstring states this sizing rule).
    """
    total = 0
    for episode in EPISODES:
        script = episode.load_script()
        total += len(script.turns) + sum(turn.max_nudges for turn in script.turns)
    return total


def _drive_turn_with_one_approval_retry(driver: PaneDriver, turn: Turn) -> TurnOutcome:
    """``drive_turn_with_nudges``, plus ONE narrow approval-prompt retry.

    Distinguishes "the harness is waiting on a permission prompt" from "the
    harness is genuinely silent" -- both raise the same
    ``TurnBudgetExceededError`` otherwise. Retries exactly once, and only
    when BOTH hold in the trailing lines of the pane at the moment of
    failure: a recognisable prompt shape, AND the name of one of the four
    W_auto writers. Anything else re-raises unchanged -- an
    unrecognised stall, or a recognised prompt for anything else, stays a
    failed cell (checklist item 6's "unsafe to drive past is a named skip,
    not a pass").
    """
    try:
        return drive_turn_with_nudges(driver, turn)
    except TurnBudgetExceededError:
        if not driver.records:
            raise
        last_pane_output = driver.records[-1].pane_output
        evidence = maybe_approve(driver.tmux, driver.pane_id, last_pane_output)
        if evidence is None or not evidence.auto_approved:
            raise
        return drive_turn_with_nudges(driver, turn)


class TestTeachbackEpisodeMatrixLive:
    """One real-mentor session per RELEASE_HARNESS; every teach-back episode
    played in sequence within that one session, each checked against the
    scratch database."""

    @pytest.fixture(autouse=True)
    def _select_harness(self, harness_name: str) -> None:
        """Named-skip BEFORE ``scratch_env`` builds anything -- mirrors
        test_harness_matrix_live.py's own rationale verbatim: a harness not
        selected via ``STUDYLOOP_ACC_HARNESS`` must never start a real,
        possibly billed session."""
        require_harness(harness_name)

    @pytest.mark.parametrize("harness_name", HARNESS_ORDER)
    def test_every_episode_leaves_its_expected_recording_deltas(
        self,
        harness_name: str,
        scratch_env: ScratchEnv,
        tmp_path: Path,
    ) -> None:
        ok, reason = harness_available(harness_name, scratch_env.env)
        if not ok:
            pytest.skip(f"{harness_name}: {reason}")

        db = Path(scratch_env.env["STUDYLOOP_DB"])
        topics_file = scratch_env.config_dir / "session-topics.md"
        # studyloop.planning.store.plans_dir() resolves STUDYLOOP_PLANS_DIR,
        # or (absent that -- ScratchEnv never sets it) <STUDYLOOP_STATE_DIR>
        # / "study-plans" (studyloop.settings._default_state_dir). This is
        # exactly where the LAUNCHED CHILD's own record_plan_learning call
        # will look, since its env carries STUDYLOOP_STATE_DIR=state_dir
        # and no STUDYLOOP_PLANS_DIR override either.
        plans_dir = scratch_env.state_dir / "study-plans"

        for episode in EPISODES:
            if episode.needs_active_plan:
                ensure_active_plan(plans_dir, episode.plan_id)

        topic = f"Teach-Back Episode Matrix: {harness_name}"
        launch = subprocess.run(
            [
                sys.executable,
                "-m",
                "studyloop.cli",
                "study",
                topic,
                "--energy",
                "5",
                "--agent",
                harness_name,
            ],
            capture_output=True,
            text=True,
            env=scratch_env.env,
            timeout=30,
        )

        tmux = TmuxHarness(env=scratch_env.env)
        state_file = scratch_env.config_dir / "session-state.json"
        outcome = "errored"
        session_name = ""
        driver: PaneDriver | None = None
        episode_results: list[dict] = []
        overall_failed = False
        try:
            tmux.wait_for(
                state_file.exists,
                timeout=15,
                msg=(
                    f"{harness_name}: session-state.json "
                    f"(exit={launch.returncode}, stderr={launch.stderr[-500:]!r})"
                ),
            )
            state = json.loads(state_file.read_text())
            session_name = state.get("tmux_session", "")
            assert session_name.startswith("study-"), (
                f"{harness_name}: expected a study-* tmux session, got {session_name!r}"
            )
            tmux.track_session(session_name)
            tmux.wait_for(
                lambda: tmux.session_exists(session_name),
                timeout=15,
                msg=f"{harness_name}: tmux session {session_name}",
            )

            main_pane = state.get("tmux_main_pane")
            assert main_pane, f"{harness_name}: no main pane in session state"
            tmux.wait_for(
                lambda: tmux.pane_has_children(main_pane),
                timeout=20,
                msg=f"{harness_name}: agent process not running in main pane",
            )

            driver = PaneDriver(
                tmux, main_pane, max_turns=_max_turns_budget(), per_turn_timeout=_PER_TURN_TIMEOUT
            )

            for episode in EPISODES:
                plan_id_for_snapshot = episode.plan_id or "none"
                before = snapshot(db, topics_file, plans_dir, plan_id_for_snapshot)
                script = episode.load_script()

                turn_outcomes: list[TurnOutcome] = []
                approval_evidence: list[dict] = []
                episode_verdict = "passed"
                episode_reason = ""
                try:
                    for turn in script.turns:
                        pane_now = prompt_window(tmux.capture_pane(main_pane, lines=400))
                        prompt_approval = detect_approval_prompt(pane_now)
                        if prompt_approval is not None:
                            approval_evidence.append(
                                {
                                    "prompt_matched": prompt_approval,
                                    "writer_named": writer_is_named_in(pane_now),
                                }
                            )
                        turn_outcomes.append(_drive_turn_with_one_approval_retry(driver, turn))
                except TurnBudgetExceededError as exc:
                    episode_verdict = "failed"
                    episode_reason = f"budget-exhausted: {exc}"
                    overall_failed = True

                after = snapshot(db, topics_file, plans_dir, plan_id_for_snapshot)
                db_violations = validate_episode(episode, before, after)
                if db_violations and episode_verdict == "passed":
                    episode_verdict = "failed"
                    episode_reason = "; ".join(db_violations)
                    overall_failed = True

                episode_results.append(
                    {
                        "episode": episode.name,
                        "verdict": episode_verdict,
                        "reason": episode_reason,
                        "db_violations": list(db_violations),
                        "reply_violations": [
                            violation
                            for turn_outcome in turn_outcomes
                            for violation in turn_outcome.violations
                        ],
                        "nudges_used": [t.nudges_used for t in turn_outcomes],
                        "approval_evidence": approval_evidence,
                    }
                )

            # N1 (checklist item 9): every teach_back_scores row this run
            # produced must have session_id NULL -- the live session id is
            # reported in the tool's reply, never stored as the row's own
            # foreign key (test_recording_replay.py's
            # TestN1LiveSessionIdIsReportedNotStored pins the same contract
            # in-process; this is the live-lane counterpart of that pin).
            import sqlite3

            conn = sqlite3.connect(db)
            try:
                rows = conn.execute(
                    "SELECT session_id FROM teach_back_scores WHERE session_id IS NOT NULL"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                rows = []
            finally:
                conn.close()
            if rows:
                overall_failed = True
                episode_results.append(
                    {
                        "episode": "__n1_session_id_check__",
                        "verdict": "failed",
                        "reason": (
                            f"{len(rows)} teach_back_scores row(s) have a non-NULL session_id"
                        ),
                        "db_violations": [],
                        "reply_violations": [],
                        "nudges_used": [],
                        "approval_evidence": [],
                    }
                )

            outcome = "failed" if overall_failed else "completed"
        finally:
            subprocess.run(
                [sys.executable, "-m", "studyloop.cli", "study", "--end"],
                capture_output=True,
                text=True,
                env=scratch_env.env,
                timeout=15,
            )
            if session_name:
                tmux.wait_for(
                    lambda: not tmux.session_exists(session_name),
                    timeout=15,
                    msg=f"{harness_name}: tmux session not destroyed after --end",
                )
            tmux.cleanup()
            bundle = write_evidence_bundle(
                tmp_path / "evidence",
                run_id=f"teachback-{harness_name}-{int(time.time())}-{secrets.token_hex(4)}",
                harness=harness_name,
                actor="scripted",
                outcome=outcome,
                platform=platform.platform(),
                auth_mode=auth_mode_for(harness_name, scratch_env),
                turns=[
                    {"prompt": r.prompt, "pane_output": r.pane_output, "elapsed": r.elapsed}
                    for r in (driver.records if driver is not None else [])
                ],
            )
            (bundle.run_dir / "episodes.json").write_text(
                json.dumps(episode_results, indent=2) + "\n", encoding="utf-8"
            )

        failed_cells = [r for r in episode_results if r["verdict"] != "passed"]
        assert not failed_cells, f"{harness_name}: episode failures: {failed_cells}"
