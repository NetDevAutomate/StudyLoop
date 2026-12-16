"""Drive one teach-back episode's turn script against a live PaneDriver.

Learning tier S1-SIM (issue #38). This is the ONE nudge-loop implementation
the live acceptance lane (``test_teachback_episode_live.py``, real harness,
marker ``acceptance``) and the CI-safe mutation matrix
(``test_teachback_episode_mutation.py``, a fake ``STUDYLOOP_TEST_AGENT_CMD``
agent, no model, no network) both call -- the mechanism the mutation matrix
proves is the exact code a live run executes, never a parallel
reimplementation that could quietly drift from what a live run actually
does.

``turn_script.send_with_nudges`` already does this for the IN-PROCESS
scripted actor, async, against a plain ``send: str -> Awaitable[str]``. This
module is PaneDriver's synchronous counterpart: ``PaneDriver.send_turn``
blocks until a reply grows the pane (``harness/drive.py``'s non-blank-line
heuristic) and returns a full pane CAPTURE, not a clean reply string, so the
loop is reimplemented here against that shape rather than awkwardly adapted
to the async one. :func:`evaluate_expectations` (``turn_script.py``) is
reused unchanged either way -- the pure violation-checking logic never needed
to differ between the two lanes, only how a "reply" is obtained does.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

_tests_dir = Path(__file__).resolve().parent.parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from harness.drive import PaneDriver, TurnBudgetExceededError  # noqa: E402

from .turn_script import Turn, TurnScript, evaluate_expectations  # noqa: E402

__all__ = [
    "TurnBudgetExceededError",
    "TurnOutcome",
    "drive_episode",
    "drive_turn_with_nudges",
]


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """What one scripted turn (plus any nudges it used) produced.

    ``violations`` is ``evaluate_expectations``'s result against the FINAL
    reply slice only -- evidence attached to the run's bundle (D-17), never
    a hard gate here; the live lane's hard gate is DB state
    (``episode.validate_episode``), checked by the caller once every turn in
    the episode has been driven.
    """

    prompt: str
    reply_text: str
    violations: tuple[str, ...]
    nudges_used: int


def _non_blank_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _reply_slice(baseline_pane: str, record_pane: str) -> str:
    """Isolate the new text one ``send_turn`` call produced.

    Mirrors ``PaneDriver.send_turn``'s own completed-reply heuristic (count
    non-blank lines; new content is whatever pushed the count past the
    captured baseline) rather than inventing a second, possibly
    inconsistent notion of "the reply" -- the lines beyond ``baseline``'s own
    non-blank count are treated as the reply, including the one echoed
    prompt line PaneDriver's docstring already accounts for. Harmless for
    ``expect_contains``/``expect_not_contains`` checks: those are evidence
    only here (D-17), never a hard gate, so one extra echoed line in the
    slice cannot wrongly fail a live run.
    """
    baseline_lines = _non_blank_lines(baseline_pane)
    current_lines = _non_blank_lines(record_pane)
    return "\n".join(current_lines[len(baseline_lines) :])


def drive_turn_with_nudges(driver: PaneDriver, turn: Turn) -> TurnOutcome:
    """Send ``turn.prompt``, then ``turn.nudge_prompt`` up to ``turn.max_nudges``
    times while the reply slice still violates ``expect_contains``.

    Only an ``expect_contains`` violation triggers a nudge (same rule as
    ``turn_script.send_with_nudges``: asking again never un-says something
    already said, so an ``expect_not_contains`` violation is left for the
    caller, still reported in the returned ``violations``). Propagates
    :class:`TurnBudgetExceededError` from ``driver.send_turn`` unchanged --
    a hung pane during a nudge is exactly as fatal as one during the
    original send, and the caller's existing budget-exhausted handling
    (mirroring ``test_harness_matrix_live.py``) applies either way.
    """
    baseline = driver.tmux.capture_pane(driver.pane_id, lines=400)
    record = driver.send_turn(turn.prompt)
    reply_text = _reply_slice(baseline, record.pane_output)
    violations = evaluate_expectations(turn, reply_text)
    nudges_used = 0
    while nudges_used < turn.max_nudges and any(
        v.startswith("expected reply to contain") for v in violations
    ):
        baseline = driver.tmux.capture_pane(driver.pane_id, lines=400)
        record = driver.send_turn(turn.nudge_prompt)
        reply_text = _reply_slice(baseline, record.pane_output)
        violations = evaluate_expectations(turn, reply_text)
        nudges_used += 1
    return TurnOutcome(
        prompt=turn.prompt, reply_text=reply_text, violations=violations, nudges_used=nudges_used
    )


def drive_episode(driver: PaneDriver, script: TurnScript) -> list[TurnOutcome]:
    """Drive every turn of ``script`` in order against ``driver``.

    The caller must size ``driver.max_turns`` for AT LEAST
    ``len(script.turns) + sum(t.max_nudges for t in script.turns)`` across
    every episode it intends to drive against the same ``driver`` -- the
    same budget-sizing rule ``ScriptedActor`` applies for the in-process
    lane (``tests/acceptance/actors/scripted.py``); an undersized budget
    raises :class:`TurnBudgetExceededError` from inside ``driver.send_turn``
    before this function does anything special with it.
    """
    return [drive_turn_with_nudges(driver, turn) for turn in script.turns]
