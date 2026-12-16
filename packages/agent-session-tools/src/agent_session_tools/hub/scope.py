"""Which sessions the hub may carry.

Every hub command (push, pull, search, status, prune) acts only on sessions
whose scope is listed in ``database.hub_allowed_scopes`` (personal unless
configured), and on rows that reach such a session through a key.

Two views of the same rule:

* Local database: the allowed sessions are the ones the replica projection
  selects for each allowed scope (``replication.snapshot._select``), so the hub
  and a replica peer agree on what a scope contains. The dependent rows are
  then narrowed to those that reach an allowed session.
* Hub: a session is in scope when the hub holds it assigned to a project that
  THIS machine's policy places in an allowed scope, or holds it unassigned when
  ``unclassified`` is allowed. The scope label another spoke stored on the hub
  is never read.

When nothing can be in scope the reason is returned instead of an empty result,
so a command can say why it sent or read nothing.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agent_session_tools.config_loader import get_hub_allowed_scopes
from agent_session_tools.context.provenance import Scope
from agent_session_tools.context.scope import ScopeError, ScopePolicy

#: The id sets ``select_local`` leaves in TEMP tables named ``hub_allowed_<name>``.
SELECTIONS = (
    "sessions",
    "messages",
    "evidence",
    "assertions",
    "relations",
    "owners",
    "observations",
)


class HubScopeConfigError(ValueError):
    """``database.hub_allowed_scopes`` is not a list of distinct scope names."""


@dataclass(frozen=True)
class HubScope:
    """The scopes the hub may carry, resolved against the local scope policy."""

    allowed: tuple[Scope, ...]
    policy: ScopePolicy | None
    #: Local project ids whose scope is allowed.
    project_ids: tuple[str, ...]
    #: Sessions with no project assignment count (``unclassified`` is allowed).
    include_unassigned: bool
    #: Why nothing can be in scope; ``None`` when something can.
    reason: str | None = None


def resolve(config: dict[str, Any]) -> HubScope:
    """Read the allowed scopes and the local policy; no database is opened.

    Raises ``HubScopeConfigError`` for an invalid ``database.hub_allowed_scopes``.
    """
    try:
        allowed = tuple(Scope(name) for name in get_hub_allowed_scopes(config))
    except ValueError as exc:
        raise HubScopeConfigError(str(exc)) from exc
    names = ", ".join(scope.value for scope in allowed)
    try:
        policy = ScopePolicy.from_config(config)
    except ScopeError as exc:
        return HubScope(
            allowed, None, (), False, f"The scope policy is not usable: {exc}"
        )
    project_ids = tuple(p.id for p in policy.projects if p.scope in allowed)
    include_unassigned = Scope.UNCLASSIFIED in allowed
    reason = None
    if not project_ids and not include_unassigned:
        reason = (
            f"No project in memory.projects has a scope the hub may carry "
            f"(database.hub_allowed_scopes: {names}), so nothing is sent to or "
            "read from the hub. Give a project that scope and run "
            "session-context policy apply, or change database.hub_allowed_scopes."
        )
    return HubScope(allowed, policy, project_ids, include_unassigned, reason)


def _drop_replica_selection(conn: sqlite3.Connection) -> None:
    for name in SELECTIONS:
        conn.execute(f"DROP TABLE IF EXISTS temp.replica_{name}")


def select_local(conn: sqlite3.Connection, hub_scope: HubScope) -> HubScope:
    """Fill ``hub_allowed_<name>`` TEMP tables with the ids the hub may carry.

    Returns the scope unchanged, or with ``reason`` set when the selection is
    refused (the policy is not applied, the schema is older than this release,
    a selected review is inconsistent). A read transaction is left open so the
    caller reads bodies from the snapshot the ids were selected in; the caller
    ends it.
    """
    from agent_session_tools.migrations import CURRENT_VERSION
    from agent_session_tools.replication.policy import ReplicaError
    from agent_session_tools.replication.snapshot import _select

    if hub_scope.reason or hub_scope.policy is None:
        return hub_scope
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != CURRENT_VERSION:
        return replace(
            hub_scope,
            reason=(
                f"The session database is at schema {version} and this release "
                f"uses schema {CURRENT_VERSION}; run session-export once to "
                "migrate it, then repeat the hub command."
            ),
        )
    for name in SELECTIONS:
        conn.execute(f"DROP TABLE IF EXISTS temp.hub_allowed_{name}")
        conn.execute(
            f"CREATE TEMP TABLE hub_allowed_{name}(id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
    try:
        for scope in hub_scope.allowed:
            _drop_replica_selection(conn)
            _select(conn, hub_scope.policy, scope)
            for name in SELECTIONS:
                conn.execute(
                    f"INSERT OR IGNORE INTO hub_allowed_{name} "
                    f"SELECT id FROM replica_{name}"
                )
    except (ScopeError, ReplicaError) as exc:
        conn.rollback()
        return replace(hub_scope, reason=f"Nothing is in scope for the hub: {exc}")
    finally:
        _drop_replica_selection(conn)
    close_over_sessions(conn)
    return hub_scope


def close_over_sessions(conn: sqlite3.Connection) -> None:
    """Keep only dependent ids that reach a session in ``hub_allowed_sessions``.

    Called after the per-scope union, and again after a caller removes sessions
    from ``hub_allowed_sessions``. Rows owned by a project or a fixed scope
    rather than by a session have no key path to a session and are removed.
    """
    sessions = "(SELECT id FROM hub_allowed_sessions)"
    for statement in (
        f"""DELETE FROM hub_allowed_messages WHERE id NOT IN (
            SELECT m.id FROM messages m WHERE m.session_id IN {sessions})""",
        f"""DELETE FROM hub_allowed_evidence WHERE id NOT IN (
            SELECT e.id FROM context_evidence e WHERE e.session_id IN {sessions})""",
        """DELETE FROM hub_allowed_assertions WHERE id IN (
            SELECT c.assertion_id FROM context_citations c
            WHERE c.evidence_id NOT IN (SELECT id FROM hub_allowed_evidence))""",
        """DELETE FROM hub_allowed_relations WHERE id NOT IN (
            SELECT r.id FROM context_relations r
            WHERE r.from_assertion IN (SELECT id FROM hub_allowed_assertions)
              AND r.to_assertion IN (SELECT id FROM hub_allowed_assertions))""",
        f"""DELETE FROM hub_allowed_owners WHERE id NOT IN (
            SELECT own.id FROM context_record_owners own
            WHERE own.session_id IN {sessions})""",
        # An observation reaches a session through its session owner, or
        # through its source evidence when every source is carried. A review
        # also needs its target.
        f"""DELETE FROM hub_allowed_observations WHERE NOT (
            id IN (SELECT so.observation_id FROM context_observation_session_owners so
                   WHERE so.session_id IN {sessions})
            OR (id IN (SELECT src.observation_id FROM context_observation_sources src)
                AND id NOT IN (
                  SELECT src.observation_id FROM context_observation_sources src
                  WHERE src.evidence_id NOT IN (SELECT id FROM hub_allowed_evidence))))
          OR id IN (
            SELECT t.observation_id FROM context_review_targets t
            WHERE (t.assertion_id IS NOT NULL
                   AND t.assertion_id NOT IN (SELECT id FROM hub_allowed_assertions))
               OR (t.relation_id IS NOT NULL
                   AND t.relation_id NOT IN (SELECT id FROM hub_allowed_relations)))""",
    ):
        conn.execute(statement)


def allowed_ids(conn: sqlite3.Connection, name: str) -> set[str]:
    if name not in SELECTIONS:
        raise ValueError("Unsupported hub selection")
    return {str(row[0]) for row in conn.execute(f"SELECT id FROM hub_allowed_{name}")}


def unapplied_reason(db_path: Path, hub_scope: HubScope) -> str | None:
    """Why the local database cannot vouch for the policy; ``None`` when it can.

    For the commands that only read or change the hub (search, status, prune):
    the project ids that filter the hub come from configuration, and they are
    trusted only when that configuration is the one applied to the database.
    The database is opened read-only.
    """
    from agent_session_tools.context.scope import _visibility_sql

    if hub_scope.reason or hub_scope.policy is None:
        return hub_scope.reason
    if not db_path.exists():
        return (
            f"Database not found: {db_path}. The hub is filtered by the scope "
            "policy applied to the local database, so there is nothing to check it against."
        )
    with closing(
        sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        try:
            _visibility_sql(
                conn,
                "s.id",
                policy=hub_scope.policy,
                scope=hub_scope.allowed[0],
                withdrawals=False,
                source_scope=False,
            )
        except (ScopeError, sqlite3.Error) as exc:
            return f"Nothing is in scope for the hub: {exc}"
    return None


def pg_session_predicate(hub_scope: HubScope, column: str) -> tuple[str, list[Any]]:
    """PostgreSQL predicate and parameters for "this hub session is in scope".

    ``column`` is an internal identifier such as ``s.id``. Only local project
    ids are sent; a tombstoned hub session is never in scope.
    """
    if not re.fullmatch(r"[A-Za-z_]\w*\.[A-Za-z_]\w*", column):
        raise ValueError("Invalid internal hub scope SQL identifier")
    branches: list[str] = []
    params: list[Any] = []
    if hub_scope.project_ids:
        branches.append(
            "EXISTS (SELECT 1 FROM context_session_projects hub_assigned "
            f"WHERE hub_assigned.session_id = {column} "
            "AND hub_assigned.project_id = ANY(%s))"
        )
        params.append(list(hub_scope.project_ids))
    if hub_scope.include_unassigned:
        branches.append(
            "NOT EXISTS (SELECT 1 FROM context_session_projects hub_unassigned "
            f"WHERE hub_unassigned.session_id = {column})"
        )
    membership = " OR ".join(branches) if branches else "FALSE"
    return (
        f"(({membership}) AND NOT EXISTS (SELECT 1 FROM context_tombstones hub_forgotten "
        f"WHERE hub_forgotten.session_id = {column}))",
        params,
    )
