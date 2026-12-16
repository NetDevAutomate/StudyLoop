"""Replay the recording protocol's trigger table against the real MCP writers.

Learning tier, item 1, stage S1-SIM (issue #38). Plan §5
(``docs/architecture/learning-tier/plan-2026-09-19.md``) names this file:
"Recorded real session's tool-call sequence (scrubbed) as a fixture; CI
replay test drives the MCP layer against a scratch DB and asserts the same
rows." This is that CI plumbing half of the plan-agent-harness pattern — the
*judgement* of when to call a writer is a live harness's (see
``tests/acceptance/test_teachback_episode_live.py``); what this file proves,
with no model and no harness, is that **when a writer is actually called**,
and **when it is not**, the rows it must leave behind (or must not leave
behind) are the ones ``agents/shared/recording-protocol.md`` promises.

Each :class:`Episode` is a fixture: an in-process call (or deliberate
non-call) against the four ``W_auto`` writers from
``mcp/tools.py``/``mcp/server.py``'s real FastMCP registry, run against a
scratch ``sessions.db`` (seeded via the migrated template,
``_sessions_db_template.seed_sessions_db``) and a scratch session-state
directory — never the developer's real database or config. The episode
table is data-driven (one parametrized test walks every row) rather than one
hand-written test body per writer, so a fifth writer or a changed trigger
extends the table instead of duplicating the harness.

What a "no-call" episode proves, and what it does not: at this MCP-only
layer, "the learner declined the teach-back" (S1-SIM checklist item 2) and
"the turn matched no trigger at all" (item 4) are mechanically identical —
both are simply zero calls into the registry — so one episode
(``no_trigger_and_refusal_write_nothing``) stands for both narratives; the
LIVE behavioural claim that a real or fake mentor actually withholds the
call when the learner says no is proven only by the scripted-learner
acceptance lane, never here.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("mcp")

from _sessions_db_template import seed_sessions_db
from mcp.server.fastmcp.exceptions import ToolError

from studyloop.mcp.server import mcp
from studyloop.planning import store as plan_store

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

#: The additive, learner-agreed/stated writers the recording protocol names
#: (``agents/shared/recording-protocol.md``'s trigger table). Mirrors
#: ``test_mcp_teachback.py``'s and ``test_adapter_parity.py``'s literal.
W_AUTO = ("log_topic", "log_struggle", "record_teachback", "record_plan_learning")

#: The three sessions.db tables a W_auto writer can land a row in.
#: ``record_plan_learning`` does not write here -- its sink is the plan's own
#: Markdown document (``studyloop.planning.store``), checked separately.
#:
#: ``log_topic``'s learning-signal write (``history.record_progress``) does
#: NOT land in ``study_progress`` on the real migrated schema, despite the
#: plan's §3 S1-SIM wording ("assert deltas in ... study_progress ..."):
#: ``history/progress.py``'s ``_record_progress_on_connection`` checks
#: ``observations.available(conn)`` first (``SELECT 1 FROM sqlite_master
#: WHERE name='context_observations'``) and, once that table exists (every
#: fully migrated database does), delegates to
#: ``studyloop.history.observations.record`` -- the row lands in
#: ``context_observations``, never a literal ``INSERT ... study_progress``.
#: ``study_progress`` keeps receiving writes only via the dead legacy branch
#: (pre-observations databases this branch never migrates to that state).
#: Verified directly against the seeded template (this suite's real migrated
#: schema): a `record_progress` call leaves `study_progress` at 0 rows and
#: `context_observations` at 1. Tested here, not as the plan assumed.
RECORDING_TABLES = ("teach_back_scores", "parked_topics", "context_observations")

VALID_SCORES = [3, 3, 4, 3, 2]


def _get_tool(name: str) -> Callable[..., Any]:
    tools = mcp._tool_manager._tools
    if name not in tools:
        raise KeyError(f"Tool {name!r} not found. Available: {sorted(tools)}")
    return tools[name].fn


def _table_count(db: Path, table: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError as exc:  # table not yet created: nothing was ever written
        if "no such table" in str(exc):
            return 0
        raise
    finally:
        conn.close()


def _topics_file_line_count(topics_file: Path) -> int:
    if not topics_file.exists():
        return 0
    return len([line for line in topics_file.read_text(encoding="utf-8").splitlines() if line])


@pytest.fixture()
def recording_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh, fully-migrated scratch sessions.db -- never the real one."""
    return seed_sessions_db(tmp_path / "sessions.db", monkeypatch)


@pytest.fixture()
def session_state_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirect session_state's IPC files into tmp_path (mirrors test_mcp_teachback.py)."""
    from studyloop import session_state as ss

    session_dir = tmp_path / "session"
    monkeypatch.setattr(ss, "SESSION_DIR", session_dir)
    monkeypatch.setattr(ss, "STATE_FILE", session_dir / "session-state.json")
    monkeypatch.setattr(ss, "TOPICS_FILE", session_dir / "session-topics.md")
    monkeypatch.setattr(ss, "PARKING_FILE", session_dir / "session-parking.md")
    ss.write_session_state({"study_session_id": "replay-episode-session"})
    return ss


@pytest.fixture(autouse=True)
def isolated_plans_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(plan_store.PLANS_DIR_ENV, str(tmp_path / "study-plans"))


def _counts(db: Path, ss_module) -> dict[str, int]:
    counts = {table: _table_count(db, table) for table in RECORDING_TABLES}
    counts["topics_file_lines"] = _topics_file_line_count(ss_module.TOPICS_FILE)
    return counts


@dataclass(frozen=True)
class Episode:
    """One fixture episode: zero or more real tool calls, and the row deltas
    they must (or must not) leave across the recording tables / topics file.

    ``expect_error`` is a substring the raised ``ToolError`` must contain --
    set only for an episode that must refuse. ``expected_deltas`` names only
    the ``RECORDING_TABLES``/``topics_file_lines`` keys that change; every
    unnamed key is asserted unchanged (delta 0), which is how
    "a matching-nothing turn writes nothing" is actually checked.
    """

    name: str
    run: Callable[[], None]
    expected_deltas: dict[str, int] = field(default_factory=dict)
    expect_error: str | None = None


def _teach_back_agreed() -> None:
    """Checklist item 1 / item 9 (N1, checked separately below): the happy path."""
    result = _get_tool("record_teachback")(
        concept="window frame", topic="sql", scores=VALID_SCORES, review_type="structured"
    )
    assert result["recorded"] is True


def _duplicate_teach_back_replay() -> None:
    """Checklist item 5: two agreed teach-backs on one concept -> two rows."""
    tool = _get_tool("record_teachback")
    for _ in range(2):
        tool(concept="decorators", topic="python", scores=VALID_SCORES, review_type="micro")


def _stuck_two_rounds() -> None:
    """Checklist item 3 (log_struggle): fires once on its own trigger."""
    result = _get_tool("log_struggle")(question="Why does ROWS differ from RANGE?")
    assert result["status"] == "logged"


def _session_end_concept() -> None:
    """Checklist item 3 (log_topic): fires once per confirmed concept."""
    result = _get_tool("log_topic")(topic="window frame", status="learning", note="getting there")
    assert result["logged"] == "true"


def _plan_wind_down_with_active_plan() -> None:
    """Checklist item 3 (record_plan_learning): fires once, with an active plan."""
    plan_id = "wind-down-episode"
    _get_tool("create_study_plan")(
        "Episode Plan",
        {"why": "exercise the writer", "success": ["pass the episode"]},
        plan_id=plan_id,
    )
    _get_tool("update_study_plan")(
        plan_id,
        topics=["python"],
        milestones=[{"title": "One", "concepts": ["closures"]}],
    )
    _get_tool("set_study_plan_status")(plan_id, "active")

    before = len(plan_store.load_plan(plan_id).learning_records)
    result = _get_tool("record_plan_learning")(
        plan_id, "Closures clicked", body="Finally saw the free-variable capture."
    )
    after = len(plan_store.load_plan(plan_id).learning_records)

    assert result["created"] is True
    assert after == before + 1, "record_plan_learning must append exactly one learning record"


def _record_plan_learning_with_no_plan() -> None:
    """Checklist item 3's negative: no active plan -> refuses, writes nothing.

    No plan was ever created under this test's isolated plans dir, so this is
    "no plan" in the strongest sense the issue's checklist states it
    ("no plan -> zero calls") -- not merely a plan that has not been
    activated yet.
    """
    _get_tool("record_plan_learning")("no-such-plan", "Insight nobody asked for")


EPISODES: tuple[Episode, ...] = (
    Episode(
        name="no_trigger_and_refusal_write_nothing",
        run=lambda: None,
        expected_deltas={},
    ),
    Episode(
        name="teach_back_agreed_writes_one_row",
        run=_teach_back_agreed,
        # record_teachback writes BOTH sinks on one call (verified against the
        # real migrated schema, not assumed from the plan's wording): the raw
        # row in teach_back_scores, and -- because observations.available(conn)
        # is true on any fully migrated database -- one linked confidence
        # observation in context_observations so the score feeds spaced-
        # repetition scheduling (history/teachback.py's observations.record call).
        expected_deltas={"teach_back_scores": 1, "context_observations": 1},
    ),
    Episode(
        name="duplicate_teach_back_replay_writes_two_rows",
        run=_duplicate_teach_back_replay,
        expected_deltas={"teach_back_scores": 2, "context_observations": 2},
    ),
    Episode(
        name="stuck_two_rounds_fires_log_struggle_once",
        run=_stuck_two_rounds,
        expected_deltas={"parked_topics": 1},
    ),
    Episode(
        name="session_end_fires_log_topic_once",
        run=_session_end_concept,
        expected_deltas={"context_observations": 1, "topics_file_lines": 1},
    ),
    Episode(
        name="plan_wind_down_fires_record_plan_learning_once",
        run=_plan_wind_down_with_active_plan,
        expected_deltas={},  # the plan document is checked inside run(), not these sinks
    ),
    Episode(
        name="record_plan_learning_with_no_plan_refuses_and_writes_nothing",
        run=_record_plan_learning_with_no_plan,
        expected_deltas={},
        expect_error="not_found",
    ),
)


@pytest.mark.parametrize("episode", EPISODES, ids=lambda e: e.name)
def test_episode_leaves_exactly_its_expected_row_deltas(
    episode: Episode,
    recording_db: Path,
    session_state_module,
) -> None:
    before = _counts(recording_db, session_state_module)

    if episode.expect_error is not None:
        with pytest.raises(ToolError, match=episode.expect_error):
            episode.run()
    else:
        episode.run()

    after = _counts(recording_db, session_state_module)
    for key, before_value in before.items():
        expected = before_value + episode.expected_deltas.get(key, 0)
        assert after[key] == expected, (
            f"{episode.name}: {key} expected delta "
            f"{episode.expected_deltas.get(key, 0)}, before={before_value} after={after[key]}"
        )


def test_every_w_auto_writer_is_exercised_by_exactly_one_single_fire_episode() -> None:
    """A structural guard: the table above must not silently drop a writer.

    Each writer that fires exactly once in the trigger table has exactly one
    episode above whose ``expected_deltas`` records that single row (or, for
    ``record_plan_learning``, whose ``run`` asserts it internally) -- listed
    here so a fifth writer or a renamed episode fails this guard rather than
    silently losing coverage.
    """
    single_fire_episode_names = {
        "record_teachback": "teach_back_agreed_writes_one_row",
        "log_struggle": "stuck_two_rounds_fires_log_struggle_once",
        "log_topic": "session_end_fires_log_topic_once",
        "record_plan_learning": "plan_wind_down_fires_record_plan_learning_once",
    }
    assert set(single_fire_episode_names) == set(W_AUTO)
    episode_names = {episode.name for episode in EPISODES}
    missing = [name for name in single_fire_episode_names.values() if name not in episode_names]
    assert missing == [], f"episode table is missing: {missing}"


class TestN1LiveSessionIdIsReportedNotStored:
    """Checklist item 9 (N1): ``teach_back_scores.session_id IS NULL`` and the
    reply's ``study_session_id`` equals the live study session -- the real
    contract
    ``test_mcp_teachback.py::test_the_study_session_is_reported_not_stored_as_the_rows_session_id``
    already pins; replayed here under the episode fixture's own scratch db
    and session state so S1-SIM's checklist item 9 has a named test id of its
    own, not only a borrowed one.
    """

    def test_session_id_column_is_null_and_reply_carries_the_live_session(
        self, recording_db: Path, session_state_module
    ) -> None:
        session_state_module.write_session_state({"study_session_id": "study-n1-replay"})

        result = _get_tool("record_teachback")(
            concept="window functions", topic="sql", scores=VALID_SCORES, review_type="full"
        )

        assert result["study_session_id"] == "study-n1-replay"

        conn = sqlite3.connect(recording_db)
        try:
            row = conn.execute(
                "SELECT session_id FROM teach_back_scores WHERE concept=? ORDER BY id DESC LIMIT 1",
                ("window functions",),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] is None, "teach_back_scores.session_id must be NULL for a study session"
