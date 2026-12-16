## Why

Agents and StudyLoop read `sessions.db` to reuse earlier work, and what they get back is diluted.
Measured on the work Mac on 2026-12-12 and 2026-12-13 (issues 0017 and 0018):

- 82% of message text (326 MB of 397 MB) is text nobody wrote: instruction files repeated once per
  session, tool output, compaction summaries. It is stored as `user` messages and indexed like
  conversation. In the top 10 word-search results, 0 to 9 per query were such text.
- 68% of message rows (196,213) are empty tool markers, and 5,338 searchable rows are one event
  stored twice.
- The file is 9.92 GB. Conversations are 7% of it. The evidence store is 35%, sync bookkeeping
  35%, embeddings 16%.
- `studyloop doctor --fix` runs for many minutes inside one SQL statement.

The owner's priority is, in order: relevance of what a session gets back, lookups fast enough to
use inside a session, then size.

## What Changes

Phase 1 changes only data each machine derives for itself. No replicated table changes shape.
It still adds migrations, and sync refuses to run between machines on different schema versions
(`replication/policy.py::state`), so each syncing machine needs the release installed before it
syncs again, as with every migration.

- Give every message one label (`authored`, `brief`, `summary`, `tool_output`, `injected`,
  `marker`) in a local derived table. `messages` rows are not modified, because replica sync
  compares every column of that table between machines.
- Build the message full-text index and the embeddings from `authored` and `brief` text only, one
  entry per distinct text.
- Return each distinct text once, with a count and the sessions that hold it, chosen and filtered
  per occurrence by scope, project and recency. Keep an option that searches everything.
- Stop exporters storing one event twice. Existing stored-twice rows are kept.
- Apply the same idea to `memory_search`: index each distinct evidence body once and leave
  injected instruction text out. `context_evidence` rows are not modified.
- Report where a lookup spends its time and how long each doctor check takes. Bound a default
  doctor check to 10 seconds, move the whole-file integrity check to a deep mode, and read its
  result: today it is discarded, so the check cannot fail (issue 0019).
- Accept the change on the existing retrieval ruler, with a label audit and questions that probe
  the excluded labels, then retune result fusion on a frozen question set.

Phase 2 reduces size. The replica bookkeeping tables are not in the snapshot set that sync sends
(`replication/snapshot.py::TABLES`), so the first two items are migrations each machine runs for
itself. Only the third changes a table that travels between machines; the owner has ruled that
cross-machine release coordination is settled after everything else is in place, so it is last.

- Keep row bases only for the newest completed offer per peer and scope, which is the one the
  merge reads, and make stalled offers terminal. Of 2,435,919 row bases, 2,023,750 belong to
  offers the merge does not read (about 0.83 GB with the index).
- Rebuild composite-key bookkeeping tables as `WITHOUT ROWID` where a measurement on a copy shows
  a saving (their automatic indexes hold about 1.4 GB).
- Store each distinct evidence body once (521 MB of bodies repeat another row exactly).
- Compact the database once at the end, since freed pages are not returned to the file system.

Prototype of the phase 1 index changes, built read-only from the live database: full-text entries
289,227 to 73,595 and 593 MB to 114 MB; embedding chunks 385,134 to 111,855; vector sidecar
1,603 MB to 363 MB; vector search 287 ms to 61 ms.

## Non-goals

- Reading the current Kiro CLI session store. That defect is issue 0016 and is fixed separately;
  its reader must meet the "one event stored once" requirement added here.
- Deleting marker rows, stored-twice rows or injected rows from `messages`.
- Replacing message text with references inside `messages`.
- Collapsing `context_retention_origins` to one row per record: contributor rows are provenance.
- An approximate vector index. Exhaustive search over 112 k chunks measured 61 ms.
- Leaving SQLite or adding a server.

## Capabilities

### New Capabilities

- `session-search-index`: message labels, what is searchable, how results are deduplicated and
  filtered, the search-everything option, lookup timings, the evidence index, and how a change to
  any of these is accepted.

### Modified Capabilities

- `session-export`: an exporter stores one event once.
- `data-store-and-sync`: row-base retention and terminal offers, row storage of composite-key
  bookkeeping tables, distinct evidence bodies, and compaction after a bulk reduction.
- `health-and-diagnostics`: doctor reports and bounds the duration of each check, and the
  whole-file integrity check runs on request with its result read.

## Impact

- Code: `packages/agent-session-tools` (exporters, `migrations.py`, `retrieval.py`,
  `embedding_store.py`, `maintenance.py`, `tiering.py`, `sync.py`, `context/`, `replication/`,
  `eval/`) and `packages/studyloop` doctor checks.
- The message full-text index is filled by three triggers and four rebuild paths; all seven must
  apply the same rule.
- Data: phase 1 and the two bookkeeping migrations rebuild or prune local data on each machine,
  so no data has to be coordinated; the release still has to be on every machine before sync
  resumes. Storing evidence bodies once changes what is sent, and needs a backup before it runs.
- Deployment: the session tools on the work Mac are an editable install of the main checkout.
  Merging to `main` therefore applies new migrations to the live database on the next export.
- Decisions settled with the owner on 2026-12-13: row bases are kept for the newest completed
  offer per peer and scope; a default doctor check is limited to 10 seconds; the `memory_search`
  question set is written from a seeded random sample of `personal`-scope evidence and stays
  uncommitted until reviewed; the bookkeeping tables are local (established from the code).
- Evidence and council record: `docs/issues/0017-*.md`, `docs/issues/0018-*.md`,
  `docs/issues/0018-council/`, `docs/issues/0019-*.md`.
