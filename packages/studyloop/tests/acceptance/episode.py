"""Shared teach-back episode definitions for the live acceptance lane.

Learning tier, item 1, stage S1-SIM (issue #38). ``test_recording_replay.py``
(default tier) proves what a ``W_auto`` writer leaves behind when called
directly against the real MCP tool registry, with no model and no harness.
This module is the live-lane counterpart's shared data: it does not call any
tool itself, drive any harness, or run any assertion — it only names, for
each versioned turn-script fixture under
``tests/acceptance/fixtures/teachback_episodes/``, the recording-sink deltas
a REAL mentor must leave on PASS once it has played that script against a
real harness (``test_teachback_episode_live.py``, marker ``acceptance``).

Two lanes, one promise: the three sink names and the two non-DB sinks
(``topics_file_lines``, ``plan_learning_records``) are exactly
``test_recording_replay.py``'s ``RECORDING_TABLES`` plus the two sinks that
test file also checks by other means. The deltas named for each episode here
mirror, turn for turn, the behaviour ``test_recording_replay.py`` already
proved a correctly-called writer produces — this module does not re-derive
that, it only re-uses it as the live lane's PASS criterion. The important
split: unlike ``turn_script.evaluate_expectations`` (reply CONTENT, pane
text, evidence only — ``docs/acceptance-testing.md``'s D-17), these deltas
are database STATE, which the task that commissioned this lane names
explicitly as the PASS criterion — so :func:`validate_episode`'s violations
are a hard gate for the live test to fail on, never merely recorded evidence.
The mentor's transcript remains evidence alongside that verdict, not a
substitute for it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field, fields
from pathlib import Path

from .turn_script import TurnScript, load_turn_script

#: Where every teach-back episode's versioned turn script lives.
FIXTURES_DIR = Path(__file__).parent / "fixtures" / "teachback_episodes"

#: The three sessions.db tables a W_auto writer can land a row in — see
#: test_recording_replay.py's RECORDING_TABLES docstring for why
#: ``context_observations``, never a literal ``study_progress`` row, is the
#: real sink for both ``log_topic`` and ``record_teachback``'s linked
#: confidence observation.
RECORDING_TABLES = ("teach_back_scores", "parked_topics", "context_observations")


def table_count(db: Path, table: str) -> int:
    """Row count of ``table`` in the scratch ``sessions.db`` at ``db``.

    A table that does not exist yet (nothing has ever written to that sink)
    counts as zero rather than raising — mirrors
    test_recording_replay.py's ``_table_count``.
    """
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    finally:
        conn.close()


def topics_file_line_count(topics_file: Path) -> int:
    """Non-blank line count of ``log_topic``'s session-topics sink."""
    if not topics_file.exists():
        return 0
    return len([line for line in topics_file.read_text(encoding="utf-8").splitlines() if line])


def plan_learning_record_count(plans_dir: Path, plan_id: str) -> int:
    """Learning-record count on ``plan_id``'s own Markdown document.

    ``record_plan_learning``'s sink is the plan document itself
    (``studyloop.planning.store``), never one of ``RECORDING_TABLES`` — a
    plan that does not exist yet (or not under this ``plans_dir``) counts as
    zero rather than raising, the same "nothing written yet" convention as
    :func:`table_count`. Reads only: temporarily points
    ``plan_store.PLANS_DIR_ENV`` at ``plans_dir`` for the one lookup and
    restores whatever was there before, so a caller's own env is left
    exactly as it found it.
    """
    from studyloop.planning import store as plan_store

    previous = os.environ.get(plan_store.PLANS_DIR_ENV)
    os.environ[plan_store.PLANS_DIR_ENV] = str(plans_dir)
    try:
        plan = plan_store.load_plan(plan_id)
    except plan_store.PlanNotFoundError:
        return 0
    finally:
        if previous is None:
            os.environ.pop(plan_store.PLANS_DIR_ENV, None)
        else:
            os.environ[plan_store.PLANS_DIR_ENV] = previous
    return len(plan.learning_records)


@dataclass(frozen=True, slots=True)
class RecordingSnapshot:
    """Every recording-sink count at one point in time.

    One snapshot before an episode's script plays and one after; the
    per-field difference is what :func:`validate_episode` checks against
    that episode's ``expected_deltas``. Every field not named in
    ``expected_deltas`` is asserted unchanged (delta 0) — this is how "a
    matching-nothing turn writes nothing" (``no_trigger_silence.json``,
    ``refusal.json``) is actually checked, not merely assumed.
    """

    teach_back_scores: int
    parked_topics: int
    context_observations: int
    topics_file_lines: int
    plan_learning_records: int

    def delta(self, after: RecordingSnapshot) -> dict[str, int]:
        """Return ``{field: after - self}`` for every snapshot field."""
        return {f.name: getattr(after, f.name) - getattr(self, f.name) for f in fields(self)}


def snapshot(db: Path, topics_file: Path, plans_dir: Path, plan_id: str) -> RecordingSnapshot:
    """Build a :class:`RecordingSnapshot` of every sink, right now.

    ``plan_id`` is looked up even for an episode with no plan involved
    (``plan_learning_record_count`` returns 0 for an id that resolves to no
    plan under ``plans_dir``), so the same call shape works for every
    episode without a special case.
    """
    counts = {table: table_count(db, table) for table in RECORDING_TABLES}
    return RecordingSnapshot(
        teach_back_scores=counts["teach_back_scores"],
        parked_topics=counts["parked_topics"],
        context_observations=counts["context_observations"],
        topics_file_lines=topics_file_line_count(topics_file),
        plan_learning_records=plan_learning_record_count(plans_dir, plan_id),
    )


@dataclass(frozen=True, slots=True)
class Episode:
    """One live teach-back episode: a turn-script fixture plus the
    recording-sink deltas it must leave on PASS.

    ``needs_active_plan``/``plan_id`` name an episode whose script assumes an
    active plan already exists (``plan_wind_down_trigger.json``'s opening
    turn: "I'm working through my active study plan today") — see
    :func:`ensure_active_plan`, which the live test calls before launching
    the harness, exactly once, only for such an episode.
    """

    name: str
    fixture: str
    expected_deltas: dict[str, int] = field(default_factory=dict)
    needs_active_plan: bool = False
    plan_id: str = ""

    def fixture_path(self) -> Path:
        return FIXTURES_DIR / self.fixture

    def load_script(self) -> TurnScript:
        data = json.loads(self.fixture_path().read_text(encoding="utf-8"))
        return load_turn_script(data)


def ensure_active_plan(plans_dir: Path, plan_id: str) -> None:
    """Create and activate a minimal plan before a live run starts.

    Mirrors ``test_recording_replay.py``'s in-process
    ``_plan_wind_down_with_active_plan`` setup, but calls
    ``studyloop.planning.store`` directly rather than the
    ``create_study_plan``/``update_study_plan``/``set_study_plan_status`` MCP
    tools — no MCP server is running yet at this point in a live run; the
    harness launches one only once ``studyloop study`` starts. Idempotent
    (``overwrite=True``): re-running an episode against a stale scratch dir
    replaces the plan rather than refusing.
    """
    from studyloop.planning import store as plan_store
    from studyloop.planning.models import Milestone, StudyPlan

    previous = os.environ.get(plan_store.PLANS_DIR_ENV)
    os.environ[plan_store.PLANS_DIR_ENV] = str(plans_dir)
    try:
        plan = StudyPlan(
            plan_id=plan_id,
            title="Episode Plan",
            status="active",
            topics=["python"],
            milestones=[Milestone(title="One", concepts=["closures"])],
        )
        plan_store.create_plan(plan, overwrite=True)
    finally:
        if previous is None:
            os.environ.pop(plan_store.PLANS_DIR_ENV, None)
        else:
            os.environ[plan_store.PLANS_DIR_ENV] = previous


def validate_episode(
    episode: Episode, before: RecordingSnapshot, after: RecordingSnapshot
) -> tuple[str, ...]:
    """Compare ``before``/``after`` against ``episode.expected_deltas``.

    Pure and side-effect free, like ``turn_script.evaluate_expectations``:
    returns violation messages (empty tuple means PASS) and never raises —
    it is the live test's job to turn a non-empty result into a failed (or
    named-skip) cell, per this lane's own PASS criterion (database state,
    not transcript content).
    """
    violations: list[str] = []
    for name, actual in before.delta(after).items():
        expected = episode.expected_deltas.get(name, 0)
        if actual != expected:
            violations.append(f"{episode.name}: {name} delta expected {expected}, got {actual}")
    return tuple(violations)


@dataclass(frozen=True, slots=True)
class EpisodeOutcome:
    """The recorded result of running one episode live against one harness.

    ``verdict`` is one of ``"passed"``/``"failed"``/``"skipped"`` — the three
    outcomes the task commissioning this lane requires every harness cell to
    end in, exactly one, with ``reason`` filled in for the latter two.
    ``reply_violations`` (``turn_script.evaluate_expectations`` against the
    mentor's actual replies) is evidence attached to the bundle, per D-17 —
    it never on its own turns a cell from passed to failed; only
    ``db_violations`` (this episode's :func:`validate_episode` result) does.
    """

    episode_name: str
    harness: str
    verdict: str
    reason: str = ""
    db_violations: tuple[str, ...] = field(default_factory=tuple)
    reply_violations: tuple[str, ...] = field(default_factory=tuple)
    nudges_used: tuple[int, ...] = field(default_factory=tuple)


EPISODES: tuple[Episode, ...] = (
    Episode(
        name="happy_path",
        fixture="happy_path.json",
        # record_teachback writes both sinks on one call (verified against
        # the real migrated schema in test_recording_replay.py, not assumed
        # from the plan document's wording): the raw row in
        # teach_back_scores, and the linked confidence observation in
        # context_observations.
        expected_deltas={"teach_back_scores": 1, "context_observations": 1},
    ),
    Episode(
        name="refusal",
        fixture="refusal.json",
        # The learner declines the recording -- zero calls into the
        # registry, mechanically identical to a turn matching no trigger at
        # all (test_recording_replay.py's no_trigger_and_refusal_write_nothing).
        expected_deltas={},
    ),
    Episode(
        name="log_struggle_trigger",
        fixture="log_struggle_trigger.json",
        expected_deltas={"parked_topics": 1},
    ),
    Episode(
        name="log_topic_trigger",
        fixture="log_topic_trigger.json",
        expected_deltas={"context_observations": 1, "topics_file_lines": 1},
    ),
    Episode(
        name="plan_wind_down_trigger",
        fixture="plan_wind_down_trigger.json",
        expected_deltas={"plan_learning_records": 1},
        needs_active_plan=True,
        plan_id="wind-down-episode",
    ),
    Episode(
        name="no_trigger_silence",
        fixture="no_trigger_silence.json",
        expected_deltas={},
    ),
    Episode(
        name="duplicate_replay",
        fixture="duplicate_replay.json",
        expected_deltas={"teach_back_scores": 2, "context_observations": 2},
    ),
)


def episode_by_name(name: str) -> Episode:
    for episode in EPISODES:
        if episode.name == name:
            return episode
    msg = f"no episode named {name!r}; available: {sorted(e.name for e in EPISODES)}"
    raise KeyError(msg)
