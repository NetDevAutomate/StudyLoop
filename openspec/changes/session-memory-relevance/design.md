## Context

Requirements are in `specs/`; measurements and the council record are in `docs/issues/0017`,
`0018` and `0019`. Facts this design rests on, each read from the code or measured on the work
Mac's database on 2026-12-13:

- Replica sync sends the tables in `replication/snapshot.py::TABLES` (`messages`,
  `context_evidence`, 21 others). It reads every column and `replication/content.py::_row` treats
  any column difference between two machines as a conflict. The replica bookkeeping tables are
  not in that set.
- The message index is `messages_fts` (FTS5, self-contained, `rowid` = `messages.rowid`), filled
  by three triggers on `messages` and rebuilt in `sync.py`, `context/lifecycle.py`, `tiering.py`
  and `maintenance.py`. `eval/arms.py` reads it directly for the frozen baseline arm.
- `retrieval._search_sql` runs FTS match, joins `messages m` and `sessions s`, applies
  `_filter_clauses` (scope visibility, project, source, dates, exclusions) and orders by rank.
  The semantic arm returns message ids and `_hydrate_sql` applies the same filters.
- Embeddings are `message_embeddings` keyed `(message_id, chunk_ix)`, with a `vec0` sidecar keyed
  `message_id#chunk_ix`. A trigger deletes a message's vectors when the message is deleted or its
  content changes. Eligibility today is a minimum content length.
- `memory_search` reads `context_evidence_fts`, an external-content index over
  `context_evidence(body)` maintained by two triggers. `context_evidence.body_sha256` exists.
- Claude Code rows already carry the harness's own flags in `messages.metadata`:
  `isCompactSummary` on 714 of 716 summaries, `toolUseResult` on 11,298 empty user rows, `isMeta`,
  `isSidechain`. Codex, Grok, Kiro CLI and Kiro Crew metadata carry positions only.
- `replication/policy.py::state` refuses a transfer unless `PRAGMA user_version` equals the
  release's `CURRENT_VERSION`. Any migration, including a purely local one, stops sync with a
  peer until that peer runs the same release.
- The installed `session-export`, `session-maint` and `session-sync` on the work Mac are an
  editable install of the main checkout, so code merged to `main` runs against the live database
  at the next export.
- Replica offers have the statuses `prepared`, `accepted`, `retired`, `applied`, `acknowledged`.
  `reconcile.choose_basis` picks the newest `acknowledged` (out) or `applied` (in) offer per peer
  and scope, and the merge reads row bases for that offer only.

## Goals / Non-Goals

**Goals:** a default search returns authored conversation, each text once, filtered per occurrence;
derived data is rebuildable and never touches a replicated row; the before and after are scored on
one database; the size work that follows cannot change what sync sends, except the one item that
is scheduled last.

**Non-Goals:** as listed in `proposal.md`. In addition, this design does not re-key embeddings by
text (see D5) and does not give `memory_search` a search-everything option.

## Decisions

### D1. The label is a pure function of the stored row

New module `agent_session_tools/labels.py`:

```python
CLASSIFIER_VERSION: int
Label = Literal["authored", "brief", "summary", "tool_output", "injected", "marker"]
SEARCHABLE: frozenset[Label]            # {"authored", "brief"}

def classify(source: str, role: str, content: str | None, metadata: Mapping[str, Any]) -> Classified
# Classified(label, rule) where rule names the structural flag or the pattern that decided it

def classify_evidence(harness: str, native_kind: str, body: str) -> Classified
```

Order: empty or marker-only content, then per-harness structural rules read from `metadata`, then
versioned prefix patterns. No I/O and no database access, so two machines with the same row and
version agree. Exporters are changed only to keep the harness's own flag in `metadata` for new
messages where they drop it today (audit per exporter; Claude Code already keeps them).

Alternative rejected: have exporters write the label. A message that arrives by sync would then
have no label, or the label would have to travel in a replicated column.

To verify before coding: what `type=api-request-blob` marks in Claude Code rows (5,137 rows the
patterns call injected and 977 they call authored).

### D2. Local derived tables (one migration, no replicated table altered)

```sql
CREATE TABLE search_texts (
    id INTEGER PRIMARY KEY,
    content_sha256 TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    anchor_message_id TEXT NOT NULL          -- the occurrence that carries the embedding (D5)
);
CREATE VIRTUAL TABLE search_texts_fts USING fts5(
    content, content='search_texts', content_rowid='id', tokenize='porter unicode61');
CREATE TABLE message_labels (
    message_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    rule TEXT NOT NULL,
    classifier_version INTEGER NOT NULL,
    text_id INTEGER REFERENCES search_texts(id)   -- set only for searchable labels
) WITHOUT ROWID;
CREATE INDEX message_labels_text ON message_labels(text_id) WHERE text_id IS NOT NULL;
CREATE TABLE message_label_queue (
    message_id TEXT PRIMARY KEY,
    queued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))   -- OD-3
) WITHOUT ROWID;
```

Triggers, all plain SQL so every writer honours them:

- `messages` insert, and update of `content`, `role` or `metadata`: add the id to the queue; on
  update also delete its label row. The triggers name only `message_id`; `queued_at` takes its
  default (OD-3).
- `messages` delete: delete its label row.
- `message_labels` delete: if no other label row has the same `text_id`, delete the
  `search_texts` row; otherwise, if the deleted row was the anchor, set the anchor to another
  occurrence.
- `search_texts` insert and delete: maintain `search_texts_fts` with the external-content
  commands.

So a forgotten or withdrawn message leaves the index in the same transaction that deletes it.
The text is stored in `messages` and in `search_texts` (about 82 MB), the same number of copies
as today, where `messages_fts` keeps its own.

`message_labels`, `search_texts` and the queue join `tiering._DERIVED_TABLES`. They are also
registered as derived in `tiering_registry.py`, left out of `compact_database`'s copy, and skipped
by `exporters/base.py::_message_is_referenced` (OD-1, OD-2). `messages_fts` and
its triggers stay until D12 has accepted the change, so both arms can be scored on one database;
a later migration drops them and updates the four rebuild paths.

### D3. One derive step fills the tables

New module `agent_session_tools/search_index.py`:

```python
def derive(conn, *, budget_seconds: float | None = None) -> DeriveStats   # drain the queue
def rebuild(conn) -> DeriveStats                                         # truncate and derive all
def pending(conn) -> int                                                 # queue length
def report(conn, *, top: int = 50, sample: int = 20) -> LabelReport      # D11
```

`derive` classifies each queued message, upserts `search_texts` by hash for searchable labels and
writes the label row. Callers: `session-export` after a successful commit (beside
`_maybe_auto_embed`, same never-fail wrapper), replica content apply, and
`session-maint labels derive|rebuild|report`. Retrieval never writes; it reports `pending` in
`retrieval_status` so stale results are visible. A classifier version bump queues every row whose
`classifier_version` is older.

### D4. Search runs in text space and filters per occurrence

`retrieval._search_sql` changes its FROM clause and keeps `_filter_clauses` unchanged, because the
filters already name `m` and `s`:

```sql
SELECT ..., fx.rank,
       COUNT(*)     OVER (PARTITION BY ml.text_id) AS copies,
       ROW_NUMBER() OVER (PARTITION BY ml.text_id
                          ORDER BY (s.project_path = :project) DESC, m.timestamp DESC) AS pick
FROM (SELECT rowid AS text_id, bm25(search_texts_fts) AS rank
      FROM search_texts_fts WHERE search_texts_fts MATCH ?) fx
JOIN message_labels ml ON ml.text_id = fx.text_id
JOIN messages m ON m.id = ml.message_id
JOIN sessions s ON s.id = m.session_id
WHERE 1=1 <_filter_clauses>          -- scope, project, source, dates: per occurrence
```

The outer query keeps `pick = 1`. `copies` and the session list therefore count only occurrences
the caller may read, and a text with none is not returned. `_hydrate_sql` gets the same shape,
entered from the semantic arm's message ids through `message_labels.text_id`, and `_fuse` keys on
`text_id`. `RetrievalHit` gains `copies: int`, `session_ids: tuple[str, ...]` and `label: str`.
`exclude_message_ids` excludes the whole text an id belongs to, so paging does not show the same
text again under another id.

### D5. Embeddings stay keyed by message; only anchors are eligible

Eligibility in `embedding_alignment` and `embedding_store` gains one predicate: the message is
the `anchor_message_id` of a `search_texts` row. The existing sweep then removes vectors of
non-anchors as it removes any ineligible row, and the existing triggers handle deletion. When an
anchor is deleted the D2 trigger names a new anchor, which shows up as backlog for the next
`embed` run.

Alternative rejected: re-key vectors by text id. It removes the anchor bookkeeping and rewrites
`embedding_store`, the alignment report, the sidecar key and the lifecycle and tiering paths.

### D6. Search everything is a term scan, not a second index

`search(..., include_excluded: bool = False)`, surfaced as `--all` on `session-query search` and
a parameter of the MCP tool. When set, the default results are followed by messages labelled
`summary`, `tool_output` or `injected` that contain every query term (case-insensitive substring),
newest first, each marked with its label and filtered by the same clauses. About 11,000 rows and
313 MB are scanned. A second full-text index for them would give back most of the size saved.
The scan time is measured in tasks before the option ships.

### D7. The evidence index holds one anchor row per body

```sql
CREATE TABLE evidence_labels (
    evidence_id TEXT PRIMARY KEY, label TEXT NOT NULL, rule TEXT NOT NULL,
    classifier_version INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE evidence_texts (
    body_sha256 TEXT PRIMARY KEY, anchor_rowid INTEGER NOT NULL) WITHOUT ROWID;
CREATE INDEX context_evidence_body ON context_evidence(body_sha256);   -- local index, no column
```

`context_evidence_fts` stays external-content over `context_evidence`, and holds only anchor
rowids of bodies that are not injected instruction text. The insert trigger becomes a queue
trigger; `search_index.derive` fills the index; the delete trigger removes the entry and, if
other rows share the body, re-anchors. `context/collection.py` joins from the matched anchor to
every `context_evidence` row with the same `body_sha256` before its scope clause, so a result
cites each visible row and none outside the caller's scope.

### D8. Lookup timings

`RetrievalStatus` gains `timings: dict[str, float] | None`, filled when `search(..., timings=True)`:
`open`, `plan`, `encode`, `lexical`, `vector`, `fuse`, `hydrate`. `session-query search --timings`
adds `startup` (process start to first statement) and `output`.

### D9. Doctor

`CheckResult` gains `duration_seconds: float` and the status `cut_short`. The runner in
`doctor/core.py` times every check. Checks that query a database install a SQLite progress
handler that interrupts the statement at the limit (10 s, `--check-timeout` to change).
`doctor/database.py` stops calling `PRAGMA integrity_check` in the default run. `doctor --deep`
runs it with a progress line, reads every returned row, and passes only on the single row `ok`.
The same fix applies to the review database check.

### D10. Exporters store one event once

`exporters/base.py::commit_batch` drops a message when the batch or the session already holds one
with the same role, text and timestamp, and counts it in `ExportStats`. The cause in the Kiro
exporter (5,098 of the 5,338 stored-twice rows) is found and fixed at the source as well; the
guard stays as the backstop for every exporter. Existing rows are untouched: they share a
`text_id`, so search shows them once.

### D11. Finding wrong labels

`search_index.report` returns the most repeated searchable texts (count, sessions, first 80
characters) and, per excluded label, a seeded sample with message id, session and deciding rule.
`session-maint labels report` prints it. A text that repeats across many sessions and is still
searchable is the signal for a new pattern.

### D12. Acceptance

1. Before anything is switched: build the D2 tables beside `messages_fts` on a clone under
   `~/.local/share/studyloop/eval-clones/`.
2. Add a retrieval arm for the text-space search. Score `frozen` (today) against it on the
   committed gold DEV set with the ruler's frozen constants; accept only if not inferior by
   `NON_INFERIORITY_MARGIN`. Report separately the gold items whose answer message is no longer
   searchable.
3. Add questions whose answer exists only in excluded text; report them for the default and
   `--all` arms.
4. `memory_search`: new `eval/evidence_sample.py` draws about 90 evidence rows (recorded seed,
   `personal` scope, stratified by harness and kind, injected text excluded). Each gets a keyword
   wording and a paraphrase. The file is written under the owner's config directory with its
   SHA-256, and is not committed until reviewed.
5. Only after 2 to 4 are recorded: retune fusion and candidate counts on the frozen sets.

### D13. Row-base retention and terminal offers (local, no wire change)

In the transaction that records a new basis (`reconcile.record_basis` callers), delete
`context_replica_row_bases` rows of every other offer for that peer and scope. When
`ledger.prepare_offer` creates an outbound offer, set earlier `accepted` outbound offers for the
same peer and scope to the existing status `retired` and delete their row bases;
`acknowledge_content` already refuses a retired offer (to confirm). `offer_json` is kept, because
`permissions._known` reads object lists from it. A one-time migration applies the same rule to
existing rows. Proof before deletion: the replication suites, plus a two-database test that syncs,
prunes one side and syncs again with identical outcome.

### D14. `WITHOUT ROWID`, by measurement

On a clone: rebuild `context_retention_origins`, `context_replica_row_bases` and
`context_replica_objects`, compare `dbstat` bytes and the replication suite's run time, and write
the result to the issue. Convert only the tables that are smaller, recreating their triggers
verbatim. After D13 the row-base table is about a sixth of its size, so it is measured after D13.

### D15. One copy of each evidence body (the coordinated change)

`context_evidence` is in the snapshot set, so this is the one change that needs every syncing
machine on the same release. Its detailed design is written when phase 2 starts, as the owner
ruled. The option to examine first keeps the wire format unchanged: bodies move to a local
`context_evidence_bodies(body_sha256, body)` and every reader, including the snapshot reader and
the FTS content source, resolves the body through one view. If that holds, mixed releases stay
compatible and the refusal rule in the spec is a safeguard only.

### D16. Compaction

`session-maint compact`: checks free space is at least the database size plus the sidecar size,
takes the export lock, runs `VACUUM`, rebuilds the sidecar and prints sizes before and after.

## How the pieces fit

```mermaid
flowchart LR
    subgraph Replicated["Sent between machines (unchanged)"]
        M["messages"]
        E["context_evidence"]
    end
    subgraph Local["Derived on each machine"]
        Q["message_label_queue"]
        L["message_labels"]
        T["search_texts + FTS"]
        V["message_embeddings<br/>(anchors only)"]
        EL["evidence_labels<br/>evidence_texts"]
    end
    X["Exporters / sync apply"] --> M
    X --> E
    M -- "insert/update trigger" --> Q
    Q -- "search_index.derive<br/>labels.classify" --> L
    L -- "searchable labels" --> T
    T -- "anchor message" --> V
    E -- "derive" --> EL
    M -- "delete trigger" --> L
    L -- "last occurrence gone" --> T
```

```mermaid
sequenceDiagram
    participant C as Caller (CLI / MCP)
    participant R as retrieval.search
    participant F as search_texts_fts
    participant O as message_labels + messages + sessions
    participant S as vec0 sidecar
    C->>R: query, scope, project
    R->>F: MATCH (ranked text ids)
    R->>S: nearest chunks (anchor message ids)
    R->>O: occurrences of those texts, filtered by scope and project
    O-->>R: one pick per text, copies, session ids
    R-->>C: fused results + retrieval_status (pending, timings)
```

## Order of work

1. D1, D2, D3 and D11 (labels and derived tables beside the old index).
2. D12 steps 1 to 4 on a clone. Stop here if the ruler rejects the change.
3. D4, D5, D6, D8 (switch retrieval), then the migration that drops `messages_fts`.
4. D7 with its own D12 step 4 receipt.
5. D9 and D10, independent of the rest.
6. D13, then D14, each machine on its own.
7. D15, coordinated, then D16 on each machine.

## Risks / Trade-offs

- A writer that bypasses the queue trigger cannot exist (it is a trigger), but a process that
  never calls `derive` leaves messages unsearchable. Mitigation: `pending` in every result and a
  doctor check that fails when the queue is older than a day.
- Pattern labels on harnesses without structural flags will be wrong for some rows. Mitigation:
  D11 report, `--all`, and versioned relabelling without a re-export.
- Window functions over a very common term join many occurrences. Mitigation: the FTS subquery is
  limited to the top candidates before the join; measured in tasks against the 0.4 to 6.5 ms
  prototype.
- Until `messages_fts` is dropped the database grows by about 0.2 GB.
- D13 deletes merge knowledge. A wrong rule shows up as conflicts on the next sync, not as data
  loss, and the backup taken before the one-time migration restores it.

## Rollback

Phase 1 is derived data: switching `retrieval` back to `messages_fts` restores today's behaviour
while that index exists; after it is dropped, `session-maint` rebuilds it from `messages`. D13 and
D14 are restored from the pre-migration backup. D15 has its own plan when designed.

## Open Questions

- What `type=api-request-blob` marks (D1).
- Whether `acknowledge_content` already refuses a `retired` offer (D13).
- The detailed design of D15, deferred to the start of phase 2 by the owner's ruling.

## Orchestrator decisions

Recorded verbatim from the orchestrator's rulings of 2026-12-13, made after the planning step
found three places where the code and this design disagree. The findings, with file and line, are
below the rulings.

> OD-1 (your point 1): A. Keep D2's DDL and column names. `exporters/base.py::_message_is_referenced` skips exactly the three tables this change adds (`message_labels`, `message_label_queue`, `search_texts`), named in one shared constant, in task 2.1's commit; add base.py and repair.py to 2.1's file list. Do not change how any existing table (including `message_embeddings`) is treated there. Test: a message that has only a label or queue row is not "referenced"; tests/test_exporter_kiro.py still passes.

> OD-2 (point 2): as you recommend. Task 2.1's commit registers the new tables as DERIVED in tiering_registry.py and `compact_database` leaves them out; task 2.6 stays as written. Add a test that a compacted database can rebuild them with `search_index.rebuild`.

> OD-3 (point 3): B, not A. Add `queued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))` to `message_label_queue`; the triggers leave it to the default; task 2.7 measures age from `queued_at`. Reason: on the live database 24,248 messages have a NULL `timestamp` and the rest use five formats with and without offsets, and a message's timestamp says when it was said, not how long it has waited. The queue is a local table, so this changes nothing that is sent. D4's SQL is unaffected.

What each ruling answers (paths under `packages/agent-session-tools/src/agent_session_tools/`):

- OD-1. `exporters/base.py::_message_is_referenced` (lines 277 to 296 at eca624cc) treats a row in
  any table whose name does not contain `fts` and that has a `message_id` or
  `evidence_message_id` column as an evidence reference. With D2's tables every message would
  count as referenced: `commit_batch` would refuse to remove an empty stale row (lines 194 to
  198), would keep every superseded twin (lines 208 to 210), and `repair.py` would raise (lines
  232 to 236).
- OD-2. Only `maintenance.py` reads `tiering._DERIVED_TABLES`. `tiering.py::compact_database`
  copies every ordinary table the two databases share, after `messages`, so the destination's
  queue trigger has already queued the ids the copy then inserts.
  `tests/test_tiering_registry.py` requires every table of a migrated database to be registered
  in `tiering_registry.py`.
- OD-3. D2's queue had no column from which "older than a day" (task 2.7) could be read.
