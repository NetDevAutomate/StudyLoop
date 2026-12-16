"""Unit tests for tests/acceptance/episode.py's shared teach-back episode data.

Outside tests/acceptance/ and unmarked, same rationale as
test_acceptance_turn_script.py and test_acceptance_isolation.py: this tests
the shared episode machinery (snapshot arithmetic, deltas, the plan-document
sink, the episode table's own structural integrity) with no model and no
harness -- the live behaviour this data drives is
tests/acceptance/test_teachback_episode_live.py's job, marked ``acceptance``.

Learning tier S1-SIM, issue #38.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))

from acceptance.episode import (  # noqa: E402
    EPISODES,
    FIXTURES_DIR,
    RECORDING_TABLES,
    Episode,
    RecordingSnapshot,
    ensure_active_plan,
    episode_by_name,
    plan_learning_record_count,
    snapshot,
    table_count,
    topics_file_line_count,
    validate_episode,
)


class TestRecordingSnapshotDelta:
    def test_delta_is_after_minus_before_for_every_field(self) -> None:
        before = RecordingSnapshot(
            teach_back_scores=1,
            parked_topics=2,
            context_observations=3,
            topics_file_lines=4,
            plan_learning_records=5,
        )
        after = RecordingSnapshot(
            teach_back_scores=1,
            parked_topics=2,
            context_observations=5,
            topics_file_lines=4,
            plan_learning_records=6,
        )
        assert before.delta(after) == {
            "teach_back_scores": 0,
            "parked_topics": 0,
            "context_observations": 2,
            "topics_file_lines": 0,
            "plan_learning_records": 1,
        }

    def test_delta_can_be_negative(self) -> None:
        before = RecordingSnapshot(0, 0, 0, 0, 5)
        after = RecordingSnapshot(0, 0, 0, 0, 2)
        assert before.delta(after)["plan_learning_records"] == -3


class TestTableCount:
    def test_missing_table_counts_as_zero(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        conn = sqlite3.connect(db)
        conn.close()
        assert table_count(db, "teach_back_scores") == 0

    def test_counts_existing_rows(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE parked_topics (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO parked_topics DEFAULT VALUES")
        conn.execute("INSERT INTO parked_topics DEFAULT VALUES")
        conn.commit()
        conn.close()
        assert table_count(db, "parked_topics") == 2


class TestTopicsFileLineCount:
    def test_missing_file_counts_as_zero(self, tmp_path: Path) -> None:
        assert topics_file_line_count(tmp_path / "session-topics.md") == 0

    def test_counts_non_blank_lines_only(self, tmp_path: Path) -> None:
        topics_file = tmp_path / "session-topics.md"
        topics_file.write_text("- window frame\n\n- closures\n", encoding="utf-8")
        assert topics_file_line_count(topics_file) == 2


class TestPlanLearningRecordCount:
    def test_nonexistent_plan_counts_as_zero(self, tmp_path: Path) -> None:
        plans_dir = tmp_path / "study-plans"
        assert plan_learning_record_count(plans_dir, "no-such-plan") == 0

    def test_counts_records_after_ensure_active_plan_and_a_real_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plans_dir = tmp_path / "study-plans"
        ensure_active_plan(plans_dir, "episode-plan")
        assert plan_learning_record_count(plans_dir, "episode-plan") == 0

        from studyloop.planning import store as plan_store

        monkeypatch.setenv(plan_store.PLANS_DIR_ENV, str(plans_dir))
        plan_store.record_learning("episode-plan", "Closures clicked", body="free vars")

        assert plan_learning_record_count(plans_dir, "episode-plan") == 1

    def test_restores_whatever_plans_dir_env_was_set_before_the_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from studyloop.planning import store as plan_store

        monkeypatch.setenv(plan_store.PLANS_DIR_ENV, "/some/caller/own/dir")
        plan_learning_record_count(tmp_path / "study-plans", "no-such-plan")
        import os

        assert os.environ[plan_store.PLANS_DIR_ENV] == "/some/caller/own/dir"

    def test_leaves_plans_dir_env_unset_when_it_started_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from studyloop.planning import store as plan_store

        monkeypatch.delenv(plan_store.PLANS_DIR_ENV, raising=False)
        plan_learning_record_count(tmp_path / "study-plans", "no-such-plan")
        import os

        assert plan_store.PLANS_DIR_ENV not in os.environ


class TestEnsureActivePlan:
    def test_creates_a_plan_that_is_active_with_the_given_id(self, tmp_path: Path) -> None:
        plans_dir = tmp_path / "study-plans"
        ensure_active_plan(plans_dir, "wind-down-episode")

        import os

        from studyloop.planning import store as plan_store

        previous = os.environ.get(plan_store.PLANS_DIR_ENV)
        os.environ[plan_store.PLANS_DIR_ENV] = str(plans_dir)
        try:
            plan = plan_store.load_plan("wind-down-episode")
        finally:
            if previous is None:
                os.environ.pop(plan_store.PLANS_DIR_ENV, None)
            else:
                os.environ[plan_store.PLANS_DIR_ENV] = previous

        assert plan.status == "active"
        assert plan.plan_id == "wind-down-episode"

    def test_is_idempotent_across_repeated_calls(self, tmp_path: Path) -> None:
        plans_dir = tmp_path / "study-plans"
        ensure_active_plan(plans_dir, "wind-down-episode")
        ensure_active_plan(plans_dir, "wind-down-episode")  # must not raise PlanExistsError


class TestValidateEpisode:
    def test_matching_deltas_produce_no_violations(self) -> None:
        episode = Episode(
            name="probe", fixture="happy_path.json", expected_deltas={"teach_back_scores": 1}
        )
        before = RecordingSnapshot(0, 0, 0, 0, 0)
        after = RecordingSnapshot(1, 0, 0, 0, 0)
        assert validate_episode(episode, before, after) == ()

    def test_an_unexpected_extra_delta_is_a_violation(self) -> None:
        episode = Episode(name="probe", fixture="happy_path.json", expected_deltas={})
        before = RecordingSnapshot(0, 0, 0, 0, 0)
        after = RecordingSnapshot(0, 1, 0, 0, 0)
        violations = validate_episode(episode, before, after)
        assert len(violations) == 1
        assert "parked_topics" in violations[0]

    def test_a_missing_expected_delta_is_a_violation(self) -> None:
        episode = Episode(
            name="probe", fixture="happy_path.json", expected_deltas={"teach_back_scores": 1}
        )
        before = RecordingSnapshot(0, 0, 0, 0, 0)
        after = RecordingSnapshot(0, 0, 0, 0, 0)  # writer never actually fired
        violations = validate_episode(episode, before, after)
        assert len(violations) == 1
        assert "teach_back_scores" in violations[0]

    def test_never_raises_for_any_mismatch(self) -> None:
        episode = Episode(name="probe", fixture="happy_path.json", expected_deltas={"x": 99})
        before = RecordingSnapshot(0, 0, 0, 0, 0)
        after = RecordingSnapshot(5, 5, 5, 5, 5)
        violations = validate_episode(episode, before, after)
        assert len(violations) == 5  # every field mismatches, none of them raised


class TestSnapshotHelper:
    def test_builds_a_snapshot_from_a_fresh_scratch_layout(self, tmp_path: Path) -> None:
        db = tmp_path / "sessions.db"
        conn = sqlite3.connect(db)
        conn.close()
        result = snapshot(db, tmp_path / "session-topics.md", tmp_path / "study-plans", "none")
        assert result == RecordingSnapshot(0, 0, 0, 0, 0)


class TestEpisodesTable:
    def test_every_fixture_file_exists_and_loads(self) -> None:
        for episode in EPISODES:
            script = episode.load_script()
            assert script.turns, f"{episode.name}: fixture has no turns"

    def test_names_are_unique(self) -> None:
        names = [episode.name for episode in EPISODES]
        assert len(names) == len(set(names))

    def test_fixtures_directory_has_no_file_unlisted_by_the_table(self) -> None:
        on_disk = {path.name for path in FIXTURES_DIR.glob("*.json")}
        listed = {episode.fixture for episode in EPISODES}
        assert on_disk == listed

    def test_only_plan_wind_down_needs_an_active_plan(self) -> None:
        needing_plan = [e.name for e in EPISODES if e.needs_active_plan]
        assert needing_plan == ["plan_wind_down_trigger"]

    def test_an_episode_needing_a_plan_names_one(self) -> None:
        for episode in EPISODES:
            if episode.needs_active_plan:
                assert episode.plan_id

    def test_expected_deltas_only_name_real_recording_snapshot_fields(self) -> None:
        valid_fields = set(RecordingSnapshot.__dataclass_fields__)
        for episode in EPISODES:
            unknown = set(episode.expected_deltas) - valid_fields
            assert not unknown, f"{episode.name}: unknown delta field(s) {unknown}"

    def test_recording_tables_matches_the_sessions_db_sinks_this_module_checks(self) -> None:
        assert RECORDING_TABLES == ("teach_back_scores", "parked_topics", "context_observations")


class TestEpisodeByName:
    def test_finds_a_known_episode(self) -> None:
        assert episode_by_name("happy_path").fixture == "happy_path.json"

    def test_raises_key_error_for_an_unknown_name(self) -> None:
        with pytest.raises(KeyError):
            episode_by_name("no-such-episode")
