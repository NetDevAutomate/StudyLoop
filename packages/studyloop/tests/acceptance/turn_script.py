"""Versioned turn-script format for the scripted learner actor.

``ACTOR=scripted`` (B1's CI-safe default, D-16 scoping) drives the mentor
through a deterministic, ordered sequence of learner turns — no LLM on the
learner side. A turn script is the data that sequence comes from: plain
data, loaded and validated by :func:`load_turn_script`, never executed code.

The format is versioned (``version``) and STRICT: an unknown top-level or
per-turn field is a loud :class:`TurnScriptError`, not a silently-ignored
key — a typo'd field name in a hand-written script must fail the run that
defines it, not the first run that happens to need the field it meant to
set.

``expect_contains``/``expect_not_contains`` are evaluated by
:func:`evaluate_expectations` (S1-SIM, issue #38): each is a list of
substrings the mentor's reply text must contain, or must not contain,
respectively, for that turn. Until this lane, nothing evaluated them, so a
non-empty value was rejected loudly rather than silently accepted; that
loader-level reservation is lifted now that an executor exists, and the
bytes of a script that always left both fields unset are unaffected either
way. :func:`evaluate_expectations` is a pure function -- it never raises and
never decides pass/fail on its own; whether a violation fails a run, or is
only recorded as evidence, is the caller's choice. The split matters because
the mentor's REPLY is not scripted the way the learner's prompt is: against
a live, non-deterministic harness, pane text is evidence attached to a run's
evidence bundle, never itself a hard assertion target
(``docs/acceptance-testing.md``'s D-17) -- a caller driving a real harness
should record violations rather than fail on them, while a caller driving a
deterministic fake mentor (this lane's mutation-style CI checks) may treat a
violation as a hard failure, because there "the reply did not say X" really
does mean "the fake under test is wrong."
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

#: The only format version this loader understands. A future incompatible
#: format bumps this and the loader rejects anything else by name (never by
#: silently misinterpreting old fields under a new shape).
SUPPORTED_VERSION = 1

_TURN_FIELDS = frozenset(
    {"prompt", "expect_contains", "expect_not_contains", "max_nudges", "nudge_prompt"}
)
_SCRIPT_FIELDS = frozenset({"version", "turns"})


class TurnScriptError(ValueError):
    """Raised for a malformed, unversioned, or unknown-field turn script."""


@dataclass(frozen=True, slots=True)
class Turn:
    """One scripted learner turn.

    ``max_nudges``/``nudge_prompt`` (S1-SIM, issue #38) let a script ask for
    a bounded number of generic follow-ups -- "go ahead", "please continue"
    -- when the mentor's first reply does not yet satisfy ``expect_contains``.
    A live mentor sometimes needs a nudge to actually perform the trigger
    action a turn is probing for (e.g. propose the five teach-back scores)
    rather than only discussing it; nudging is bounded so a mentor that
    never complies still ends the turn rather than looping forever. See
    :func:`send_with_nudges`.
    """

    prompt: str
    expect_contains: tuple[str, ...] = field(default_factory=tuple)
    expect_not_contains: tuple[str, ...] = field(default_factory=tuple)
    max_nudges: int = 0
    nudge_prompt: str = ""


@dataclass(frozen=True, slots=True)
class TurnScript:
    """An ordered, versioned sequence of scripted learner turns."""

    version: int
    turns: tuple[Turn, ...]


def _require_dict(value: Any, *, what: str) -> dict:
    if not isinstance(value, dict):
        raise TurnScriptError(f"{what} must be a mapping, got {type(value).__name__}")
    return value


def load_turn_script(data: dict) -> TurnScript:
    """Validate and parse a raw (e.g. JSON-decoded) turn-script mapping.

    Rejects: missing/unsupported ``version``, any unknown top-level or
    per-turn field, a non-list ``turns``, an empty script, and a turn
    missing its required ``prompt``.
    """
    _require_dict(data, what="turn script")

    unknown_top = set(data) - _SCRIPT_FIELDS
    if unknown_top:
        raise TurnScriptError(f"unknown turn-script field(s): {sorted(unknown_top)}")

    if "version" not in data:
        raise TurnScriptError("turn script is missing required field 'version'")
    version = data["version"]
    if version != SUPPORTED_VERSION:
        raise TurnScriptError(
            f"unsupported turn-script version {version!r}; this loader supports "
            f"version {SUPPORTED_VERSION} only"
        )

    raw_turns = data.get("turns")
    if not isinstance(raw_turns, list) or not raw_turns:
        raise TurnScriptError("turn script must have a non-empty 'turns' list")

    turns: list[Turn] = []
    for index, raw_turn in enumerate(raw_turns):
        _require_dict(raw_turn, what=f"turns[{index}]")
        unknown_turn = set(raw_turn) - _TURN_FIELDS
        if unknown_turn:
            raise TurnScriptError(f"unknown field(s) on turns[{index}]: {sorted(unknown_turn)}")
        if "prompt" not in raw_turn or not isinstance(raw_turn["prompt"], str):
            raise TurnScriptError(f"turns[{index}] is missing a string 'prompt'")
        for expectation_field in ("expect_contains", "expect_not_contains"):
            raw_value = raw_turn.get(expectation_field, [])
            if not isinstance(raw_value, list) or not all(
                isinstance(item, str) for item in raw_value
            ):
                raise TurnScriptError(
                    f"turns[{index}]: {expectation_field!r} must be a list of strings"
                )
        max_nudges = raw_turn.get("max_nudges", 0)
        if not isinstance(max_nudges, int) or isinstance(max_nudges, bool) or max_nudges < 0:
            raise TurnScriptError(f"turns[{index}]: 'max_nudges' must be a non-negative integer")
        nudge_prompt = raw_turn.get("nudge_prompt", "")
        if not isinstance(nudge_prompt, str):
            raise TurnScriptError(f"turns[{index}]: 'nudge_prompt' must be a string")
        if max_nudges > 0:
            if not nudge_prompt:
                raise TurnScriptError(
                    f"turns[{index}]: 'max_nudges' > 0 needs a non-empty 'nudge_prompt'"
                )
            if not raw_turn.get("expect_contains"):
                raise TurnScriptError(
                    f"turns[{index}]: 'max_nudges' needs a non-empty 'expect_contains' to "
                    "wait for -- nudging never helps an expect_not_contains-only turn"
                )
        turns.append(
            Turn(
                prompt=raw_turn["prompt"],
                expect_contains=tuple(raw_turn.get("expect_contains", ())),
                expect_not_contains=tuple(raw_turn.get("expect_not_contains", ())),
                max_nudges=max_nudges,
                nudge_prompt=nudge_prompt,
            )
        )

    return TurnScript(version=version, turns=tuple(turns))


def evaluate_expectations(turn: Turn, reply: str) -> tuple[str, ...]:
    """Check ``turn``'s ``expect_contains``/``expect_not_contains`` against ``reply``.

    Pure and side-effect free: returns a tuple of human-readable violation
    messages (empty when every expectation holds), and never raises for a
    failed expectation -- it is the CALLER's decision whether a violation
    fails a run or is only recorded as evidence (see the module docstring).
    A substring match is a plain ``in`` check, case-sensitive, against the
    reply text as given; a turn with neither field set always returns an
    empty tuple without inspecting ``reply`` at all.
    """
    violations: list[str] = []
    for needle in turn.expect_contains:
        if needle not in reply:
            violations.append(f"expected reply to contain {needle!r}, it did not")
    for needle in turn.expect_not_contains:
        if needle in reply:
            violations.append(f"expected reply to NOT contain {needle!r}, it did")
    return tuple(violations)


class TurnExpectationError(AssertionError):
    """Raised by a caller that chooses to treat a violation as a hard failure
    (e.g. a deterministic-fake-mentor mutation test) -- never raised by
    :func:`evaluate_expectations` itself."""


@dataclass(frozen=True, slots=True)
class NudgedReply:
    """What :func:`send_with_nudges` produced for one turn."""

    reply: str
    violations: tuple[str, ...]
    nudges_used: int


async def send_with_nudges(send: Callable[[str], Awaitable[str]], turn: Turn) -> NudgedReply:
    """Send ``turn.prompt``, then resend ``turn.nudge_prompt`` up to
    ``turn.max_nudges`` times while the reply still violates ``expect_contains``.

    Only an ``expect_contains`` violation triggers a nudge: asking again
    never un-says something the mentor should not have said, so an
    ``expect_not_contains`` violation is left for the caller to handle (and
    is still reported in the returned ``violations``) rather than retried.
    A turn with ``max_nudges == 0`` sends the prompt exactly once, same as
    before this function existed.
    """
    reply = await send(turn.prompt)
    nudges_used = 0
    violations = evaluate_expectations(turn, reply)
    while nudges_used < turn.max_nudges and any(
        v.startswith("expected reply to contain") for v in violations
    ):
        reply = await send(turn.nudge_prompt)
        nudges_used += 1
        violations = evaluate_expectations(turn, reply)
    return NudgedReply(reply=reply, violations=violations, nudges_used=nudges_used)
