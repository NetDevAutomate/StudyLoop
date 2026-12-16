"""The sender's content projection must not plan a cross product of its id sets.

``context_native_message_sources`` has the composite primary key
``(message_id, evidence_id)``. When both columns are constrained with
``IN (SELECT id FROM replica_...)``, SQLite drives one index search with BOTH
IN-operators and probes every (message, evidence) pair: on the first real push
(192,768 messages x 128,430 evidence rows, 2026-11-10) that statement ran for
over 30 minutes. The projection now uses a correlated EXISTS for the second
column, which keeps a single IN-driven search plus one primary-key probe per
row. This test pins the plan on the real schema with id sets large enough that
the cross-product plan cannot finish inside its budget.
"""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from agent_session_tools.migrations import migrate
from agent_session_tools.replication.snapshot import NATIVE_LINK_PREDICATE, Projection

SCHEMA = (
    Path(__file__).resolve().parents[1] / "src" / "agent_session_tools" / "schema.sql"
)
#: 20,000 x 20,000 = 4e8 candidate pairs for a cross-product plan; a handful of
#: rows for the correct one. The gap is four orders of magnitude, so the budget
#: below is generous without being flaky.
IDS = 20_000
BUDGET_SECONDS = 10


@pytest.fixture
def selected_db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(tmp_path / "sessions.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    migrate(conn)
    # Only the link table matters here; its parents are not needed for the plan.
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        "CREATE TEMP TABLE replica_messages(id TEXT PRIMARY KEY) WITHOUT ROWID"
    )
    conn.execute(
        "CREATE TEMP TABLE replica_evidence(id TEXT PRIMARY KEY) WITHOUT ROWID"
    )
    conn.executemany(
        "INSERT INTO replica_messages VALUES (?)", ((f"m{i}",) for i in range(IDS))
    )
    conn.executemany(
        "INSERT INTO replica_evidence VALUES (?)", ((f"e{i}",) for i in range(IDS))
    )
    conn.executemany(
        "INSERT INTO context_native_message_sources VALUES (?,?,?)",
        ((f"m{i}", f"e{i}", "0" * 64) for i in range(0, IDS, 100)),
    )
    # One link whose evidence was NOT selected: it must be excluded, not
    # merely tolerated, so the EXISTS clause is doing real work.
    conn.execute(
        "INSERT INTO context_native_message_sources VALUES (?,?,?)",
        ("m1", "unselected-evidence", "1" * 64),
    )
    conn.commit()
    yield conn
    conn.close()


def _collect_native_links(conn: sqlite3.Connection) -> list[dict]:
    """The exact read ``snapshot.collect`` performs for the link table."""
    projection = Projection(conn)
    # Unstaged reads return a list; the staged branch is not exercised here.
    return list(
        projection.read("context_native_message_sources", NATIVE_LINK_PREDICATE)
    )


def test_native_link_projection_is_not_a_cross_product(selected_db) -> None:
    timer = threading.Timer(BUDGET_SECONDS, selected_db.interrupt)
    timer.start()
    started = time.monotonic()
    try:
        rows = _collect_native_links(selected_db)
    except sqlite3.OperationalError as exc:  # pragma: no cover - the failure mode
        pytest.fail(
            f"link projection interrupted after {BUDGET_SECONDS}s: {exc}; "
            "the planner is probing the message x evidence cross product again"
        )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert elapsed < BUDGET_SECONDS
    assert len(rows) == IDS // 100
    assert all(row["evidence_id"] != "unselected-evidence" for row in rows)


def test_native_link_plan_is_driven_by_one_in_operator(selected_db) -> None:
    """The plan, not the clock: one IN-driven search, never two IN-operators on one search."""
    plan = [
        row[3]
        for row in selected_db.execute(
            "EXPLAIN QUERY PLAN SELECT count(*) FROM context_native_message_sources r "
            f"WHERE {NATIVE_LINK_PREDICATE}"
        )
    ]
    in_operators = [line for line in plan if "FOR IN-OPERATOR" in line]
    assert len(in_operators) == 1, plan
