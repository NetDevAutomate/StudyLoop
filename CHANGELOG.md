# Changelog

All notable public changes to StudyLoop are recorded here.

StudyLoop is preparing its first pre-release. The public API and installation
experience may change before `1.0.0`.

## [Unreleased]

### Added

- **`studyloop uninstall`:** removes StudyLoop from a machine in one command. It prints a plan
  first (`--dry-run` stops there), then removes the hooks, MCP servers, steering mandates,
  status line, scheduled sweep, agent definitions and skills for every supported harness, with
  or without the source checkout, and last the two uv tools. A link is removed when it leads
  into a StudyLoop `agents/` tree, whichever checkout made it; a file or directory that only
  carries a StudyLoop name is moved to `~/studyloop-uninstall-<time>/kept/`, not deleted. Your
  data is kept unless you pass `--purge-data`, which first writes a checked copy of
  `sessions.db`, `review.db` and `config.yaml` and removes nothing if that copy fails.
  `--backup-db` takes the copy without a purge, and a purge keeps
  `~/.config/studyloop/backups/` unless `--purge-backups` is given. The command exits 1 and
  names what is left when anything of StudyLoop's remains.
- **Lean local SQLite storage (schemas 50 and 51):** `messages_fts` uses external-content
  storage (`content='messages'`), so message text is stored once. `context_evidence_fts` indexes
  only `origin = 'conversation_message'` rows. `session-export` caps non-conversation tool
  evidence at `database.max_tool_evidence_bytes` (default `2048`). `local_retention_state` stops
  exports re-importing locally pruned transcripts. Migration 51 also rebuilds the evidence index
  on a store of more than 20,000 evidence rows, where migration 50 left the old tool entries in
  place. This release uses schema 51, and replica sync refuses a peer on another schema version,
  so upgrade every machine before syncing between them.
- **`session-maint slim` and `session-maint prune --local`:** `slim` migrates to the current
  schema, caps oversized uncited tool evidence at `database.max_tool_evidence_bytes` (or
  `--max-tool-bytes`), compacts the replication ledgers and retention origins, and switches
  SQLite to `auto_vacuum=INCREMENTAL`. It compacts the file in place, so other session tools that
  have the database open stay on the same file; while another process is writing it refuses and
  says so. `prune --days N --local` removes old sessions without a NAS or external mirror; it
  keeps undated, learner-anchored and cited sessions, and selects, deletes and records its
  retention floor in one transaction. Both are dry runs until `--no-dry-run`, and a dry run
  neither migrates nor writes.
- **Optional PostgreSQL 17 + `pgvector` hub (`session-sync hub`):**
  `session-sync hub init|push|pull|sync|status|prune|search` under the `agent-session-tools[hub]`
  extra, with an optional push after `session-export` (`database.hub_auto_sync: true`) that never
  fails the export. The hub carries only sessions whose scope is listed in
  `database.hub_allowed_scopes` (default `personal`) and the rows that belong to them. Without an
  applied scope policy nothing is sent, and the command says why and exits 1. The client refuses
  a hub host that is not loopback unless the URL carries `sslmode=require`; `localhost` counts
  as loopback only when it resolves to loopback addresses. A pull keeps the body of a message
  that already exists locally (it may have been scrubbed since the hub received it) and does not
  import what the hub records as retired. Notes, learning metadata, study progress, parked topics
  and study notes move in either direction only when the incoming copy is not older. An
  incremental push also sends a session whose hub copy differs from a local copy that is not
  older, and the first push to a hub is a full one. The deployment is
  `docker/hub/docker-compose.yml`, published on `127.0.0.1`; see `docs/hub-deployment.md`.
- `session-export --kiro-session sess_<uuid>` exports a single Kiro CLI chat. Kiro passes
  the chat's id to its hooks, so a stop hook can export the chat that just replied in a fraction
  of a second instead of scanning every Kiro session on the machine; the scheduled sweep still
  runs the full export and the semantic index. The full Kiro scan is also faster: it no longer
  re-reads the KiroCrew sessions it skipped last time unless they changed (a 44,000-session
  machine went from about 14 s to under 5 s).
- The learning tier's recording writers (`log_topic`, `log_struggle`, `record_teachback`,
  `record_plan_learning`) now have a scripted-learner acceptance test that drives a real study
  session on each of the seven supported harnesses and checks the writers actually fire -- not
  just that each harness's instructions name them -- part of issue #38's verification stage. It
  is opt-in (`just testacc`), run by the maintainer with real harness logins, and not part of the
  test suite a contributor runs by default.
- Antigravity CLI (`agy`) is now a preview harness: `studyloop study --agent antigravity` starts a
  mentor session without writing anything to your global Antigravity settings, and
  `session-export --antigravity-only` brings its conversations into session memory and search.
  Antigravity Desktop conversations can also be imported for search, though that reader has not
  yet been run against a real Desktop install -- it is built and tested only against fixtures of
  Google's documented on-disk layout, so treat it as unverified for now. Desktop is also known to
  sometimes leave a conversation's transcript empty (a reported persistence bug); that is counted
  as an empty session, not an error, and is not recoverable. Gemini CLI and the Antigravity IDE
  are still not supported.
- `session-sync push`/`pull`/`sync` now show live progress on stderr (never stdout) while a
  run is working: the current phase, "scope k of n", the local export's current table and
  row count, a sealed row/byte count, a staged transfer's bytes-sent-of-sealed, and, while
  waiting on the remote peer, `remote: <operation>` with the age of its last heartbeat. It is
  shown only on a real terminal; set `STUDYLOOP_SYNC_PROGRESS=1` to force it on (e.g. when
  piping stderr to a log) or `=0` to force it off. Each phase also shows the last measured
  duration of that same step, if one was recorded on this machine.
- `session-sync status [--db PATH] [--json]` now also reports whether a structured sync run
  currently holds this database's run lock: pid, command line, current phase, elapsed time and
  time since its last update, without ever blocking; `--json` prints just that.
- `push`, `pull` and `sync` take `--retries` (default 2; 0 disables): after either optimistic
  refusal a crossed run can legitimately hit ("Sender access changed during snapshot
  selection", "Accepted snapshot changed before release"), the whole exchange is re-run on a
  new connection, announced on stderr, instead of failing outright (`docs/issues/0013`).
- `studyloop install sweep [--uninstall]` schedules a full `session-export` every two hours as
  the safety net for what the stop hooks miss. On macOS it writes and loads the launchd agent
  `~/Library/LaunchAgents/com.studyloop.export-sweep.plist` (`StartInterval` 7200, `RunAtLoad`
  off, `--lock-timeout 600`, logs under `~/.local/share/studyloop/logs/`) with
  `launchctl bootstrap gui/$UID` (falling back to `launchctl load`) and retires a hand-made
  `com.sessionweaver.export-sweep` job where it finds one;
  on Linux it writes and enables the systemd user units
  `~/.config/systemd/user/studyloop-export-sweep.{service,timer}` (`OnBootSec` 15 min,
  `OnUnitActiveSec` 2 h, `Persistent`). Re-running it changes nothing when the definition is
  current and loaded. `studyloop doctor` gains an `export_sweep` row under `harness`: a
  hand-made job still installed or a stale definition warns and names the command, no sweep
  is informational.
- `session-sync forks <peer>` writes a per-peer decision sheet of the sessions sync leaves
  untouched on both machines. For each one it says which machine holds the original file,
  whether one copy's text contains the other's, and whether any of your own messages would be
  lost whichever side is kept, with excerpts no longer than one line, and it writes two id
  lists ready for `resolve`.
- `session-sync resolve <peer> --keep peer` removes this machine's copy of a refused session so
  the peer's copy arrives on the next sync, without the permanent tombstone a delete would
  leave. It refuses when the copy has notes, tags, learner records or citations, or when this
  machine still holds the original file and the next export would bring the copy back.
- `session-sync peer add <name> --scope <scope>` sets a memory peer up in one command: it makes
  the dedicated replica key, pins the other machine's host key, adds the grant to `config.yaml`
  (your comments are kept and the previous file is saved beside it), and then logs in to the
  other machine with your ordinary SSH to add its half, including the `authorized_keys` line that
  limits the key to replication. A host key is pinned without asking only when your own SSH
  already trusts it. When it cannot reach the other machine it prints the one command to run
  there. Running it again changes nothing that is already in place.
- `session-sync peer check <name>` tests a peer step by step (grant, key, host key, address, local
  database, connection, negotiation), stops at the first step that fails and prints the fix, so
  a rejected key, a changed host key and a missing forced command no longer look the same.
  `--debug` on `session-sync push`, `pull` and `sync` runs the same checks before the transfer
  and shows OpenSSH's own log when one fails. The check sends no session data.
- `session-sync push <hostname>` finds the machine in a host inventory under `memory.sync`
  (`username`, `db_path` and `hosts.<name>.ip_address.primary`/`secondary`) and runs the
  structured replication protocol. It tries the primary address and falls back to the secondary
  when the primary does not answer on the SSH port. The SSH user can be set at the top, per host,
  in the peer's `ssh.user`, or with `--user` on `push`, `pull` and `sync`. Each machine's `db_path` must name the
  database StudyLoop actually uses there, or replication is refused; a remote `db_path` is set
  on the remote machine, never from the sending side. Each peer still needs its explicit
  `memory.sync.peers` grant (scopes, key and known-hosts file). The host key of an inventory
  host is looked up under its peer name (`HostKeyAlias`), so one known-hosts entry covers both
  addresses.
- `session-export` imports KiroCrew transcripts as the export-only source `kirocrew`
  (`--sources kirocrew`, `--kirocrew-only`). It reads `~/.kiro/crew/sessions/*.jsonl` (or
  `$KIROCREW_HOME/sessions/`), merges compacted turns back from the `archive/` segments, stores
  the `user` and `assistant` rows with KiroCrew's own durable row ids, keeps the `tool` row count
  in the session metadata, counts metadata-only cron stubs as `empty`, and skips unchanged
  transcripts on incremental runs. KiroCrew is an autonomous agent built on kiro-cli, not a mentor
  harness, so the six-harness contract is unchanged: it has no adapter, installer link or study
  extraction, and the parity guard now pins the export-only set alongside the harness set.
  `session_search`/`session_list` and `studyloop doctor` admit the new label.
- `session-sync push <endpoint>` now falls back to the endpoint's `secondary` IP when the
  `primary` one refuses or times out. The reachability probe only looked for a hung `ssh`, so a
  primary that failed fast was reported as reachable and the fallback never ran.
- `session-maint fix-perms --remote` runs the `ssh <endpoint> chmod 600 <remote db>` it previously
  only printed, once per configured sync endpoint (BatchMode, 10 s connect / 30 s total), one
  result row per endpoint with a classified reason (unreachable / permission / timeout / missing);
  a failed host never stops the sweep and the exit is non-zero at the end. Off by default.
- `session-maint fix-perms` also tightens the backup and snapshot directories to 0700 when this
  user owns them (reported per directory; `--dry-run` honoured).

- `session-maint delete --days N --confirm --forget-learner-records` also deletes the old
  sessions that hold learner records (study sessions, teach-backs, parked topics, notes), and
  those records with them, after listing what it will destroy by table. It still needs
  `--confirm`, goes through the same tombstone as every other delete so the next export cannot
  bring the sessions back, and refuses on a database that has not been migrated.
- `session-maint fix-perms [--dry-run]` makes existing snapshot, backup and vector sidecar
  files owner-only (0600) and reports counts; copies made before they were created owner-only
  kept the umask's 0644.
- `session-maint delete --allow-unmigrated` runs the pre-41 delete anyway, with a warning that
  the deletion can be re-imported by the next export.
- `--bind ADDRESS` on `studyloop web` and `studyloop study` serves the dashboard on one
  address this machine has -- a Tailscale or other VPN address, where the tunnel encrypts
  the traffic -- instead of every interface, behind the same password gate `--lan` had.
  An address the machine lacks, or a wildcard (`0.0.0.0`, `::`), is refused with the
  addresses it could find. The server also keeps listening on `127.0.0.1`, so
  `studyloop drill`'s result hop and the browser on this machine work as before. The
  setup guide's second-device section now leads with an `ssh -L` tunnel, then `--bind`.
- `studyloop web --show-url` prints the sign-in address of the dashboard your study
  session started -- token included -- for when the tab was closed and the address
  printed at start has scrolled away. It refuses plainly when no server is up.

- Optional learning modules (issue #53). `studyloop module new <id>` scaffolds a module -- a
  directory of data with one offline drill -- that passes `studyloop module check`, the
  conformance check with seventeen quotable rules (`MC001`-`MC017`, `--json` for CI).
  `studyloop module add <path>` installs a conforming module from a local path as an immutable
  snapshot recorded in `modules.lock.json`; `module list` and `module remove` manage it. Nothing
  is fetched from the network and no module code is ever imported or run as a library.
- `studyloop drill setup|check|cleanup <module>/<deck>/<task>` runs one phase of an installed
  module's drill: one script plus literal arguments, without a shell, in a scratch directory with
  an environment built from scratch. Every phase shows the exact command and the script's
  checksum and asks before running -- there is no `--yes` -- and the result is printed with one
  line saying whether the mentor in your running session was told.
- A drill's check result reaches the mentor in your live study session as one bounded block
  labelled as data (never as an instruction), on both the browser terminal and the ACP path;
  when it cannot be delivered the CLI says why (`Mentor not told: <reason>`), never silently.
- A **Labs** entry in the Web UI sidebar, present only while a module is installed. It lists each
  module's drills by deck and task -- prompt and success criteria, never hint, solution or mentor
  notes -- and **Start drill** starts your study session for that drill (or joins the one already
  running) and shows the commands to run in your terminal; **Cancel drill** leaves the session as
  it was. Nothing runs from the browser.
- `studyloop doctor` reports each installed module's declared prerequisites (`docker`, `kind`,
  `kubectl`) and their versions; it installs nothing and creates no cluster.
- The documentation site gains the shipped **Module contract (v1)** page -- layout, manifest,
  drill fields, how a phase runs, Labs -- with an "Adding a module" checklist, and the CLI
  reference documents `module` and `drill`.
- A twenty-page **Contribute** section of the documentation site, modelled on the Terraform AWS
  Provider contributor guide: a numbered start-here path (environment, debugging), one page per
  kind of change (CLI command, web route and UI, MCP tool, doctor check, harnesses and agents,
  content pipeline, documentation), the testing tiers, and the process pages — changelog, pull
  requests with the branch / commit / PR-title naming standard and eight worked examples from
  real history, issues and prioritisation, AI usage — plus a developer reference (code map,
  conventions) and two proposal pages that say plainly the module contract and module index are
  at design stage. Every command a page shows was run first and is pinned by a drift test
  (`test_contributor_guide_drift.py`); a pull-request template carries the five review questions.
- A first-contribution walkthrough, source-code map and testing cookbook with runnable Python
  and Playwright examples. An optional-topic-module proposal explains the boundaries for
  Kubernetes drills and a possible registry; no plugin runtime or registry is introduced.
- The `now` engine's recommendation can carry one passive **first move**
  (issue #30). On a low-energy day, the sit-with proposal names one tiny
  action on the deferred milestone — *Open “Advanced Sql 4H” from Complete Sql
  Databases Bootcamp — the match is the phrase “window function” — and read
  for ten minutes, nothing more* — naming a lesson only when the Course
  Explorer index matches the milestone's own concepts, and stating the course
  and the matched concept so a lexical match can be judged from the sentence;
  when nothing matches it names the milestone and says why (*no indexed lesson
  mentions “window frame” yet*). A plan-related active primary carries the same
  move as a warm-up into itself (*… then start the repair* / *the review* /
  *the milestone*), never on recall. CLI `now` prints `First move:` beneath the
  door; the Today card shows the line with an **Open the lesson** control that
  opens the lesson in the Course Explorer beside the current view; Body Double
  and Study Session carry the move and the control from the picker into the
  live session, and the Today card's **Start →** now hands the Study picker the
  action's topic, energy and move (it used to hand it nothing). The move
  belongs to the material it arrived beside: editing or re-picking the topic,
  a hand-off during a live session, or rejoining another session never shows
  it under different material. Proposal only — the companion says nothing
  about it. The no-plan payload is byte-identical.
- A standalone `studyloop-study-notes` Agent Skill with per-lesson Markdown and
  section-overview templates, source/enrichment attribution, and explicit
  Obsidian-only, xTiles-only, and linked dual-destination workflows. Installed
  separately through the skills CLI, not by `studyloop install agents`; its
  guide is published on the docs site as *Lesson Study Notes*
  (`docs/study-notes-skill.md`).
- The mentor writes to the learning tier (issue #38, item 1 of the
  learning-tier plan). A `record_teachback` MCP tool records a teach-back
  score through the same validator the `studyloop teachback` CLI uses (the
  CLI now delegates to it; its messages are unchanged), so a mentor session's
  teach-back reaches tomorrow's recommendation instead of stopping at the
  conversation. One `agents/shared/recording-protocol.md` carries a
  machine-readable trigger table naming exactly the four append-only writers
  (`log_topic`, `log_struggle`, `record_teachback`, `record_plan_learning`);
  every harness definition and the built live persona name the same four,
  and parity tests pin the names, the protocol hash and the absence of any
  new pre-approval — recording stays prompt-per-call on every harness, by
  owner decision. Scheduling mutators never fire from the protocol. A
  child-process isolation guard proves the four writers land nowhere outside
  the sandbox database. Owner decisions 1–5 are recorded in the plan (#34).

### Changed

- **Project status:** the README now says that development is ad hoc for the foreseeable
  future and that improved session monitoring is in progress, to be integrated when finished.
- The legacy-sync refusal (`Legacy SQL sync cannot transfer scoped or source-grounded memory`)
  no longer says the structured path is "not yet exposed" in this build. It names the path that
  carries protected context -- the structured replication protocol, selected when `memory.sync`
  names the peer and `session-sync push <peer>` is given that name rather than a `user@host:path`
  -- so a learner refused on a current-schema database can see what to configure instead of
  reading the refusal as a missing feature.
- `session-maint sync-full` keeps `database.full_db_path` as a one-way mirror of the everyday
  database, bound to it on the first run, and copies whole sessions together with the memory
  captured from them (never this machine's own replication, access or policy state), so
  `session-maint prune` can remove verified old sessions from a current database; a repeat run
  copies nothing, and when the copy cannot be made safely it prints a reason code and the fix.
- `studyloop study` and both web start doors now say `STUDYLOOP_AGENT=<value> is not a known
  harness (known: …)` when the variable names an unregistered harness, instead of the generic
  "No AI agent found"; the unset case is unchanged.
- The LAN address printed for a second device is discovered the same way by `studyloop study`
  and `studyloop web` (`studyloop.web.lan_hosts.candidate_lan_hosts`); the launcher no longer
  prints a hostname that resolves to loopback (`127.0.1.1`) when a routable address exists.
- `studyloop doctor`: each row's repair is now `fix_command` (an exact command) and `fix_note`
  (prose), shown as the command in backticks with the note beneath; `--json` carries both plus the
  derived `fix_hint` for existing consumers.
- Tests: the docs-drift check now covers `README.md`, `CONTRIBUTING.md` and every top-level
  `docs/*.md` page (447 fenced command examples, 26 YAML blocks, up from 300 / 18); both branches
  of the MCP launch command are pinned; the readiness-scaling tests reach the loaded conftest
  through a shared helper and the suite proves the conftest is executed once.

- `session-maint delete --days N` says what it keeps. Sessions older than N days
  that hold learner records were already kept; the `--days` help now says so,
  and the final line reports how many were deleted and how many were kept and
  names the flag that would delete them, instead of reporting that no old
  sessions were found when every old session was kept.
- `session-maint delete` refuses a database older than schema 41 (no tombstones: the next
  export would re-import what was deleted) and names the migration to run first.
- Body Double is for anything you are doing, and a live session is the
  agent's screen. The **Focus** card is gone from Body Double: it listed the
  three most recent study topics with an "at capacity" chip above the picker
  and the terminal, which read as a limit on what could be body-doubled (the
  activity field was always free text). The three-topic rule is unchanged where
  study threads start, and committed focus is managed with `studyloop focus`;
  notes taken in Body Double are filed under the activity. While a session is
  live the view's heading and big timer step aside: the session strip carries
  the activity, the Pomodoro (time, Start/Pause/Resume, Break) and **End
  session**, the console fills the rest of the window, and Capture folds to one
  row beneath it — its Note and Park tabs open it, and ending the session gives
  back the layout you had. The floating Park-a-thought button and Pomodoro
  widget step aside during a live Body Double session (the `P` shortcut still
  parks), because they covered the terminal's last line and the End button.
  Measured at 1440×900 before the change, the terminal started 432px down the
  page and ran below the window.
- The `openspec/` tree is no longer listed in `.gitignore`. Seventy-eight
  tracked, load-bearing files lived under an ignored path, so every new spec
  or archive file was invisible to `git status` and skipped by `git add -A`.
  The `herdr-ghostty-multiplexer-transport` change is archived as deferred
  (the owner's 2026-09-05 decision, unchanged: tmux stays the production
  default, herdr an experimental opt-in) with its five open tasks closed as
  not built and its spec deltas deliberately not merged — they modified
  requirements no main spec contains and describe a wterm selector and a ttyd
  fallback the tree has since retired. The July e2e/MCP archive's four open
  tasks are reconciled against the tree (all four were built the same day
  their "not done" notes were written), so `openspec validate --archived
  --all` is green for the first time since the release guard was added.
- `session-sync push`/`pull`/`sync` no longer always re-read and re-check a
  scope's whole content a second time at release: when nothing in it has
  changed since it was prepared, the already-prepared copy is sent instead.
  Any real change still falls back to exactly the same full re-check as
  before, so a raced or edited row is refused exactly as it always was
  (`docs/issues/0014`). The live progress line (`docs/issues/0013`) now also
  says whether a release was reused or re-exported.
- The database schema is now version 49. Migration 49 adds three guards on
  `context_replica_content_state` so the replica content generation can only
  advance: a lower or equal value, a delete and an `INSERT OR REPLACE` are
  refused with "Replica content generation can only advance", "... cannot be
  removed" or "... cannot be replaced". The migration runs on first use and
  changes no data. Sync refuses a peer on a different schema version, and a
  process started before the upgrade refuses the upgraded database, so update
  every machine and restart long-running tools such as `session-db-mcp`.

### Deprecated

- `--lan` on `studyloop web` and `studyloop study` is deprecated and is removed in the
  next release: it serves on every interface of every network the machine joins, in
  cleartext. Use `--bind ADDRESS` with one address. Until removal `--lan` behaves as
  before, prints a deprecation line and its security caveats, and cannot be combined
  with `--bind`.
- `session-maint archive` is deprecated. It copies only sessions and messages into a
  separate file that nothing in StudyLoop reads. The supported way to move old
  sessions out of the everyday database is `session-maint sync-full` and then
  `session-maint prune` (both need `database.full_db_path`). That is not a
  drop-in replacement: `sync-full` mirrors whole sessions, with the memory
  captured from them, into the full database, and `prune` removes from the
  everyday one only the sessions it has verified there and keeps any session
  that holds learner records. `sync-full` carries the whole context tier as of
  this release, so `archive` will be removed in the release after this one;
  until then it prints this notice and otherwise behaves as before.

### Fixed

- A staged `session-sync` transfer may now carry 2,000,000 rows (was 1,000,000). Every transfer
  carries the scope's complete projection, and a `personal` scope of 1,160,374 rows (239,493
  messages, 237,905 message-to-evidence links, 673,052 evidence rows; 1.67 GB raw) was refused
  with "Snapshot exceeds transfer limits" before any row moved, with the 4 GiB byte bound under
  half used. One connection carries a whole `sync`, a staged body each way, so its budgets rise
  with the row bound: 8,192 requests (was 4,096) and about 8.25 GiB (was 4 GiB, the size of one
  staged body). Both ends enforce the bounds, so peers must run the same release. This raises the
  ceiling and does not remove it: the offer manifest's 128 MiB bound holds about 1.3 million
  objects, which a scope reaches at roughly 2.2 million rows.
- The "Snapshot exceeds transfer limits" refusal now names the bound, the value reached and the
  table that reached it, for example `(rows 1,160,370 > 1,000,000 at context_evidence)`. The
  totals run across every table read so far, so the last table on the progress line was not the
  one that crossed the bound.
- `session-maint slim` and the search-index repair no longer fail on a database that holds
  messages with no content. The repair indexed every message, the check expected only those with
  content, and a slim stopped with "FTS integrity check failed after slim rebuild" after it had
  trimmed the evidence and before it compacted the file. The repair now indexes the same rows the
  database indexes as messages arrive.
- A web study session whose agent prints a message and exits straight away now shows that
  message. The terminal could end the session before it had read the agent's last output, so
  an agent that could not start (not signed in, a bad option) left an empty terminal with no
  reason on it. It happened about one time in six on Linux.
- `session-sync push`, `pull` and `sync` now explain a peer that refuses to start. When the
  other machine had no grant for this one, a different `db_path`, an unapplied project policy
  or no forced command, the transfer failed with "Replica frame or connection byte limit
  exceeded", which pointed at nothing. It now lists what to check on the peer and names
  `session-sync peer check`, as it already did when the peer simply hung up.
- `studyloop install sweep` prints each file it wrote on one line. In a narrow terminal a long
  path used to be wrapped in the middle of a word, so it could not be copied.
- `session-export` now imports the Kiro CLI chats that kiro-cli 3.8 and 3.9 write. Those
  versions keep each chat in its own folder under `~/.kiro/sessions/` (a `session.json` and a
  `messages.jsonl`, grouped by workspace), a third place the Kiro importer never read, so no Kiro
  chat started on or after kiro-cli 3.8 reached the session database. Your own messages and
  Kiro's visible replies are imported, each reply with the model that wrote it; Kiro's hidden
  reasoning, its system prompt and the job and workflow notices it writes into the chat are not.
  Tool calls and their results are kept as evidence, not as conversation. KiroCrew's sessions
  are still left to the `kirocrew` source, including the ones it runs under its
  `kirocrew-workspace` folder in Kiro's default mode. A damaged line in the middle of a chat no
  longer loses the whole chat: it is skipped and counted, and the rest is imported.
- `session-export` now imports kiro-cli 3.x sessions again. kiro-cli moved from a sqlite
  database (`~/Library/Application Support/kiro-cli/data.sqlite3`) to one `<uuid>.json` +
  `<uuid>.jsonl` pair per session under `~/.kiro/sessions/cli/`, and the Kiro importer kept
  reading only the sqlite tables, so every session after the switch was silently never captured
  (a learner's daily-driver harness went 22 days without a single exported message before this
  was noticed, issue #49). The importer now reads both stores under the one `kiro` source: a
  session's `Prompt` text becomes a user message, an `AssistantMessage`'s `text` blocks become
  the assistant's reply (joined in order when there is more than one; its hidden `thinking` is
  never exported), and `toolUse`/`ToolResults` records contribute tool-call evidence rather than
  conversation text. A session already exported by KiroCrew's own transcript store is skipped
  here so it is not imported twice, and `studyloop doctor`'s `export_freshness` row no longer
  carries the special-case probe this gap needed; its per-harness age listing stays.
- Two `session-sync` runs against the same database no longer refuse each other with "Sender state
  changed after negotiation" or "Accepted snapshot changed before release". A new
  per-database lock now serialises a whole `push`/`pull`/`sync` run (and a whole `serve`
  connection): an initiator waits for it up to `--lock-timeout` seconds (default 900, new on
  `push`, `pull` and `sync`), and `serve` refuses instead of waiting when it is busy, so two
  machines syncing to each other at the same moment back off and retry instead of deadlocking
  (`docs/issues/0012`).
- A `session-sync` connection no longer dies when this side runs a long local operation. The
  client now writes a heartbeat frame every 15 s for the life of the connection (the mirror of
  the server's heartbeat during an operation), the server reads past those frames, and a
  request resets the client's deadline when it is sent, so only the far side's silence counts
  against the 120 s idle deadline. Before, a `pull` whose local commit took fifteen minutes
  ended "Replica connection deadline exceeded" after the commit had succeeded, both sides'
  deadlines having expired in the silence, and the acknowledgement never reached the sender
  (`docs/issues/0011`); any local digest walk over two minutes failed the same way. A write to
  a pipe the far side has closed now raises the connection-ended error instead of a raw
  `BrokenPipeError`. Both ends must run this release: an older server refuses a client
  heartbeat as an invalid request.
- A sealed `session-sync` metadata packet (an offer with its object manifest, an acceptance, a
  receipt, a control batch) and the wire frame that carries it are now bounded at 128 MiB
  (`MAX_METADATA_BYTES`), separate from the 32 MiB snapshot body. An offer names every object a
  staged body carries, about 100 bytes an entry, so the shared 32 MiB bound refused a
  368k-object `personal` scope with "Replica metadata exceeds transfer limit" although the
  manifest was within its 1,000,000-entry rule. Both ends enforce the bound; peers must run the
  same release.
- A refused `session-sync` request now names its reason. When the far side raises a
  `ReplicaError` (a fixed literal such as "Peer instance changed; managed reconciliation is
  required" or "Snapshot exceeds transfer limits"), `serve` carries that text in the
  `ok: false` envelope and the client prints `Remote replica refused <op>; no completion is
  claimed: <reason>`. Before, the server sent `null`, exited 1 silently and the client
  discarded its stderr, so a refused bind left no trace on either machine. Any other
  exception type still yields the bare line: its text may name a path or a value. Old peers
  send `null` and old clients ignore the field, so mixed versions keep working.
- A staged `session-sync` transfer may now carry up to 4 GiB of raw content (was 1 GiB). A
  sender with no acknowledged basis for a peer (first exchange, or a peer re-bound after its
  replica identity changed) ships the scope's complete projection in one staged offer, and a
  `personal` scope of 991 MB (246 MB messages, 745 MB evidence bodies) was refused with
  "Snapshot exceeds transfer limits" before any row moved. Both ends enforce the bound, so
  peers must run the same release. Staging is an on-disk store; the bound limits disk, not RAM.
- The Claude Code, Codex and Kiro export hooks now pass `--lock-timeout` a few seconds under
  their harness's hook timeout (Claude Code 25 s under 30 s, Kiro 8 s under kiro-cli's 10 s
  default, Codex 15 s under 20 s), so an export queued behind another `session-export` gives
  up with its one-line reason and the dated `FAILED exit=1` line in
  `~/.config/studyloop/export-hook.log` instead of being killed silently when the hook times
  out. The Codex hook also moves from the `>/dev/null 2>&1 || true` PATH command under a 3 s
  timeout -- which killed exports mid-write (its runs take up to 5 s) and hid the fact -- to
  the same pinned, logged command the other two run, under a 20 s timeout. `studyloop install
  agents` and `studyloop doctor --fix` rewrite an already-installed hook in place (the command
  and the hook timeout; every other byte of `~/.claude/settings.json` and `~/.codex/hooks.json`
  stays), and the doctor flags a hook without the flag or with a stale timeout.
- A `session-export` run its harness killed no longer leaves its capture attempt `started` for
  ever (`session-context health` showed `incomplete_attempt` for that harness until the next
  run). The next run of the same harness on the same machine records every older unfinished
  attempt as `failed` with `error_class: interrupted`, in the same transaction as its own
  `started` row; attempts of other machines or other harnesses are never touched. `health`
  counts them per harness as `interrupted_attempts` and says what `incomplete_attempt` means.
- `session-export` no longer dies with a `database is locked` traceback when another export
  (the Claude Code, Codex or Kiro stop hook's, or the launchd sweep's) is writing at the same
  time. Exports of one database now queue behind each other on a lock file beside it
  (`sessions.db.lock`), a waiting run says which export it waits for, and the database
  connection waits the same `--lock-timeout` (default 120 s, as `session-maint embed`) for
  writers the lock file does not cover. A lock still held at the deadline is one line naming
  the writer and exit 1, with the batches already committed kept. Before, the connection gave
  up after sqlite3's 5 s default.
- Semantic search no longer lags the table by however long it has been since the last
  `session-maint embed`: once the vector index exists, every embedding pass (the export hook's
  included) writes its new vectors into the index too. On a work machine the index had fallen
  150k vectors behind in a week and the next `session-maint embed` spent ten silent minutes
  catching up; that reconcile is now the repair path and usually a no-op.
- The embedding alignment check (run by `session-maint embed`, `embed-check`, `studyloop doctor`
  and the export hook) hashed every message once per chunk row instead of once per message;
  on a 264k-row table it took 17 s and ate most of the export hook's 20 s embedding budget.
  It now hashes each message once (about 1 s).
- `session-maint embed` no longer crashes with `database is locked` when the export hook that
  runs after every Claude Code or Kiro turn is writing at the same time. It now waits for the
  other writer (`--lock-timeout`, default 120 s) and, if the lock is still held, says which
  process to look for and exits 1 with the batches already written kept.
- A Kiro CLI conversation that continued after its project directory was renamed is now
  exported in full instead of stopping at the old directory's last message; its project path
  is the newest directory.
- `session-export` of a Kiro CLI session no longer keeps a twin of each message left by the
  pre-November SQL sync. Those copies carried no position metadata and sat on a `seq` the
  current exporter also writes, often a few seqs below the row with the same text, so every
  re-export kept both. A re-export now drops an unpositioned row when a positioned row in the
  same session holds the same role and text and a positioned row holds the unpositioned row's
  `seq`, and keeps the positioned rows and their ids. An unpositioned row whose text no
  positioned row holds, including prose that kiro-cli compaction shifted onto a reused `seq`,
  and any row whose `seq` is empty are kept as before. A copy that an evidence row still cites
  is left in place and counted; `session-export` prints the count as `copies:` when it is not
  zero. Existing data needs `session-export --kiro-only --full`: the default incremental
  export skips a session whose source has not changed, so the rule never runs on it.
- `session-sync push` no longer aborts with `Sender access changed during snapshot selection`
  because another local process (a `session-export` hook, an open harness's `session-db-mcp`)
  wrote to the database while the push was selecting what to send. The sender reads its whole
  selection inside one SQLite read transaction, so the body it sends is always one consistent
  state of the database; it now only aborts when the access state changes (a scope, grant,
  retirement or policy change), or when a write touches the rows of the accepted offer itself
  (`Accepted snapshot changed before release`), and a body written after the selection travels
  with the next push rather than being reported as already shared. Pushing no longer needs every
  harness session closed on the sending machine; the receiving side still compares its full state,
  so a `pull` into a machine with open harness sessions can still abort (`docs/issues/0005`).
- `session-db-mcp` no longer costs about 1.4 GB of wired memory per open harness session on
  Apple Silicon. The encoder that embeds a search query loaded its weights onto the GPU (MPS),
  whose allocator reserved a ~1 GB graphics region per process that could neither be compressed
  nor paged out; each Claude Code or kiro-cli session runs its own copy, so six sessions held
  several gigabytes for a model that encodes one short string per search. The query encoder now
  loads on the CPU: the measured footprint of one server after twenty searches drops from
  1623 MB to 400 MB, the weights become a file mapping that every copy shares, and the
  embeddings are numerically identical (cosine 1.0). Bulk embedding in `session-maint embed`
  still uses the GPU where there is one.
- `session-db-mcp` and the web server no longer load the query encoder at boot on a database
  that has no vector index (no `sessions.vec.db` beside it, or an index with no vectors, which is
  every machine that has not run `session-maint embed`). The semantic arm cannot run without the
  index, so the boot-time warm bought nothing and cost about 300 MB per open harness session; the
  measured footprint of one server after twenty searches drops from 385 MB to 81 MB. The warm now
  reports `disabled` with the reason, a search on such a database stays lexical without
  constructing the encoder, and a database with a populated index still warms at boot so the
  first search does not pay the load.
- `session-sync push` and `pull` between two machines that an earlier legacy SQL sync had already
  copied sessions between no longer fail as a whole. The push was refused at commit
  (`Divergent sessions identity`, 212 of 284 shared sessions differed only in exporter-derived
  columns) and the pull at acceptance (`Offer is unavailable in the configured boundary`, 45 Claude
  Code subagent copies stored under a dash-encoded, non-absolute `project_path` no root can match).
  Merge rule, decided with the owner and recorded in `docs/issues/0003` and `0004`: a receiver's
  `sessions` row advances to the incoming one only when it is an information subset of it (same
  id, source and `project_path`; every receiver value NULL, the column default or equal; every
  receiver `metadata` key present with an equal value, except the exporter cache key
  `fingerprint`), and a shared message advances only when its id, session, role and text are
  identical (the sender's `seq`/`model`/`timestamp`/`metadata` are taken as one export). No
  timestamp and no claim by the sender decides anything; nothing only the receiver holds is
  discarded, and a shared three-way basis still takes precedence. A session this machine has never
  classified, whose `project_path` is not absolute and whose copy passes the same subset test,
  adopts the sender's classification as an `explicit` assignment with a `context_scope_audit` row
  (`peer:<name>`); `allowed_scopes` and the refusal of already-classified sessions are unchanged.
  Refusal is now per session with a count: the refused session, its messages and native rows stay
  untouched on both sides while the rest of the transfer commits; the receipt (contract v4) carries
  `refused_sessions` and the basis keys of the refused rows (hashes of ids the sender itself sent),
  which the sender validates against its own basis and drops from it, so a refusal on one transfer
  can never become the shared basis that lets the next transfer in the other direction take the
  peer's copy unexamined. The receiver lists the identities in its own output only, and the
  `unchanged` entry repeats the count while nothing changes. The two genuine forks found
  (`pdf_by_chapters`/`notebooklm_pdf_by_chapters`, `tmp/archive/ubunutu`), one codex subagent session
  whose header differs both ways (`git_branch` on one machine, the re-import's metadata on the
  other) and seven sessions whose
  message text a newer exporter rendered differently are listed for a hand decision.
- When a memory peer hangs up before answering, `session-sync push`, `pull` and `sync` no longer
  stop at "Replica connection ended before a complete response". The error names the peer and the
  address it reached, and lists what to check on that machine: a StudyLoop version with the
  structured replication protocol, the `authorized_keys` forced command running
  `session-sync serve --peer <this machine>`, its reciprocal `memory.sync.peers` grant, and that
  its `db_path` names the database its StudyLoop uses.
- `session-sync push macmini` (any bare host name) on a machine without `memory.sync` no longer
  shows the legacy-sync refusal that blames a remote path you never typed. It now says the name
  is not a configured memory peer and that `memory.sync` is missing from your config file. The
  `user@host:/path` form is still refused for databases that hold captured memory. A bare name
  that an old `hosts`/`endpoints` entry still owns keeps that refusal, which now ends by naming
  the `memory.sync` entries to add.
- **Session start no longer writes to `~/.claude/settings.json`.** Every session (and every
  test that set one up) added a `projects[<dir>].hasTrustDialogAccepted` entry there to
  pre-accept Claude Code's workspace-trust prompt. Claude Code keeps workspace trust in
  `~/.claude.json` and ignores a `projects` map in settings.json, so the entries did nothing
  and grew the file without bound (4,039 entries, 602 KiB on one host). The write is removed
  for every harness; existing entries can be dropped with
  `ccs fix --only foreign-projects --apply`.
- Structured `session-sync push <peer>` no longer loses the receipt of a transfer the receiver
  committed. A receiver spends minutes committing a large first body (187 s for 700 MB) and the
  protocol carried nothing meanwhile, so the sender's idle deadline fired with the receiver still
  working; the body landed but the sender never recorded it. The server now writes a heartbeat
  frame every 15 s while an operation runs, and the client reads past heartbeats as progress. A
  peer that goes silent for the full deadline still fails.
- Structured `session-sync push <peer>` no longer fails a healthy first transfer with "Replica
  connection deadline exceeded". The wire's 120 s deadline was a budget for the whole connection,
  set when it opened; a first content transfer streams hundreds of 4 MiB chunks over ssh and was
  cut off at about 45 s with both peers still answering. The deadline is now an idle timeout: it
  bounds how long a peer may go silent, and an exchange that keeps moving is bounded by the byte
  and request limits instead.
- Structured `session-sync push <peer>` accepts an offer that names more than 100,000 objects.
  The manifest check applied the snapshot body's row bound even though the body itself may be
  staged at up to 1,000,000 rows, so a 134,738-object database was refused with "Invalid replica
  object manifest". Offers are now checked against the staged bound (and, as before, the 32 MiB
  packet bound); control batches keep the smaller bound they page at. The error names the count
  and the limit.
- Structured `session-sync push <peer>` no longer refuses a whole scope because a parked topic
  or study note points at a study session from before record ownership existed. In an entirely
  unassigned database the read path shows such legacy rows, and a new parked topic may reference
  one, but the replication projection carries learner rows only through their owner rows, so the
  owned child travelled without its parent and the sender's own closure check stopped the
  transfer ("Learner study dependency is absent"). A child is now carried only when its parent is;
  until the parent is claimed, the child stays local and everything else in the scope replicates.
  The unowned parents are the rows the projection already reports in its legacy counts.
- Structured `session-sync push <peer>` no longer stalls for the whole run on a large database.
  The sender's content projection constrained both columns of `context_native_message_sources`'
  composite key with `IN (SELECT …)`, and SQLite answered that with one index search driven by
  both IN-operators, probing the cross product of the message and evidence id sets (2.5e10 pairs on
  a 190k-message database: over 30 minutes without finishing). The second column is now a
  correlated `EXISTS`; the same selection takes 0.1 s. A regression test pins the plan on the real
  schema with id sets large enough that the cross-product plan cannot finish inside its budget.
- `just spec-check` and CI's `spec-check` job pass again. The release gate's deferral marker in
  an openspec change's `.openspec.yaml` is now `x-deferred:` (was `deferred:`): the OpenSpec
  validator rejects keys it does not know, `--strict` turns that warning into a failure, and the
  strict run covers active changes, so the job had been red since the key was added. OpenSpec's
  `x-` prefix is reserved for tool-specific metadata; `OPENSPEC_VERSION` moves from 1.14.1 to
  1.16.0, the first release that documents and honours it. The convention is now written down in
  `docs/contributor-conventions.md`.

- `session-maint sync-full` re-syncs a session whose transcript grew since the last sync. The old
  copier detected change by `sessions.content_hash`, which no exporter ever writes, so a re-export
  with new turns was never copied again; the mirror compares the session's messages and file
  references in both directions.
- Annotation retirements (a retired note, tags or learning record) now reach the full database as a
  permanent control, so a record you retired in the everyday database is not resurrected from the
  archive by the next sync.
- Study sessions started from the web dashboard get the real Socratic mentor again. Since
  2026-09-14 every web-started focus session, on every harness, received a placeholder mentor
  (four lines: no Socratic engine, no progress tracking, no MCP tools, no wind-down) because the
  dashboard's `focus` mode had no persona file and the launcher fell back in silence. Sessions
  started from the CLI (`studyloop study`) were unaffected. `focus` is now served the study
  persona, and a mode with no persona file logs one warning naming the mode and path.
- The mentor a launched session receives now knows how to look up your history before teaching:
  both served personas carry the session-start memory recipe (`session_search`, `memory_search`,
  `get_concept_context`, each with its CLI fallback for a harness whose MCP server is not
  connected). Codex sessions, which have no steering file, had never been told.
- The wind-down's second-brain offer reaches launched sessions: the study mentor offers once to
  publish when `studyloop brain status --json` says publishing is supported, follows the xTiles
  wind-down skill when that provider is connected, and otherwise says nothing about either. The
  co-study companion makes the same offer only at energy above 4, within 30 minutes, and in place
  of its forward anchor, never as a second close-out.
- Session export is stated once, consistently: every harness's StudyLoop hook exports the
  conversation at session end, and the mentor runs `session-export` itself only if you ask or the
  hook is reported missing. The steering mandate, the OpenCode and pi definitions and both
  personas said this three different ways (the mandate and two definitions ordered a manual export
  at every wrap-up). The personas also cite the shared protocol files where they are installed
  (`~/.agents/shared/`), falling back to the checkout when the hub is absent.
- The legacy-sync refusal (`session-sync` to a peer without the structured protocol, and the
  `studyloop focus` data movement) now names the `context_*` table(s) that triggered it
  ("Protected rows found in: context_evidence."), so a learner can tell captured evidence from a
  deletion marker or a parked-topic board layout. The protected set is unchanged: every
  current-schema export writes evidence rows the legacy copier would drop.
- Scrubber: a private key cut off at the front and flattened onto one line (`<b64> <b64> -----END …
  PRIVATE KEY-----`, with or without a PGP `=XXXX` checksum, glued or spaced) is redacted whole;
  only the END armour used to go.
- `session-maint prune` ages a session by its newest known timestamp
  (`COALESCE(updated_at, created_at, MAX(messages.timestamp))`, the same rule as `delete`); a Kiro
  v1 conversation with no `updated_at` is no longer "older than N days" however new it is, and
  sessions of unknown age are kept and counted.
- `session-maint delete`, `session-context forget --apply` and `prune` no longer refuse on a
  pre-existing orphaned row elsewhere in the database ("Purge violated a database dependency"); the
  dependency check is scoped to what the purge changes, pre-existing orphans are reported by table
  and left in place, and a dependent the schema does not cascade is still refused with its table
  named.
- Backup, snapshot and full-tier directories are created owner-only (0700); a directory that
  already exists keeps its mode.
- Scrubber: a PGP private key flattened onto one line with its `Version:`/`Comment:` headers is
  redacted whole; a flattened cut-off key loses every body run, not only the first; `ghp_`/`gho_`
  tokens of 36-255 characters are redacted whole (they were matched at exactly 36); redacting a
  text with thousands of armour lines is linear (20,000 lines: 1.25 s to 0.02 s).
- `session-maint delete` on a database older than schema v5 removes the deleted messages'
  full-text index rows, so a search no longer finds the deleted session.
- `session-maint sync-full`, `prune` and `snapshot` print a legacy-sync refusal as a `❌` line
  and exit 1 instead of a Python traceback.
- A sessions database last written by an older release could never reach the
  current schema. `init_db`'s legacy reconciliation adds every final-shape
  column to the tables that already exist *before* the migrations run, and
  three migrations then `ALTER TABLE ... ADD COLUMN` the same column
  unguarded: v37 (`practice_attempts.topic`/`concept`, so any database at
  v24–v36), v32 (`context_session_projects.assignment_kind`, v31) and v44
  (`context_capture_runs.withdrawn`, v34–v43). The ALTER failed with
  `duplicate column name`, the whole sequence rolled back, and because the
  reconciliation's own ALTERs had already auto-committed, every later
  `migrate()` — `session-maint embed`, `session-export`, any `studyloop`
  command — failed the same way with `user_version` stuck (a v30 database
  reported "Migrating database from version 30 to 48 … duplicate column
  name: topic"). All three now check for the column first; databases already
  left in that state migrate on the next run. A test replays a database
  stopped at every schema version through `init_db`, and the same database
  after the old reconciliation touched it through `migrate()`, so an
  unguarded ALTER cannot ship again.
- A database stopped at exactly v5 in rollback-journal mode failed to migrate
  with `cannot change into wal mode from within a transaction`: the
  pragma-only v6 migration was executed inside `migrate()`'s `BEGIN
  IMMEDIATE` as the first statement, before any page was dirty, where SQLite
  refuses it instead of ignoring it. Pragma-only migrations now run only
  after the commit, where they already had to be re-applied to take effect.
- `session-maint embed` and `session-maint embed-check` work on a database an
  older release last wrote. Both read the embedding table migration 48 created
  without migrating first, so a database still at an earlier schema (one
  machine's was at v30) stopped with `OperationalError: no such column:
  e.content_sha256` instead of embedding. They now bring the schema current on
  open, as `session-export` already does, and a migration that refuses to run
  is one `❌` line and exit 1 rather than a traceback.
- The MCP/web query-encoder warm read its model pin from the wrong database
  under `session_db` or `STUDYLOOP_DB`: `_pinned_db_model` took
  `database.path` straight out of `load_config()` instead of going through
  `get_db_path`, so both overrides were skipped and the warm pinned itself
  to the default-path `sessions.db` — the learner's real one from inside a
  unit test (one machine's is pinned to `all-mpnet-base-v2`, which is how
  `test_load_indicator`'s warm test failed there), and never the one
  searches use under either override. It now resolves the database the way
  every other reader does, and the `agent-session-tools` test conftest
  mirrors the repo-root `STUDYLOOP_DB` isolation it already mirrored for
  `STUDYLOOP_STATE_DIR`, so a package-rooted `pytest` run cannot reach the
  real database either.
- The semantic layer's missing-runtime hint names the venv that raised it and
  a command that fixes that venv (#46). `embedding_store.INSTALL_HINT` was the
  literal `uv tool install 'agent-session-tools[semantic]'` everywhere it was
  printed — the warm's failure detail (the web header chip's tooltip),
  `session-maint embed`, `doctor` — but that installs into
  agent-session-tools' own tool venv, which is almost never the interpreter
  that raised the error (`studyloop web` runs in the `studyloop` tool venv, a
  developer's `session-maint` in the workspace `.venv`), so following it
  changed nothing. The hint is now computed from the interpreter's prefix and
  from where this package's own source lives, each venv judged by evidence:
  one of the two installer-managed tool venvs (`studyloop`,
  `agent-session-tools`, direct children of uv's tool dir) gets
  `cd <checkout> && ./scripts/install.sh --tools-only`, the checkout's own
  `.venv` gets `cd <checkout> && uv sync --all-packages --group dev --extra
  semantic`, and any other interpreter gets `uv pip install --python <prefix>
  '<checkout>/packages/agent-session-tools[semantic]'` — with an explicit
  placeholder when no checkout is known, since the package is not published.
  Verified on a venv with neither runtime: `doctor` warned, the hint's
  command was run verbatim, the re-check passed.
- `agent-session-tools[semantic]` declares what the ONNX query-encoder path
  imports directly — `onnxruntime`, `tokenizers`, `huggingface-hub` (#46).
  The default `auto` backend resolves to ONNX for `bge-small-en-v1.5`, and
  those three used to arrive only through `kokoro-onnx` in `[tts]`, so `[all]`
  worked by coupling and `[semantic]` alone failed at `onnxruntime is not
  installed`. A contract test scans the semantic layer's source for its
  third-party imports and fails if the extra stops declaring one.
- `studyloop doctor` reports a missing semantic runtime as a warning, not an
  info, wherever a surface resolves to hybrid (#46). The check probed
  `sentence_transformers` as a proxy for "the extra is installed" — not what
  the ONNX path imports — and reported *info: semantic layer not installed;
  does not apply* even when the web and MCP surfaces were resolving to hybrid
  and silently falling back to lexical search. It now resolves the backend
  first, probes that path's own modules (`embedding_store.RUNTIME_MODULES`),
  names the missing ones and the surfaces affected, and carries the
  venv-correct hint; with no hybrid surface it stays an info.
- `scripts/council/run_council.py` finds the gateway key again when the
  proxy's `.env` holds a 1Password reference (`LITELLM_MASTER_KEY_REF=op://…`)
  instead of a literal `LITELLM_MASTER_KEY`: the reference is resolved with
  `op read`, and a failed resolution is a clean exit naming the reference and
  the CLI's reason, never the key.
- Three order- and machine-dependent test failures are deterministic:
  `test_artefact_fetch` no longer inherits the `HF_HUB_OFFLINE=1` the warm
  writes process-wide (six cases reported `offline_skip` whenever a retrieval
  test ran first), the virgin-HOME scope test supplies a `tmux` stand-in (a
  `mise` shim on PATH cannot resolve its tool under a scrubbed HOME, so the
  CLI exited on the multiplexer message before the scope check), and the
  `agent-session-tools` conftest restores `HF_HUB_OFFLINE` after every test.
- Ending any Kiro session could overwrite the learner's `study-mentor.json`
  with a stale copy. The Kiro adapter swaps a generated agent file onto
  `~/.kiro/agents/study-mentor.json` for a terminal session, backing up what
  was there, and its teardown restored that backup unconditionally — but
  teardown also runs after ACP sessions, which launch the separate
  `studyloop` agent and never swapped anything, so a backup left by a
  crashed session weeks earlier was restored over whatever the learner had
  since installed (a 17 Sep backup against an 11 Oct installer symlink on one
  machine). Setup's crash recovery had the same flaw. A backup is now
  restored only over StudyLoop's own swapped-in file (a regular file whose
  `prompt` is `file://…/studyloop-…`) or an empty slot; anything else is left
  alone and the obsolete backup is discarded with a warning. The backup also
  preserves a symlink as a symlink, so `studyloop install agents`' link into
  the repo survives a session instead of coming back as a regular-file copy.
  `agent_launcher` carried a second copy of the swap logic for its tests; it
  now delegates to the adapter.
- Every web session start, Kiro ACP sessions included, edited the learner's
  `~/.claude/settings.json`: `setup_session_dir` pre-trusts the session
  directory in Claude Code's user settings so a *Claude* session is not
  blocked by the workspace-trust prompt, and skips that for any other named
  harness — but both web start routes called it without naming one, which
  keeps the historical unconditional pre-trust. Every session directory is a
  new path, so the "already trusted" short-circuit never applied and the file
  was rewritten on each start (2,810 `projects` entries, 546 KB, on one
  developer machine). Both routes now name the starting harness; a Claude PTY
  session still pre-trusts its directory. Found by the dogfood test's
  real-home write guard once that test could reach its teardown.
- Every web Kiro ACP session start failed with a bare `Could not start (500)`
  on kiro-cli 2.29.0, the server log ending in `_RpcError: subprocess exited
  before responding`. The child had not exited: kiro-cli emits
  `_kiro.dev/commands/available` notifications of ~74 KB per line during
  `session/new` (the more agents installed, the longer), and `ACPTransport`
  read stdout with asyncio's default 64 KiB `readline()` limit, whose
  `ValueError` the reader loop took for end-of-stream, failing the pending
  `session/new`. The subprocess pipes now carry a 16 MiB line limit, an
  over-long frame is logged and dropped (the stream resyncs at the next
  newline) instead of ending the session, and the pending-request failure
  message says what is actually known (`agent exited with code N` vs `agent
  stdout closed … process still running`). A handshake failure now raises a
  typed `ACPHandshakeError` naming the stage and carrying the agent's stderr
  tail, and `POST /api/session/start` turns it into a structured 500 (`error`,
  `agent`, `stderr_tail`, `repair`) and aborts the study-session record —
  previously the exception escaped unhandled and the record stayed open.
- The live-Kiro dogfood test (`test_web_acp_dogfood_kiro.py`, opt-in via
  `-m live_kiro`) could not run to a verdict. Its server launch inherited the
  pytest process's scope-less test config and was refused 409
  `context_scope_unavailable` before any agent ran; it now classifies its
  child explicitly. Past that it hung without end: the module carries the
  `live_kiro` marker, not `e2e`, so the conftest hook that grants e2e modules
  300 s never applied and pyproject's unit default of 60 s (SIGALRM) fired
  inside the test's own 180 s wait — landing in Playwright's dispatcher
  greenlet and killing it, after which every sync Playwright call
  (`page.close()`, `context.close()`) spun forever against the dead greenlet.
  The module now carries `pytest.mark.timeout(720)`, above its own deadlines.
  Its permission auto-allow had also never fired (it read a
  `pendingPermission._request_id` field the console does not set) and ran
  only during the persona turn, while Kiro asks permission for tool calls
  during the answer turn too; both phases now answer prompts through the
  console's own `_selectPermissionOption`. The answer budget is 300 s, since
  the real agent runs its session-start protocol (several tool calls, each a
  permission round-trip) before answering, and a timeout now reports the
  console's state instead of a bare "120000ms exceeded". First green run:
  48 s. The server it spawns also wrote each session's directory (`CLAUDE.md`,
  the `studyloop` wrapper, IPC files) into the developer's real
  `~/.config/studyloop/sessions/`: the test keeps the real `HOME` on purpose
  (Kiro's auth and the installed `studyloop` agent live there), but the
  module-scoped server fixture starts before the conftest's per-test
  `STUDYLOOP_SESSION_DIR` isolation applies, so the server inherited no
  override. The launcher now gives the server its own throwaway session dir,
  as every other spawned server already gets from `_isolated_child_env`.
  Found by the conftest's R-49d real-home guard on the first run after the
  fixes above (nine `acp-sql-*` directories had accumulated).
- The first CI run on `main` after the module-contract and contributor-guide
  work (`2844b16b`) went red in three places, none of them the shipped code:
  - `test (3.13)`: 68 failures and 15 errors, all `No module named pytest` /
    `No module named 'studyloop'` from subprocesses. The contributor-guide drift
    test executes four fenced `uv run studyloop …` commands in a fresh
    environment that dropped the `UV_PYTHON` `setup-uv` exports, so `uv run`
    resolved its interpreter from `.python-version` (3.12), found the job's
    3.13 `.venv` disagreeing, and did what it does: `Removed virtual environment
    at: .venv` -- the venv the suite was running from -- then failed the
    recreation offline. Every later test that shelled out to `.venv/bin/python`
    or the `studyloop` console script failed. The test now pins `UV_PYTHON` to
    the interpreter the suite runs on, so the venv is never recreated under it.
  - `test (3.12)` and `(3.13)`: `test_missing_core_tool_refuses_before_consent…`
    deletes the fake `docker` to model an unresolvable core tool, but the fake
    tools' scratch PATH keeps `/usr/bin:/bin` and `ubuntu-latest` ships a real
    Docker at `/usr/bin/docker`, which resolved instead and carried the drill
    through consent to exit 0. That test now narrows PATH to the fake bin dir
    alone (nothing may run in it anyway). Reproduced locally with a second PATH
    dir holding a `docker`: old test fails with CI's exact assertion, fixed test
    passes.
  - `audit` and `audit-full`: pip-audit advisories published since the 28 Sep
    lock -- pyjwt 2.13.0 (15), urllib3 2.7.0 (3), virtualenv 21.1.0 (4),
    sentence-transformers 5.2.3 (1) and fsspec 2026.2.0 (1). `uv.lock` moves
    exactly those five (plus virtualenv's `python-discovery`), holding
    sentence-transformers below 6; both audit commands are clean and the full
    unit suite is unchanged on the new lock.
  - `e2e`, Labs journey phase 7: the fake harness agent treated the delivered
    `practice_check` block as the learner's answer to its one generic-bank
    question, graded it correct, printed `DONE` and exited -- ending the session
    whose live state file the phase's replay check reads next (reproduced
    locally in 6 s: `last_release.reason = "session ended"`). The fake agent now
    acknowledges a line carrying the `<<<studyloop:practice_check` sentinel
    (`FAKE-AGENT NOTED: practice_check result received`) and never grades it;
    a unit test pins the spelled-out sentinel to the product's constant.
  - `e2e`, three dev-terminal keyboard tests: `_mount_terminal` pretends a
    session exists (no PTY child, the socket closes 1008) and nothing told the
    server, so this release's server-side-ended detection asked
    `/api/session/state`, was told no session was live, and the Study view
    honestly left its live layout -- hiding `.xterm-mount` under the click
    (`element is not visible`; deterministic locally in isolation). The helper
    now writes the matching `session-state.json` first, as the reload test
    already does, so the server reports the session the mount pretends to have.
  - `test (3.12)`: the job's 25-minute `timeout-minutes` cancelled the default
    suite at 98 % on the last two pushes while `(3.13)` finished in 20 and 24
    minutes -- the suite grew past the budget, nothing hung. The job now has the
    `e2e` job's 40 minutes.
- The three Kiro agent files are installed as copies, not links. kiro-cli
  rewrites an agent file it loads -- the legacy `hooks` object becomes the
  array form, the `toolsSettings` denylist regexes become `permissions.rules`
  globs -- and through the installer's links that rewrite landed in the
  repository's `agents/kiro/studyloop.json` and `study-plan-architect.json`
  on 2026-10-12, both in one second: seven manifest tests red, and the migrated
  denylist carried a bare `*` (every shell command denied) where
  `curl .* \| bash` had been. The copy keeps that rewrite on the learner's
  machine; a re-run of `studyloop install agents` refreshes a migrated copy from
  the shipped definition (no `.bak`, it is StudyLoop's own file by name), still
  backs up a foreign file at the same path, and `--uninstall` removes only
  ours. The directories beside the files (`shared/`, `study-mentor/`,
  `study-plan-architect/`, skills) stay links, so every `file://` resource
  resolves as before. Run `studyloop install agents --tool kiro` once to replace
  an existing link.
- The `voice-tts` OpenSpec specification described the architecture that was
  deleted, not the one that shipped: it required browser-side Kokoro via
  `transformers.js` and forbade any server-side synthesis for the web path,
  the exact inverse of the `/api/tts/*` server tier. The web-path requirement
  now specifies the server tier (host synthesis, the `server-openvox →
  web-speech → silent` ladder, 503-on-unreachable, the `openvox_*`-only key
  split, English-only voices, the `Kokoro (server)` badge label) and states
  that `tts.backend` governs the terminal/CLI/MCP surfaces alone. Alongside
  it, `docs/voice-output.md` had the key split backwards ("`tts.backend` is
  not CLI-only") and named raw tier ids the badge deliberately no longer
  shows; it now describes the server tier's key split and the badge labels.
- A Body Double or Study Session tab that was mid-session when the agent
  exited or `studyloop web` was restarted no longer stays stuck in its live
  layout — a Pomodoro timer, an End button and a dead console, with no way to
  start a session short of reloading the page. The console now tells the view
  that owns it when the session has ended under it (the server's stopped frame,
  or a lost connection that `/api/session/state` confirms is a lost session),
  and the view returns to its picker with the activity still typed in and a
  one-line reason above it ("Your session ended: the connection to the server
  was lost (was studyloop web restarted?)"). On an agent exit the console also
  hangs up at once, so the server frees the slot immediately and the next
  Start is not refused for a session that has already finished. Covered by ten
  console unit tests and five browser journeys against the real server.
- Web voice plays again. From 2 September the page's security policy
  (`default-src 'self'`, no `media-src`) refused the `blob:` URL every
  server-voice utterance plays through, so the badge said **Kokoro (server)**,
  the speech server answered every request, and nothing was heard. The policy
  now allows `media-src 'self' blob:`, for media only. A new browser test fakes
  the speech server's answers, so CI checks that the audio actually plays; the
  only earlier test needed a running speech server and so never ran in CI.
- When the speech server sends audio that the browser will not play, a notice
  now says so and stays up for 8 seconds. The refusal used to be silent, which
  made a browser-side problem look like a dead speech server.
- A slow but healthy speech server keeps the server voice. The page gave
  `/api/tts/health` 2.5 seconds, and OpenVox's own model list takes 1.2 to
  2.7 seconds, so about one page load in five fell back to system voices with
  the server up. The budget is now 8 seconds; a server that is not running
  still fails at once.
- The web header is one line of controls on the brand's centre line.
  **Voice**, **Theme**, **Font** and **Size** each have a visible label, set
  above the control and out of the layout, so every control is the same 32px
  height and sits on one centre line; the voice picker matches the other
  pickers instead of a smaller 12px style. The voice-engine badge ("System
  voices", "Kokoro (server)") is a coloured dot and small text beside the Voice
  label, yellow when something other than the host's Kokoro is speaking; it
  never had a style, so it rendered as large bold text in the middle of the
  header. At a 1024px tablet width with the semantic chip showing, the controls
  wrap instead of running 75px past the window.
- CSS and JavaScript are revalidated before a browser reuses them
  (`Cache-Control: no-cache`, answered with a 304 when unchanged), like the page
  itself. They were sent with no Cache-Control, so after an update a browser
  could pair the new page with a days-old stylesheet or script.
- `studyloop doctor` no longer gives advice that is wrong or leads nowhere:
  - `project_aliases` is no longer called inert. Session search reads it
    (`PROJECT_ALIASES.md`), and deleting it as the row advised would have cut
    `--project` searches off from every aliased path.
  - Grok Build's definition is checked against the repo-root `AGENTS.md` it
    shares with Codex, instead of "No manifest entry for grok".
  - The xTiles row says whether the wind-down skill is installed and which
    harnesses register an `xtiles` MCP server; the offer can only appear in a
    session connected to one.
  - A stale `export_freshness` row lists every harness's own age, instead of
    naming only the newest message across every harness (which hid a 22-day
    Kiro gap behind Codex's fresher one).
  - The Kokoro model-files row appears only for `tts.backend: kokoro`, the one
    backend that reads them, and says they download on first use.
  - "Obsidian export disabled" says it means the session-memory export
    (`obsidian.export_enabled`), which is independent of `second_brain`, and
    how to turn it on.
- Web (ACP) Kiro sessions run StudyLoop's own `studyloop` agent. They started
  `kiro-cli acp` with no `--agent`, so each ran under whatever the learner's
  default Kiro agent was: Kiro's built-in (its own system prompt, the learner's
  personal steering and skills, every MCP server in their global `mcp.json`)
  or the learner's own agent. `studyloop install agents` now installs
  `~/.kiro/agents/studyloop.json` (StudyLoop's two MCP servers, the persona
  agents' session-export hook and command denylist, no persona, no
  pre-approved tools), every Kiro ACP launch names it, and `studyloop doctor`
  checks that kiro-cli validates and lists it and that no built-in agent
  shadows it. Run `studyloop install agents --tool kiro` (or
  `studyloop doctor --fix`) once after upgrading.
- The `now` engine counts every "last seen N day(s) ago" from the one clock
  it reads per plan. The due-progress collector took its day count from a
  second clock inside `history/progress.py`, so under a frozen test clock the
  count — and the score built from it — drifted with the real date (the
  medium-energy screen in receipt `now-rubric-2026-09-16` printed 8 days for
  a struggle planted 3 days back). Production always read one wall clock, so
  no learner saw the split; `spaced_repetition_due()` gains a keyword-only
  `now` for callers that already hold an instant, defaulting to the wall
  clock for everyone else.
- A browser tab rejoining a session whose transport had already drained no
  longer leaves *Task exception was never retrieved … StopAsyncIteration* in
  the server log. The WebSocket pump pulls each transport event as its own
  future; when a newer socket took the slot, or the client closed while the
  drained future was already complete, the pump exited without reading that
  future's `StopAsyncIteration`. The pump now retrieves the result of a done
  pull future on every exit path.
- `studyloop web` started from an installed tool no longer shows
  **semantic: failed (0.0s)**. The installer co-installed `agent-session-tools`
  into the `studyloop` tool venv without its extras, so the semantic runtime
  (tokenizers, onnxruntime, huggingface-hub, numpy, sqlite-vec) never reached
  the venv that serves the web UI: the boot-time encoder warm failed at import
  and search silently stayed lexical-only, while `studyloop doctor` in the same
  venv called the encoder check "does not apply". The co-install now carries
  `[all]`, and the nightly install job and `scripts/smoke-uv-tool-install.sh`
  import the runtime in that venv. Existing installs pick it up with
  `./scripts/install.sh --tools-only`.
- Returning to the Study view after `studyloop web` restarted no longer offers
  the session the old server was running and then reports *This session
  reports transport "pty", which this view cannot render*. A browser-terminal
  or ACP session runs inside the server that started it; when that server
  stops without ending it, `/api/session/state` now reports the session ended
  (the verdict `/session/start` already reached) instead of live with nothing
  to connect to, and deletes nothing, because an unended session's parking lot
  holds unflushed notes. The console's fallback also stops blaming the
  renderer when only the connection is missing: a known transport with no
  connection URL now reads *The server did not return a connection for this
  session*.
- The test suite's own isolation no longer depends on how `pytest` is
  invoked. Run with a directory above the tests as its argument
  (`pytest packages`, or `pytest .` from the checkout), the suite used to
  reach the developer's real tmux server for the whole run, and its
  end-of-run guards reported every existing file under `~/.config/studyloop`
  and the Obsidian vault's `Study` folder as written by the run. pytest loads
  `packages/studyloop/tests/conftest.py` lazily under those arguments, after
  its `pytest_sessionstart` hook would have fired, so the tmux socket
  redirect and the guards' "before" snapshots never ran. The redirect now
  happens when the workspace-root `conftest.py` is imported (and in the
  package conftest under the same marker for a package-rooted run), the
  snapshots are taken when the package conftest is imported, and a
  regression test runs `pytest packages` in a child pytest against a decoy
  home that already holds files, with a control proving the guards still
  catch a planted write. `just test` and CI were never affected.

### Security

- Migration 51 restores seven replica and retention guard triggers as explicit definitions.
  Migration 50 had rewritten them so that all seven were off whenever the lifecycle mode was
  `compact`, and one rewrite let an offer's scope be changed. Four are unconditional again. The
  three that `session-maint slim` and `session-maint prune --local` delete through are lifted
  only inside a compaction, by a row SQLite refuses to commit, so a failed or interrupted
  compaction cannot leave them off.
- The PostgreSQL hub is no longer reachable from the network, and no longer receives every
  session. The shipped compose file publishes it on `127.0.0.1` with a password that must be
  set in the environment; other machines use an SSH local port-forward. `session-sync hub`
  refuses an unencrypted connection to a host that is not loopback, and sends, returns,
  searches, counts and prunes only the scopes in `database.hub_allowed_scopes`. A hub started
  from an older compose file stays published on every interface until it is moved
  (`docs/hub-deployment.md`), and rows pushed before this change stay on it.
- The web dashboard gives its cookie only to a browser that opens the sign-in address
  the launcher or `studyloop web` prints (`…?token=…`); a bare visit to `/` shows a
  sign-in page instead of handing the cookie to whatever process asked. The token is
  new for each server, so a tab left open across a restart must be reopened from the new
  address -- the page says so rather than pretending to recover. The `studyloop study`
  launcher opens the browser at that address itself and prints it; with `--bind` or
  `--lan` the printed address for the other device carries the token too, where it
  used to print the address without it.
- Course artefacts served from the dashboard (audio, video, slides) now require the
  same cookie as the API; they were the one learner-content read outside it.
- A browser page served from another port on this machine can no longer open the
  dashboard's WebSockets: a loopback origin is accepted only on the server's own port.
  `STUDYLOOP_ALLOWED_ORIGINS` remains the explicit allow-list for anything else.
- `fastmcp` 3.2.0 → 3.4.11 (GHSA-7xgj-8392-5q4r, post-transform component
  authorization skipped on direct calls), `filelock` 3.25.0 → 4.2.4
  (CVE-2026-112907, CVE-2026-112913, CVE-2026-112940; a transitive dependency of
  `virtualenv`, `huggingface-hub` and `torch`, none of which uses the
  `SoftReadWriteLock` whose on-disk protocol 4.0 changed) and `setuptools` 83.0.0 →
  84.2.1 (GHSA-xmj3-9gf7-h52w); both dependency audits are clean again.
- Five locked dependencies move to releases with published security fixes: `authlib`
  1.7.2 → 1.9.11, `joserfc` 1.6.8 → 1.8.0 and `opentelemetry-api` 1.45.1 → 1.46.1 (all
  pulled in by `fastmcp`, which the MCP servers use), `dnspython` 2.8.0 → 2.9.2 (pulled in
  by email validation) and `filelock` 4.2.4 → 4.6.1 (pulled in by `huggingface-hub`, `torch`
  and the virtualenv tooling). Both dependency audits report no known vulnerabilities again.

### Removed

- The `tutor-progress-tracker` Kiro skill. `studyloop install` no longer links it into
  `~/.kiro/skills`, and the Kiro `study-mentor` agent no longer loads it. Checkpoints are still
  recorded with `tutor-checkpoint`, which the `study-mentor` skill documents. An existing
  `~/.kiro/skills/tutor-progress-tracker` link is not removed by the installer: delete it by hand.
- The `database.archive_path` setting. Nothing ever read it: `session-maint
  archive` always wrote its file beside the everyday database
  (`<name>_archive.db`), whatever the setting said. A `config.yaml` that still
  has the line keeps loading; the line can be deleted.

## [0.5.0] - 2026-09-21

### Added

- An acceptance-test tier modelled on the Terraform provider's `make testacc`:
  every test under `packages/studyloop/tests/acceptance/` skips with a named
  reason unless `STUDYLOOP_ACC=1`; `just testacc` selects harnesses
  (`STUDYLOOP_ACC_HARNESS`), actors and `-k` expressions; each test runs in a
  guarded scratch environment (fresh HOME and state dir, sanitized child env,
  dedicated tmux socket, symlink/sentinel sweeper guards, an escape-canary
  test) that can never touch `~/.config/studyloop`; a versioned turn-script
  format drives a deterministic scripted learner; the first live lane runs
  Kiro over web ACP. The UAT tier is reserved behind an additional
  `STUDYLOOP_UAT=1`. See `docs/acceptance-testing.md`.
- The acceptance tier covers every harness over the CLI/tmux path: a
  parametrised matrix drives the real installed binary (named skip when
  absent or unauthenticated), a budget-guarded tmux PaneDriver records every
  turn, and each run writes a per-run evidence bundle (pane transcript, DB
  delta, harness version/platform/auth mode). Coverage is reported as a
  harness × surface × transport matrix that separates "test exists (gated)"
  from recorded clean live runs.
- The learner side of an acceptance conversation is pluggable
  (`STUDYLOOP_ACC_ACTOR`): `scripted` (deterministic, CI-safe, default),
  `gateway` (LiteLLM), `direct` (OpenAI/Anthropic SDK for contributors
  without the gateway), and `harness` (a second harness plays the learner on
  its own tmux socket) — one async, cancellable LearnerActor protocol with a
  hard turn/token budget and honest usage reporting; missing credentials are
  a named skip, never a failure.
- The UAT sign-off tier's recording infrastructure: a durable evidence-bundle
  writer (private 0700 run dirs, atomic writes, sha256 file inventory,
  manifest with harness/actor/rubric provenance, resolved from the real
  environment before scratch substitution), a redacted-summary generator with
  versioned, hash-pinned redaction rules, a versioned rubric loader with
  explicit failure conditions, and a strict runner where a sign-off can never
  pass through skips or an empty selection. The live LLM/browser journeys and
  the council-graded sign-off itself are follow-on work, tracked in
  `docs/acceptance-testing.md`.
- `session-maint fetch-query-encoder` fetches and sha256-verifies the pinned
  ONNX query-encoder artefact (explicit action only — searches and hooks
  never download), and `studyloop doctor` gains a `query_encoder_artefact`
  check whose `--fix` runs the fetch. This makes the degradation message's
  "fetch it once" promise true.
- A query-encoder construction seam for the semantic layer
  (`semantic_search.query_encoder: torch|onnx`): the query side of a hybrid
  search can now use a pinned fp32 ONNX `bge-small-en-v1.5` (artefact
  revision + sha256 recorded in the model registry; fetched only by explicit
  user action, never mid-search), cached by (model, backend, revision) with
  single-flight construction and load-phase events (default: see Changed).
- An honest load indicator for encoder loads: timer-driven stderr phase
  messages past 300 ms ("last load: X s" from per-machine cold/warm records —
  never a percentage bar), and a web encoder-warm status chip fed by
  `GET /api/retrieval/health`.
- **Study Plans reach the surfaces you decide on.** One `PlanApplication`
  seam (`studyloop.planning.application`) now carries every plan use case —
  browse, inspect, prepare planning, active guidance, apply a change, assess —
  and the CLI, the Web UI and the MCP server all go through it. Two bugs that
  seam exists because of are closed: activation readiness is judged once on
  the resulting document for every entry path (create-with-status and
  whole-document replacement included), and a checkpoint whose database write
  failed is reported as partial instead of as a clean record.
- **`studyloop now` is plan-aware.** An active plan biases the recommendation
  — matching due work and a synthesised next milestone carry explicit plan and
  milestone references, urgent reviews and fresh struggles can still outrank
  new milestone work, several active plans are considered deterministically,
  and a milestone beyond today's energy is deferred with a reason rather than
  dropped. CLI `now`, Web Today, the recap and MCP `get_next_action` consume
  one additive result; with no active plan the JSON is byte-identical to the
  pinned golden. `get_next_action` gains `interleave` parity with the CLI.
- **Repair carries an energy demand of its own, and a body-doubling floor.**
  A live struggle (`struggling`, seen within 14 days) asks for 6/10, an older
  struggle or a weak teach-back for 4/10, a concept still `learning` for none;
  below the day's capability a repair is deferred like new work into
  `energy_deferred_repairs` — never ranked — while due recall and teach-back
  reviews are never deferred. The due-review reader emits every `struggling`
  row as a hands-on "guided repair" as well, so that copy carries the same
  demand and defers with the repair, named once — without it the repair the
  learner had just been spared came back as the primary. When nothing
  plan-related fits the day and an active, ready plan exists, one low-scoring
  proposal is synthesised: sit with the plan in a body-double session
  (`studyloop study "<plan>" --mode co-study`), leading with the progress the
  plan records and naming what is deferred. Every offered command quotes
  learner-authored text as one shell word.
- **The low-energy teach-back is the one-sentence kind, with a way out.** A
  concept still `learning` is offered as a *micro* teach-back
  (`studyloop teachback … --type micro`) and its reason reads as the gentle
  review it is, not "repair now"; the teach-back protocol gains a low-energy
  fallback — when the sentence will not come, the mentor gives a short guided
  explanation and asks for one phrase back, instead of walking the four-round
  stuck ladder, and the blank is not scored.
- **Plan with the architect from the Web UI.** *Plans → Plan with architect*
  launches the Study Plan Architect through the ordinary session machinery
  (one-session authority, reconnect, the same console) with a `planning`
  purpose; starting a conversation creates no draft. The manual form remains.
  `studyloop plan repair <id>` opens the architect on an active plan the
  readiness gate refuses to write, and `studyloop plan close <id>` reviews a
  fully-checked plan against its evidence and proposes *extend* or *close* —
  status never changes by itself, and a partial review never proposes a clean
  close. A fully-checked plan that is not active can be closed or deleted; the
  architect asks which.
- **MCP lifecycle parity for Study Plans**: `list_study_plans`,
  `get_study_plan`, `get_planning_interview`, `create_study_plan`,
  `update_study_plan`, `set_study_plan_status`, `set_study_plan_milestone`,
  `evaluate_study_plan` and `delete_study_plan` (confirmation required), thin
  adapters over the same seam; the mission is revisable through
  `update_study_plan`. `studyloop doctor` reports a plan document it cannot
  read by name instead of hiding it behind "all ready".

### Changed

- **Semantic search is no longer opt-in on long-lived surfaces.** Retrieval
  mode resolution is tri-state and per-surface: an explicit
  `semantic_search.hybrid: true|false` in the config file always wins; an
  absent key falls through to the surface default (`resolve_mode(surface=…)`),
  and the MCP and web surfaces now default to **hybrid** while the one-shot
  CLI stays lexical. The flip passed the owner-signed Stage 5 gate on the
  shipping system (30 starts × 100 requests per cell: p95 upper bound
  77–187 ms against ≤ 200 ms, paired overhead 26–89 ms against ≤ 100 ms,
  first-query p95 618–740 ms against ≤ 3,500 ms; receipts under
  `docs/architecture/session-memory/receipts/semantic-layer/`), and is
  confirmed against the owner's one-shot SEALED run (G2 non-inferiority
  passed; G1's +0.05 lift was not established at n=84 — consistent with, but
  under-powered against, the census; the owner ruled to keep the default
  under the registration's re-open clause, receipt committed). The `retrieval_status`
  payload's field-level schema is now pinned by a contract test.
- **The query side of a hybrid search defaults to the ONNX encoder**
  (`semantic_search.query_encoder: auto` — onnx where the model has a pinned
  artefact, torch otherwise; explicit `torch`/`onnx` always wins). Parity
  against the torch encoder passed on the full gold DEV set (91/91 identical
  ranked lists, cosine ≥ 0.999 per query); encoder load falls from ~2.9 s to
  ~0.2 s and a one-shot CLI hybrid search from ~2.9 s to ~0.33 s p50.

### Fixed

- The Study Plan Architect's launch from the Web UI waits at most 8 s for the
  session picker's options, so a stalled `/api/session/options` cannot hold a
  click forever; leaving the page before a requested launch lands leaves a
  session like any other (reattachable, ended with *End*) rather than a
  half-state.
- A legacy `study_progress` row with no `last_seen` no longer crashes the
  struggle collector — and with it `studyloop now` — on the way to a
  recommendation.
- The release gate (`scripts/check-release-consistency.py --release`) read a
  folded `deferred: >-` reason in an openspec change's `.openspec.yaml` as the
  literal marker `>-`, so it printed no reason and would have accepted an
  empty one — the unexplained deferral the guard exists to refuse. It now
  reads the indented text and refuses an empty block.
- The Study Session view's timer ran its `init()` twice per page load (Alpine's
  own call plus the markup's `x-init`), each run reading `/api/session/state`.
  A tab sitting on the session picker could adopt a session started in
  another tab when the slower read landed — Start hidden under the live
  layout, no 409, no reattach offer. `init()` now runs once per page load;
  a second tab's Start reaches the server and is offered reattach. Named by
  the state captured at the click in CI (third occurrence, first with
  evidence) and pinned by a `node --test` replay of that race.

### Security

- The offered commands in `studyloop now` (`evidence_command`, the body-double
  door) quote every learner-authored value — plan titles, concepts, topics —
  as a single shell word. A plan titled `SQL $(touch pwned) Windows` used to
  run its substitution when the offered line was pasted into a shell.
- `anyio` 4.12.1 → 4.15.1 for two published advisories (CVE-2026-63374,
  CVE-2026-64847); both dependency audits are clean again.

### Removed

- The forbidden-token test that failed the suite whenever "KiroCrew" appeared
  in a tracked file. It pinned the 0.3.0-era removal of the KiroCrew
  integration and made the removal impossible to even mention in docs or this
  changelog; the removal has shipped and the guard is retired (owner decision,
  2026-09-15).

## [0.4.0] - 2026-09-14

### Added

- The study-plan-architect is a first-class mentor role in every harness. One
  canonical persona (`agents/shared/personas/plan-architect.md`) is delivered by
  the launcher through `studyloop study --mode plan-architect` (or the
  `studyloop plan architect` alias) to Codex, pi and Grok Build, and installed
  as a native named agent for Claude Code, Kiro CLI and OpenCode by
  `studyloop install agents`; doctor reports the definitions; the installer's
  next steps point at it again.
- OpenCode and Grok Build now get both StudyLoop MCP servers (`session-db`,
  `studyloop`) registered by `studyloop install agents` / `doctor --fix`:
  OpenCode globally in `~/.config/opencode/opencode.json` and per session, Grok
  Build through `grok mcp add` (status read from `grok mcp list --json`, the
  legacy `user-settings.json` map honoured read-only). Server names are the
  same in every harness config; `studyloop-mcp` and `session-db-mcp` are the
  commands. The CLI fallback (`session-query`) stays documented for all six;
  pi remains CLI-only because it has no MCP support by design.
- `just release-check` can run before the release tag exists: the release
  consistency check gained a `--pre-tag` mode that defers only the tag/date
  assertion, `just release-verify` runs the strict form after tagging, and a
  release note that is still the `prepare-release` skeleton now fails the gate.
- Semantic session search. Schema 48 adds an embedding substrate to the
  session database (`message_embeddings`, chunked and content-hashed, with a
  `sqlite-vec` sidecar index); `session-maint embed` fills the backlog,
  `session-maint embed-check [--fix]` audits alignment, `studyloop doctor`
  reports `embeddings_alignment`, and the export hook keeps vectors current.
  Every agent-facing search (`session_search` over MCP, `session-query`, the
  retrieval half of `memory_search`) now goes through one `retrieval.search`
  service, so identical requests return identical ordered results. Natural
  language queries no longer crash on FTS5 syntax. Hybrid mode fuses the
  lexical and embedding arms with unweighted Reciprocal Rank Fusion; it is
  off by default and enabled with `semantic_search.hybrid: true` or, for one
  process, `STUDYLOOP_RETRIEVAL_MODE=hybrid`.
- Doctor checks `exporter_schema` (the installed `session-export` agrees with
  the database schema) and `export_freshness`; session-export hooks are pinned
  to the installed binary by absolute path and log what they did.
- The source install selects its Python deterministically and says so. A
  committed `.python-version` (3.12) drives `uv sync`/`uv run`;
  `studyloop install tools` passes the same minor to every `uv tool install`;
  `./scripts/install.sh` prints the interpreter uv resolved, installs the
  pinned 3.12 through uv when no matching interpreter exists, and refuses
  anything outside 3.12–3.14; `UV_PYTHON=3.13 ./scripts/install.sh` is the
  documented override. The nightly install workflow now runs the real
  installer (a separate `installer` job) and checks Python 3.14 as a signal;
  CI asserts each matrix job runs the Python it names.
- `obsidian.filename_template` is honoured by the Obsidian export (it was
  documented but never read).
- `scripts/check-release-consistency.py --release` also requires the version's
  git tag to exist and the CHANGELOG heading date to be no earlier than it.

- Grok Build sessions export automatically at session end. `studyloop install
  agents` / `studyloop doctor --fix` write `~/.grok/hooks/studyloop.json` (under
  `GROK_HOME` when set), a `SessionEnd` hook running `session-export
  --grok-only` that skips a subagent's own teardown and never fails the hook,
  plus the session-memory mandate in `~/.grok/rules/session-db.md`. Doctor
  reports `session_export_hook_grok`; the shared `AGENTS.md` wind-down step now
  names the Grok flag beside Codex's.

### Fixed

- Export hooks and doctor's `exporter_schema` check follow uv's real tool bin
  directory (`UV_TOOL_BIN_DIR`, else `uv tool dir --bin`) instead of assuming
  `~/.local/bin`; with the default directory the portable `$HOME/.local/bin`
  form is unchanged. Found by the first run of the `uv tool install` smoke
  inside `just release-check`. The smoke itself now pins the interpreter from
  `.python-version` like the installer.

- Installing from source no longer depends on whichever `python3` happens to be
  on `PATH`: the installer used to validate that interpreter and then let `uv`
  pick a different one, and `uv tool install` resolved without any `--python`
  at all (reported by a user who needed `UV_PYTHON=3.12`). See "Added".
- The documentation and the code now agree on the harness contract: six
  first-party mentor harnesses everywhere (Kiro CLI, Codex and Claude Code core;
  OpenCode, pi and Grok Build preview), `session-export --help` lists the Grok
  source, the mentor install guide detects `grok`, and the architecture notes
  state which harnesses register MCP servers (Claude Code, Kiro CLI, Codex) and
  which speak ACP (Kiro CLI, Grok Build). CONTRIBUTING.md and SECURITY.md no
  longer name a version line that goes stale. Reviewed against the OKF removal:
  no `okf`/`ontolog` code remains and no reference to Kiro's crew tooling (never
  a StudyLoop harness) remains; tests now lock both out.
- Session-memory documentation describes the shipped database: schema 48, the
  embedding substrate, the retrieval modes and their precedence, and the
  `session-maint embed`/`embed-check` commands. The `semantic_search` example
  no longer lists `fts_weight`/`semantic_weight` (removed from the defaults as
  well: fusion is unweighted), the `session_search` MCP docstring names both
  retrieval modes, and the four copies of an obsolete "schema-30" warning are
  gone.
- Configuration keys behave as documented. `agent-session-tools` honours a
  top-level `session_db:` with the same precedence as `studyloop`, so both
  packages open the same database; `studyloop doctor` no longer flags the
  `database`, `hosts`, `semantic_search`, `thresholds`, `logging` and
  `excluded_dirs` sections the setup guide recommends as unknown; `studyloop
  setup` puts the chosen harness first in `agents.priority` instead of writing
  a dead `ai_assistant` key; the Obsidian doctor check verifies the memory
  directory is writable; the undocumented `tts.pause` key and the false
  tmux-resurrect doctor claim are removed from the setup guide.
- Installed mentor prompts only instruct commands and tools that exist: the
  phantom `tutor-progress` command is replaced by the real
  `tutor-checkpoint <skill> --notes`; the Claude Code status line renders the
  energy label; pi and OpenCode prompts fall back to `session-query` where the
  session-db MCP server is not registered; the MCP README says the installer
  writes Codex's config; the orphaned, wrong-schema `agents/opencode/mcp.json`
  is deleted; the installer's next steps no longer name the unshipped
  `study-plan-architect` agent.
- Architecture and reference docs match the tree: file maps point at the real
  modules, the deleted "Stub" card generator is gone from the backend lists,
  dead links are fixed, the TUI guide's timer numbers come from the code, the
  first-week `extract-struggles` example passes the required `--harness`, the
  CLI reference documents `session-maint embed`/`embed-check` and the doctor
  exit codes accurately, and the study-plans guide acknowledges the
  `record_plan_learning` MCP tool.
- Developer tooling: the Claude Code `openspec-gate` hook resolves its script
  through `${CLAUDE_PROJECT_DIR}` (a `cd` in the session used to break every
  shell call), the local `ci-standards` bandit skip list matches CI, and
  `just release-check` runs the `uv tool install` smoke script.
- `studyloop doctor` no longer crashes on a Kiro CLI that has migrated the
  `study-mentor` agent file. The shipped template writes
  `{"hooks": {"stop": [...]}}`; a migrated file writes `{"hooks": [{"trigger":
  "stop", "action": {...}}]}`, and the Kiro hook check assumed the first shape.
  It now reads either, so the session-export hook is still reported present,
  canonical or legacy whichever schema the installed Kiro CLI uses.
- A fresh install can start a session and call every memory tool from its
  first run, instead of hitting an unhandled traceback or a bare sqlite
  error. Both packages' config writers now write `memory.default_scope:
  unclassified` explicitly for a brand-new `config.yaml` (the *runtime*
  default when no config exists at all, or when an existing file omits the
  key, stays intentionally unset). Every remaining case where scope is
  genuinely unconfigured — the `studyloop` CLI (now exits `2`), all seven
  previously-unguarded MCP tool call sites, and `session-db-mcp`'s
  `open_context()` on a database that does not exist yet — now reports one
  structured `{code: "scope_unconfigured", message, remediation}` diagnostic
  instead of a crash or an ad-hoc error shape.
- Re-exporting a touched OpenCode session can no longer destroy conversation
  history. OpenCode rewrites `time.updated` on any touch and flushes its
  message/part files asynchronously, so a re-export can legitimately read
  nothing; the importer deleted the previously captured rows *before* it knew
  the replacement set was non-empty, turning that ordinary race into permanent
  loss of the only surviving copy of a session. It now collects first and, like
  every other importer, hands replacement to the shared commit path, which
  removes only empty stale rows, refuses to drop a message any evidence row
  still cites, and files edited text as a revision instead of overwriting the
  original.
- One bad batch can no longer abandon the rest of an export run. Each importer's
  leftover partial batch was committed outside its per-source error guard, and
  the OpenCode and Kiro importers had no guard around their mid-loop commits
  either — so a single collision or transient database error propagated out of
  the importer, and because sources are exported in sequence with no guard of
  their own, every later source was skipped. Any source with fewer than fifty
  sessions has only a final batch, so for small harnesses nothing was contained
  at all. Every batch commit now records the failure and continues; the database
  is still rolled back exactly as before.

## [0.3.0] - 2026-09-06

### Added

- The web app's Today panel can now launch your configured second brain with
  one explicit click. A read-only `GET /api/second-brain/launch-target` route
  reports the selected provider's honest launch state (never cached, never a
  configuration error's detail); the Today panel renders at most one launcher
  action from that prefetched state and navigates only inside the click
  handler — xTiles opens once in a new `noopener,noreferrer` tab, Obsidian
  hands the current tab to the `obsidian://` link. Nothing navigates during
  page load, refresh, publication, or wind-down, and no server module launches
  anything, redirects, or contacts a provider for it.
- `studyloop brain destination set --provider xtiles --url URL` (and
  `... destination clear`) retains a reviewed, assistant-supplied xTiles page
  URL without changing provider consent. The URL is validated at the
  configuration boundary — HTTPS, exactly `xtiles.app` or `app.xtiles.app`, a
  real page path, no userinfo, port, query, or fragment, Unicode/IDNA
  lookalikes rejected — and a rejected value is reported by reason category
  only, never echoed. Confirmation and Settings show at most the host, never
  the full retained URL.
- Obsidian launch targets resolve to `<vault>/<folder>/Today.md` when that
  note exists inside the vault, falling back to the vault root, and are
  enabled only when the browser is on the device running StudyLoop (decided
  from the direct request peer; behind a reverse proxy the action stays
  safely disabled).
- Settings renders one card per second-brain provider — active for the
  selected provider, muted otherwise — with the launch API's own reason as
  guidance and the CLI command that would select a muted provider. No web
  form writes configuration.
- `studyloop.settings.mutate_raw_config()` is now the single atomic
  read-modify-write owner for configuration mutation: an exclusive sibling
  lock, a reread after locking, whole-config validation, a synced `0600`
  temporary sibling, and an atomic replace that preserves the destination's
  mode. `brain enable` and both destination commands go through it, so two
  concurrent StudyLoop writers can no longer silently lose each other's
  update.
- An installed-wheel web smoke (`just smoke-web`, part of `just
  release-check`) builds the wheel, installs `studyloop[web]` into an
  isolated environment outside the checkout, starts the installed
  application, requests the launch-target route, and loads every launcher
  asset reachable from `main.js`'s import graph — so a packaging regression
  in the launcher cannot ship invisibly again.
- A session-memory reliability candidate: `session-repair` inspects existing
  imports and offers explicit, backed-up repair; `session-sync all` reconciles
  configured peers by pushing to every peer before pulling from every peer.
  Release acceptance is pending. The candidate retains the existing trusted
  whole-database transport, without enforced work/personal scope, propagated
  forgetting or validated decision arbitration.
- Grok local transcript import through `session-export --grok-only`, separate
  from StudyLoop's supported mentor and automatic-hook integrations.
- A [conversation memory guide](docs/session-memory.md) covering repair,
  verification, project-filter limits and permitted database sharing.
- Session memory is now an installer/doctor invariant across all five release
  harnesses. `studyloop install agents` installs one
  `studyloop-session-memory` skill (MCP-first query with `session-query`
  fallback) and a real automatic export hook for Kiro (`stop`), Codex
  (`SessionEnd`), Claude Code (`Stop`), OpenCode (`session.idle`) and pi
  (`session_shutdown`). Doctor checks the query/export executables, each
  harness's reachable skill, steering mandate and native hook separately;
  `doctor --fix` uses the same top-level installer rather than a drifting
  partial repair path. Codex's global hook also covers Codex app sessions that
  load `~/.codex/hooks.json`; consumer Claude Desktop remains explicitly
  unverified rather than being conflated with Claude Code.

### Changed

- Topic exercises are now an explicit developer preview rather than part of
  the supported learner surface. Their value alongside the mentor's existing
  Socratic workflow is still unproven, so normal CLI help, MCP discovery and
  the production web API no longer expose them. Opt in deliberately with
  `studyloop --dev exercise …`, an MCP config that launches
  `studyloop-mcp --dev`, or `studyloop web --dev` for the HTTP API. Removing
  the flag removes the surface entirely (unknown CLI command, no `exercise_*`
  tools in `tools/list`, no `/api/exercises` routes) rather than leaving a
  registered command that fails at runtime. The implementation and documents
  remain available for evaluation and can return to the supported surface if
  learner demand demonstrates value.

### Fixed

- Conversation import and repair preserve stable message identities, retained
  history and local annotations; changed Codex, Claude Code and Kiro transcripts
  can be revisited without discarding unrelated history.
- Sync reconciliation revisits shared sessions even when timestamps have not
  changed, preserves different nonempty message content and archives conflicting
  learner-row variants. SSH runs unattended with bounded connection attempts,
  and a failed peer does not prevent attempts to other configured peers.
- Secret-store tests isolate provider fallback variables as well as their
  temporary configuration, preventing ambient credentials from entering the
  observed failure assertions.
- Release validation now runs without the three warning classes found during
  the 0.3.0 readiness pass: hook JSON merges no longer use an
  `exists()`-then-`read_text()` TOCTOU shape; Starlette TestClient uses the
  exact-pinned `httpx2==2.12.0` successor package; and the real PTY transport
  tests scope Python 3.13's multithreaded `forkpty()` warning to that one
  intentional test module. PyMuPDF's known SWIG `__module__` deprecation is
  handled at its import boundary and its surviving SWIG types are labelled,
  preventing both import-time and interpreter-shutdown warnings without a
  global pytest filter.

## [0.2.1] - 2026-09-05

### Added

- `studyloop plan record <plan-id> --title <title> [--body … | --body-file …]`
  appends a learning record to a plan document, with a matching MCP tool
  (`record_plan_learning`) so a mentor can record what was learned at
  wind-down. Before this, a learning record existed only if you typed it into
  the plan by hand — and an xTiles wind-down's record lived only in xTiles.
  The write goes through the plan renderer (never appended as raw text),
  numbering continues from the highest existing record, and re-running with
  the same title and body changes nothing. The xTiles wind-down now records
  into the plan first, so the xTiles page is a projection of a record the plan
  already has. ADR-0010 was amended to state the rule the code obeys:
  `studyloop plan …` is the plan document's only writer.
- `studyloop brain wind-down --json [--connector NAME]...` answers the one
  question the end-of-session protocol needs: which second-brain offer to make,
  if any. It returns the channel, whether to offer, the exact sentence to say,
  and why — so an agent no longer derives the decision from flags, and the
  offer sentence cannot drift between the CLI, the protocol, the skill and the
  guide (they are pinned byte-identical by tests).

### Changed

- The xTiles guidance now matches what a person actually saw running the three
  prompts end to end (Kiro CLI 2.21.0, 2026-09-04). The planner prompt creates a
  planner tile and reports its URL — the one shape the live UI check validates.
  The project prompt no longer promises a Kanban board or refreshing collection
  pages: the connector cannot create board views and refuses to patch collection
  pages on any tier. The wind-down prompt now says to skip the Review task when
  `get_due_cards` returns nothing due, rather than inventing a date. The guide
  also now says that the next action and due reviews sent to xTiles reflect your
  whole study history (they are not plan-scoped), that per-write permission
  prompts are xTiles' statement about its connector and what you see depends on
  your assistant, that the xTiles learning outcome is recorded in the source
  plan before the assistant projects it into xTiles, that StudyLoop itself still
  performs no xTiles network call, and that planner tiles can be removed through
  the connector
  while pages and projects must be deleted in the xTiles interface by hand.
- `studyloop install agents` no longer links the xTiles wind-down skill into
  `~/.config/opencode/skills`: OpenCode already lists the shared skills hub as a
  global search path, so the extra link risked a duplicate listing.

### Fixed

- The Obsidian publisher closed three review residuals: containment is now
  checked before any directory is created (a hostile ancestor symlink can no
  longer cause directories outside the vault) and once more immediately before
  the atomic replace; `--dry-run` now says "would replace your edits in …" —
  with the same warning a real publish prints — instead of a plain "would
  write"; and a note whose permissions cannot be read is refused rather than
  silently rewritten with default permissions.
- `get_study_history` (the MCP tool) and `studyloop plan evaluate` no longer
  fail when searching session history: the full-text query joined two tables
  that both carry a `content` column without qualifying it, and OR'd multiple
  `MATCH` constraints, which FTS5 refuses. Multi-word topics such as
  "window functions" now also match as phrases rather than scattered terms.

## [0.2.0] - 2026-09-04

### Added

- An optional second-brain layer: `studyloop brain status` reports whether a
  provider is configured, and `studyloop brain publish --plan <id>` publishes a
  projection of that plan. Nothing is written anywhere until you opt in with a
  `second_brain:` section in `config.yaml`, and nothing ever writes back to the
  plan document.
- Publish your study plans, today's next action and due reviews into an Obsidian
  vault as safe, idempotent notes StudyLoop owns. Your own notes are never
  overwritten: StudyLoop writes only files carrying its own marker, only inside
  the folder you name, never through a symbolic link, and it reads your personal
  notes for a plan only when you ask it to with `studyloop brain pull`.
  Republishing an unchanged plan writes nothing at all. Nothing in this feature
  runs an external program or stores a credential.
- An Obsidian study-plan template ships with StudyLoop
  (`studyloop brain template --install`); it mirrors the plan document's sections,
  so a plan you write by hand in your vault and one StudyLoop published look the
  same. Templates carry no ownership marker, so a note you make from one is yours.
- `studyloop brain` publishes plans and today's study to a configured second brain,
  pulls your notes back on request, and `studyloop config init` can enable it when
  you point StudyLoop at a vault. `studyloop doctor` reports the provider, the vault
  and whether that vault is writable — but only if you have configured one.
- The project website, [www.studyloop.dev](https://www.studyloop.dev/), is linked
  from the README and the documentation home.
- xTiles users can move today's study and their whole plan into xTiles through
  their assistant's MCP connector: the Second Brain guide ships the three prompts,
  and `studyloop install agents` installs an opt-in wind-down skill into every
  harness it detects. The skill is silent unless your provider is `xtiles` and an
  `xtiles` server is connected, and StudyLoop stores no xTiles credential.

### Changed

- The wind-down protocol offers, once, to publish the session to your second brain
  when one is configured that can be published to. It says nothing otherwise.

### Notes for anyone who ran a pre-release build

- An optional Obsidian CLI adapter existed during development and was **withdrawn
  before release**, after a multi-model review found that it could write into a vault
  other than the one you configured, and that it passed your plan text as a
  command-line argument where other users on the machine could read it. StudyLoop
  writes notes directly instead, which is all this feature ever needed.
- The keys `use_cli`, `vault_name`, `template` and `daily_note` are gone. If any of
  them is still in your `config.yaml`, StudyLoop now says so and stops rather than
  ignoring it — `daily_note` used to append a line to your own daily note, and you
  should know that it no longer does.

## [0.1.0] - 2026-09-03

### Added

- A learner-focused Web UI for starting Study Sessions, Body Double sessions,
  reviews, and study-plan work.
- First-party harness support for Kiro CLI, Codex, and Claude Code.
- Preview harness support for OpenCode and pi.
- Session-history import for each supported harness.
- Study-plan creation in the Web UI (**Study Plans → New plan**) and the CLI. The
  Web UI form is manual, with seed suggestions drawn from your own history; an
  agent-led planning interview is not integrated there yet.
- AuDHD-aware session scaffolding, spaced review, teach-back, parking-lot, and
  wind-down workflows.
- A strict public-documentation build and a separate internal audit/archive
  area.
- `SECURITY.md`: how to report a vulnerability, the supported-version policy
  (`0.1.x` only, pre-1.0), and a two-sentence summary of the LAN-password and
  encrypted-secrets-store threat model.
- `THIRD-PARTY-NOTICES.md` now credits all 26 vendored web assets under
  `web/static/vendor/` — four SIL OFL font families (Atkinson Hyperlegible,
  Inter, Lexend, OpenDyslexic) and eight JavaScript libraries (Alpine.js,
  htmx + the SSE extension, marked, DOMPurify, highlight.js, mermaid, Fuse.js,
  xterm.js + its three addons) — not just the one design-influence credit it
  previously had.
- `web/static/vendor/MANIFEST`: upstream URL, version, and sha256 for every
  vendored web asset, checked by a test that recomputes each hash and fails
  on a mismatch or an unlisted file. Every non-local URL was re-fetched and
  byte-compared while writing this — which also confirms two things a prior
  review flagged as unverified: htmx's current licence is Zero-Clause BSD
  (not BSD-2-Clause), and the vendored xterm.js "6.0.0" is a real upstream
  tag, not a typo.

### Changed

- Reworked the README and public guide around learner outcomes and approachable
  setup, with a real Kiro CLI walkthrough captured from the Web UI.
- Made the supported harness contract explicit across setup, diagnostics,
  launching, session export, and documentation.
- Made struggle extraction require an explicitly selected live model and a real
  exported harness session.
- Added source-session provenance and transaction-safe writes to struggle
  extraction.
- `practice verify --run-command` now requires `--yes` (or an interactive `y`
  at the prompt) in addition to `--run-command` before it actually executes a
  practice deck's verification command; the resolved command is always
  printed first. Without confirmation, nothing runs and the command exits 2.
- `mcp[cli]` is now pinned `>=1.0.0,<2` everywhere it is declared, so an
  unlocked install (a future `pip install`/`uv tool install` outside this
  repo's lockfile) can no longer select the 2.x release that renamed
  `FastMCP` and breaks `studyloop-mcp`/`session-db-mcp` at import.
- `fastmcp` (agent-session-tools) is now pinned `>=3.1.1,<4`: an unlocked
  install previously resolved fastmcp 4.x, which transitively pulled in
  the same broken mcp 2.x release the pin above already guards against.
- The workspace-root `pyproject.toml` version now matches
  `packages/studyloop/pyproject.toml`'s (both `0.1.0`); the release-consistency
  check now fails if the two ever disagree again.
- Removed the `studyloop[sessions]` extra and dropped `sessions` from
  `studyloop[all]`: `agent-session-tools` is not published, so it can never
  resolve as a wheel extra outside this repo's own workspace, and the extra
  was never actually what delivered it into the CLI tool venv anyway --
  `studyloop install tools`/`./scripts/install.sh` already add it
  unconditionally, independent of any extra. `studyloop[all]` still expands to
  `content`, `bedrock`, `notebooklm`, `tui`, `web`, and `mcp`; every one of
  those (plus `all` itself) is now proven, per-extra, to install and import
  from a bare built wheel with no workspace present.

### Removed

- Product-selectable fake agent and deterministic content backends. Test
  fixtures now live only in the test suite and are excluded from distributed
  packages.
- First-party session-harness claims for Gemini CLI, Antigravity, Grok, and
  local-model launchers.
- Session exporters outside the five-harness pre-release contract.
- The 90-day study heatmap from the Flashcards panel. It was a
  placeholder that always rendered 90 empty cells with no real per-day
  data behind it — advertised as a working feature while doing nothing.
  Will return in 0.2.0 wired to real review counts, under the
  asymmetric-visibility design in [ADR-0006](docs/adr/0006-bridge-aware-deferred-topics.md).
- Public pages that exposed implementation notes, internal architecture detail,
  or release-planning material.
- `ttyd` entirely — the browser terminal fallback and the server transport
  that backed it. `studyloop study --transport`, `studyloop web --ttyd-port`,
  the `ttyd_port` config key, the `/terminal/` HTTP+WebSocket proxy, and the
  `transport: "ttyd"` / `STUDYLOOP_TRANSPORT=ttyd` request paths are all
  removed; requesting `ttyd` now fails with a clear error instead of being
  silently downgraded to another transport. `studyloop study` is unaffected —
  it never depended on ttyd to work. See
  [ADR-0008](docs/adr/0008-retire-ttyd-entirely.md).

### Fixed

- `THIRD-PARTY-NOTICES.md` linked Apache-2.0 and MPL-2.0 (DOMPurify,
  Fuse.js) instead of reproducing them; both licences require the licence
  text to accompany redistribution (Apache-2.0 §4, MPL-2.0 §3.1). Both are
  now reproduced in full; confirmed neither project ships an upstream
  `NOTICE` file at its pinned version.
- `THIRD-PARTY-NOTICES.md` said `vendor/` "ships 26 third-party files";
  four of those 26 are first-party `@font-face` glue CSS sheets this repo
  wrote itself, not third-party. Split into 22 genuinely third-party plus
  4 named first-party files.
- Ending a Study Session or Body Double session used to close the
  confirmation dialog and tear down the session state before the
  `/api/session/end` request even resolved, so a failed request looked
  identical to a successful one — the setup guide says ending from here is
  what saves the summary and evidence. The dialog now stays open with an
  error message and a working retry (the same button) until the server
  actually confirms the end. The two "no confirmation, resolve a blocking
  session immediately" paths keep their existing behaviour (tear down
  regardless — a stuck banner is worse) but now show a toast on failure
  instead of staying silent. Flashcard/quiz review recording
  (`/api/review`) also now shows a toast on failure instead of silently
  discarding it.
- `docs/first-week.md` said "All eight agent CLIs"; the pre-release contract
  is five (Kiro CLI, Codex, Claude Code as core; OpenCode and pi as
  preview). Corrected.
- The "Web PWA" section of `docs/cli-reference.md` is now "Web UI" and
  states the app is installable but does not work offline, matching the
  qualifier already used on `docs/index.md`/`docs/web-ui-guide.md`.
- The study-plan brain-dump field's hint claimed "the study-plan agent can
  turn it into the fields below" — no agent decomposition is wired;
  `submitPlan()` keeps the text verbatim. Hint now says so.
- `docs/agent-install.md`'s OpenCode section conflated two different
  mechanisms under one "installs" narrative: the global
  `studyloop install agents --tool opencode` write to
  `~/.config/opencode/agents/`, and the separate project-local
  `.opencode/agents/study-mentor.md` + `.opencode/opencode.json` that
  `studyloop study --agent opencode` writes at session start. Split into
  two clearly-labelled paragraphs.
- `releases/v0.1.0.md` hardcoded a numeric test-total claim — a number that
  goes stale the moment the suite grows — in direct violation of the rule
  its own sibling
  public page, `CONTRIBUTING.md`, states in the imperative. Replaced with a
  pointer to the release-gate evidence.
- `docs/cli-reference.md` now documents the 8 `content` subcommands that
  manage NotebookLM notebooks/podcast syllabi (`autopilot`, `delete`,
  `download`, `generate`, `list`, `status`, `syllabus`) and the fast content
  index (`index`), plus `studyloop topic` (singular) — the command AI
  agents run every session to log activity, which had no public reference
  entry at all. `docs/content-pipeline.md` gained a short table for the
  NotebookLM subcommands and a paragraph on `content index`.
- `studyloop doctor --category updates` was an advertised, `--help`-listed
  choice that always produced zero results (nothing is published, so its
  one check is deliberately unregistered) and an unreachable `--fix`
  branch. Removed from the CLI's category choices until a release exists
  to check against; `docs/cli-reference.md`'s category list updated to
  match, and now mentions the new tmux check under `core`.
- The error `studyloop install tools/agents` and `doctor --fix` raise
  outside a source checkout named a pre-`studyctl`-rename project
  ("socratic-study-mentor") instead of studyloop.
- `studyloop doctor` now checks for tmux (3.1+, `studyloop study`'s hard
  dependency) under the `core` category, with an install hint, instead of
  giving no signal at all before a first `studyloop study` fails outright.
- A bad scalar config value (e.g. `web_port: "abc"`) now raises a one-line
  actionable error naming the key, the file, and the bad value, instead of
  an unhandled Python traceback. `studyloop config show` now also warns
  about unknown or retired top-level config keys (a misspelled key, or one
  left over from a removed feature) — `doctor` already did.
- `docs/tui-guide.md`'s break-schedule table disagreed with the actual
  energy-adaptive thresholds in three numbers and both the Medium/High band
  boundaries (doc: Medium 4-7 = 20/45/90, High 8-10 = 25/50/120; code:
  Medium 4-6 = 20/40/75, High 7-10 = 25/50/90). Table corrected to match
  `logic/break_logic.py`.
- `studyloop backlog add`/`list`/`resolve --help` told you to run
  `studyloop topics ...` — a different real command that rejects those
  arguments. The examples now say `studyloop backlog ...`, matching
  `suggest`'s docstring, which was already correct.
- The TUI sidebar's `+5min focus` key was dead: the binding was registered
  as `"plus_sign"`, but Textual's real name for the `+` key is `"plus"`, so
  pressing `+` never fired. Fixed; `docs/tui-guide.md`'s claim that `+`
  lengthens the Pomodoro focus period is now true.
- `session-query list --since 7d` on `docs/setup-guide.md` and
  `docs/cli-reference.md` raised an unhandled traceback if pasted verbatim —
  `query_utils.parse_date` only accepts `YYYY-MM-DD` or `last-N-days`. Both
  pages now show `--since last-7-days`, matching the fix already applied to
  `docs/first-week.md`.
- `docs/setup-guide.md`'s "Interactive Setup" section described
  `studyloop config init`'s three questions (knowledge bridging, a "study
  material location" question `setup` never asks, an Obsidian vault path)
  under the `studyloop setup` heading. It now describes `setup`'s real,
  shorter flow (notes folder, optional focus-topic confirmation, optional
  harness pick) and correctly separates out `config init`'s own three
  questions instead of conflating the two commands.
- Removed the dangling `GEMINI.md` symlink at the repo root (it pointed at
  `agents/gemini/GEMINI.md`, which no longer exists now that Gemini CLI is
  not a supported mentor harness). A guard test now fails the suite if any
  tracked symlink ever points at a missing target again.
- Cross-machine sync (`session-sync push`/`pull`/`sync`) no longer overwrites
  global tables (`study_progress`, `study_sessions`, `teach_back_scores`,
  `knowledge_bridges`, `concepts`, `concept_aliases`, `concept_relations`,
  `message_concepts`, `parked_topics`, `scrub_log`) unconditionally. Every row
  is now gated on `updated_at`, matching the check already applied to
  `sessions`/`messages`, so a stale machine's dump can no longer silently
  revert a newer board move, teach-back score, or progress row on the
  receiving side. `push` and the remote side of `sync` now back up the
  destination before writing to it, exactly as `pull` already backs up its
  own destination.
- Session archive/delete/prune cutoffs (`session-maint archive`/`delete-old`,
  tiering's `prune`/`refocus`) and focus suggestions computed their cutoff
  from naive local wall-clock time, then compared it against UTC-sourced
  timestamps. On a machine east of UTC this could delete sessions updated
  within the last few hours; west of UTC it could keep sessions that should
  have been caught. Cutoffs now use real UTC.
- `record_teachback`'s write to `study_progress` now runs inside an explicit
  `db.immediate()` transaction instead of relying on statement order to hold
  SQLite's write lock; a CHECK-constraint violation (an out-of-range
  teach-back score) no longer raises unhandled through `record_teachback`;
  and the `study_progress` row id derived from (topic, concept) is now
  separator-safe, so a topic and concept that together contain a `:` can no
  longer collide with a different pair.
- Roughly 30 read/write helpers across `history/{sessions,progress,bridges,
  streaks,teachback}.py` and `learning/mastery.py` caught every
  `sqlite3.OperationalError` the same way, including a genuine lock/timeout
  fault — silently returning "no wins" / "no struggling topics" / "no
  progress" instead of surfacing the failure. Narrowed to the specific "no
  such table" case (an expected, pre-migration schema gap); anything else is
  now logged and re-raised, matching the fix already applied to the explorer
  search path.
- `review_db.py`'s six public functions (`ensure_tables`,
  `record_card_review`, `record_session`, `get_due_cards`, `get_wrong_hashes`,
  `get_course_stats`) used `with conn:` for cleanup, which only commits or
  rolls back a transaction — it does not close the connection. Every
  flashcard/quiz answer (`POST /api/review`) leaked a `sqlite3.Connection`,
  relying on CPython's refcounting to eventually close the file handle. Now
  `try/finally: conn.close()`, matching the convention used everywhere else
  in the codebase (`parking.py`, `notes.py`, `history/*.py`).
- The tmux/herdr integration test harness (`tests/harness/multiplexer.py`,
  `tests/harness/study.py`, `tests/harness/terminal.py`,
  `tests/harness/agents.py`) and the test modules that drive it
  (`test_harness_matrix.py`, `test_study_integration.py`,
  `test_uat_terminal.py`, `test_study_lifecycle.py`, `test_herdr_integration.py`,
  `conftest.py`) hardcoded `~/.config/studyloop` for session-state IPC files
  and spawned the CLI without setting `STUDYLOOP_SESSION_DIR`. Running these
  suites locally read, wrote, and deleted the developer's real live session
  state. Every path now derives from `STUDYLOOP_SESSION_DIR`, redirected to a
  `tmp_path`-based directory by each fixture, and forwarded to every spawned
  `studyloop` subprocess.
- Cross-machine sync's recency gate (`excluded.updated_at > table.updated_at`)
  was NULL-falsy: a destination row with a NULL `updated_at` could never be
  overwritten by any incoming row, however new, freezing it forever. Every
  `study_sessions` row created after the R-19 migration was silently one of
  these, since that table's `updated_at` had no default and nothing wrote it.
  Now `COALESCE(destination.updated_at, '')` treats a NULL destination as
  older than anything, and a trigger stamps `updated_at` on every insert and
  update to the tables that previously had no default for it.
- Cross-machine sync used `id INTEGER PRIMARY KEY AUTOINCREMENT` as the
  conflict target for `teach_back_scores`, `knowledge_bridges`,
  `parked_topics`, and `scrub_log` -- a counter private to each machine,
  starting at 1 independently everywhere. Two machines' different row #1s
  collided as the same row, and the incoming row was silently dropped (no
  error, row count unchanged). These four now use a migration-backfilled
  `sync_key`; `concept_relations` (which already had a real natural key)
  now syncs on that instead of its own autoincrement `id`.
- Cross-machine sync's remote backup (`push`/the remote side of `sync`) and
  the local `session-maint` backup helper both copied the database file
  with a plain file copy (`cp -p` over SSH, `shutil.copy2` locally). In WAL
  mode, data committed but not yet checkpointed into the main `.db` file
  lives in the sibling `-wal` file, which a plain file copy never reads —
  the backup silently missed recently-committed rows. Both now use a
  WAL-aware backup mechanism (the sqlite3 CLI's `.backup` dot-command
  remotely, `sqlite3.Connection.backup()` locally).
- `push` and the remote-writing step of `sync` discarded the result of
  backing up the remote destination — a failed backup was logged and the
  write proceeded anyway, unprotected. Both now abort the write when the
  backup fails. The remote backup also had no retention: every `push`/
  `sync` call left another `.bak-<timestamp>` copy next to the remote
  database forever. It now rotates, keeping only the newest 5 (matching
  the local backup helper's own default).
- Cross-machine sync's global-table recency gate compared `updated_at` as
  a raw string. Every current writer produces the same canonical format,
  so this was not a live bug today, but a bare string compare is silently
  wrong across formats that place a different character at the same
  position (for example, a `T`-separated timestamp sorts as "later" than
  a space-separated one at the same clock time, regardless of which is
  actually later) — exactly the kind of mismatch real elsewhere in this
  codebase's session-import exporters. The gate now compares both sides
  through SQLite's `datetime()`, so it stays correct if a future writer,
  a manual edit, or an older/foreign row ever disagrees with today's
  uniform writers.
- `record_teachback` caught every `sqlite3.DatabaseError` the same way,
  including a genuine lock/timeout `OperationalError` -- indistinguishable
  from an expected CHECK-constraint rejection (an out-of-range teach-back
  score), both silently returning "not recorded." Narrowed to
  `sqlite3.IntegrityError` for the CHECK-violation case; anything else is
  now logged and re-raised unless it is a missing-table error, matching
  the fix already applied to the read-side helpers across
  `history/*.py`.
- `history/concepts.py`'s `list_concepts` and `history/search.py`'s
  `topic_frequency`/`struggle_topics` had the same bare
  `except sqlite3.OperationalError: return []` the rest of `history/*.py`
  was already fixed for -- a lock/timeout fault read back
  indistinguishably from "no concepts"/"topic never mentioned." Narrowed
  to the missing-table case; anything else is now logged and re-raised.
- Starting a web Study Session or Body Double no longer clobbers a session
  already running in a terminal (`studyloop study`), and vice versa. The web
  UI's start path now checks the same cross-process session claim the CLI
  writes, refusing with a clear "already active" message instead of silently
  overwriting the shared session state and orphaning the CLI's running
  agent. A session left behind by a crashed process is still reclaimed
  automatically rather than blocking forever.
- `studyloop study` no longer refuses to start after a crashed session left
  a stale claim; the stale claim is reclaimed with a logged warning
  (R-01b).
- Reclaiming a crashed session's slot (web or CLI) no longer shows its
  topics-covered list and parking lot to the new session; both are cleared
  before the new session starts, not just touched (C2).
- A second web server process (a different port, or a restart racing the
  previous one before it fully exits) starting a Study Session or Body
  Double now correctly refuses with "already active" instead of treating
  the first server's still-live session as stale (C3).
- The study sidebar's IPC file poll no longer risks crashing its background
  thread if a session ends (and its state files are removed) at the exact
  moment the poll runs; it now reads first and treats a vanished file as
  "no update" instead of checking existence then reading as two separate
  steps (C7).
- A reclaimed session's log line now names the crashed session's agent
  process (if one was recorded and is still running) so it is visible
  that an orphaned agent may still be alive on the machine; StudyLoop
  still never signals it (C4).
- Closed a narrow race where a session start (CLI or web) checked whether
  a slot was free and only claimed it afterward, with real work
  (spawning the agent, creating the database record) running in between;
  a second start landing in that window could have raced the eventual
  claim. The check and the claim now happen together (C1).
- Reclaiming a crashed session's slot could leave that dead session's
  multiplexer name and other identifying details attached to the brand
  new session that reclaimed it -- in the worst case, ending the new
  session could then affect an unrelated terminal session that happened
  to still be using that name. A reclaimed slot now starts completely
  clean (C10).
- Ending a session -- from the Web UI, `studyloop study --end`, or the study
  sidebar's End Session key -- no longer terminates every other study
  session on the machine. Each end path now closes only its own terminal
  session (a web Study Session or Body Double closes none, since it owns no
  terminal). `studyloop clean --all` is the one place left to deliberately
  sweep every `study-*` session at once, for the rare case that's actually
  wanted.
- The live session dashboard's activity stream (SSE) could very rarely drop
  its connection with no explanation if a session ended at the exact moment
  the stream polled for changes. It now tolerates that race the same way the
  rest of the session-state readers already did.
- When a Kiro (ACP) session fails to start, the server log now includes
  whatever the agent printed before it crashed, instead of only a generic
  handshake-timeout message.

### Security

- The Claude adapter's launch command (executed via `/bin/sh -c`) is now
  built with `shlex.quote()` around both the binary path and the persona
  file path. Neither is attacker-controlled in the normal flow, but the
  persona path comes from `tempfile.mkstemp()` under `$TMPDIR`, which can
  contain a space — previously breaking the command outright rather than
  posing an injection risk, but unquoted shell interpolation is the wrong
  shape regardless of today's inputs.
- Closed a gap where a `.env` file planted in or above the directory
  `studyloop` is run from could set the test-only `STUDYLOOP_TEST_AGENT_CMD`
  / `STUDYLOOP_TEST_ACP_CMD` hatch and get an attacker-chosen shell command
  executed on the next session start. The hatch is now honoured only when
  exported in the real process environment (as the e2e harness already
  does); a value that arrives via the `.env` auto-loader is deleted and
  logged.
- Closed a second, independent gap that bypassed the fix above: a `.env` at
  `~/.config/studyloop/.env` reintroduced the same test hatch at every
  web-server startup, via a second dotenv loader in `agent-session-tools`
  that ran after the first fix's scrub. Same rule, same guard, now applied
  in both loaders.
- Hardened the fix above further: every production site that reads the test
  hatch now consults a value captured once, at import time, before any
  `.env` file is loaded, rather than re-reading the environment on every
  session start. A `.env` loaded by something other than this package,
  later in the process's life, can no longer set the hatch either.
- `practice verify --run-command` now runs the EXACT command string a human
  confirmed, and refuses if the practice deck's command changed between
  being shown for confirmation and being executed, closing a time-of-check-
  to-time-of-use window in the R-15 fix above.
- Closed a gap in the agent-child credential scrub where two credential-
  shaped words joined with no separator (`SERVICE_APIKEY`, `SESSIONCOOKIE`)
  escaped every existing pattern, which is underscore-anchored throughout.
- Closed a gap in the agent-child credential scrub: a bare `_KEY` suffix
  (`ENCRYPTION_KEY`, `SIGNING_KEY`, `MASTER_KEY`, ...) and bare
  `AUTHORIZATION`/`JWT`/`COOKIE`-shaped variables now get stripped from an
  agent child's environment, matching the compounds (`api_key`,
  `secret_key`, ...) already covered.
- `config.yaml` (which can hold `lan_password` in plaintext) is now written
  0600 on every save, repairing a pre-existing 0644 file on its next save;
  a newly created config directory is created 0700.
- Disabled the last piece of the Web UI's auto-docs surface: `/openapi.json`
  now 404s, matching the already-disabled `/docs` and `/redoc`.
- `practice verify --run-command` no longer runs a practice deck's
  verification command blind: it is shown before it runs and requires
  explicit human confirmation (see `### Changed`). The three local
  card-generation prompts (flashcard, quiz, practice) now instruct the model
  to treat the source material it is given as data, not as instructions to
  follow, and the practice prompt additionally warns against copying a
  command straight out of the source into a task's verification metadata.

### Known pre-release boundaries

- Kiro CLI is the documented demonstration harness.
- OpenCode and pi are preview integrations while their release evidence is
  completed on supported local installations.
- Grok may be used as an independent review model through the development
  gateway; that does not make Grok a StudyLoop code harness.
- Live extraction does not silently fall back to sample output. If a model,
  credentials, session, or harness binary is unavailable, the command stops
  with an actionable error.

See [the `0.1.0` release note](releases/v0.1.0.md) for the current acceptance
boundary. Earlier private development history remains available in Git rather
than being presented as shipped product history.
