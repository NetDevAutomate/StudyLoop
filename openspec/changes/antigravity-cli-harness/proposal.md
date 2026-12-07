## Why

The owner asked for Google Antigravity CLI (binary `agy`) to become StudyLoop's seventh coding
harness, and for the session tools to ingest both Antigravity CLI and Antigravity Desktop
sessions. `docs/contributor-harnesses-agents.md` ("Why additions are declined") is explicit that
a seventh harness is normally an issue first, not a pull request, because every layer — tier
contract, doctor, installer links, exporter registry, export CLI source choices — has to move
together or one layer silently drifts from the others; it also requires all seven of its
questions answered before a proposal is in scope. This change is that issue's answer, carried
straight to the OpenSpec route because the owner's request is the trigger `docs/contributing.md`
names for skipping the issue step.

Antigravity was not a blank slate: `docs/agent-install.md:16` and the governing
`docs/architecture/session-memory/receipts/adapter-scope-2026-09-10.md` both name it, alongside
Gemini CLI, as explicitly **excluded** — a decision first written into the docs on 2026-08-31
(`edecdce8`) and reaffirmed by the 2026-09-10 Stage-1 adapter-scope ruling, which searched for the
literal `antigravity` and found only that one exclusion sentence, never an adapter, exporter, or
test. [`docs/adr/0022-antigravity-cli-harness.md`](../../../docs/adr/0022-antigravity-cli-harness.md)
records the owner reversing that exclusion for the CLI only; Gemini CLI stays excluded.

A four-model council (`codex` as `gpt-6.2-sol`, `kiro-cli` as `claude-opus-5`, `opencode` as
`zai-coding-plan/glm-5.4`, `pi` as `global.anthropic.claude-opus-4-8`) reviewed an independent
design brief and a live terminal probe of `agy` 1.5.25 before this proposal was written; `grok`
could not be seated (spending-limit/credits block on `grok-4.7`, then a Bedrock auth-header gap on
the account's default model — an account failure, not a design objection) and is excluded from the
count, not counted as either approval or dissent. All four seated members returned
APPROVE-WITH-CHANGES; every required change they raised is folded into this design, cited in
`design.md` §8 by the member who raised it.

## What Changes

Package boundaries below mirror `judge.md`'s "4–6 disjoint work packages" split; this proposal
describes the whole change, not just this package's (governance) slice.

### A. Harness hub + adapter (preview tier)

`antigravity` joins `PREVIEW_HARNESSES` (`Harness("antigravity", "Antigravity CLI", "agy",
False)`); `SESSION_SOURCE_BY_HARNESS["antigravity"] = "antigravity_cli"`. The adapter writes the
rendered persona as plain `AGENTS.md` into the session directory (confirmed live: `agy` reads it
in both interactive and `-p` modes, no `GEMINI.md` needed) and launches with
`agy --settings '{"trustedWorkspaces": ["<session_dir>"]}'`, appending `--continue` to resume —
confirmed safe to call unconditionally even with no prior conversation in that directory. The
settings string must carry the **exact, non-canonicalized** cwd spelling (confirmed live on
macOS: `/tmp/...` suppresses the trust prompt and leaves `settings.json` byte-identical;
`/private/tmp/...`, the realpath of the same directory, does not suppress it). No global write,
no opt-in env var, no teardown. `doctor/agents.py` gains `TOOL_AGENTS["antigravity"] = ("agy",
"")` — per-session-only persona, no installed definition, the Codex/Grok precedent.

### B. Session exporters: two source labels

`EXPORT_ONLY_SOURCES` gains `antigravity_desktop` (the `kirocrew` precedent: exporter and search
only, no adapter, installer row, or study extraction). One exporter class,
`AntigravityExporter(source_name, root)`, registered twice — `antigravity` → source
`antigravity_cli`, root `~/.gemini/antigravity-cli`; `antigravity_desktop` → root
`~/.gemini/antigravity` — reads `brain/<id>/.system_generated/logs/transcript.jsonl`, maps
`USER_EXPLICIT`/`USER_INPUT` steps to `user` (the text inside `<USER_REQUEST>...</USER_REQUEST>`
only — not a fixed list of sibling tags to strip, because a real fixture carries a third wrapper
tag (`<USER_SETTINGS_CHANGE>`) the brief's "verified facts" never named), `MODEL`/
`PLANNER_RESPONSE` to `assistant` verbatim with model/token metadata, and excludes
`SYSTEM_MESSAGE`/`GENERIC`/anything else from `messages` (counted in session metadata instead) —
`schema.sql`'s documented role set has no `system` value. Session ids are namespaced by source
(`f"{source_name}_{conversation_id}"`) so the same UUID in two stores can never collide.
`conversation_summaries.db` (WAL SQLite, opened read-only) supplies project path/title/timestamp,
falling back to `cache/conversation_metadata.json` (observed stale — secondary only) then to
`None`; a locked DB or missing row never blocks message import. The Antigravity **IDE** store
(`~/.gemini/antigravity-ide`) is out of scope — a third, unverified store with no product
rationale for folding it into either label.

Antigravity Desktop ships as export-only in this change (the owner's request named it
explicitly, overriding the design council's unanimous recommendation to defer it entirely — see
`design.md` §3 and the ADR). It reuses the identical exporter class against Google's documented
`transcript.jsonl` layout and is tested against fixtures built to that shape; it has **not** been
run against a real Desktop store, because Desktop is not installed on any machine reachable by
this change's research or probe. Desktop is known to sometimes leave a transcript empty (a
reported persistence bug, indistinguishable from a cold start unless handled); such sessions are
counted as empty, not recovered.

### C. Install-time MCP registration

`register_antigravity_mcp_servers()` / `unregister_antigravity_mcp_servers()` in `installers.py`,
wired into the existing `register_mcp_servers()`/`unregister_mcp_servers()` and `_MCP_HARNESSES`,
mirror `register_grok_mcp_servers` exactly: `studyloop install agents` is itself the explicit,
opt-in action, so no second env-var gate is added. New hardening beyond the Grok precedent: a
`timeout=` on every `subprocess.run` call (Grok's has none today — a pre-existing gap, now a real
risk given `agy`'s documented not-logged-in block), and an existence-only check (never a read) of
`~/.gemini/antigravity-cli/antigravity-oauth-token` before registering, so an unauthenticated
`agy` cannot stall installation. `agy mcp add/list/remove` itself has never been live-tested in
this change's research — only its strings-level presence was confirmed — so conflict handling and
exit codes are inferred from Grok's pattern, not confirmed for `agy`; this is called out in docs,
not hidden behind a green receipt.

### D. ACP and the IDE store: both deferred

`agy acp` exists but `ACP_CAPABLE_AGENTS` is unchanged this change (unanimous across all four
seated council members: additive later, not required now). The Antigravity IDE store is out of
scope entirely, not folded into either CLI or Desktop (§B).

### E. Docs, parity tests, and this governance package

Every six→seven literal (`test_adapter_parity.py`, `test_docs_harness_contract.py`,
`test_exporters_registry.py`, `test_source_scope.py`, `test_export_cli_sources.py`) flips in the
same commit as the hub change; the tier-contract doc sweep (`docs/contributor-harnesses-agents.md`,
`docs/agent-install.md`, `agents/shared/install-mentor.md`, `docs/acceptance-testing.md`,
`README.md`) runs in parallel. This package (P6) covers only the governance artefacts: this
OpenSpec change, `docs/adr/0022-antigravity-cli-harness.md`, the `CHANGELOG.md` entry, and a dated
evidence receipt — it does not implement or test any of A–D; see `tasks.md` for exactly which
artefacts exist on disk at the time this package finished.

## Non-goals

No ACP client for Antigravity this change (§D). No Antigravity IDE support, in any form (§B, §D).
No automated recovery of an empty Desktop transcript (§B) — a known, reported persistence bug on
Google's side, not something this exporter can work around. No global, persistent trust write —
`--settings` is per-invocation only (§A). No hermetic test env var: `GEMINI_HOME` was tested
negative, so every Antigravity exporter/adapter test must inject a fixture root, never invoke the
real `agy` binary, and never read the real `~/.gemini` tree.

## Decision record

Design decisions, the council's required changes and how each was resolved, and the live probe's
load-bearing findings are recorded in `design.md`, which cites the ADR rather than restating it
for anything that will still matter once this change is archived.
