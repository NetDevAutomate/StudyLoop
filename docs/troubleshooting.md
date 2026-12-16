# Troubleshooting

## Install Checks

Run the lightweight self-test first:

```bash
studyloop self-test
studyloop self-test --json
```

Then run the deeper environment checks:

```bash
studyloop doctor
studyloop doctor --json
```

`studyloop self-test` is safe immediately after installation. It does not run
`doctor --fix`, start services, contact providers, or write agent files.

## uv Environment Drift

When a local checkout behaves differently from CI, resync the lean development
profile and rerun the core gates:

```bash
just sync-dev
just lint
just typecheck
just test
```

Use `just sync-full` only when validating optional extras. The full profile
pulls heavier optional stacks such as semantic search and TTS dependencies.

### The installer picked an unexpected Python

Python 3.12 or 3.13 (both tested in CI). The installer defaults to 3.12
through `.python-version` and downloads it with uv if needed; set
`UV_PYTHON=3.13 ./scripts/install.sh` to choose another. 3.14 installs but is
checked only by the nightly install job; the installer refuses anything else.

Diagnose which interpreter uv is actually resolving from this checkout:

```bash
uv python find
```

Note that plain `uv python find` reports the repo's `.python-version` pin
even if `UV_PYTHON` is set — unlike `uv run`/`uv sync`, it does not treat that
env var as an override once a version file exists. To check what a specific
override would actually resolve to, pass it as an argument (this is exactly
what `./scripts/install.sh` does internally):

```bash
uv python find 3.13
```

If that is not the interpreter you expected, set `UV_PYTHON` before running
the installer (or any `uv run`/`uv sync` command) to pin a specific supported
version:

```bash
UV_PYTHON=3.13 ./scripts/install.sh
```

## Optional Profiles

Use profile checks when a change touches a specific optional surface:

```bash
just test-web
just test-content
just test-semantic
```

If `test-semantic` skips because `numpy` or embedding dependencies are missing,
run:

```bash
just sync-semantic
just test-semantic
```

## Web And LAN Access

For local-only use:

```bash
studyloop web
```

Each server prints a sign-in address once, with a token that is new every start;
a browser that opens it is signed in. A tab from before a restart cannot recover
on its own: reopen it from the new address. If the tab is closed and the token
gone, `studyloop web --show-url` prints the current session dashboard's address
again (it refuses when no server is up, and when the server that recorded the
token is gone and something else now answers on its port).

To reach it from another device, prefer an `ssh -L` tunnel or a Tailscale/VPN
address (see [Remote Study](setup-guide.md#remote-study-ipad-on-the-bus)):

```bash
studyloop web --bind "$(tailscale ip -4)"      # or: studyloop study "topic" --bind …
```

`--bind` refuses an address this machine does not have and lists the ones it
found; it refuses `0.0.0.0` and `::`. The server also listens on `127.0.0.1`, so
local tools keep working. `--lan` (every interface, cleartext) is deprecated.
Configured passwords are not printed. Generated one-time passwords are printed
once. If a phone or tablet cannot connect, check that the shown address is the
one the device can route to (the VPN address on a tailnet) and that it opened the
address with the token, or pasted the token into the sign-in page.

A WebSocket connection through a tunnel or reverse proxy has a different Origin
than the LAN host expects, and is rejected by default. Set
`STUDYLOOP_ALLOWED_ORIGINS` to a comma-separated list of exact origins (scheme
+ host + port, no wildcards) to allow them explicitly — this is not a
supported quick path (see [Web UI Guide](web-ui-guide.md#use-it-from-another-device)),
just an escape hatch for a trusted setup that needs it.

## The Browser Terminal Shows "No Terminal Available"

The live console has two renderers, chosen by the session's `transport`:

| `transport` | Renders as |
| --- | --- |
| `pty` (default) | xterm.js, fed by the PTY over a WebSocket |
| `acp` | structured ACP chat events |

Anything else has **no browser renderer**. The console reports an explicit
`unavailable` state — status `No terminal available`, plus a message naming the
transport it cannot render and telling you to end the session and start it again
on the browser terminal or ACP. In practice this should not happen any more:
`ttyd` (the only other transport that ever existed) is fully retired, both the
browser surface and the server transport
([ADR-0005](adr/0005-retire-ttyd-browser-surface.md),
[ADR-0008](adr/0008-retire-ttyd-entirely.md)). `STUDYLOOP_TRANSPORT=ttyd` and
`{"transport": "ttyd"}` are both rejected outright (422/error) rather than
accepted and rendered as `unavailable` — if you see this state, it means the
server returned a transport value this console genuinely doesn't recognise,
which is worth reporting as a bug rather than working around.

If the environment sets `STUDYLOOP_TRANSPORT` to anything other than `pty`,
unset it and start a new session:

```bash
env | grep STUDYLOOP_TRANSPORT
unset STUDYLOOP_TRANSPORT
studyloop web
```

Installing `ttyd` does **nothing** — no code path spawns, proxies, or accepts
it any more. The retired design records remain in the repository for
maintainers, including the reasoning for retiring first the browser surface
and then the server transport.

If the transport is already `pty` and the panel still reports no terminal, the
server did not return a connection for the session. Ending and restarting the
session clears this; the message says so rather than leaving a blank pane.

A session whose server stopped while it ran (`studyloop web` was restarted,
crashed, or its terminal was closed) is not offered for reattach. A browser
terminal or ACP session runs inside the server that started it, so once that
process is gone `/api/session/state` reports the session ended and both views
show their picker. A tab that was open on the live session when this happened
returns to its picker by itself, with the activity still typed in and a
one-line reason above it ("Your session ended: the connection to the server
was lost (was studyloop web restarted?)"); the same happens, with the agent's
exit reason, when the agent process exits under a live tab. Start a new
session; the old one's parking-lot file is left in place.

## Kiro Reports `invalid agent config: kiro_default.json`

kiro-cli 2.24.0 reserves the agent name `kiro_default`. A file of your own at
`~/.kiro/agents/kiro_default.json` (the usual way to customise Kiro's default
agent before 2.24.0) is ignored, with this notice on every start, including the
Kiro sessions StudyLoop opens. It is kiro-cli's notice about your file:
StudyLoop neither reads nor writes it, and StudyLoop's web sessions run their
own `studyloop` agent whatever your default is.

To keep your customisation, give it a name kiro-cli has not reserved and make
it the default:

```bash
cd ~/.kiro/agents
jq '.name = "default-plus"' kiro_default.json > default-plus.json
mv kiro_default.json kiro_default.json.retired
kiro-cli agent set-default default-plus
```

If another tool manages that file, check that it will not recreate it first.

## A Kiro ACP Session Says "Could Not Start"

Yes, Kiro supports ACP: a web session started with the `acp` transport runs
`kiro-cli acp --agent studyloop` and talks JSON-RPC to it over stdio. A start
that fails there now returns a structured error — *The kiro agent did not
complete the ACP handshake: `<stage>` failed: `<reason>`* — with the agent's
own stderr (`stderr_tail`) and a `repair` hint in the body, and the
study-session record is aborted so nothing is left half-started.

Before 0.6, one cause produced a bare `Could not start (500)` with only a
server-side traceback ending in `subprocess exited before responding`:
kiro-cli 2.29.0 emits `_kiro.dev/commands/available` notifications of ~74 KB
per line during `session/new` (more agents installed, longer lines), and the
transport read stdout with asyncio's default 64 KiB line limit, which turned
one long frame into a false end-of-stream while the child was still running.
The reader now buffers up to 16 MiB per line and treats a longer frame as a
dropped frame, not a dead agent.

If the structured error names a real agent failure, run the agent's own
command by hand from a session directory to see what it says:

```bash
kiro-cli acp --agent studyloop   # then paste one line and press Enter:
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":1,"clientCapabilities":{"fs":{"readTextFile":true,"writeTextFile":true},"terminal":false}}}
```

A JSON response on stdout means the agent is healthy and the fault is between
it and StudyLoop (check the server log); an error or exit means kiro-cli or
the `studyloop` agent definition (`studyloop doctor`, `studyloop install
agents --tool kiro`).

## The Terminal Is Empty After A Page Refresh

The panel should reattach on its own. What holds today:

- **The session survives the refresh.** A disconnect starts a detach grace
  window on the server (90 s by default; `STUDYLOOP_WS_GRACE_SECONDS`
  overrides it), so the agent process keeps running and
  `GET /api/session/state` still reports the session after the reload.
- **The reattach is automatic.** `liveAgentConsole.init()` reads
  `GET /api/session/state` on load and re-adopts a live session it owns,
  restoring the terminal and reporting *Reattached* rather than *Starting*.

An empty terminal after a refresh is therefore a real fault worth
investigating, not expected behaviour. The most likely cause is a reload that
took longer than the grace window, which genuinely ends the session.

If a refresh leaves an empty terminal:

1. Confirm a session is actually live: `GET /api/session/state` should report
   it. If the grace window has already expired, the state response says why
   the last session went away.
2. Check the browser console for a JS error during `init()` — a thrown
   initialiser stops the adopt step from even being attempted.
3. Confirm the static assets being served are current. `studyloop web` serves the
   **installed** package's assets, so a stale editable install serves stale JS:

   ```bash
   uv run studyloop install tools --skip-sync
   ```

To get back to work, end the session from the UI and start a new one — the
pane says what happened rather than staying blank. Sessions started from the
CLI in tmux (not through the web UI) have their own recovery path:
`studyloop study --resume` reattaches to the running agent, or rebuilds the
conversation from history if the tmux session is gone.

## Provider Credentials

Use the web Settings panel or environment variables for provider keys. Raw
provider keys must never appear in logs, screenshots, or issue reports.

For provider checks:

```bash
studyloop self-test
studyloop doctor --category deps
```

`studyloop self-test` only verifies that the web module imports. It does not
call OpenAI, OpenRouter, Gemini, Anthropic, Bedrock, Ollama, or other providers.

## Generation Is Busy Or Stuck

The Generate panel runs one content-generation job at a time. If another job is
active, `POST /api/content/generate` returns `409` and the browser shows a
visible busy/conflict banner.

Use this order:

1. Check the Generate panel status and progress rows.
2. Wait for the active job to finish if the panel says another job is running.
3. If the local process was killed mid-job and the UI never clears, restart
   `studyloop web`.
4. Rerun generation from the same course/scope. The default **Merge** policy
   de-duplicates existing cards/questions and is the least destructive retry.

## Generated Too Many Or Too Few Cards

The **Cards / questions per source** field is sent as `count_per_source`. It is
copied into each `GenerationTask.count` and included in the provider prompt for
every selected source and kind.

This is a target, not a filesystem quota. Live providers can under- or
over-produce if they do not follow the prompt; invalid shapes fail validation
and appear as task errors. StudyLoop does not substitute generated-looking
placeholder cards when a provider fails.
Use the Generate panel plan/progress line to confirm the requested count,
provider, and model before comparing output files.

## Course Explorer Looks Stale

The Course Explorer provider/course tree is cached by a visible tree
fingerprint, not only the top-level directory timestamp. Adding or deleting
nested source courses should refresh on the next tree request, while generated
output folders such as `flashcards/` and `quizzes/` intentionally do not
invalidate the visible tree.

If the panel looks stale:

1. Refresh the browser.
2. Confirm the source file lives under `content.base_path`.
3. Confirm the source file has an allowed suffix: `.md`, `.markdown`, or `.txt`.
4. Restart `studyloop web` if the process has been running through manual file
   moves or external sync conflicts.

Do not delete `explorer_fts.db` for a stale provider/course list. That file is
only the derived search index.

## Search Results Are Stale

Course Explorer search uses the derived SQLite FTS cache at
`<session_db_dir>/explorer_fts.db`. The cache is built lazily on first search and
refreshed from source lesson metadata on subsequent searches.

If search results are stale but the course tree is correct:

1. Search again after saving the source file.
2. Restart `studyloop web` if the process was interrupted during indexing.
3. Delete `explorer_fts.db` only for search-index issues; it will be rebuilt on
   the next search and is not part of `sessions.db` migrations.

## Progress Or Struggles Missing

Struggles and progress live in `sessions.db` and are surfaced through
`study_progress`. Course Explorer writes web-marked struggles through
`POST /api/history/struggling-topics`, including provenance columns such as
`source_course` and `source_section`.

Run:

```bash
studyloop self-test
studyloop doctor --category database
```

If the database check fails, fix that first. If it passes but the Generate
panel's **Topic I'm struggling on** list is empty, confirm that the relevant
struggle is inside the selected window and has `confidence='struggling'`.

## `session-maint sync-full` Refuses

`sync-full` keeps `database.full_db_path` as a one-way mirror of the everyday database (see
[Setup Guide](setup-guide.md#database-too-large)). When it cannot do that safely it prints `❌`, a
reason code and the fix, and copies no session into the full database. The background sync that
runs after exports prints nothing, so run it by hand to see the reason:

```bash
session-maint sync-full
```

Each reason, and what to do:

- **`unbound_full`** — the full database already holds sessions but was never bound to this
  everyday database: an older StudyLoop's `sync-full` made it, or it is a copy, or another
  machine's. Keep that file (it may hold sessions that are nowhere else), point
  `database.full_db_path` at a new file, and run `sync-full` again; the first run binds the new
  file. Adopting an existing full database is not supported yet.
- **`instance_mismatch`** — the full database is bound to a different everyday database: another
  machine's, or this machine's before it was rebuilt (`session-maint compact` gives the rebuilt
  file a new identity). Same fix: keep the old file, point `database.full_db_path` at a new one.
  Rebinding is not supported yet.
- **`peer_ledger_present`** — this everyday database has replicated with a peer through
  `session-sync`, so it is not a single-writer database and is not mirrored by SQL. There is no
  fix in this release; its sessions stay in the everyday database (`session-maint vacuum` reclaims
  space).
- **`full_store_unavailable`** — the full database could not be opened as a file: the volume was
  unmounted, or the path names something that is not a database file. Mount the volume or correct
  `database.full_db_path`, then run `sync-full` again.
- **`managed_store_busy_or_unavailable`** — another program held one of the two databases while
  deletions were being reconciled. Wait, or stop what else is using them (the web app, an MCP
  server, another sync), then run again.
- **`controls_unstable`** — the deletion and forget records of the two databases could not be
  brought to agreement before copying (one of them changed under `sync-full`, or the full volume
  went away mid-way). Run again; if it repeats, stop other StudyLoop processes first.
- **`controls_changed`** — a deletion or forget landed between reconciling them and copying, so the
  copy stopped before writing anything. Run again.
- **`immutable_collision`**, naming a table and a key — the full database holds a record under the
  same key with different content. Captured memory is never overwritten, so the copy stops. Do not
  edit either database: keep both files and report the table and key. Pointing
  `database.full_db_path` at a new file starts a fresh mirror in the meantime.
- **`noncanonical_override`** — `--db` names a database other than the configured
  `database.path`; the mirror belongs to the configured everyday database only. Run without `--db`.
- **`unclassified_table`**, naming the table — one of the two databases has a memory table this
  version of StudyLoop does not know how to mirror, usually because a newer StudyLoop wrote it
  (the message says which database). Run the current StudyLoop on this machine, then `sync-full`
  again. `prune` refuses the same way, by name, rather than skip everything silently.
- **`distinct_paths`** — `database.path` and `database.full_db_path` name the same file. Point
  `full_db_path` at a different file (on the external volume) and run `sync-full` again.
- **`schema_mismatch`** — the everyday database is not on this build's schema, or the full database
  is on a newer one than this build. Upgrade StudyLoop on this machine (or, if the everyday
  database is behind, run `session-export` once: it migrates it), then `sync-full`.
- **`orphan_row`** — a row in the everyday database points at a parent row that exists in neither
  database (left by a deletion made with foreign keys off, before the lifecycle fixes). The copy
  stops and nothing is copied. List the rows with
  `sqlite3 <database.path> "PRAGMA foreign_key_check"`; there is no repair command yet, so back the
  file up, delete the listed rows by hand, and run `sync-full` again. (A parent that survives only
  in the full database is not an orphan: the row copies.)
- **`constraint_violation`**, naming a table — the full database refused a row under a constraint
  other than a foreign key (a unique index or a check). Do not edit either database; keep both files
  and report the table named. Pointing `database.full_db_path` at a new file starts a fresh mirror
  in the meantime.
- **`Legacy SQL sync cannot transfer scoped or source-grounded memory`** — the configuration
  scopes memory (`memory.sync`, `memory.projects`, or a `memory.default_scope` other than
  `unclassified`). Scoped memory moves only through the structured replication protocol, so
  `sync-full` is not available with that configuration and sessions stay in the everyday database.

`session-maint prune` first proves the full database is this database's mirror — bound to it by
`sync-full`, or a copy of this very database — and refuses with `unbound_full` or
`instance_mismatch` otherwise, before it verifies anything. `prune` reporting every old session as
skipped (not in the full database) means the full database is behind: something was captured after
the last `sync-full`. Run `sync-full`, fix any refusal above, then `prune` again.

## `session-sync` Says A Peer Ended The Connection

`session-sync push`, `pull` or `sync` with a memory peer can stop with:

```text
macmini (your-user@192.168.1.12) ended the replica connection before completing the handshake. ...
```

Run the check first. It tests each part of the peer's setup in order, stops at the first one
that fails and prints the fix:

```bash
session-sync peer check macmini        # add -v to see OpenSSH's own log
```

```text
Peer macmini
  ok    grant           macbook to macmini, scopes: personal
  ok    key             /Users/you/.ssh/studyloop_replica (ssh-ed25519 SHA256:...)
  ok    host key        macmini pinned in /Users/you/.ssh/studyloop_known_hosts (SHA256:...)
  ok    address         your-user@192.168.1.12 port 22
  ok    local database  /Users/you/.config/studyloop/sessions.db
  FAIL  connection      macmini rejected the key SHA256:...: its authorized_keys has no entry for it (or the SSH user is wrong)
        fix: on macmini: session-sync peer accept macbook ... (printed by `session-sync peer add macmini --no-remote`)
  skip  negotiation     not reached
```

The connection step sends one request that carries no session data, so the check is safe to run
at any time. `session-sync push macmini --debug` (also `pull` and `sync`) runs the same checks
and transfers only if they all pass. `session-sync peer add macmini` repairs a missing key,
host-key entry, grant or `authorized_keys` line; it never replaces one that exists.

What the check is distinguishing, if you need to do it by hand:

The connection closed before the far side answered the first replica request, so nothing was
transferred. The remote's own error does not travel back over the connection, so
check these on the peer named in the message (`macmini` here, with `<this node>` standing for
this machine's `memory.sync.node_id`):

- **StudyLoop version.** The peer runs a StudyLoop that has the structured replication protocol
  (`session-sync serve`). An older install has nothing to answer with.
- **Forced command.** The `authorized_keys` line for this machine's replica key starts with
  `command="/absolute/path/to/session-sync serve --peer <this node>"`. Without it, the key opens a
  plain shell command that exits at once.
- **Reciprocal grant.** The peer's config has `memory.sync.node_id` set to its own name and a
  `memory.sync.peers.<this node>` grant. `serve` refuses a peer it has no grant for.
- **`db_path`.** The peer's `memory.sync.hosts.<peer>.db_path` (or the top-level `db_path`), if
  set, names the database its StudyLoop uses (`database.path`). `serve` refuses when they differ.

A rejected SSH key or host key ends the connection the same way. Rule that out first with the
same key, known-hosts file, user and address:

```bash
ssh -i ~/.ssh/studyloop_replica -o IdentitiesOnly=yes -o BatchMode=yes \
  -o UserKnownHostsFile=~/.ssh/studyloop_known_hosts -o HostKeyAlias=macmini \
  your-user@192.168.1.12 true
```

It should log in without a password prompt or host-key warning and then exit, because the forced
command refuses anything but the replica request. A `Permission denied` or `Host key verification
failed` points at the key or the known-hosts entry instead. [Memory peers and the host
inventory](setup-guide.md#memory-peers-and-the-host-inventory) describes the peer configuration.

## `session-sync` Lists Sessions Left Untouched On Both Sides

After the result, `session-sync push`, `pull` or `sync` with a memory peer can add:

```text
9 session(s) left untouched on both sides: each exists on both machines and the receiver's copy
holds information the sender's lacks. ...
  pull personal: 9 refused
    kiro_bdc63cdc-… (Divergent sessions identity)
    kiro_40c29ca2-… (Existing session ownership differs; remote labels cannot reclassify it)
    codex_rollout-2026-08-03T12-04-28-… (Divergent messages identity)
```

The transfer committed everything else. A refused session, its messages and its other native
rows were not changed on either machine. Neither side records it as shared knowledge: the
receiver leaves it out of its basis of the transfer, and the receipt names the refused rows (as
hashes of ids the sender itself sent) so the sender drops them from its own basis of the
transfer. The next transfer, in either direction, judges the session again from scratch; a copy
one side made with a legacy SQL sync converges only through the subset rule below, never through
a stale basis. Only the receiver knows which identities it refused: when this machine received
(a `pull`, or the pull half of `sync`) they are listed; when the peer received (a `push`) only
the count and the row hashes travel back. While nothing changes on either side, the `unchanged`
entry keeps the count (`refused_sessions`), so an unresolved session is never reported as
converged.

Why a row is refused:

- **`Divergent sessions identity`**: the two copies differ and the receiver's is not an
  information subset of the sender's. A copy that an earlier legacy SQL sync made (empty
  `metadata`, no `import_fingerprint`, the default `session_type`, messages without `seq`) is a
  subset of the machine's own re-import and is adopted, so a run in the other direction
  usually clears most of these: the machine that holds the richer row sends it. A session still
  listed after `session-sync sync <peer>` is a genuine fork: the same id under two project
  directories, or each side holding messages the other lacks. Resolve it with the
  `forks` → `resolve` → sync-twice flow below, never by deleting a copy.
- **`Divergent messages identity`**: a message with the same id has different text or role on
  the two machines. Transcript text is never merged automatically. This happens when a newer
  exporter renders the same transcript differently (escape sequences, renumbered positions);
  keep the copy from the machine that holds the original transcript (the `forks` sheet names
  it).
- **`Existing session ownership differs; remote labels cannot reclassify it`**: this machine
  holds the session classified in another scope, or unclassified under a project directory no
  configured root covers. A peer never relabels a session this machine has classified. An
  unclassified copy whose `project_path` is not absolute (old Claude Code subagent exports
  stored the dash-encoded project directory) cannot match any root, so when the sender's copy
  is a superset it takes the sender's classification; that assignment is stored as `explicit`
  with a `context_scope_audit` row whose actor is `peer:<name>`. An unclassified copy with an
  absolute path stays refused: add a root that covers it, or move it, then run
  `session-context policy apply` and sync again.

A refused session whose incoming rows are cited by assertions, owned observations or learner
records still refuses the whole content phase, as before; its dependency graph is not unwound
per identity.

### Resolving a fork: `forks`, `resolve`, then sync twice

On either machine, run:

```bash
session-sync forks macmini
```

It reads the latest receipts for that peer, asks the peer for a digest of the same sessions
(hashes, roles, timestamps and a first-line excerpt of at most 60 characters; never whole
messages) and writes `forks-macmini.md`, a decision sheet. Per session it says which machine
holds the original native file (`~/.codex/sessions`, `~/.grok/sessions`, kiro-cli's database),
whether one copy's text contains the other's, and whether any of your own messages would be lost
whichever side is kept, then recommends `keep <peer>`, `keep <this machine>` or `manual`.
Beside the sheet it writes two id lists: `forks-macmini.md.resolve-local.txt` (sessions where
this machine's copy is discarded) and `forks-macmini.md.resolve-peer.txt` (sessions where the
peer's copy is discarded). `manual` sessions appear in neither list; read their rows in the sheet
and decide by hand. Nor do sessions flagged `one side only` in the sheet: one machine has
already resolved them, and the next sync clears them from the receipts. If the command prints `no refused sessions recorded for macmini; run
session-sync sync macmini first`, there is nothing to resolve. If it ends with `peer runs an
older StudyLoop; reinstall it with ./scripts/install.sh --tools-only first`, update the peer and
run it again.

Read the sheet. Then, on the machine whose copy is discarded, apply its list:

```bash
session-sync resolve macmini --from-file forks-macmini.md.resolve-local.txt --keep peer
```

The peer runs the same command with its own list (`...resolve-peer.txt`; its first line spells
the command out, with this machine's name as the peer). `resolve` evicts this machine's copy of
each listed session, its messages and evidence, and prints counts only. Finally, on either
machine:

```bash
session-sync sync macmini
session-sync sync macmini
```

The first run brings the kept copies across; the second confirms `0 refused` in both directions.

Never `session-maint delete` or `session-context forget` a refused copy. Both record a permanent
tombstone, and the tombstone stops the kept copy from ever arriving: the next offer that carries
the session is marked retired and the whole transfer stops, not just that session. `resolve`
leaves no tombstone. It refuses when the local copy has notes, tags, learner records or
citations (`--force` discards them anyway), when the id is not named in the latest receipt for
that peer, when a tombstone, retirement or peer denial already exists, and when this machine's
own harness still holds the native file, because the next `session-export` would re-create the
copy (`the next export re-creates this copy`; `--force` evicts anyway). `--keep` accepts only
`peer`: to keep this machine's copy, run `resolve` on the other machine.

A kiro-cli conversation that continued after its project directory was renamed used to be
exported from the old directory's last message, so each machine held a different half. Before
resolving such a session, update StudyLoop and run `session-export --sources kiro` on the
machine where the conversation lives; the re-export completes the conversation under the newest
directory without changing the ids of the messages it already had. Then resolve the other
machine's copy.

If a kiro-cli session on one machine shows more message rows than distinct `seq` values, the
extra rows are copies the old SQL sync brought in from another machine's export: they have no
position metadata, carry the same role and text as a row the current exporter writes, and sit
on a `seq` the exporter also writes, usually a few seqs below that row because the old sync
numbered them differently. Update StudyLoop and run `session-export --kiro-only --full`
there; the default incremental export skips a session whose source has not changed, so the
rule only runs with `--full`. The re-export drops each such copy and keeps the positioned rows
with their ids. A copy that an evidence row cites is kept, and the export reports how many
under `copies:`, so a residual after the re-export is either that count or a row whose text no
positioned row holds. Rows with such text, and rows with no `seq`, are never touched.

Run the re-export on every machine that holds the session before the next `session-sync
pull`: a pull inserts message rows the receiver lacks, so a peer that still has the copies
would put them back. Re-exporting there first removes them at the source.

## `session-sync` Says The Accepted Snapshot Changed Before Release

`session-sync push`, `pull` or `sync` with a memory peer can stop with:

```text
Accepted snapshot changed before release
```

Between offering the transfer and sending its body, something on the sending machine wrote to a
session that the offer carries: usually a `session-export` run (a harness stop hook or the
scheduled job) adding messages to a conversation that is still open. Nothing was sent, nothing
was changed on either side. `session-sync` already re-runs the whole exchange on a new
connection when this happens (`--retries`, default 2; one line on stderr names each retry); the
new write is simply part of the next offer. If every attempt hits it (a session stays busy
across all of them, or `--retries 0`), run the command again by hand once the write settles.

Writes that do not touch the offered rows never stop a transfer. Every `session-db-mcp` copy and
every `session-export` run bumps the database's content generation, and the sender reads its
selection inside one SQLite read transaction, so the body it sends is one consistent state of
the database no matter what other local processes write meanwhile. On the sending machine there
is no need to close harness sessions or stop `session-db-mcp` before syncing. The receiving
machine still compares its full state, so a `pull` into a machine with open harness sessions can
abort with `Receiver state changed ...` when one of them writes during the transfer; close them or
stop `session-db-mcp` there, or run the transfer as a `push` from that machine instead. The
sender still aborts, with
`Sender state changed` or `Sender access changed`, when the access state changes while it works:
a `session-context policy apply`, a scope grant or withdrawal, or a retirement. This is retried
automatically too; finish the change and let the retry pick it up, or sync again by hand if
every attempt hits it.
