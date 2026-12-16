# Conversation memory, repair and sync

StudyLoop stores imported coding conversations in SQLite so an agent can find
earlier discussion and you can revisit how an answer was reached. The reliability
candidate improves capture, repair and configured sync. It is awaiting release
acceptance; these instructions describe the candidate checkout.

This is conversation history. A stored statement such as “the tests passed” is
still a statement from that conversation, not independent proof of validation.
Automatic arbitration and source-bound decision checks remain deferred.

## Install and check capture

Use the [setup guide](setup-guide.md) to install StudyLoop from source. The
existing installer registers skills and hooks for its supported mentor harnesses;
see [agent installation](agent-install.md#session-memory-and-automatic-export).
Then inspect the wiring and import the local transcripts:

```sh
studyloop doctor --category harness
session-export
session-query list --since last-7-days
```

The importer accepts `antigravity`, `antigravity_desktop`, `claude`, `codex`, `grok`,
`kiro`, `kirocrew`, `opencode` and `pi` as `--sources` values. For example,
`session-export --sources codex --sources claude`.
The `pi` importer also handles supported oh-my-pi archives. `kirocrew` is an
export-only source: KiroCrew's own transcripts (`~/.kiro/crew/sessions/*.jsonl`,
or `$KIROCREW_HOME/sessions/`, with compacted turns merged back from its
`archive/` segments) become searchable sessions, but KiroCrew is not a mentor
harness, so it has no adapter, installer link or study extraction. Its `tool`
rows are counted in the session metadata and not stored as messages.

Re-importing a session never destroys conversation text. Harnesses rewrite a
session's modified time on any touch, compact their own histories, and write
transcript files asynchronously, so a re-export can legitimately read fewer
messages than were captured before — or none at all. Every importer therefore
collects the new payload first and lets the shared commit path reconcile: it
removes only empty stale rows, refuses to drop a message that an evidence row
still cites, and records edited text as a further revision (carrying
`source_record_id`) rather than overwriting the original. The one exception is
a row an exporter names as superseded: the Kiro CLI importer stamps every
message with `kiro_source_position` and, on re-export, names the rows without
that stamp whose role and text a stamped row already holds and whose `seq` a
stamped row holds (copies left by the legacy SQL sync, numbered a few seqs
apart) so the commit path drops them. An unstamped row whose text no stamped
row holds keeps the compaction promise above and stays; a cited copy is
kept and counted. A re-export that reads
nothing is reported as `empty` and changes no stored message. One failing batch
is recorded in the `errors` count and does not stop the remaining batches or
sources.

The position-stamping scheme above is specific to kiro-cli's legacy sqlite
store (`~/Library/Application Support/kiro-cli/data.sqlite3`), which has no
native per-turn id. kiro-cli 3.x keeps sessions in `~/.kiro/sessions/cli/`
instead (one `<uuid>.json` + `<uuid>.jsonl` pair per session); the `kiro`
importer reads both stores under one source. The directory store's own
`message_id` is already a stable key, so its messages need no position
stamp or twin reconciliation. A directory-store session already exported by
KiroCrew (`agent_name` starting `kirocrew`, or `cwd` under `~/.kiro/crew/`)
is skipped to avoid a duplicate of what the `kirocrew` source already holds;
if the very same conversation id somehow exists in both kiro-cli stores, the
sqlite copy wins and the directory-store entry is skipped rather than merged.

kiro-cli 3.8 and 3.9 write to a third store, the workspace store: one
`~/.kiro/sessions/<workspace id>/sess_<uuid>/` folder per chat, holding
`session.json` and `messages.jsonl`. The same `kiro` importer reads it. A
learner's own `user` records and the `Say` replies become messages; Kiro's
hidden `Reasoning`, the `session_start` record (system prompt and steering) and
the notices Kiro writes as `user` records (marked `notification` or
`syntheticUserMessageReason`) are never stored. Each record's own `id` is the
message key, so an appended turn keeps the earlier messages' ids. A reply's
model is the one its own turn's reasoning names. A session in KiroCrew's
`agentMode`, or whose workspace is under `~/.kiro/crew/` or a
`kirocrew-workspace` folder, is skipped like the directory store's. An
unreadable line is skipped and counted in the session's
`kiro_session_unreadable_lines` instead of failing the session, because real
stores hold NUL-filled lines in the middle of long, otherwise good chats.

Grok Build import reads local `chat_history.jsonl` files with sibling
`summary.json` under `~/.grok/sessions/`, or the configured `GROK_HOME` sessions
directory. `session-export --grok-only` imports those files. Grok Build is also a
preview mentor harness alongside OpenCode and Antigravity CLI; the installer writes a
`SessionEnd` hook to `~/.grok/hooks/studyloop.json` (or `$GROK_HOME/hooks/`) that
runs that export when a session ends and skips a subagent's own teardown. Choosing a
Grok model through a gateway does not identify a conversation archive.

Antigravity CLI import reads `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl`,
one file per conversation; `session-export --antigravity-only` imports those files, with
`conversation_summaries.db` consulted (read-only) for each conversation's project path and
title. A separate, export-only source, `antigravity_desktop`, reads the same transcript shape
under `~/.gemini/antigravity` — Antigravity Desktop, a different application from the CLI.
`session-export --antigravity-desktop-only` imports it, but this reader has never been run
against a real Desktop install: it is built and tested only against the documented on-disk
layout. Desktop is also reported to sometimes leave a conversation's transcript empty; an
empty transcript is simply counted `empty`, not treated as an import failure, and cannot be
recovered. Antigravity IDE is a third, separate store that neither source reads.

Doctor checks executable, skill and hook configuration. A passing wiring check
does not prove the most recent session was exported. Verify a known recent
conversation with `session-query`. Desktop coverage depends on discoverable local
transcripts and the application's hook behaviour; consumer Claude Desktop is
not covered by the Claude Code integration, and Antigravity Desktop coverage
is unverified for the reasons above.

## Recover missing conversations

The default database is `~/.config/studyloop/sessions.db`; use the path configured
for your installation if different. Repair requires an existing database. On a
new installation, run the normal export first.

```sh
# Inspect first; this does not apply conversation changes.
session-repair --db ~/.config/studyloop/sessions.db

# After reviewing the report, back up and apply the repair.
session-repair --db ~/.config/studyloop/sessions.db --apply

# With unchanged transcripts, missing/changed counts should now be zero.
session-repair --db ~/.config/studyloop/sessions.db
```

Apply creates a private SQLite-consistent backup beside the database and merges
inside a transaction. Errors and identity conflicts block application. Keep the
backup until you have checked the recovered history. Each machine can recover
only transcripts available there; no parser can recover deleted original files
or certify that every cloud conversation is present.

This release uses schema 51 (`migrations.CURRENT_VERSION`); sync refuses any
database whose `user_version` differs, in either direction, so upgrade every
machine before syncing between them. Migration 48 is the shipped embedding
substrate: a chunked, content-hashed `message_embeddings` table kept aligned by
trigger, with an optional `sqlite-vec` sidecar index. Migration 49 adds guards
so the replica content generation can only advance. Migration 50 makes the
local store lean: external-content `messages_fts`, conversation-only
`context_evidence_fts`, configurable tool-output byte capping
(`database.max_tool_evidence_bytes`), and `local_retention_state`, so a
standalone single-machine database stays small and prunable via
`session-maint slim` and `session-maint prune --local`.
Migration 51 replaces the seven replica and retention guard triggers that
migration 50 rewrote with explicit definitions. Only the three that
`session-maint slim` and `session-maint prune --local` delete through are
lifted during a compaction, and the exemption is a row SQLite refuses to
commit, so a failed or interrupted compaction cannot leave them off.
Migration 51 also rebuilds `context_evidence_fts` from conversation rows on a
store where migration 50 left earlier tool entries in the index (more than
20,000 evidence rows).
The optional PostgreSQL hub (`session-sync hub`) carries only sessions whose
scope is listed in `database.hub_allowed_scopes` (default `personal`) and the
rows that belong to them; without an applied scope policy it sends nothing and
says why. The client refuses a hub host that is not loopback unless the URL
carries `sslmode=require`. A hub pull keeps the body of a message that already
exists locally and takes learner rows only when the hub's copy is not older.
`docs/hub-deployment.md` in the repository has
the loopback deployment and the SSH port-forward for other machines.
Rehearse upgrades and recovery on a disposable copy of a supported database
first.

Embedding is opt-in and offline: run `session-maint embed` to fill the
backlog (`session-maint embed-check --fix` audits and repairs it; `studyloop
doctor` reports the same state as `embeddings_alignment`). Once a database is
embedded, set `semantic_search.hybrid: true` in `config.yaml` (or export
`STUDYLOOP_RETRIEVAL_MODE=hybrid`) to fuse the semantic arm into
`session_search`/`session-query`. Every result's `retrieval_status.mode` is
`"hybrid"` when both arms ran and were fused, `"lexical"` otherwise (the
`note` field says why when hybrid was asked for but could not run). Until
`session-maint embed` has built the vector index, `session-db-mcp` and the web
server do not load the query encoder at all: search stays lexical and each
server process stays small instead of holding a model it cannot use. Once the
index exists, every later embedding pass (including the bounded one
`session-export` runs after each export) writes its new vectors into the index
as well, so semantic search keeps up with the table without another
`session-maint embed`; that command's final reconcile is then the repair path,
not the normal one.

## Find useful history

```sh
session-query search "database decision" --project "$PWD"
session-query show SESSION_ID
session-query context SESSION_ID
```

Replace `SESSION_ID` with an ID returned by search or list. Project aliases can
group known checkout paths.

Type the question the way you would ask it. Search plans plain language into
safe full-text terms (all terms first, then any term when nothing matches), so
a sentence containing "and", "or", a question mark or a backtick is searched,
not rejected. Only an uppercase `AND`/`OR`/`NOT` or the `fts:` prefix is
treated as explicit FTS5 syntax (`session-query search 'fts:"exact phrase" NOT
docker'`). Every result -- the CLI's JSON and the `session_search` MCP tool
alike -- carries a `retrieval_status` naming the plan, the terms and the
queries tried, and each row carries a `message_id` to cite, so an empty result
tells you what was searched instead of saying nothing. Inspect contrary advice and changed requirements;
the newest or most frequently repeated answer is not automatically the right one.
Agents should identify the relevant session and explain what remains unverified.

Project filters narrow results. They do **not** enforce a work/personal privacy
boundary. Do not give an agent access to a database containing material it may
not read.

### Configure the boundary

A fresh install's generated `config.yaml` sets `memory.default_scope:
unclassified` explicitly, so a new install can search and record from its
first session. To classify history as `personal` or `work` instead, edit
that key (or configure per-project roots) and see
[context-memory.md](context-memory.md#configure-the-boundary) for the full
`memory:` shape and `session-context policy apply`. If the boundary is ever
left genuinely unset (a hand-edited file, or an install predating this
default), every scope-dependent tool call and `studyloop` command reports one
structured `scope_unconfigured` diagnostic instead of a crash, naming the fix.

## Sync permitted databases

Only sync when each destination may receive the entire selected database.
There is no per-peer work/personal filtering in this candidate. A project filter
on a search command does not limit what sync transfers.

Configure the machines in the [hosts section](setup-guide.md#host-configuration)
and establish SSH access with verified host keys first. Install compatible tools
and run repair locally on each machine before reconciliation.

```sh
session-sync endpoints
session-sync all
# Or reconcile one configured peer:
session-sync sync macmini --reconcile
```

`all` pushes to every configured peer before pulling from every peer. It revisits
shared sessions to recover missing messages even when timestamps are unchanged.
Other peers are attempted after a failure, and any failed operation produces a
nonzero exit status. With more than two machines, another run may be needed to
distribute history first discovered during the pull phase.

Different nonempty messages are not silently overwritten. Sync reports the
conflict; explicit repair from a database snapshot can retain variants for review.
This does not promise identical databases after conflicting edits.

A session that `session-sync sync` leaves refused on both sides is a fork: each
machine's copy holds something the other lacks. `session-sync forks <peer>` writes
a decision sheet naming which machine holds the original file and whether either
choice loses your own text, and `session-sync resolve <peer> --keep peer` applies
the decision on the machine whose copy is discarded, without the permanent
tombstone a delete would leave. See
[Resolving a fork](troubleshooting.md#resolving-a-fork-forks-resolve-then-sync-twice).

## What remains outside this release

- Enforced work/personal boundaries and destination-specific permissions.
- Forgetting that propagates through peers, restore and derived indexes.
- Automatic decision arbitration and verified interpretation of evidence.
- A new standalone shared installer and comprehensive capture-health telemetry.

Deleting a row locally is not a distributed forget operation: another database,
backup or original transcript can bring it back. Exported Obsidian notes are also
separate copies. See the [CLI reference](cli-reference.md#agent-session-tools)
for commands and the [roadmap](roadmap.md) for the broader product boundary.

For the architecture behind this guide — one SQLite file holding three table
families, what each MCP tool reads, and which retrieval claims the measurements
do and do not support — see the decision record at
`docs/architecture/session-memory/README.md` in the repository (internal; not
published on this site).
