# Antigravity CLI evidence — one live probe, one machine, one account · 2026-12-07

**What this receipt is not.** This is **not** the repository's full five-item
`scripts/harness-evidence.py` receipt that `harness-evidence-2026-09-16.md` (pi, OpenCode, Grok
Build) ran: install+doctor, session launch, session export, live release check, and
plan-architect mode, each captured as redacted command output across scrubbed-scratch and
real-auth modes on an unattended overnight run. Antigravity's code (adapter, exporter, installer
wiring) had not landed when this governance package ran, so none of that is runnable yet — see
the Acceptance run section below for exactly what is pending and why.

**What this receipt is.** An honest record of the one live terminal probe that exists for
Antigravity CLI: a single interactive session on a single developer machine, under a single
account's entitlement tier, never reproduced by a second run or a second account. It is strong
direct evidence for launch, trust, and resume mechanics — diff-verified, not just observed — but
it is one data point, not a release-grade receipt, and it is presented that way everywhere this
change cites it (`design.md` §5, `docs/adr/0022-antigravity-cli-harness.md`).

## Method

- Host: macOS, Antigravity CLI **1.5.25**, binary `agy`, inside a detached tmux session
  (`agyprobe`, 200×50), driven with `send-keys`/`capture-pane`.
- Every workspace was a fresh `mktemp -d` directory under `/tmp` (macOS realpath
  `/private/tmp/...` — load-bearing to item 2 below).
- `~/.gemini/antigravity-cli/settings.json` was backed up before any run and restored
  byte-for-byte at the end, verified with `diff`. No `--dangerously-skip-permissions` or
  equivalent flag was used; no OAuth token was read. The tmux session was killed and all seven
  probe directories removed afterward.
- Fixtures captured to `/tmp/agy-fixtures-live/` (`transcript.jsonl`, a matching
  `conversation_summaries.db` row with `raw_summary` omitted, and a provenance `README.md`) and
  `/tmp/agy-fixtures-cli/` (the real `conversation_summaries.schema.sql` `CREATE TABLE`
  statement). These are the fixtures the exporter package's test plan (`design.md` §4,
  `judge.md` §F) is specified to use; whether they have been copied into
  `packages/agent-session-tools/tests/` is for that package's own evidence, not this one.
- The account's entitlement email appeared once in the TUI banner during the probe and was
  deliberately omitted from every captured artefact as personal account information, not a
  finding.

## Findings, by item, with their verification tier

| # | Item | Verdict | Decisive evidence | Tier |
|---|---|---|---|---|
| 1 | Plain `AGENTS.md` in cwd drives the persona, both interactive and `-p` mode | **Confirmed** | A one-line persona (`Begin every reply with the token MENTOR-OK`) was honoured verbatim on the first turn in a fresh workspace, in both modes | Verified live, one run |
| 2 | `--settings '{"trustedWorkspaces":[...]}'` suppresses the trust prompt with no global write, **only** when the path spelling is exact | **Confirmed, both directions** | `/tmp/agyprobe6.../` spelling: prompt suppressed, `settings.json` diff-identical before/after. `/private/tmp/agyprobe7.../` (the realpath of the *same* directory): prompt still appeared | Verified live, both positive and negative case |
| 3 | `--continue` is safe to call unconditionally | **Confirmed, both directions** | A directory with prior history restored real context (a "repeat your previous reply" check echoed the exact prior turn, persona prefix intact); a brand-new directory fell through to an ordinary fresh session with no error, no hang, no resume hint | Verified live |
| 4 | Transcripts land in `brain/<id>/.system_generated/logs/transcript.jsonl` **during** the session, not deferred to exit | **Confirmed** | For the `-i`-flag run, `conversation_summaries.db` and the transcript file were both queried while the TUI was still open, before quitting, and were already present | Verified live |
| 5 | `conversation_summaries.db.workspace_uris` quirk: the `-i`-flag conversation had `workspace_uris` as an empty string, plus a mismatched auto-generated title | **Confirmed, one occurrence** | One `-i`-flag run (`08fac79a-...`) | Verified live, single occurrence — the exporter's fallback chain (`design.md` §4) is required to degrade this to `project_path = None`, not raise |
| 6 | `cache/conversation_metadata.json` does not refresh from any CLI invocation | **Confirmed, and unresolved** | Stayed at exactly 25 entries / unchanged mtime through interactive, `-i`, `-p`, and `conversations list` calls, while `conversation_summaries.db` grew to 27+ rows during the same session | Verified live; what actually refreshes this file was **not determined** — treat it as a weak, possibly-stale fallback only, never a freshness assertion in a test |
| 7 | Not-logged-in blocks for up to 60 seconds before exiting 1 | **Not re-confirmed this probe** | Carried forward from a separate, earlier research pass (`agy-persona-launch.md`) | **Single-report** — this probe did not exercise an unauthenticated account |
| 8 | `agy mcp add/list/remove` | **Not exercised** | No probe in this run or any prior research pass drove the MCP subcommands against a live install | **Unverified** beyond a binary-strings-level presence check from an earlier pass |
| 9 | Antigravity Desktop, any claim | **Not exercised** | Desktop is not installed on this or any machine reachable by this change's research | **Unverified against a real store** — ships only against fixtures built to the documented layout; see the ADR |

## Acceptance run — 2026-12-07

**What this is.** One acceptance run, on one machine, under one account's entitlement tier,
against the real signed-in `agy 1.5.25` and this working tree's code via `uv run`. It closes the
launch → export → search gap the "pending" section above used to describe, plus five more steps
this change's acceptance plan also names. It is **not** a second machine, a second account, or a
CI-run receipt — treat every row the same way the rest of this document treats single-occurrence
evidence: real, but one data point.

**Isolation.** A scratch root created with `mktemp -d`; `STUDYLOOP_STATE_DIR`, `STUDYLOOP_DB`,
`STUDYLOOP_CONFIG`, `STUDYLOOP_SESSION_DIR`, `STUDYLOOP_PLANS_DIR`, `SESSION_CONTEXT_SCOPE`, and a
scratch `TMUX_TMPDIR` were all pointed at it; `HOME`/`XDG_*` were deliberately left real (driving
the actual signed-in `agy` requires its real OAuth token and global `~/.gemini` state).
`~/.gemini/antigravity-cli/settings.json` and `~/.gemini/config/mcp_config.json` were hashed
before anything ran and restored byte-for-byte identical afterward (hashes matched exactly). No
OAuth token was read or printed. Every scratch artefact (root, tmux socket, tmux server) was
removed at the end; no stray `agy` processes remained.

| # | Step | Result |
|---|---|---|
| 1 | Doctor | **PASS** — detects antigravity truthfully (persona "written per session," smoke responds 1.5.25, MCP row correctly "missing or incomplete" before step 6 registered it) |
| 2 | Launch | **PASS** — `AGENTS.md` persona written; launch used the exact `--settings '{"trustedWorkspaces": ["<session_dir>"]}'` form; no trust prompt; mentor replied with the expected persona-prefixed text |
| 3 | Resume | **PASS** — `--continue` confirmed in argv; mentor repeated its prior reply verbatim |
| 4 | Export & search | **PASS** — real `session-export --antigravity-only` against the real `~/.gemini/antigravity-cli` store into a scratch output database (never the real `sessions.db`): 29 added, then a second run reported 0 added / 29 skipped; `sessions`/`messages` rows correct (project_path, timestamps, roles, clean content); both CLI `session-search` and the in-process MCP `session_search(source="antigravity_cli")` found the imported session; default export includes `antigravity_cli`, silently omits `antigravity_desktop` |
| 5 | Desktop (documented-shape fixture only, not a real install) | **PASS** — a synthetic store built from the real CLI transcript plus the schema fixture; `antigravity_desktop_<uuid>` and `antigravity_cli_<uuid>` coexist for the same UUID, both searchable, no id collision |
| 6 | MCP registration | **PASS** — register (changed=2) → `agy mcp list`/tools visible over `/mcp` → re-register no-op (changed=0) → unregister (changed=2, list empty) → byte-identical restore of both config files |
| 7 | Study extraction | **PASS** — `pre_filter` accepts `antigravity_cli`, rejects `antigravity_desktop`; `--harness antigravity` is a valid CLI option, no such option exists for desktop |
| 8 | `just testacc` | **PASS** — the literal `HARNESS=antigravity` form fails loudly exactly as documented; the correct positional form (`just testacc antigravity ... test_harness_matrix_live.py`, with `STUDYLOOP_ACC_REAL_AUTH=1`) produced a real, passing live run for antigravity — the first live-run data point for that matrix cell |

**Scope note.** This run drove the CLI/tmux launch path (step 2), not the web PTY launch path —
the symlinked-cwd trust-prompt defect a parallel code review found and this package's fixer pass
fixed (`session/transports/pty.py`'s child `PWD`) lives specifically in the web PTY path
(`web/routes/session/_transport.py` → `PTYTransport.start()`), which this acceptance run never
exercised. Its absence from the table above is a scope gap in this run, not evidence the web path
was already fine; the fix is covered by its own unit test instead
(`test_pty_transport.py::TestHappyPath::test_child_pwd_env_matches_literal_cwd_spelling_not_realpath`).

**Defects found in this run:** none — every documented behavior held up against the real binary
and this code, as it stood once the fixer pass's fixes (duplicate `step_index` collisions, the
greedy-regex sibling-block leak, malformed-metadata import failures, the `splitlines()` JSONL
rejection, the MCP ownership/args check, the PTY `PWD` fix, the orchestrator PATH-quoting fix) were
already applied. One pre-existing, not-introduced-by-this-change rough edge was noted during the
run: `packages/agent-session-tools/tests/fixtures/antigravity/conversation_summaries.schema.sql`
is a raw `.schema` dump with a `CREATE INDEX` before its `CREATE TABLE`, so a naive
`executescript()` fails; `test_exporter_antigravity.py` already works around this in
`_schema_statements_in_dependency_order()`.

**What could not be verified in this run:**
- A real Antigravity Desktop install (none on this machine).
- `extract-struggles`'s live Bedrock model path (only the deterministic `pre_filter` gate was
  exercised; no Bedrock credentials in scope).
- The other six `just testacc` harness cells and the browser/UAT lanes (out of scope for this
  run).
- `agy`'s cross-tool skill discovery at `~/.agents/skills/` (already flagged upstream-unverified
  in `docs/agent-install.md`).
