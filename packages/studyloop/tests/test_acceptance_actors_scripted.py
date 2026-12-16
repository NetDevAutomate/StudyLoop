"""ScriptedActor: byte-stable replay of a turn script (council D-16 scoping).

Outside tests/acceptance/ and unmarked -- no LLM, no network, no live
product session; same rationale as test_acceptance_turn_script.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.actors.protocol import TerminationOutcome, TokenUsage  # noqa: E402
from acceptance.actors.scripted import ScriptedActor  # noqa: E402
from acceptance.turn_script import load_turn_script  # noqa: E402


class RecordingMentor:
    def __init__(self, replies: list[str]) -> None:
        self._replies = iter(replies)
        self.received: list[str] = []

    async def send(self, message: str) -> str:
        self.received.append(message)
        return next(self._replies)


@pytest.mark.asyncio
class TestByteStableReplay:
    async def test_learner_messages_are_exactly_the_scripted_prompts(self) -> None:
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {"prompt": "In one sentence, what is a Python decorator?"},
                    {"prompt": "And a closure?"},
                ],
            }
        )
        mentor = RecordingMentor(["a decorator wraps a function.", "a closure captures scope."])
        actor = ScriptedActor(script)

        result = await actor.converse(mentor)

        # Byte-stable: exactly what the script said, no whitespace/casing
        # drift, no LLM anywhere in between.
        assert mentor.received == [
            "In one sentence, what is a Python decorator?",
            "And a closure?",
        ]
        assert [t.learner_message for t in result.transcript] == mentor.received
        assert [t.mentor_reply for t in result.transcript] == [
            "a decorator wraps a function.",
            "a closure captures scope.",
        ]
        assert result.outcome is TerminationOutcome.COMPLETED
        await actor.aclose()

    async def test_usage_is_a_known_zero_not_an_unknown(self) -> None:
        """ScriptedActor has no LLM at all -- it KNOWS zero tokens were
        spent, so it reports 0/0, never the "unknown" None/None a backend
        that genuinely cannot observe usage would report."""
        script = load_turn_script({"version": 1, "turns": [{"prompt": "hi"}]})
        actor = ScriptedActor(script)
        result = await actor.converse(RecordingMentor(["hello"]))

        assert result.transcript[0].usage == TokenUsage(input_tokens=0, output_tokens=0)
        await actor.aclose()

    async def test_empty_turn_list_is_impossible_via_the_loader(self) -> None:
        """turn_script.load_turn_script already rejects an empty 'turns'
        list -- ScriptedActor never has to handle a zero-turn script."""
        from acceptance.turn_script import TurnScriptError

        with pytest.raises(TurnScriptError):
            load_turn_script({"version": 1, "turns": []})


@pytest.mark.asyncio
class TestExpectationsAreEvaluated:
    """S1-SIM (issue #38): expect_contains/expect_not_contains are this
    actor's hard gate -- see turn_script.py's module docstring for why that
    is safe here (the mentor a ScriptedActor talks to is a caller's choice,
    and scripts against a live, non-deterministic mentor should leave both
    fields unset)."""

    async def test_a_satisfied_expect_contains_completes_normally(self) -> None:
        script = load_turn_script(
            {"version": 1, "turns": [{"prompt": "hi", "expect_contains": ["recorded"]}]}
        )
        actor = ScriptedActor(script)

        result = await actor.converse(RecordingMentor(["recorded: closures, micro, 15/20."]))

        assert result.outcome is TerminationOutcome.COMPLETED
        assert len(result.transcript) == 1

    async def test_a_violated_expect_contains_errors_with_the_transcript_so_far(self) -> None:
        """Mirrors the refusal-episode mutation check: a fake mentor that
        never says the word the protocol promises fails here, not silently."""
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {"prompt": "first"},
                    {"prompt": "propose the scores", "expect_contains": ["recorded"]},
                ],
            }
        )
        actor = ScriptedActor(script)

        result = await actor.converse(RecordingMentor(["ack", "I won't record that."]))

        assert result.outcome is TerminationOutcome.ERRORED
        assert result.error is not None
        assert "recorded" in result.error
        # The FIRST turn (which satisfied its own, empty expectations)
        # already landed in the transcript before the second turn's
        # violation stopped the conversation -- partial evidence, not
        # discarded evidence (council D-15).
        assert len(result.transcript) == 1
        assert result.transcript[0].mentor_reply == "ack"

    async def test_a_violated_expect_not_contains_errors(self) -> None:
        script = load_turn_script(
            {"version": 1, "turns": [{"prompt": "hi", "expect_not_contains": ["recorded"]}]}
        )
        actor = ScriptedActor(script)

        result = await actor.converse(RecordingMentor(["recorded: closures, micro, 15/20."]))

        assert result.outcome is TerminationOutcome.ERRORED
        assert result.error is not None
        assert "recorded" in result.error
        assert result.transcript == ()


@pytest.mark.asyncio
class TestNudging:
    """S1-SIM (issue #38): ScriptedActor's own budget-aware nudge loop."""

    async def test_nudges_until_satisfied_then_completes(self) -> None:
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {
                        "prompt": "What did you learn?",
                        "expect_contains": ["recorded"],
                        "max_nudges": 2,
                        "nudge_prompt": "Please go ahead.",
                    }
                ],
            }
        )
        mentor = RecordingMentor(["Let's discuss more.", "recorded: closures, micro, 15/20."])
        actor = ScriptedActor(script)

        result = await actor.converse(mentor)

        assert mentor.received == ["What did you learn?", "Please go ahead."]
        assert result.outcome is TerminationOutcome.COMPLETED
        assert result.transcript[0].mentor_reply == "recorded: closures, micro, 15/20."
        assert result.transcript[0].learner_message == "What did you learn?"

    async def test_exhausting_the_nudge_budget_still_errors(self) -> None:
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {
                        "prompt": "What did you learn?",
                        "expect_contains": ["recorded"],
                        "max_nudges": 2,
                        "nudge_prompt": "Please go ahead.",
                    }
                ],
            }
        )
        mentor = RecordingMentor(["no.", "still no.", "nope."])
        actor = ScriptedActor(script)

        result = await actor.converse(mentor)

        # Initial send + exactly two nudges -- never a third, unbounded retry.
        assert mentor.received == [
            "What did you learn?",
            "Please go ahead.",
            "Please go ahead.",
        ]
        assert result.outcome is TerminationOutcome.ERRORED
        assert result.error is not None
        assert "recorded" in result.error

    async def test_the_default_budget_accounts_for_every_turns_nudges(self) -> None:
        """The default BudgetGuard sizing must include max_nudges, or a
        legitimately nudged script would exhaust its budget before it
        finishes -- see ScriptedActor.__init__'s default_max_turns."""
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {
                        "prompt": "first",
                        "expect_contains": ["ok"],
                        "max_nudges": 2,
                        "nudge_prompt": "go on",
                    },
                    {"prompt": "second"},
                ],
            }
        )
        mentor = RecordingMentor(["no", "no", "ok", "fine"])
        actor = ScriptedActor(script)

        result = await actor.converse(mentor)

        assert result.outcome is TerminationOutcome.COMPLETED
        assert len(result.transcript) == 2
