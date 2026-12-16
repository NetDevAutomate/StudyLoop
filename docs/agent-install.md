# Connect your AI coding tool

StudyLoop turns a supported coding assistant into an AuDHD-aware Socratic mentor. You keep using the tool you already know; StudyLoop supplies the study behaviour, session context, and progress export.

## Supported in the initial pre-release

The core release harnesses are:

- **Kiro CLI** — the reference experience used in StudyLoop demos
- **Codex**
- **Claude Code**
- **pi** — core since 2026-09-16, when all five release-evidence items passed on a real install (`docs/architecture/plan-integration/receipts/harness-evidence-2026-09-16.md`)

StudyLoop also includes complete integrations for **OpenCode**, **Grok Build**, and **Antigravity CLI**. They are shown as preview harnesses until their live release checks pass on the target environment; the same receipt records exactly which check each one is still missing.

Gemini CLI is not a mentor harness in this pre-release.
Its presence on your computer will not make StudyLoop advertise or select it.

The `study-plan-architect` persona (Claude, OpenCode, Kiro) interviews you into
a study plan and evaluates it against real study evidence at the start,
middle, and end of a session — see [Study Plans](study-plans.md). It installs
alongside the mentor via `studyloop install agents` and starts with
`studyloop plan architect` on every harness (see "Start a study session"
below and each harness's section for the native name).

## Install automatically

From a StudyLoop source checkout, install every supported harness detected on your computer:

```bash
studyloop install agents
```

Or install one explicitly:

```bash
studyloop install agents --tool kiro
studyloop install agents --tool codex
studyloop install agents --tool claude
studyloop install agents --tool opencode
studyloop install agents --tool pi
studyloop install agents --tool grok
studyloop install agents --tool antigravity
```

Then check the result:

```bash
studyloop doctor --category agents
```

The installer links StudyLoop-managed definitions (copying the three Kiro agent files, see below) while preserving an existing file as a `.bak` backup when necessary. Use `studyloop install agents --uninstall` to remove what StudyLoop installed; see [Removing StudyLoop](#removing-studyloop) for exactly what that covers.

## Start a study session

The easiest route is the Web UI: open **Study Session**, choose an available harness, and start. From the command line:

```bash
studyloop study "Python generators" --agent kiro
```

Replace `kiro` with `codex`, `claude`, `opencode`, `pi`, `grok`, or `antigravity`.

## What each integration installs

### Kiro CLI

Kiro receives the `study-mentor` agent, its focused skills, and the voice helper. Start it directly with:

```bash
kiro-cli chat --agent study-mentor
```

Kiro is the demo harness because it makes the named mentor and session flow visible without requiring users to understand prompt files.

Kiro also receives the `study-plan-architect` agent. Start it directly with:

```bash
kiro-cli chat --agent study-plan-architect
```

Kiro also receives `studyloop`, StudyLoop's own agent for web sessions. Every
Study Session or planning session that runs Kiro over ACP starts
`kiro-cli acp --agent studyloop`, so your default Kiro agent — and whatever
prompt, steering, skills or MCP servers it loads — never configures a
StudyLoop session. It carries no persona (the session sends one), reaches only
StudyLoop's `studyloop` and `session-db` MCP servers, and pre-approves no
tools, the same grants ACP sessions had before it existed. You never start it
yourself; `studyloop doctor` checks that kiro-cli validates and lists it.

The three Kiro agent files (`study-mentor.json`, `studyloop.json`,
`study-plan-architect.json`) are installed as **copies** under `~/.kiro/agents/`,
not links: kiro-cli rewrites an agent file it loads (its hook and permission
schema migrate in place), and a link would carry that rewrite back into
StudyLoop's own sources. If kiro-cli has migrated your copy, that is expected;
`studyloop install agents --tool kiro` refreshes it from the shipped definition.
The directories beside them (`shared/`, `study-mentor/`, `study-plan-architect/`,
the skills) remain links, so their `file://` resources resolve exactly as before.

Kiro also receives the opt-in `studyloop-xtiles-wind-down` skill at `~/.kiro/skills/`, as a symlink to the shared copy described below. It stays silent unless your second-brain provider is `xtiles` and an `xtiles` MCP server is connected.

### Codex

Codex reads the `AGENTS.md` that `studyloop study` writes into each session directory, built from the shared mentor persona, and starts Codex there. That persona is Codex's only StudyLoop instruction (Codex has no steering slot), so it carries the session-start memory recipe (`session_search`, `memory_search`, `get_concept_context`, each with its CLI fallback) and the wind-down's second-brain gate itself; export is the session-end hook's job, and the persona says so. `studyloop install agents --tool codex` writes nothing into a repository: it wires the session-end export hook and both StudyLoop MCP servers.

Codex needs no skill link of its own: it reads `~/.agents/skills/` natively, which is where the shared `studyloop-xtiles-wind-down` copy lives. The skill stays silent unless your provider is `xtiles` and an `xtiles` MCP server is connected.

Codex has no named-agent feature, so the study-plan-architect persona reaches it the same way the mentor does — through the launcher, not a second `AGENTS.md`:

```bash
studyloop study --mode plan-architect --agent codex
```

### Claude Code

Claude Code receives the `socratic-mentor` agent and a session-export hook. The installer merges the hook into existing settings and does not replace unrelated hooks.

Claude Code also receives the `study-plan-architect` subagent, installed the same way. Inside a Claude Code session, ask for it by name ("use the study-plan-architect subagent to build my study plan"); `/agents` lists the installed subagents. Or launch it through StudyLoop with `studyloop study --mode plan-architect --agent claude`.

Configure Claude Code's model provider before starting a StudyLoop session. If
you use AWS Bedrock, Claude Code needs Bedrock enabled and valid AWS credentials
in its own settings or launch environment. A credit error from the direct
Anthropic service is a reason to check which provider Claude Code is using;
it does not establish that your Bedrock access is unavailable. StudyLoop's
mentor installation does not configure or switch your model provider.

It also receives the opt-in `studyloop-xtiles-wind-down` skill at `~/.claude/skills/`, as a symlink to the shared copy described below. It does nothing at all unless your provider is `xtiles` and an `xtiles` MCP server is connected.

### OpenCode

Two separate mechanisms write two separate sets of files, at two different times:

- **`studyloop install agents --tool opencode`** (the install command above) writes a **global** `study-mentor` agent definition to `~/.config/opencode/agents/study-mentor.md`, available to any OpenCode session on the machine, and registers both StudyLoop MCP servers (`session-db`, `studyloop`) into `~/.config/opencode/opencode.json`'s `mcp` object.
- **`studyloop study --agent opencode`** (starting a session) separately writes a **project-local** `.opencode/agents/study-mentor.md` and `.opencode/opencode.json` (both StudyLoop MCP servers, in OpenCode's own config schema) into that session's working directory. This happens at session start, not at install time — if you only ran the install command and are looking for these project-local files, that's why they aren't there yet.

Either path gets you the same mentor behaviour. StudyLoop does not choose or hard-code an OpenCode model; your working OpenCode provider and model remain authoritative.

Both copies of the mentor definition carry the same self-gated xTiles line as
Codex's. OpenCode reads the shared `~/.agents/skills/` hub directly, so the
installer does not create a redundant `~/.config/opencode/skills/` link.

OpenCode also receives a global `study-plan-architect` agent definition at
`~/.config/opencode/agents/study-plan-architect.md`. Select it from OpenCode's
agent picker, or launch it through StudyLoop with
`studyloop study --mode plan-architect --agent opencode`.

### pi

pi reads the project `AGENTS.md` and resumes through its native `--continue` option. Its session-export extension writes real pi sessions to StudyLoop’s session database at session end (the mentor runs `session-export --pi-only` itself only if you ask or the extension is reported missing); it does not generate fixture or placeholder progress.

Its `AGENTS.md` carries the same self-gated xTiles line. pi discovers the
shared `~/.agents/skills/` hub natively, so both the xTiles wind-down skill and
the session-memory skill are available without a duplicate link.

pi has no named-agent feature either, so reach the study-plan-architect
persona through the launcher: `studyloop study --mode plan-architect --agent pi`.

### Grok Build

Grok Build is xAI's terminal coding agent (binary `grok`). Like Codex, it reads the `AGENTS.md` that `studyloop study` writes into each session directory, so there is no Grok-specific persona and no `agents/grok/` directory, by design. `studyloop install agents --tool grok` writes nothing into a repository. Launching through `studyloop study` creates the session context and starts Grok Build in that directory; it resumes through its native `--resume` option.

Grok Build discovers the shared `~/.agents/skills/` hub natively (its skill discovery scans `.agents/skills/` at every tier), so the `studyloop-session-memory` skill reaches it with no Grok-specific link.

Grok Build has no named-agent feature: `studyloop study --mode plan-architect --agent grok` launches the study-plan-architect persona the same way.

Grok Build asks "Do you trust the contents of this directory?" for every fresh
session directory and swallows anything else typed until it is answered. In an
interactive session, answer `y`. For unattended sessions (the acceptance lane),
set `STUDYLOOP_GROK_TRUST_SESSION_DIR=1` and StudyLoop pre-trusts the session
directory (and its parent) in `$GROK_HOME/trusted_folders.toml` — Grok's own
trust file, nothing else. This is opt-in on purpose: it edits your Grok
security state, so it never happens silently (council review, 2026-09-16).

If `grok` is not on your PATH yet:

```bash
curl -fsSL https://x.ai/cli/install.sh | bash
```

Then confirm the wiring:

```bash
studyloop doctor --category agents
```

Doctor checks that the `grok` binary responds. There is no installed Grok definition to check: the launcher writes the persona as `AGENTS.md` into each session directory, and the repo-root `AGENTS.md` is the contributor file.

### Antigravity CLI

Antigravity CLI is Google's terminal coding agent (binary `agy`). Like Codex and Grok Build, it reads the `AGENTS.md` that `studyloop study` writes into each session directory, so there is no Antigravity-specific persona and no `agents/antigravity/` directory, by design.

Antigravity CLI asks to trust a fresh workspace before it will read or edit anything in it. StudyLoop answers that prompt for you on every launch by passing `--settings '{"trustedWorkspaces": ["<session_dir>"]}'` on the command line — a per-invocation argument, not a write to your global `~/.gemini/antigravity-cli/settings.json`. That file is never touched; trust is supplied fresh every session and forgotten when the process exits. The path inside `trustedWorkspaces` must be the exact, non-canonicalized directory StudyLoop passes — Antigravity CLI compares it as a literal string against its own reported working directory, not a resolved realpath, so the launcher never substitutes one spelling for the other.

`studyloop install agents --tool antigravity` writes nothing into a repository and installs no agent definition: it registers StudyLoop's `session-db` and `studyloop` MCP servers globally with `agy mcp add`, the same point at which Grok Build's are registered with `grok mcp add`. `studyloop install agents --uninstall` removes them the same way, with `agy mcp remove`. `agy` itself can block for up to 60 seconds waiting for sign-in when it is not signed in — but registration is hardened specifically against that: if `agy` is not on PATH, or the OAuth token file it writes on sign-in (`~/.gemini/antigravity-cli/antigravity-oauth-token`) does not exist, registration (and unregistration) is skipped immediately with no `agy` subprocess call at all, so `studyloop install agents`/`--uninstall` never waits on that block. When `agy` IS signed in, every registration call still carries its own 10-second timeout, well under the 60-second risk.

Launching through `studyloop study` creates the session context and starts Antigravity CLI in that directory; it resumes with its native `--continue` option, which StudyLoop passes unconditionally — safe even the first time, when there is no prior conversation to resume.

If `agy` is not signed in when you launch a session directly (outside `studyloop doctor`, which only runs the instant, offline `agy --version` health check), it waits up to 60 seconds for you to sign in before exiting — StudyLoop does not intercept a direct launch the way it does `install agents`, so budget for that wait if you have not signed in yet. There is no separate "launch timeout" StudyLoop imposes on top of it.

Antigravity CLI has no native lifecycle-hook surface at all — no launch-time, session-end, or equivalent mechanism was found for `agy` — so `studyloop doctor` reports that absence as a documented N/A, not a silent gap or an auto-fixable warning. Run `studyloop install sweep` to schedule session-export on a timer instead; without it, Antigravity CLI sessions are only exported the next time something else (another hook, or a manual `session-export`) runs.

Antigravity CLI is treated as a hub-served harness for the shared skills in `~/.agents/skills/` (`studyloop-xtiles-wind-down`, `studyloop-session-memory`): no per-harness link is installed for it, the same as Codex, OpenCode and Grok Build. The evidence for `agy` actually reading that hub is weaker than for those three — a single secondary web source, never live-probed, reports cross-tool skill discovery at `~/.agents/skills/` since `agy` v1.5.16 — so if a future `agy` release does not read that directory, the skills silently go unseen rather than erroring; `session-query` directly, or asking the mentor to run it, still surfaces a prior session either way.

Session export reads two separate stores under this one harness: `antigravity_cli` (`~/.gemini/antigravity-cli`, the CLI's own transcripts — a full exporter, covered by tests) and `antigravity_desktop` (`~/.gemini/antigravity`, the separate Antigravity Desktop application). The Desktop reader is built to read the same on-disk transcript layout Google documents for the CLI and is tested against fixtures of that shape, but it has **not** been run against a real Desktop install — the app was not available on the machine this exporter was written on. Desktop is also known to sometimes leave a conversation's transcript empty (a reported persistence bug); an empty transcript is counted as an empty session, not an error, and cannot be recovered. Desktop's `conversations/*.pb` files are not read at all. Antigravity IDE (`~/.gemini/antigravity-ide`) is a third, separate store that this release does not read or export from under any label.

If `agy` is not on your PATH yet, install it from Google's own instructions before running the commands above.

Then confirm the wiring:

```bash
studyloop doctor --category agents
```

Doctor checks that the `agy` binary responds. There is no installed Antigravity definition to check: the launcher writes the persona as `AGENTS.md` into each session directory, and the repo-root `AGENTS.md` is the contributor file.

## Session memory and automatic export

`studyloop install agents` installs one canonical
`studyloop-session-memory` skill into `~/.agents/skills/`. Codex, OpenCode,
pi, Grok Build and Antigravity CLI discover that hub directly; Kiro and Claude
receive links from their native skill directories. The skill
prefers the `session_search` MCP tool and falls back to the installed
`session-query` CLI, so a missing MCP registration never silently disables
retrieval.

The installer also installs a real lifecycle hook for every release harness
that exposes one:

| Harness | Automatic export hook | Query path |
|---|---|---|
| Kiro CLI | `stop` hook in the global `study-mentor` agent | bundled `session-db-mcp`, plus skill fallback |
| Codex | global `~/.codex/hooks.json` `SessionEnd` hook | shared skill + `session-query` |
| Claude Code | global `~/.claude/settings.json` `Stop` hook | native skill link + `session-query` |
| OpenCode | global plugin, `session.idle` event | shared skill + `session-db`/`studyloop` MCP + `session-query` fallback |
| pi | global extension, `session_shutdown` event | shared skill + `session-query` (no MCP by design) |
| Grok Build | global `~/.grok/hooks/studyloop.json` `SessionEnd` hook | shared skill + `session-db`/`studyloop` MCP + `session-query` fallback |
| Antigravity CLI | none — `agy` exposes no lifecycle-hook surface, so `doctor/harness.py` has no branch for it | `session-db`/`studyloop` MCP (registered at install time) + shared skill (unverified discovery) + `session-query` fallback |

All installed hooks run `session-export --<harness>-only` best-effort and never
block session close. Codex reviews and trusts a newly installed command-hook
hash on first use; StudyLoop does not bypass that security prompt.

The Claude Code, Codex and Kiro hooks run the same pinned, logged command
(`$HOME/.local/bin/session-export --<harness>-only --lock-timeout N
>>~/.config/studyloop/export-hook.log`, with a dated `FAILED exit=` line when the
exporter fails) and each passes a `--lock-timeout` a few seconds under its
harness's own hook timeout: Claude Code 25 s under a 30 s hook, Kiro 8 s under
kiro-cli's 10 s default, Codex 15 s under a 20 s hook. An export that queues
behind another `session-export` (see [concurrent
exports](cli-reference.md#concurrent-exports)) then gives up on its own and the
log says which writer it waited for; left at the exporter's 120 s default the
harness would kill the hook first, silently. Re-running `studyloop install
agents` (or `studyloop doctor --fix`) brings an older installed hook up to this
form in place: the command and the hook timeout are rewritten, the other hooks
in the file keep their bytes.

Check both layers (skill/query and hook/export), or repair them, with:

```bash
studyloop doctor --category harness
studyloop doctor --category harness --fix
```

### Desktop applications

A passing doctor check establishes installed wiring, not successful capture of
the most recent conversation. Check a known recent session with `session-query`.
See [conversation memory](session-memory.md) for repair and sharing limits.

Codex's official hook configuration is global (`~/.codex/hooks.json`) and is
used by Codex sessions that load that config, including the Codex app. Claude
Code's hook is installed into Claude Code's own `~/.claude/settings.json`.
The consumer **Claude Desktop** application is a different product: this repo
has no evidence that it supports Claude Code hooks or writes Claude Code's
session store, so StudyLoop does not claim or fake support for it. Doctor
reports only evidence-backed coding-harness integrations.

**Antigravity Desktop** is different again: it is a tracked export-only source
(`antigravity_desktop`, see the Antigravity CLI section above), not a mentor
harness — there is no adapter, no installer, and no doctor row for it, and
`studyloop install agents` never touches it. `session-export` reads its store
if present on this machine, but that reader has not been exercised against a
real Desktop install; treat any Desktop session it finds as a bonus, not a
verified capture path.

## Study-plan tools over MCP

The `studyloop` MCP server (the `studyloop-mcp` command; per-harness
registration is in `agents/mcp/README.md`) exposes the learner's study plans
to any connected agent. Every tool
goes through the same plan application layer the CLI and Web UI use, so the
readiness gate, the lifecycle statuses and the "the Markdown document is the
source of truth" rule are identical on every surface. An agent that cannot
reach the MCP server can do most of this work with `studyloop plan …` at a
shell; two operations have no CLI command — revising an existing plan's
fields (title, topics, target date, energy floor, review cadence, notes,
milestones, status, and the mission: why, success criteria, constraints, out
of scope), and deleting a plan — and need an MCP-connected session
(`update_study_plan`, `delete_study_plan`) or the Web API (`PATCH` and
`DELETE /api/plans/{id}`; the Web UI itself offers neither control). The
mission joined the revision fields on 2026-09-17 (item 3b), so the architect
can repair every blocker the readiness gate names — a missing mission, missing
success criteria or missing milestones — with `update_study_plan`; a
whole-document `PATCH` with `markdown` remains the other door, and both are
readiness-checked on save. Whether the tools are reachable depends on the agent
process having the `studyloop` server registered *and* the harness letting
the agent see and use it, not on the persona. The harness-launched architect
definitions attach it: Kiro CLI's `agents/kiro/study-plan-architect.json`
declares the `studyloop` and `session-db` servers under `mcpServers`, lists
`@studyloop` and `@session-db` in `tools` (Kiro's visibility array — an
agent whose `tools` is `@builtin` alone sees no MCP tool, server or not) and
trusts exactly the ten tools above as `@studyloop/<tool>` in `allowedTools`;
the `session-db` tools stay visible but prompt. Claude Code's
`agents/claude/study-plan-architect.md` names the same ten in its frontmatter
`tools:` allow-list as `mcp__studyloop__<tool>`; the server itself is
registered globally for Claude Code by `studyloop install agents`, which
merges `studyloop` and `session-db` into `~/.claude.json`'s `mcpServers`, so
that allow-list names tools the agent process can actually reach. That is the
least-privilege grant the maintainer decided on 2026-09-16 (plan-integration
follow-on decision D-A: no harness-launched architect falls back to the shell
with full permissions): nothing else on the `studyloop` server is trusted, and
the learner's confirmation before `delete_study_plan` remains a persona rule
— a tool permission is not the learner's authorisation. One spelling
detail matters for Kiro: `@server/tool` is the form an agent config honours;
`mcp_server_tool` belongs to `mcp.json`'s `autoApprove` and is ignored in an
agent file. That spelling was established by probing kiro-cli 2.21.4 and
2.22.0 (`docs/architecture/plan-integration/receipts/kiro-agent-tools-probe-2026-09-16.md`);
if your kiro-cli is newer, re-run the receipt's two probes before trusting
the grant. The same correction reached the Kiro `study-mentor` on
2026-09-16: its twelve MCP grants had used the `mcp_` spelling and were
inert, so after `studyloop install agents` an existing mentor install starts
seeing and using the six `studyloop` tools and the six `session-db` tools its
file always named. OpenCode, Codex, Grok Build and Antigravity CLI register the
server globally (`studyloop install agents` writes it into each harness's own
MCP configuration), so their architects reach the tools without a per-agent
grant; pi has no MCP client and takes the CLI fallback the persona describes
by design. A Web-launched architect (`purpose=planning`) carries the same
persona and uses whichever servers its agent process is connected to.

| Tool | Purpose |
|---|---|
| `list_study_plans(status=None)` | List plan summaries, active first; filter to one lifecycle status. |
| `get_study_plan(plan_id, include_markdown=False, include_history=False, history_limit=20)` | Read one plan in full — mission, milestones, records, readiness — optionally with its Markdown and the checkpoint log (1–200 rows). |
| `get_planning_interview()` | The interview questions, an evidence seed from the study databases, and the plans that already exist — call before interviewing. |
| `create_study_plan(title, answers, plan_id=None, status="draft")` | Draft a new plan from interview answers; never replaces an existing plan (a taken id is a conflict). |
| `update_study_plan(plan_id, …)` | Revise the title, topics, target date, energy floor, review cadence, notes, milestones (the whole list), status, and the mission — why, success criteria, constraints, out of scope — together, judged as one document and saved once. On an active plan that is not ready, a write that leaves any blocker standing is refused and nothing is saved. |
| `set_study_plan_status(plan_id, status)` | Move a plan between `draft`, `active`, `paused`, `complete`, `abandoned`; activation is readiness-gated. |
| `set_study_plan_milestone(plan_id, index, done)` | Mark one milestone complete (`done=true`) or reopen it (`false`) — set, not toggle, so a retry is safe. |
| `evaluate_study_plan(plan_id, phase, study_id="", record=False)` | Evaluate the plan at a `start`/`mid`/`end` checkpoint against real study evidence. The default is a preview that writes nothing; `record=true` appends the checkpoint to the log and the document and reports each write (`db_write`, `document_write`, `recording_complete`). |
| `delete_study_plan(plan_id, confirmed=False)` | Delete the plan document — irreversible, so it is refused unless `confirmed=true`. The plan's checkpoint history is kept. |
| `record_plan_learning(plan_id, title, body="", status="active")` | Append a learning record to the plan — the wind-down's first write. |

A refused call is a tool error whose message starts with a machine-readable
kind — `not_found:`, `invalid_id:`, `conflict:`, `invalid:`,
`invalid_milestone:`, `not_ready:`, or `plan_error:` for a refusal the
mapping has not met — followed by the plan layer's own message. A `not_ready:` refusal names every blocker, so the agent can ask the
learner for what is missing instead of reporting that something is wrong; on
a plan that is already active it adds "pause it or repair the blockers before
writing". A recorded evaluation whose database or document write failed is
not an error: the response says which write failed (`recording_complete:
false` with the reason in `warnings`) and still carries the evaluation.

## Data integrity

Agent installation never seeds study progress. Session export records genuine harness sessions, and struggle extraction requires an explicitly configured live model. If the live extractor cannot authenticate or returns invalid data, it fails without writing partial progress.

## Troubleshooting

Run:

```bash
studyloop doctor --category agents --json
```

The human-readable output gives repair guidance; JSON is useful when another agent is helping with setup. If a harness appears unavailable, first confirm its binary responds to `--version`, then rerun the installer for that harness.

## Removing StudyLoop

To remove StudyLoop from a machine, run:

```bash
studyloop uninstall --dry-run     # print what would go, change nothing
studyloop uninstall               # ask, then remove
```

It works with or without the source checkout and covers every supported harness, detected or
not. In order, it:

1. Prints the plan: every link, file and settings entry, by kind.
2. Removes StudyLoop's hooks, MCP servers, steering mandates, Claude status line and the
   scheduled export sweep. Your own hooks, servers and settings keep their exact bytes.
3. Removes every link that leads into a StudyLoop `agents/` tree, whichever checkout made it,
   and every link to something it removes.
4. Moves, without deleting, anything that only carries a StudyLoop name: a real `study-mentor`
   skill directory, the installer's `.bak` files, Kiro's `.lock` files, a mandate you edited.
   They go to `~/studyloop-uninstall-<time>/kept/`, under the same path they had below your
   home directory.
5. Removes the `studyloop` and `agent-session-tools` uv tools.
6. Checks again and exits non-zero, naming what is left, if anything of StudyLoop's remains.

Your data stays: `~/.config/studyloop/` with the session database, and
`~/.local/share/studyloop/`. To remove it too:

```bash
studyloop uninstall --purge-data
```

A purge first copies `sessions.db`, `review.db` and `config.yaml` to
`~/studyloop-uninstall-<time>/data/` and checks the database copy with SQLite. If the copy
fails, the check fails or the disk is too small, nothing is removed. Other options:

| Option | Effect |
|---|---|
| `--backup-db` | Take the copy without a purge. |
| `--no-backup-db` | Purge without the copy. |
| `--backup-dir DIR` | Put the copy and the moved files in `DIR`, for example on a larger disk. |
| `--purge-backups` | With `--purge-data`: also remove `~/.config/studyloop/backups/`. A purge keeps it otherwise. |
| `--yes` | Do not ask. |

The command never touches your Obsidian vault, a session hub's PostgreSQL data or the source
checkout. Restart any open coding-agent session afterwards: an MCP server started earlier keeps
running until its session ends.

### Removing only the agent definitions

```bash
studyloop install agents --uninstall
```

This older, narrower command needs the source checkout and leaves the tools and data in place.
It covers every harness it detects, or only those you name with `--tool <name>`; the
shared `~/.agents/` skill hub is removed in both cases. For each harness it removes:

- the agent definitions, skills and plugin/extension files StudyLoop linked or copied;
- the session-export steering mandate (`session-db.md`). If you edited it, or an
  older StudyLoop release wrote it, it is moved to `session-db.md.bak` instead of
  deleted, so it stops loading but your text is kept;
- the session-export hook StudyLoop merged into Claude Code's `~/.claude/settings.json`,
  Codex's `~/.codex/hooks.json` and Grok Build's `$GROK_HOME/hooks/studyloop.json`
  (that last file is deleted once nothing else is in it). Hooks you added yourself stay;
- the `session-db` and `studyloop` MCP servers from Claude Code (`~/.claude.json`),
  Kiro (`~/.kiro/settings/mcp.json`), Codex (`~/.codex/config.toml`), OpenCode
  (`~/.config/opencode/opencode.json`), Grok Build (`grok mcp remove`) and
  Antigravity CLI (`agy mcp remove`). Every other server and setting in those
  files keeps its exact bytes.

It does not:

- restore the `.bak` backups the installer made of files it replaced — rename them back
  yourself if you want them;
- remove the `statusLine` entry from `~/.claude/settings.json` when StudyLoop created that
  file for you; the status-line script it points at is removed, so delete that entry by hand;
- remove empty containers it leaves behind, such as `"mcpServers": {}`;
- touch your session database, study data or `~/.config/studyloop/`.

Running it twice is safe: the second run finds nothing to remove.

## Shared skill hub

StudyLoop installs canonical skills once under `~/.agents/skills/`:

```text
~/.agents/skills/
├── studyloop-session-memory/
│   └── SKILL.md
└── studyloop-xtiles-wind-down/
    ├── SKILL.md
    └── references/harnesses.md
```

Codex, OpenCode, pi and Grok Build discover this directory directly. Kiro and
Claude use symlinks from `~/.kiro/skills/` and `~/.claude/skills/`. One body
per skill means an update reaches every supported harness without copy drift.

The xTiles skill remains self-gating: it is silent unless the configured
second-brain provider is xTiles and an xTiles MCP server is connected. The
session-memory skill is always relevant: it queries at session start and names
the matching export command, while native hooks provide the automatic
end-of-session safety net.
