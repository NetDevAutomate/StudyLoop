"""Scoped content projection for the structured protocol's data plane.

This module does not perform sync or claim deletion reconciliation. The protocol
coordinator must reconcile lifecycle controls before accepting a content snapshot.
The existing SQL transport is never used here.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import sqlite3
import time

from ..context import records
from ..context.observations import ObservationStore
from ..context.provenance import Scope
from ..context.store import Access, ContextStore, _hash, _json
from ..load_indicator import TICK_SECONDS
from .policy import PeerPolicy, ReplicaError, check_plan, hello, open_read, same_grant
from .progress import NULL_REPORTER, Reporter
from .staging import Stage, StagedSnapshot

MAX_ROWS = 100_000
MAX_BYTES = 32 * 1024 * 1024
#: Bound on one sealed metadata packet (an offer, acceptance, receipt or control
#: batch), separate from the ``MAX_BYTES`` snapshot body. An offer's manifest
#: names every object a staged body carries at roughly 100 bytes an entry (kind
#: plus a 64-hex id), so it needs about a hundred times the room a snapshot
#: body does. Under the former 32 MiB bound a 368k-object personal scope was
#: refused as "Replica metadata exceeds transfer limit" (2026-11-29). Objects
#: are sessions, evidence and interpretations, not messages or link rows: 58%
#: of the rows of a real scope (678,014 of 1,160,374 on 2026-12-15, a 66 MB
#: manifest). 128 MiB holds about 1.3 million entries, which is the object
#: share of a body at the ``MAX_STAGED_ROWS`` bound.
MAX_METADATA_BYTES = 128 * 1024 * 1024


class SnapshotTooLarge(ReplicaError):
    """Only a size refusal permits the coordinator to choose staged transport."""


NATIVE = (
    "sessions",
    "messages",
    "session_notes",
    "session_tags",
    "session_learning_metadata",
    "file_references",
)
CONTEXT = (
    "context_session_projects",
    "context_evidence",
    "context_native_message_sources",
    "context_assertions",
    "context_citations",
    "context_relations",
    "context_observations",
    "context_observation_sources",
    "context_observation_owners",
    "context_observation_session_owners",
    "context_observation_supersedes",
    "context_review_targets",
    "context_record_owners",
    "context_record_study_links",
    "context_record_observations",
    "context_annotation_retirements",
    "context_observation_retired_subjects",
)
TABLES = (*NATIVE, *records.TABLES, *CONTEXT)

#: Which ``context_native_message_sources`` rows a scope carries: those whose
#: message AND evidence are both selected. Deliberately ``IN`` + correlated
#: ``EXISTS``, not two ``IN``s. The table's primary key is the composite
#: ``(message_id, evidence_id)``; with both columns constrained by
#: ``IN (SELECT ...)`` SQLite plans one index search driven by BOTH
#: IN-operators and probes the cross product of the two id sets. On the first
#: real push (192,768 messages x 128,430 evidence rows, 2026-11-10) that was
#: 2.5e10 probes and the statement ran for over 30 minutes without finishing.
#: The EXISTS form keeps the message-driven search and adds one primary-key
#: probe per row: 0.1 s on the same database. ``test_replica_snapshot_plan``
#: pins this on the real schema.
NATIVE_LINK_PREDICATE = (
    "r.message_id IN (SELECT id FROM replica_messages) "
    "AND EXISTS (SELECT 1 FROM replica_evidence e WHERE e.id=r.evidence_id)"
)


@dataclass
class Projection:
    conn: sqlite3.Connection
    rows: int = 0
    raw_bytes: int = 0
    staging: Stage | None = None
    reporter: Reporter = NULL_REPORTER

    def selected(self, name, query, values=()):
        if name not in {
            "sessions",
            "messages",
            "evidence",
            "assertions",
            "relations",
            "owners",
            "observations",
        }:
            raise ReplicaError("Unsupported internal selection")
        self.conn.execute(
            f"CREATE TEMP TABLE replica_{name}(id TEXT PRIMARY KEY) WITHOUT ROWID"
        )
        self.conn.execute(f"INSERT INTO replica_{name} {query}", values)

    def read(self, table, where="1", values=()):
        if table not in TABLES:
            raise ReplicaError("Unsupported snapshot table")
        columns = [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]
        quoted = ['"' + c.replace('"', '""') + '"' for c in columns]
        sizes = "+".join(f"coalesce(length(CAST(r.{c} AS BLOB)),0)" for c in quoted)
        n, byte_count, largest = self.conn.execute(
            f"SELECT count(*),coalesce(sum({sizes}),0),coalesce(max({sizes}),0) FROM {table} r WHERE {where}",
            values,
        ).fetchone()
        self.rows += n
        self.raw_bytes += byte_count
        from .staging import MAX_RAW_ROW_BYTES, MAX_STAGED_BYTES, MAX_STAGED_ROWS, Stage

        staged = isinstance(self.staging, Stage)
        row_limit = MAX_STAGED_ROWS if staged else MAX_ROWS
        byte_limit = MAX_STAGED_BYTES if staged else MAX_BYTES
        # Name the bound, the value reached and the table that reached it. The
        # totals run across every table read so far, so the table named is the
        # one whose rows crossed the bound, not the last one a progress line
        # showed (docs/issues/0058: the refusal was first blamed on the table
        # read just before). Counts and a fixed table name only, never a value.
        exceeded = (
            f"rows {self.rows:,} > {row_limit:,}"
            if self.rows > row_limit
            else f"raw bytes {self.raw_bytes:,} > {byte_limit:,}"
            if self.raw_bytes > byte_limit
            else f"one row of {largest:,} raw bytes > {MAX_RAW_ROW_BYTES:,}"
            if staged and largest > MAX_RAW_ROW_BYTES
            else None
        )
        if exceeded:
            raise SnapshotTooLarge(
                f"Snapshot exceeds transfer limits ({exceeded} at {table}); "
                "no truncated snapshot returned"
            )
        order = ""
        if staged:
            info = list(self.conn.execute(f"PRAGMA table_info({table})"))
            keys = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
            order = " ORDER BY " + ",".join('r."' + key + '"' for key in keys)
        selected = (
            dict(row)
            for row in self.conn.execute(
                "SELECT "
                + ",".join("r." + c for c in quoted)
                + f" FROM {table} r WHERE {where}"
                + order,
                values,
            )
        )
        if self.reporter is not NULL_REPORTER and n:
            selected = self._reported(table, selected)
        result = (
            self.staging.add(table, selected)
            if self.staging is not None
            else list(selected)
        )
        # ``n`` -- THIS table's own row count, from the ``count(*)`` above --
        # not ``self.rows`` (the running total across every table ``read()``
        # has handled on this ``Projection`` so far). Reporting the cumulative
        # total under each table's own name mislabelled it as that table's
        # count, and froze at the previous table's value for however long
        # this table's own read/stage took (``_reported`` above is what
        # makes that live instead).
        self.reporter.export_table(table=table, rows=n)
        return result

    def _reported(self, table, rows):
        """Yield ``rows``, calling ``export_table`` as they pass -- throttled
        to ``TICK_SECONDS`` -- so a single long table read (design item A:
        "table name and rows so far") visibly advances instead of freezing
        until the whole table is staged. Only wrapped by ``read()`` when a
        real reporter is attached, so the per-row ``time.monotonic()`` check
        costs a caller with none nothing.
        """
        count = 0
        last = time.monotonic()
        for row in rows:
            count += 1
            now = time.monotonic()
            if now - last >= TICK_SECONDS:
                self.reporter.export_table(table=table, rows=count)
                last = now
            yield row


def _select(
    conn,
    policy,
    scope,
    *,
    _include_withdrawn=False,
    _staging=None,
    reporter=NULL_REPORTER,
):
    """Select authorized IDs; the withdrawal exception is only for local discard.

    No content-export or ordinary-reader entry point forwards that exception.
    Quarantine inspection uses these temporary IDs without calling collect/read.
    """
    from ..context.withdrawal_gate import predicate
    from ..context.scope import _visibility_sql

    selection = Projection(conn, staging=_staging, reporter=reporter)
    # source_scope=False: replication carries history to another copy rather than
    # returning it to a reader. A retired harness label is withheld from reads by
    # the same predicate on the receiving side, so scoping it out here would not
    # hide anything extra — it would drop 1,279 sessions from the only surviving
    # copy of them. Hiding is not deletion.
    visible, values = _visibility_sql(
        conn,
        "s.id",
        policy=policy,
        scope=scope,
        withdrawals=not _include_withdrawn,
        source_scope=False,
    )
    selection.selected(
        "sessions", "SELECT s.id FROM sessions s WHERE " + visible, values
    )
    selection.selected(
        "messages",
        "SELECT id FROM messages WHERE session_id IN (SELECT id FROM replica_sessions)",
    )
    selection.selected(
        "evidence",
        "SELECT e.id FROM context_evidence e WHERE session_id IN (SELECT id FROM replica_sessions) AND "
        + ("1" if _include_withdrawn else predicate(conn, "evidence", "e.id")),
    )
    selection.selected(
        "assertions",
        """SELECT a.id FROM context_assertions a
        WHERE EXISTS (SELECT 1 FROM context_citations c WHERE c.assertion_id=a.id)
        AND NOT EXISTS (SELECT 1 FROM context_citations c WHERE c.assertion_id=a.id
          AND c.evidence_id NOT IN (SELECT id FROM replica_evidence)) AND """
        + ("1" if _include_withdrawn else predicate(conn, "assertion", "a.id")),
    )
    selection.selected(
        "relations",
        """SELECT r.id FROM context_relations r
        WHERE from_assertion IN (SELECT id FROM replica_assertions)
          AND to_assertion IN (SELECT id FROM replica_assertions) AND """
        + ("1" if _include_withdrawn else predicate(conn, "relation", "r.id")),
    )
    owner_queries, owner_values = [], []
    for table in records.TABLES:
        clause, params = records._visible_sql(
            conn,
            table,
            "r.id",
            policy,
            scope=scope,
            _include_withdrawn=_include_withdrawn,
        )
        if table in (
            "study_sessions",
            "teach_back_scores",
            "parked_topics",
            "study_notes",
        ):
            clause += " AND (r.session_id IS NULL OR r.session_id IN (SELECT id FROM replica_sessions))"
        if table in ("parked_topics", "study_notes"):
            parent, parent_values = records._visible_sql(
                conn,
                "study_sessions",
                "parent.id",
                policy,
                scope=scope,
                _include_withdrawn=_include_withdrawn,
            )
            # The parent must be SELECTED, not merely visible. In an entirely
            # unassigned database the visibility predicate also admits legacy
            # study sessions with no owner row, but this projection selects
            # learner rows through their owner rows only, so such a parent is
            # never in the projection and its owned child would fail the
            # closure check ("Learner study dependency is absent") and refuse
            # the whole scope. The first real push hit exactly that: three
            # owned parked topics whose study sessions predate ownership.
            # Requiring an explicit owner on the parent makes "what the child
            # may reference" and "what the projection carries" the same set;
            # the child stays local until its parent is claimed.
            clause += (
                " AND (r.study_session_id IS NULL OR EXISTS (SELECT 1 FROM study_sessions parent "
                "WHERE parent.id=r.study_session_id AND (parent.session_id IS NULL OR "
                "parent.session_id IN (SELECT id FROM replica_sessions)) AND "
                "EXISTS (SELECT 1 FROM context_record_owners pown WHERE pown.table_name='study_sessions' "
                "AND pown.row_id=CAST(parent.id AS TEXT)) AND " + parent + "))"
            )
            params = [*params, *parent_values]
        owner_queries.append(
            f"SELECT own.id FROM {table} r JOIN context_record_owners own "
            f"ON own.table_name=? AND own.row_id=CAST(r.id AS TEXT) WHERE {clause}"
        )
        owner_values.extend([table, *params])
    selection.selected("owners", " UNION ".join(owner_queries), owner_values)
    clause, values = ObservationStore(conn)._visible(
        policy, scope, _include_withdrawn=_include_withdrawn
    )
    selection.selected(
        "observations",
        "SELECT o.id FROM context_observations o WHERE "
        + clause
        + """
        AND NOT EXISTS (SELECT 1 FROM context_record_observations link WHERE link.observation_id=o.id
          AND link.record_id NOT IN (SELECT id FROM replica_owners))
        AND NOT EXISTS (SELECT 1 FROM context_review_targets target WHERE target.observation_id=o.id
          AND ((target.assertion_id IS NOT NULL AND target.assertion_id NOT IN (SELECT id FROM replica_assertions))
            OR (target.relation_id IS NOT NULL AND target.relation_id NOT IN (SELECT id FROM replica_relations))))""",
        values,
    )
    if _include_withdrawn:
        # Local discard needs ownership IDs, not valid interpretation payloads.
        # A corrupt report must not prevent its scoped owner from removing it.
        return selection
    invalid_review = conn.execute("""SELECT o.id FROM context_observations o
        JOIN context_review_targets target ON target.observation_id=o.id
        LEFT JOIN context_relations rel ON rel.id=target.relation_id
        WHERE o.id IN (SELECT id FROM replica_observations) AND (
          json_type(o.payload,'$.citations') IS NOT 'array'
          OR EXISTS (SELECT 1 FROM json_each(o.payload,'$.citations') item
            WHERE NOT EXISTS (SELECT 1 FROM context_observation_sources dep
              WHERE dep.observation_id=o.id
                AND dep.evidence_id=json_extract(item.value,'$.evidence_id')))
          OR EXISTS (SELECT 1 FROM context_citations c
            WHERE c.assertion_id IN (target.assertion_id,rel.from_assertion,rel.to_assertion)
              AND NOT EXISTS (SELECT 1 FROM context_observation_sources dep
                WHERE dep.observation_id=o.id AND dep.evidence_id=c.evidence_id))) LIMIT 1""").fetchone()
    if invalid_review:
        raise ReplicaError(
            "Selected review has undeclared captured inputs; no bodies selected"
        )
    return selection


def legacy_owned_table_gaps(conn, policy, scope):
    """Visible learner rows this scope selects that no owner row has claimed.

    Extracted from ``collect()`` so the release fast path (docs/issues/0014)
    can recompute this one field live, inside its own transaction, without
    re-running the whole projection. No payload is read here, only counts.
    """
    scope = Scope(scope)
    legacy_counts = {}
    for table in records.TABLES:
        clause, values = records._visible_sql(conn, table, "r.id", policy, scope=scope)
        count = conn.execute(
            f"SELECT count(*) FROM {table} r WHERE {clause} AND NOT EXISTS "
            "(SELECT 1 FROM context_record_owners own WHERE own.table_name=? AND own.row_id=CAST(r.id AS TEXT))",
            [*values, table],
        ).fetchone()[0]
        if count:
            legacy_counts[table] = count
    return legacy_counts


def collect(conn, policy, scope, *, _staging=None, reporter=NULL_REPORTER):
    """Select native and owned derivative closure before materializing payloads."""
    scope = Scope(scope)
    p = _select(conn, policy, scope, _staging=_staging, reporter=reporter)
    rows = {}
    for table in NATIVE:
        key = "id" if table == "sessions" else "session_id"
        predicate = f"r.{key} IN (SELECT id FROM replica_sessions)"
        if table == "file_references":
            # The session and message are both dependencies; malformed cross-scope
            # references must not expose even a filename from the excluded side.
            predicate += " AND (r.message_id IS NULL OR r.message_id IN (SELECT id FROM replica_messages))"
        rows[table] = p.read(table, predicate)
    rows["context_session_projects"] = p.read(
        "context_session_projects", "r.session_id IN (SELECT id FROM replica_sessions)"
    )
    rows["context_native_message_sources"] = p.read(
        "context_native_message_sources", NATIVE_LINK_PREDICATE
    )
    for table, selection in (
        ("context_evidence", "evidence"),
        ("context_assertions", "assertions"),
        ("context_relations", "relations"),
        ("context_observations", "observations"),
        ("context_record_owners", "owners"),
    ):
        rows[table] = p.read(table, f"r.id IN (SELECT id FROM replica_{selection})")
    rows["context_citations"] = p.read(
        "context_citations", "r.assertion_id IN (SELECT id FROM replica_assertions)"
    )
    for table in (
        "context_observation_sources",
        "context_observation_owners",
        "context_observation_session_owners",
        "context_review_targets",
        "context_record_observations",
    ):
        rows[table] = p.read(
            table, "r.observation_id IN (SELECT id FROM replica_observations)"
        )
    rows["context_record_study_links"] = p.read(
        "context_record_study_links", "r.record_id IN (SELECT id FROM replica_owners)"
    )
    rows["context_observation_supersedes"] = p.read(
        "context_observation_supersedes",
        """
        r.observation_id IN (SELECT id FROM replica_observations)
        OR r.previous_id IN (SELECT id FROM replica_observations)""",
    )
    rows["context_annotation_retirements"] = p.read(
        "context_annotation_retirements",
        "r.session_id IN (SELECT id FROM replica_sessions)",
    )
    rows["context_observation_retired_subjects"] = p.read(
        "context_observation_retired_subjects",
        """
        r.subject_sha256 IN (SELECT subject_sha256 FROM context_observations
          WHERE id IN (SELECT id FROM replica_observations))""",
    )
    for table in records.TABLES:
        rows[table] = p.read(
            table,
            """CAST(r.id AS TEXT) IN
            (SELECT own.row_id FROM context_record_owners own
             WHERE own.table_name=? AND own.id IN (SELECT id FROM replica_owners))""",
            (table,),
        )
    # Administrative content projection records excluded classes explicitly. The
    # final coordinator must refuse claiming full sync until lifecycle and legacy
    # state are reconciled. No payload from these tables is read here.
    legacy_counts = legacy_owned_table_gaps(conn, policy, scope)
    access = Access(
        scope=scope,
        projects=frozenset(p.id for p in policy.projects if p.scope == scope),
        include_unassigned=scope == Scope.UNCLASSIFIED,
    )
    store = ContextStore(conn)
    for row in rows["context_evidence"]:
        store.source(row["id"], access)
    for row in rows["context_assertions"]:
        store.assertion(row["id"], access)
    observations = ObservationStore(conn)
    clause = observations._visible(policy, scope)
    for row in rows["context_observations"]:
        observations._checked(row, policy, scope, visible_snapshot=clause)
    from .content import _closure, _review_bindings

    _closure(rows, policy, scope.value)
    reporter.export_closure()
    _review_bindings(conn, rows, access)
    reporter.export_sealed(rows=p.rows, bytes=p.raw_bytes)
    return rows, legacy_counts


def export_snapshot(path, config, plan, scope, *, reporter=NULL_REPORTER, capture=None):
    """Prepare a content snapshot; the lifecycle/SSH coordinator is a separate gate."""
    return _export(path, config, plan, scope, reporter=reporter, capture=capture)


def export_staged(path, config, plan, scope, *, reporter=NULL_REPORTER, capture=None):
    """Caller owns a complete disposable projection and must close it."""
    stage = Stage()
    try:
        result = _export(
            path, config, plan, scope, staging=stage, reporter=reporter, capture=capture
        )
        if not isinstance(result, StagedSnapshot):
            raise ReplicaError("Staged export did not produce owned staging")
        return result
    except BaseException:
        stage.close()
        raise


def _export(
    path, config, plan, scope, *, staging=None, reporter=NULL_REPORTER, capture=None
):
    """``capture``, when a dict, receives ``content_revision`` (docs/issues/0014's
    Option A fast path) from THIS call's own read transaction -- never a separate
    connection or a later read -- so a caller can later prove no tracked body
    table changed since. It is local bookkeeping only: never part of the
    hashed/wire result.
    """
    check_plan(plan, scope=scope)
    peer = PeerPolicy.from_config(config, plan["receiver"]["node"])
    conn = open_read(path)
    try:
        from .permissions import current

        if current(conn, peer.peer, scope, "out")[1] != "granted":
            raise ReplicaError("Outgoing scope permission is withdrawn")
        # This read is the first on ``conn`` and pins its WAL snapshot: every
        # selection and body read below sees exactly this database state,
        # whatever other local processes write meanwhile. Only the access
        # generation is pinned to the plan; new bodies are tolerated here and
        # judged by digest at release (policy.same_grant).
        sender_hello = hello(conn, peer)
        if not same_grant(sender_hello, plan["sender"]):
            raise ReplicaError("Sender state changed after negotiation")
        if capture is not None:
            capture["content_revision"] = sender_hello["state"]["content_revision"]
        rows, legacy = (
            collect(conn, peer.policy, scope, reporter=reporter)
            if staging is None
            else collect(conn, peer.policy, scope, _staging=staging, reporter=reporter)
        )
        from .reconcile import choose_basis

        result = {
            "contract": "session-replica-content/v2",
            "basis": choose_basis(conn, peer.peer, scope),
            "plan": plan,
            "scope": scope,
            "tables": rows,
            "legacy_owned_table_gaps": legacy,
            "lifecycle_reconciled": False,
        }
        if staging is not None:
            from .staging import StagedSnapshot

            staging.seal()
            result = StagedSnapshot(staging, result)
        else:
            if len(_json(result).encode()) > MAX_BYTES:
                raise SnapshotTooLarge(
                    "Encoded snapshot exceeds transfer limit; no content returned"
                )
            result["sha256"] = _hash(_json(result))
            if len(_json(result).encode()) > MAX_BYTES:
                raise SnapshotTooLarge(
                    "Encoded snapshot exceeds transfer limit; no content returned"
                )
        if PeerPolicy.from_config(config, peer.peer) != peer:
            raise ReplicaError("Sender configuration changed during snapshot selection")
        # A separate fresh connection can observe reclassification during the
        # read; an unrelated body write (docs/issues/0005) is not a reason to
        # discard a snapshot that is consistent by construction.
        with closing(open_read(path)) as monitor:
            if not same_grant(hello(monitor, peer), plan["sender"]):
                raise ReplicaError("Sender access changed during snapshot selection")
        return result
    finally:
        conn.close()
