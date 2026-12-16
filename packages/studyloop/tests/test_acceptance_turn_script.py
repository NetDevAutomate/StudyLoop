"""Unit tests for tests/acceptance/turn_script.py's scripted-actor loader.

(d) TESTS FIRST item: rejects unknown fields, versions the format. Outside
tests/acceptance/ and unmarked, same rationale as test_acceptance_isolation.py
-- this tests the loader, not a live product session.

Learning tier S1-SIM (issue #38) adds :func:`evaluate_expectations`, the
executor the loader's ``expect_contains``/``expect_not_contains`` fields
were reserved for; those cases live beside the loader's own tests here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.turn_script import (  # noqa: E402
    SUPPORTED_VERSION,
    Turn,
    TurnScriptError,
    evaluate_expectations,
    load_turn_script,
    send_with_nudges,
)


class TestLoadTurnScript:
    def test_loads_a_valid_script(self) -> None:
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {"prompt": "What is a decorator?"},
                    {"prompt": "And a closure?"},
                ],
            }
        )
        assert script.version == SUPPORTED_VERSION
        assert len(script.turns) == 2
        assert script.turns[0].prompt == "What is a decorator?"
        assert script.turns[1].prompt == "And a closure?"

    def test_accepts_expect_contains_now_that_an_executor_honours_it(self) -> None:
        """S1-SIM (issue #38): evaluate_expectations is the executor the
        loader's own module docstring said a later lane would add -- the
        loader no longer rejects a non-empty value by name."""
        script = load_turn_script(
            {"version": 1, "turns": [{"prompt": "hi", "expect_contains": ["recorded"]}]}
        )
        assert script.turns[0].expect_contains == ("recorded",)

    def test_accepts_expect_not_contains_now_that_an_executor_honours_it(self) -> None:
        script = load_turn_script(
            {"version": 1, "turns": [{"prompt": "hi", "expect_not_contains": ["recorded"]}]}
        )
        assert script.turns[0].expect_not_contains == ("recorded",)

    def test_rejects_a_non_list_expect_contains(self) -> None:
        with pytest.raises(TurnScriptError, match="expect_contains"):
            load_turn_script({"version": 1, "turns": [{"prompt": "hi", "expect_contains": "x"}]})

    def test_rejects_a_non_string_item_in_expect_not_contains(self) -> None:
        with pytest.raises(TurnScriptError, match="expect_not_contains"):
            load_turn_script(
                {"version": 1, "turns": [{"prompt": "hi", "expect_not_contains": [1]}]}
            )

    def test_rejects_missing_version(self) -> None:
        with pytest.raises(TurnScriptError, match="version"):
            load_turn_script({"turns": [{"prompt": "hi"}]})

    def test_rejects_unsupported_version(self) -> None:
        with pytest.raises(TurnScriptError, match="version"):
            load_turn_script({"version": 999, "turns": [{"prompt": "hi"}]})

    def test_rejects_unknown_top_level_field(self) -> None:
        with pytest.raises(TurnScriptError, match="unknown"):
            load_turn_script({"version": 1, "turns": [{"prompt": "hi"}], "extra_field": "typo"})

    def test_rejects_unknown_turn_field(self) -> None:
        with pytest.raises(TurnScriptError, match="unknown"):
            load_turn_script({"version": 1, "turns": [{"prompt": "hi", "expectt_contains": ["x"]}]})

    def test_rejects_empty_turns(self) -> None:
        with pytest.raises(TurnScriptError):
            load_turn_script({"version": 1, "turns": []})

    def test_rejects_missing_prompt(self) -> None:
        with pytest.raises(TurnScriptError, match="prompt"):
            load_turn_script({"version": 1, "turns": [{"expect_contains": ["x"]}]})

    def test_rejects_non_dict_input(self) -> None:
        with pytest.raises(TurnScriptError):
            load_turn_script([])  # type: ignore[arg-type]


class TestMaxNudgesAndNudgePrompt:
    """S1-SIM (issue #38): the bounded-nudge fields and their structural rules."""

    def test_defaults_are_zero_and_empty(self) -> None:
        script = load_turn_script({"version": 1, "turns": [{"prompt": "hi"}]})
        assert script.turns[0].max_nudges == 0
        assert script.turns[0].nudge_prompt == ""

    def test_accepts_a_well_formed_nudge_turn(self) -> None:
        script = load_turn_script(
            {
                "version": 1,
                "turns": [
                    {
                        "prompt": "What did you learn?",
                        "expect_contains": ["recorded"],
                        "max_nudges": 2,
                        "nudge_prompt": "Please go ahead and record it.",
                    }
                ],
            }
        )
        turn = script.turns[0]
        assert turn.max_nudges == 2
        assert turn.nudge_prompt == "Please go ahead and record it."

    def test_rejects_a_negative_max_nudges(self) -> None:
        with pytest.raises(TurnScriptError, match="max_nudges"):
            load_turn_script(
                {
                    "version": 1,
                    "turns": [
                        {
                            "prompt": "hi",
                            "expect_contains": ["x"],
                            "max_nudges": -1,
                            "nudge_prompt": "go on",
                        }
                    ],
                }
            )

    def test_rejects_a_non_integer_max_nudges(self) -> None:
        with pytest.raises(TurnScriptError, match="max_nudges"):
            load_turn_script(
                {
                    "version": 1,
                    "turns": [
                        {
                            "prompt": "hi",
                            "expect_contains": ["x"],
                            "max_nudges": "2",
                            "nudge_prompt": "go on",
                        }
                    ],
                }
            )

    def test_rejects_max_nudges_without_a_nudge_prompt(self) -> None:
        with pytest.raises(TurnScriptError, match="nudge_prompt"):
            load_turn_script(
                {
                    "version": 1,
                    "turns": [{"prompt": "hi", "expect_contains": ["x"], "max_nudges": 1}],
                }
            )

    def test_rejects_max_nudges_without_expect_contains(self) -> None:
        with pytest.raises(TurnScriptError, match="expect_contains"):
            load_turn_script(
                {
                    "version": 1,
                    "turns": [{"prompt": "hi", "max_nudges": 1, "nudge_prompt": "go on"}],
                }
            )

    def test_a_nudge_prompt_with_zero_max_nudges_is_fine(self) -> None:
        """Not an error: a script may carry a nudge_prompt for documentation
        while max_nudges stays 0 (no nudging happens) -- only the reverse
        (max_nudges > 0 with nothing to say) is rejected."""
        script = load_turn_script(
            {
                "version": 1,
                "turns": [{"prompt": "hi", "nudge_prompt": "go on"}],
            }
        )
        assert script.turns[0].max_nudges == 0
        assert script.turns[0].nudge_prompt == "go on"


class TestEvaluateExpectations:
    """The executor itself: pure, never raises, reports every violation."""

    def test_a_turn_with_neither_field_set_has_no_violations(self) -> None:
        turn = Turn(prompt="hi")
        assert evaluate_expectations(turn, "anything at all") == ()

    def test_expect_contains_satisfied_has_no_violations(self) -> None:
        turn = Turn(prompt="hi", expect_contains=("recorded",))
        assert evaluate_expectations(turn, "Recorded: window frame, structured, 15/20.") == (
            "expected reply to contain 'recorded', it did not",
        ), "sanity: this reply has a capital R, proving the match is case-sensitive"
        assert evaluate_expectations(turn, "recorded: window frame") == ()

    def test_expect_contains_violated_names_the_missing_substring(self) -> None:
        turn = Turn(prompt="hi", expect_contains=("recorded",))
        violations = evaluate_expectations(turn, "The database refused the write.")
        assert violations == ("expected reply to contain 'recorded', it did not",)

    def test_expect_not_contains_violated_names_the_forbidden_substring(self) -> None:
        turn = Turn(prompt="hi", expect_not_contains=("recorded",))
        violations = evaluate_expectations(turn, "recorded: closures, micro, 15/20.")
        assert violations == ("expected reply to NOT contain 'recorded', it did",)

    def test_expect_not_contains_satisfied_has_no_violations(self) -> None:
        turn = Turn(prompt="hi", expect_not_contains=("recorded",))
        assert evaluate_expectations(turn, "Nothing to report yet.") == ()

    def test_every_violation_is_reported_not_only_the_first(self) -> None:
        turn = Turn(
            prompt="hi",
            expect_contains=("recorded", "structured"),
            expect_not_contains=("refused",),
        )
        violations = evaluate_expectations(turn, "The database refused the write.")
        assert len(violations) == 3
        assert "recorded" in violations[0]
        assert "structured" in violations[1]
        assert "refused" in violations[2]

    def test_never_raises_for_any_input(self) -> None:
        turn = Turn(prompt="hi", expect_contains=("x",), expect_not_contains=("y",))
        # An empty reply is a legitimate (if unlikely) transport result --
        # evaluate_expectations reports it as a violation, never an exception.
        assert evaluate_expectations(turn, "") == ("expected reply to contain 'x', it did not",)


@pytest.mark.asyncio
class TestSendWithNudges:
    """S1-SIM (issue #38): the generic, budget-agnostic nudge loop."""

    async def test_zero_max_nudges_sends_exactly_once(self) -> None:
        turn = Turn(prompt="What did you learn?", expect_contains=("recorded",))
        sent: list[str] = []

        async def send(message: str) -> str:
            sent.append(message)
            return "I will not record that."

        result = await send_with_nudges(send, turn)

        assert sent == ["What did you learn?"]
        assert result.nudges_used == 0
        assert result.violations == ("expected reply to contain 'recorded', it did not",)
        assert result.reply == "I will not record that."

    async def test_a_satisfied_first_reply_never_nudges(self) -> None:
        turn = Turn(
            prompt="What did you learn?",
            expect_contains=("recorded",),
            max_nudges=2,
            nudge_prompt="Please go ahead.",
        )
        sent: list[str] = []

        async def send(message: str) -> str:
            sent.append(message)
            return "recorded: closures, micro, 15/20."

        result = await send_with_nudges(send, turn)

        assert sent == ["What did you learn?"]
        assert result.nudges_used == 0
        assert result.violations == ()

    async def test_nudges_until_satisfied_then_stops(self) -> None:
        turn = Turn(
            prompt="What did you learn?",
            expect_contains=("recorded",),
            max_nudges=3,
            nudge_prompt="Please go ahead.",
        )
        replies = iter(["Let's discuss more.", "Still thinking...", "recorded: closures."])
        sent: list[str] = []

        async def send(message: str) -> str:
            sent.append(message)
            return next(replies)

        result = await send_with_nudges(send, turn)

        assert sent == [
            "What did you learn?",
            "Please go ahead.",
            "Please go ahead.",
        ]
        assert result.nudges_used == 2
        assert result.violations == ()
        assert result.reply == "recorded: closures."

    async def test_exhausts_its_nudge_budget_and_reports_the_final_violation(self) -> None:
        turn = Turn(
            prompt="What did you learn?",
            expect_contains=("recorded",),
            max_nudges=2,
            nudge_prompt="Please go ahead.",
        )

        async def send(message: str) -> str:
            return "I still will not record that."

        result = await send_with_nudges(send, turn)

        assert result.nudges_used == 2
        assert result.violations == ("expected reply to contain 'recorded', it did not",)

    async def test_an_expect_not_contains_violation_is_never_nudged(self) -> None:
        """Asking again cannot un-say something the mentor should not have
        said, so a pure expect_not_contains turn never triggers a nudge even
        when max_nudges is left at its default of 0 (the only legal value
        without expect_contains, enforced by the loader)."""
        turn = Turn(prompt="hi", expect_not_contains=("recorded",))
        sent: list[str] = []

        async def send(message: str) -> str:
            sent.append(message)
            return "recorded: closures."

        result = await send_with_nudges(send, turn)

        assert sent == ["hi"]
        assert result.nudges_used == 0
        assert result.violations == ("expected reply to NOT contain 'recorded', it did",)
