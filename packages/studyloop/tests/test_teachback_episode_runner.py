"""Mechanics tests for tests/acceptance/episode_runner.py's nudge loop.

Mirrors test_harness_drive.py's own convention exactly: a throwaway scripted
`sh` "harness" under a real tmux pane, never a real coding-agent binary --
runs under the default ``just test`` gate (marked ``integration``, needing
only tmux), not behind ``STUDYLOOP_ACC=1``. What this file proves is new
logic ``test_harness_drive.py`` does not cover: ``drive_turn_with_nudges``
actually re-sends ``nudge_prompt`` while ``expect_contains`` is unmet, stops
re-sending once it is, and never exceeds ``max_nudges``. Whether the real
recording tools actually get CALLED (DB state) is a separate concern, proven
without a model by test_teachback_episode_mutation.py; this file is pane-text
mechanics only.

Learning tier S1-SIM, issue #38.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.episode_runner import drive_turn_with_nudges  # noqa: E402
from acceptance.turn_script import Turn  # noqa: E402
from harness.drive import PaneDriver, TurnBudgetExceededError  # noqa: E402
from harness.tmux import TmuxHarness  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [
    pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed"),
    pytest.mark.integration,
]


def _write_sh_harness(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(body)
    script.chmod(0o755)
    return script


@pytest.fixture
def compliant_on_first_try(tmp_path: Path) -> Iterator[tuple[TmuxHarness, str]]:
    """A harness that satisfies ``expect_contains`` on its very first reply."""
    script = _write_sh_harness(
        tmp_path,
        "compliant-harness.sh",
        '#!/usr/bin/env bash\nwhile IFS= read -r line; do\n  echo "recorded: $line"\ndone\n',
    )
    tmux = TmuxHarness()
    session_name = f"episode-runner-compliant-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["tmux", "new-session", "-d", "-s", session_name, str(script)],
        check=True,
        capture_output=True,
    )
    tmux.track_session(session_name)
    panes = tmux.wait_for_value(
        lambda: tmux.list_panes(session_name) or None, timeout=10, msg="compliant harness pane"
    )
    pane_id = panes[0]["pane_id"]
    try:
        yield tmux, pane_id
    finally:
        tmux.cleanup()


@pytest.fixture
def complies_on_third_prompt(tmp_path: Path) -> Iterator[tuple[TmuxHarness, str]]:
    """A harness that only says "recorded" starting on its THIRD line of input.

    Proves the nudge loop actually keeps resending (not just checking once):
    the first reply (to the original prompt) must violate
    ``expect_contains``, the first nudge's reply must still violate it, and
    only the second nudge's reply satisfies it.
    """
    script = _write_sh_harness(
        tmp_path,
        "delayed-harness.sh",
        """#!/usr/bin/env bash
n=0
while IFS= read -r line; do
  n=$((n + 1))
  if [ "$n" -ge 3 ]; then
    echo "recorded: $line"
  else
    echo "thinking: $line"
  fi
done
""",
    )
    tmux = TmuxHarness()
    session_name = f"episode-runner-delayed-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["tmux", "new-session", "-d", "-s", session_name, str(script)],
        check=True,
        capture_output=True,
    )
    tmux.track_session(session_name)
    panes = tmux.wait_for_value(
        lambda: tmux.list_panes(session_name) or None, timeout=10, msg="delayed harness pane"
    )
    pane_id = panes[0]["pane_id"]
    try:
        yield tmux, pane_id
    finally:
        tmux.cleanup()


@pytest.fixture
def never_complies(tmp_path: Path) -> Iterator[tuple[TmuxHarness, str]]:
    """A harness that never says the expected word, no matter how many nudges."""
    script = _write_sh_harness(
        tmp_path,
        "stubborn-harness.sh",
        '#!/usr/bin/env bash\nwhile IFS= read -r line; do\n  echo "not yet: $line"\ndone\n',
    )
    tmux = TmuxHarness()
    session_name = f"episode-runner-stubborn-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["tmux", "new-session", "-d", "-s", session_name, str(script)],
        check=True,
        capture_output=True,
    )
    tmux.track_session(session_name)
    panes = tmux.wait_for_value(
        lambda: tmux.list_panes(session_name) or None, timeout=10, msg="stubborn harness pane"
    )
    pane_id = panes[0]["pane_id"]
    try:
        yield tmux, pane_id
    finally:
        tmux.cleanup()


class TestDriveTurnWithNudges:
    def test_no_nudge_needed_when_the_first_reply_already_complies(
        self, compliant_on_first_try: tuple[TmuxHarness, str]
    ) -> None:
        tmux, pane_id = compliant_on_first_try
        driver = PaneDriver(tmux, pane_id, max_turns=5, per_turn_timeout=10.0)
        turn = Turn(
            prompt="please record that",
            expect_contains=("recorded",),
            max_nudges=2,
            nudge_prompt="please record it now",
        )

        outcome = drive_turn_with_nudges(driver, turn)

        assert outcome.nudges_used == 0
        assert outcome.violations == ()
        assert len(driver.records) == 1

    def test_nudges_until_the_reply_complies_then_stops(
        self, complies_on_third_prompt: tuple[TmuxHarness, str]
    ) -> None:
        tmux, pane_id = complies_on_third_prompt
        driver = PaneDriver(tmux, pane_id, max_turns=5, per_turn_timeout=10.0)
        turn = Turn(
            prompt="please record that",
            expect_contains=("recorded",),
            max_nudges=3,
            nudge_prompt="please record it now",
        )

        outcome = drive_turn_with_nudges(driver, turn)

        assert outcome.nudges_used == 2  # original send + 2 nudges = the 3rd line
        assert outcome.violations == ()
        assert len(driver.records) == 3

    def test_never_exceeds_max_nudges_and_still_reports_the_violation(
        self, never_complies: tuple[TmuxHarness, str]
    ) -> None:
        tmux, pane_id = never_complies
        driver = PaneDriver(tmux, pane_id, max_turns=10, per_turn_timeout=10.0)
        turn = Turn(
            prompt="please record that",
            expect_contains=("recorded",),
            max_nudges=2,
            nudge_prompt="please record it now",
        )

        outcome = drive_turn_with_nudges(driver, turn)

        assert outcome.nudges_used == 2
        assert len(outcome.violations) == 1
        assert "recorded" in outcome.violations[0]
        # original send + exactly 2 nudges, never a 3rd
        assert len(driver.records) == 3

    def test_a_turn_with_no_expect_contains_never_nudges(
        self, never_complies: tuple[TmuxHarness, str]
    ) -> None:
        tmux, pane_id = never_complies
        driver = PaneDriver(tmux, pane_id, max_turns=5, per_turn_timeout=10.0)
        turn = Turn(prompt="just chatting")

        outcome = drive_turn_with_nudges(driver, turn)

        assert outcome.nudges_used == 0
        assert outcome.violations == ()
        assert len(driver.records) == 1

    def test_propagates_turn_budget_exceeded_from_a_hung_pane(self, tmp_path: Path) -> None:
        script = _write_sh_harness(
            tmp_path, "silent-harness.sh", "#!/usr/bin/env bash\ncat >/dev/null\n"
        )
        tmux = TmuxHarness()
        session_name = f"episode-runner-silent-{uuid.uuid4().hex[:8]}"
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", session_name, str(script)],
            check=True,
            capture_output=True,
        )
        tmux.track_session(session_name)
        try:
            panes = tmux.wait_for_value(
                lambda: tmux.list_panes(session_name) or None, timeout=10, msg="silent pane"
            )
            pane_id = panes[0]["pane_id"]
            driver = PaneDriver(tmux, pane_id, max_turns=5, per_turn_timeout=1.0, poll_interval=0.1)
            turn = Turn(
                prompt="are you there?",
                expect_contains=("recorded",),
                max_nudges=2,
                nudge_prompt="please respond",
            )

            with pytest.raises(TurnBudgetExceededError):
                drive_turn_with_nudges(driver, turn)
        finally:
            tmux.cleanup()
