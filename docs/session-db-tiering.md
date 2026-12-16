# Session-DB Tiering

How StudyLoop keeps every code-harness conversation forever without the
local database growing forever.

## Architecture

```mermaid
graph TB
    subgraph "Every machine (macOS / Ubuntu / WSL2)"
        HARNESS[Code harnesses + studyloop sessions] -->|"1. write (always local, never fails)"| HOT["HOT: ~/.config/studyloop/sessions.db<br/>working set · all operational reads<br/>prunable to N days"]
        HOT -->|"2. one-way mirror sync<br/>background, bound to this hot DB"| FULL["FULL: database.full_db_path<br/>the record · single-writer mirror"]
        FULL -->|"3. auto-snapshot + retention"| SNAP["snapshot_dir"]
        SEARCH["session-query search-cmd"] -->|always| HOT
        SEARCH -.->|"4. federated: ATTACH read-only<br/>when mounted, tag [full]"| FULL
        PRUNE["studyloop prune / focus set"] -->|"5. verify-then-delete<br/>REFUSES if FULL unreachable"| HOT
    end
```

| Tier | Path | Role |
|------|------|------|
| **Hot** | `database.path` (always local) | Spool + working set. Every exporter writes here unconditionally. All operational reads (`struggles`, `resume`, `now`, web, MCP). Prunable. |
| **Full** | `database.full_db_path` (e.g. external volume) | The record. Complete history, kept by the background `sync-full` as a single-writer mirror of this machine's hot DB: bound to it on the first sync, it receives whole sessions and the memory captured from them, never the hot DB's own replication, access or policy state. Read opportunistically by federated search; verification anchor for prune. |
| **Snapshots** | `database.snapshot_dir` | Point-in-time `VACUUM INTO` copies of the full DB, auto-created every `snapshot_interval_days` after a sync, rotated to `snapshot_retention`. Protect the record from corruption that sync would faithfully propagate. |

The full DB is **per-machine** and, since the mirror contract (ADR-0016,
2026-10-23), **single-writer**: it is bound to the everyday database that
first synced into it, and `sync-full` refuses to write anyone else's. Cross-
machine consolidation through `session-sync --tier full` is therefore not
available on the current schema: the legacy SQL path refuses any database
that holds captured memory (`replication/legacy.py`), and a second machine
writing into a bound full database would contradict the binding. `--tier
hot` (default) still moves the recent working set between hosts (prune-aware
— locally pruned sessions are not resurrected). What `--tier full` should
mean under the mirror contract is an open design item.

## Configuration

```yaml
database:
  path: ~/.config/studyloop/sessions.db          # hot — keep local
  full_db_path: /Volumes/<external-drive>/StudyLoop/DB/sessions_full.db
  snapshot_dir: /Volumes/<external-drive>/StudyLoop/Backups
  snapshot_retention: 7
  snapshot_interval_days: 7                      # 0 = manual only
  sync_mode: always                              # or: daily
  backup_dir: ~/.config/studyloop/backups        # hot maintenance backups
  backup_retention: 5
  backup_max_mb: 1024

hosts:
  macmini:
    user: alex
    sessions_db: ~/.config/studyloop/sessions.db
    full_db: /Volumes/<external-drive>/StudyLoop/DB/sessions_full.db  # for --tier full
    ip_address: {primary: 192.168.1.10}
```

Leaving `full_db_path` empty disables tiering entirely — everything
behaves as a single local DB.

## Key operations

```bash
session-maint sync-full         # mirror hot -> full (idempotent, locked; a refusal prints a reason code and the fix)
session-maint snapshot          # manual point-in-time snapshot of the full DB
session-maint fts-check --fix   # check/repair the FTS index invariant
session-maint compact SRC DEST  # rescue a bloated DB into a clean one
studyloop prune --days 30 --apply     # trim old, verified sessions from hot
studyloop focus set "python" "sql"    # set focus; pulls focus history, prunes stale
studyloop focus apply                 # retry deferred refocus data movement
session-query search-cmd "topic"      # federated (hot + full); --local-only to skip
session-sync sync HOST                # hot tier, prune-aware
session-sync sync HOST --tier full    # consolidate records across machines
```

## Safety invariants

1. **Writes never depend on a mount.** Exports land in the hot DB
   unconditionally; sync forwards to the record when the volume is there.
   The copy compares rows, not timestamps, so a week offline is caught up by
   the first sync after remount.
2. **Prune is mechanically unable to lose data.** A session is deleted
   only when the full DB holds the same id with a matching content hash
   and every one of its messages, and holds everything else `sync-full`
   copies from hot. Full DB unreachable → prune refuses.
3. **Learning tables are never pruned.** Tables with no link to a
   conversation (`study_progress`, `concepts`, `card_reviews`, ...) are never
   touched. Tables that do link to one — `study_sessions`,
   `teach_back_scores`, `parked_topics`, `study_notes`, `practice_attempts`,
   `knowledge_bridges` — *anchor* it: a session that owns any learner record
   is excluded from prune candidates and reported as `skipped_anchored`, so
   the conversation and its records leave hot together or not at all.
   Spaced repetition, mastery, the backlog and streaks never degrade.
4. **FTS is an audited invariant**: `count(messages_fts) ==
   count(messages WHERE content IS NOT NULL)`, checked on every
   `studyloop doctor` run. History: a non-idempotent export path once
   grew this index to 45GB (586 duplicate copies of 32MB of text), and
   `INSERT OR REPLACE` imports leaked orphans because SQLite's REPLACE
   does not fire delete triggers. Both paths are fixed; the doctor check
   catches any regression the day it starts.

## Failure behaviour

| Failure | Behaviour |
|---------|-----------|
| Volume unmounted at export | Export succeeds locally; sync skips; auto catch-up on next trigger |
| Volume unmounted at search | Silent fallback to local-only results |
| Volume unmounted at prune/refocus | Refuses / defers (`focus apply` retries) |
| Sync crash mid-run | Single transaction; rollback; next run redoes the same diff |
| Concurrent triggers | Lockfile serialises; losers skip |
| Full DB populated but never bound, or bound to another hot DB | `sync-full` refuses (`unbound_full` / `instance_mismatch`) and copies nothing; point `full_db_path` at a new file and keep the old one |
| Full DB corrupted | Restore newest snapshot, re-run `sync-full` |

## Restore procedures

**Hot DB lost** (disk failure, new machine): copy the record into place as the
new everyday database —

```bash
cp /Volumes/<external-drive>/StudyLoop/DB/sessions_full.db ~/.config/studyloop/sessions.db
studyloop doctor
```

— and keep working from it. Two consequences of the binding, until a rebind
exists (an open design item): the restored everyday database carries the full
database's own identity, not the one the full database is bound to, so the
next `sync-full` into that same full file refuses (`instance_mismatch`) —
point `database.full_db_path` at a new file, which the first run binds, and
keep the old one; and `studyloop prune` cannot trim the restored copy against
the old full file for the same reason (it would refuse before verifying). With
`sync_mode: always` the loss window is seconds — whatever the last background
sync missed.

**Full DB corrupted or lost:**

```bash
# Restore the newest snapshot
cp /Volumes/<external-drive>/StudyLoop/Backups/sessions_full_snapshot_<newest>.db \
   /Volumes/<external-drive>/StudyLoop/DB/sessions_full.db
# Refill the gap since that snapshot from the hot DB
session-maint sync-full
```

**Bloated DB (FTS duplication, historic bug):**

```bash
session-maint compact /path/to/bloated.db /path/to/clean.db
# verify counts in the output, then replace/retire the bloated file
```

## Standalone Lean Local Mode (No External Server)

Single-machine users without a NAS or second host can keep `~/.config/studyloop/sessions.db` compact on the current schema (51):

- **External-content FTS5:** `messages_fts` reads directly from `messages`, removing the duplicate text copy (`messages_fts_content`).
- **Conversation-only evidence FTS:** `context_evidence_fts` indexes `origin = 'conversation_message'` rows rather than megabytes of raw tool dumps.
- **Tool-output capping:** `database.max_tool_evidence_bytes` (default `2048`) caps raw tool arguments and outputs on ingest while keeping cited evidence and conversation messages untouched.
- **Local slimming & pruning:**

```bash
session-maint slim --dry-run                 # preview tool evidence capping + ledger compaction
session-maint slim --no-dry-run              # migrate to the current schema, compact, convert to auto_vacuum=INCREMENTAL
session-maint prune --days 90 --local --no-dry-run
```

`slim` caps at `database.max_tool_evidence_bytes` unless `--max-tool-bytes` is given, and compacts the file in place: other session tools that have the database open stay on the same file, and while another process is writing `slim` refuses and says so. It needs free space of about the size of the database for SQLite's write-ahead log, and as much again in the temporary directory.

`prune --local` skips undated sessions, learner-anchored sessions, and cited sessions by default, and records `local_retention_state.pruned_before` so subsequent `session-export` runs do not re-import pruned transcripts. Selection, deletion and the retention floor are one transaction. Its dry run opens the database read-only and does not migrate it.

## Optional PostgreSQL 17 + pgvector Hub

Multi-machine setups can optionally centralize history in PostgreSQL 17 with `pgvector` and `lz4` TOAST compression while each workstation keeps a lean 90-day local SQLite spoke. [Hub deployment](hub-deployment.md) is the runbook: the shipped compose file publishes the hub on `127.0.0.1` only, and another machine reaches it through an SSH local port-forward.

Set the hub URL without a password, as `database.hub_url` in `config.yaml` or `STUDYLOOP_HUB_URL` in `~/.config/studyloop/.env` (for example `postgresql://studyloop@127.0.0.1:5436/studyloop`); the password goes in `~/.pgpass` or `PGPASSWORD`.

```bash
session-sync hub init
session-sync hub push --full
session-sync hub pull --days 90
session-sync hub sync --days 90
session-sync hub status
session-sync hub search "kafka consumer lag"
session-sync hub prune --days 365 --dry-run
```

Two rules apply to every hub command:

- **Scope.** The hub carries only sessions whose scope is listed in `database.hub_allowed_scopes` (default `["personal"]`; `work` and `unclassified` are the other values) and the rows that belong to them. Push, pull, search, the counts in `status`, and prune all follow it. The scope comes from the local scope policy (`memory.projects`, applied with `session-context policy apply`), so project ids must mean the same thing on every machine that shares a hub. With no applied policy, or no project in an allowed scope, a hub command prints `Nothing sent to or read from the hub.` with the reason and exits 1. Rows that belong to no session (for example `card_reviews`) stay local, and `hub push` reports how many. The hub commands need the local database at the current schema.
- **Transport.** A hub URL whose host is not loopback is refused unless the URL itself carries `sslmode=require`, `verify-ca` or `verify-full`. The message names both remedies: the SSH local port-forward, or `sslmode=require` for a hub that has TLS.

Rows pushed before the scope rule existed stay on the hub; the rule hides them from pull, search, status and prune and does not remove them.

What a push or pull may replace:

- **Messages.** A pull never replaces the body of a message that exists locally; it fills only columns that are empty locally. A message scrubbed on this machine stays scrubbed.
- **Learner rows.** Session notes, learning metadata, study progress, parked topics and study notes are replaced, on the hub by a push and locally by a pull, only when the incoming `updated_at` is not older.
- **Retired objects.** Evidence, assertions, relations and owner records the hub records as retired are not imported by a pull.
- **Incremental push.** The watermark is the time the last push to this hub started. A session behind it is still sent when the hub's copy differs from a local copy that is not older. The first push to a hub, or to a hub URL that changed, is a full push.

Set `database.hub_auto_sync: true` in `config.yaml` to trigger an incremental push after `session-export`. When the hub is unreachable, the URL is refused or nothing is in scope, the export prints `Hub auto-sync skipped` with the reason and still succeeds.
