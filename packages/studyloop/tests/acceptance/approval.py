"""Approval-prompt detection for the live teach-back lane (S1-SIM checklist
item 6: decision-2 live per-harness approval behaviour, issue #38).

A harness that has not pre-approved the four ``W_auto`` writers may pause on
a tool-call permission prompt instead of ever replying -- indistinguishable,
from PaneDriver's pane-growth heuristic alone, from a genuinely silent/hung
harness; both end in the same ``TurnBudgetExceededError``. This module adds
a narrow, named step in between: scan the pane text for a recognisable
approval-prompt SHAPE (evidence, D-17 -- recorded, never itself a pass/fail
target) and, if one is seen, send a SINGLE approval keystroke -- but ONLY
when the prompt on screen names one of the four writers. Never a blanket
"always approve" flag, and never a
skip-permissions launch flag: the narrowest possible carve-out, named after
the four writers that this whole stage (S1-SIM) exists to prove actually
fire.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The four W_auto writers (agents/shared/recording-protocol.md's trigger
#: table) -- mirrors test_recording_replay.py's W_AUTO literal. Only a turn
#: whose own text names one of these is ever eligible for auto-approval.
W_AUTO = ("log_topic", "log_struggle", "record_teachback", "record_plan_learning")

#: Patterns a tool-call permission prompt is reasonably likely to contain,
#: across harnesses that render one in-pane rather than out-of-band. Kept
#: short and generic on purpose -- a false negative (prompt not recognised)
#: degrades to today's behaviour (budget-exhausted, a named failure); a
#: false positive here would send a stray keystroke, which is why the
#: approval this module sends also requires the same trailing window of the
#: pane to name one of the four writers.
_APPROVAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"allow\s+this\s+tool", re.IGNORECASE),
    re.compile(r"do you want to (proceed|continue|allow)", re.IGNORECASE),
    re.compile(r"\(y/n\)", re.IGNORECASE),
    re.compile(r"press enter to (approve|continue|confirm)", re.IGNORECASE),
    re.compile(r"\[allow\].*\[deny\]", re.IGNORECASE),
)


def detect_approval_prompt(pane_text: str) -> str | None:
    """Return the matched pattern's text, or ``None`` if nothing matched.

    Pure and side-effect free: never sends a keystroke, never decides
    whether approving is appropriate -- that is :func:`writer_is_named_in`'s
    and the caller's job.
    """
    for pattern in _APPROVAL_PATTERNS:
        match = pattern.search(pane_text)
        if match:
            return match.group(0)
    return None


def writer_is_named_in(turn_text: str) -> str | None:
    """Return the ``W_AUTO`` writer named in ``turn_text``, or ``None``.

    Pure text search. :func:`maybe_approve` applies it to the prompt window
    of the pane, so the carve-out is "the prompt on screen is for one of
    these four", not "one of these words appears somewhere in scrollback".
    """
    for writer in W_AUTO:
        if writer in turn_text:
            return writer
    return None


@dataclass(frozen=True, slots=True)
class ApprovalEvidence:
    """What was observed and (if anything) done about one approval prompt."""

    prompt_matched: str
    writer_named: str | None
    auto_approved: bool


#: How many trailing pane lines count as "the prompt on screen now". Older
#: scrollback is ignored so a prompt answered many turns ago is never
#: re-answered, and a writer named in an earlier reply cannot license an
#: approval for something else.
_PROMPT_WINDOW_LINES = 30


def prompt_window(pane_text: str) -> str:
    """The trailing ``_PROMPT_WINDOW_LINES`` non-blank lines of ``pane_text``."""
    lines = [line for line in pane_text.splitlines() if line.strip()]
    return "\n".join(lines[-_PROMPT_WINDOW_LINES:])


def maybe_approve(
    tmux, pane_id: str, pane_text: str, *, approval_keys: str = "y"
) -> ApprovalEvidence | None:
    """Detect a prompt on screen and approve it ONLY when the prompt itself
    names a ``W_AUTO`` writer.

    Both the prompt shape and the writer name must appear in the same
    trailing window of the pane (:func:`prompt_window`): the gate is "the
    harness is asking to run one of the four recording writers", read from
    what the harness shows, not from what the scripted learner typed.

    Returns ``None`` when no prompt is on screen. Returns an
    :class:`ApprovalEvidence` with ``auto_approved=False`` when a prompt is on
    screen but names none of the four writers: the caller must treat that as
    a named failure or skip, and never approve it anyway.
    """
    window = prompt_window(pane_text)
    matched = detect_approval_prompt(window)
    if matched is None:
        return None
    writer = writer_is_named_in(window)
    if writer is None:
        return ApprovalEvidence(prompt_matched=matched, writer_named=None, auto_approved=False)
    tmux.send_keys(pane_id, approval_keys, enter=True)
    return ApprovalEvidence(prompt_matched=matched, writer_named=writer, auto_approved=True)
