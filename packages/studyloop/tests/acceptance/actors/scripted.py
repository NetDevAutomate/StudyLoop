"""``ACTOR=scripted`` -- B1's deterministic, CI-safe default (council D-16).

Wraps ``tests/acceptance/turn_script.py``'s loader behind the
:class:`~acceptance.actors.protocol.LearnerActor` protocol: each learner
message sent to the mentor is exactly ``Turn.prompt``, byte-for-byte, in
script order, with no LLM anywhere on the learner side.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from acceptance.actors.budget import BudgetGuard
from acceptance.actors.protocol import (
    ConversationResult,
    LearnerTurn,
    TerminationOutcome,
    TokenUsage,
)
from acceptance.turn_script import evaluate_expectations

if TYPE_CHECKING:
    import asyncio

    from acceptance.actors.protocol import MentorTransport
    from acceptance.turn_script import TurnScript


class ScriptedActor:
    """Replays a versioned turn script (see ``acceptance/turn_script.py``)."""

    name = "scripted"

    def __init__(self, turn_script: TurnScript, *, budget: BudgetGuard | None = None) -> None:
        self._script = turn_script
        # One turn per scripted line, PLUS every turn's own max_nudges, by
        # default: a nudge is an extra message sent to the mentor, so it is
        # budgeted exactly like a normal turn (grok F9 -- no send, scripted
        # or nudged, escapes the budget guard). A caller may still pass a
        # tighter BudgetGuard to prove the "capped before the script ends"
        # path (used by this backend's own budget-exhaustion test).
        default_max_turns = len(turn_script.turns) + sum(
            turn.max_nudges for turn in turn_script.turns
        )
        self._budget = budget or BudgetGuard(max_turns=default_max_turns)

    async def converse(
        self,
        mentor: MentorTransport,
        *,
        cancel: asyncio.Event | None = None,
    ) -> ConversationResult:
        transcript: list[LearnerTurn] = []
        for turn in self._script.turns:
            if cancel is not None and cancel.is_set():
                return ConversationResult(
                    outcome=TerminationOutcome.CANCELLED, transcript=tuple(transcript)
                )
            if not self._budget.has_budget_for_next_turn():
                return ConversationResult(
                    outcome=TerminationOutcome.BUDGET_EXHAUSTED, transcript=tuple(transcript)
                )
            try:
                mentor_reply = await mentor.send(turn.prompt)
                self._budget.record_turn(output_tokens=0)
                violations = evaluate_expectations(turn, mentor_reply)
                nudges_used = 0
                # Only an expect_contains violation is nudge-worthy (see
                # turn_script.py's Turn/send_with_nudges docstrings): asking
                # again never un-says something the mentor should not have
                # said. Each nudge is its OWN budgeted send, checked before
                # it goes out -- a mentor that never complies stops at the
                # budget, not at an infinite loop.
                while (
                    nudges_used < turn.max_nudges
                    and any(v.startswith("expected reply to contain") for v in violations)
                    and self._budget.has_budget_for_next_turn()
                ):
                    mentor_reply = await mentor.send(turn.nudge_prompt)
                    self._budget.record_turn(output_tokens=0)
                    nudges_used += 1
                    violations = evaluate_expectations(turn, mentor_reply)
                if violations:
                    # A failed expect_contains/expect_not_contains (after
                    # every allowed nudge) is this actor's hard gate (see
                    # turn_script.py's module docstring): ScriptedActor
                    # always talks to a mentor a caller chose to make
                    # deterministic enough to script expectations against --
                    # a live, non-deterministic mentor should simply leave
                    # both fields unset. Folded into the same ERRORED outcome
                    # a transport failure already uses, so the transcript
                    # captured so far is never discarded either way.
                    raise AssertionError("; ".join(violations))
            except Exception as exc:  # becomes an outcome, never a raise
                return ConversationResult(
                    outcome=TerminationOutcome.ERRORED,
                    transcript=tuple(transcript),
                    error=str(exc),
                )
            # One LearnerTurn per SCRIPT turn, not per physical message: for
            # a nudged turn, `learner_message` stays the turn's original
            # scripted prompt (the action under test), while `mentor_reply`
            # is whichever reply is current when the loop above stopped --
            # the one that finally satisfied expect_contains, or the last
            # one tried if every nudge was spent. The nudge prompts
            # themselves are not separately recorded here; a caller that
            # needs them has `nudges_used` available via the same violations
            # check this method already ran.
            transcript.append(
                LearnerTurn(
                    learner_message=turn.prompt,
                    mentor_reply=mentor_reply,
                    usage=TokenUsage.zero(),
                )
            )
        return ConversationResult(
            outcome=TerminationOutcome.COMPLETED, transcript=tuple(transcript)
        )

    async def aclose(self) -> None:
        return None


__all__ = ["ScriptedActor"]
