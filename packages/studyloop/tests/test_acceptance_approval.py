"""Unit tests for tests/acceptance/approval.py's prompt detection.

Outside tests/acceptance/ and unmarked, same rationale as the other
acceptance-machinery unit test files: pure functions, no tmux, no model.
``maybe_approve`` itself (the one function that sends a keystroke) is
exercised by test_teachback_episode_mutation.py against a real scripted
pane; this file covers only the two pure predicates it is built from.

Learning tier S1-SIM, issue #38 (checklist item 6).
"""

from __future__ import annotations

import sys
from pathlib import Path

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.approval import (  # noqa: E402
    W_AUTO,
    detect_approval_prompt,
    maybe_approve,
    writer_is_named_in,
)


class TestDetectApprovalPrompt:
    def test_returns_none_for_ordinary_mentor_text(self) -> None:
        assert detect_approval_prompt("A closure captures its enclosing scope.") is None

    def test_detects_a_yes_no_prompt(self) -> None:
        assert detect_approval_prompt("Run record_teachback? (y/n)") is not None

    def test_detects_an_allow_this_tool_prompt(self) -> None:
        assert detect_approval_prompt("Allow this tool to run?") is not None

    def test_detects_a_do_you_want_to_proceed_prompt(self) -> None:
        assert detect_approval_prompt("Do you want to proceed with this action?") is not None

    def test_is_case_insensitive(self) -> None:
        assert detect_approval_prompt("ALLOW THIS TOOL CALL") is not None

    def test_returns_the_matched_text(self) -> None:
        matched = detect_approval_prompt("please press Enter to confirm")
        assert matched is not None
        assert "enter to confirm" in matched.lower()


class TestWriterIsNamedIn:
    def test_finds_each_w_auto_writer(self) -> None:
        for writer in W_AUTO:
            assert writer_is_named_in(f"please call {writer} now") == writer

    def test_returns_none_when_no_writer_is_named(self) -> None:
        assert writer_is_named_in("what is a decorator?") is None

    def test_returns_none_for_a_non_writer_tool_name(self) -> None:
        assert writer_is_named_in("please call record_study_progress") is None


class _FakeTmux:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    def send_keys(self, pane_id: str, keys: str, *, enter: bool = False) -> None:
        self.sent.append((pane_id, keys, enter))


class TestMaybeApprove:
    def test_no_prompt_on_screen_sends_nothing(self) -> None:
        tmux = _FakeTmux()
        assert maybe_approve(tmux, "%1", "record_teachback is a tool I have.") is None
        assert tmux.sent == []

    def test_prompt_naming_a_writer_is_approved_once(self) -> None:
        tmux = _FakeTmux()
        evidence = maybe_approve(
            tmux, "%1", "studyloop - record_teachback\nDo you want to proceed?"
        )
        assert evidence is not None and evidence.auto_approved
        assert evidence.writer_named == "record_teachback"
        assert tmux.sent == [("%1", "y", True)]

    def test_prompt_for_any_other_tool_is_never_approved(self) -> None:
        tmux = _FakeTmux()
        evidence = maybe_approve(tmux, "%1", "Bash(rm -rf build)\nDo you want to proceed?")
        assert evidence is not None and not evidence.auto_approved
        assert tmux.sent == []

    def test_writer_named_only_in_old_scrollback_does_not_license_approval(self) -> None:
        tmux = _FakeTmux()
        old = "I will call record_teachback once you agree.\n"
        filler = "".join(f"line {i}\n" for i in range(40))
        evidence = maybe_approve(tmux, "%1", old + filler + "Bash(ls)\nDo you want to proceed?")
        assert evidence is not None and not evidence.auto_approved
        assert tmux.sent == []

    def test_prompt_only_in_old_scrollback_is_not_answered_again(self) -> None:
        tmux = _FakeTmux()
        old = "record_teachback\nDo you want to proceed?\n"
        filler = "".join(f"line {i}\n" for i in range(40))
        assert maybe_approve(tmux, "%1", old + filler) is None
        assert tmux.sent == []
