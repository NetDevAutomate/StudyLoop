# ADR-0022: Antigravity CLI joins the release harness set as a preview adapter; Desktop ships export-only and unverified

**Status:** Accepted, 2026-12-07 · **Date:** 2026-12-07 · **Deciders:** a four-seat design
council (`codex` as `gpt-6.2-sol`, `kiro-cli` as `claude-opus-5`, `opencode` as `zai-coding-plan
glm-5.4`, `pi` as `global.anthropic.claude-opus-4-8`; `grok` could not seat — a spending-limit/
credits block on `grok-4.7`, then a Bedrock `Authorization header is missing` error on the
account's default model — excluded from the count, not counted as approval or dissent), an
orchestrator ruling arbitrating the council's APPROVE-WITH-CHANGES answers against a live
terminal probe of `agy` 1.5.25, and Andy Taylor (owner), who both requested the change and
overrode the council's unanimous recommendation to defer Antigravity Desktop entirely. ·
**Change:** `openspec/changes/archive/2026-12-07-antigravity-cli-harness`.

## Context

`docs/agent-install.md:16` and the governing
`docs/architecture/session-memory/receipts/adapter-scope-2026-09-10.md` both named Antigravity,
alongside Gemini CLI, as explicitly **excluded** from StudyLoop's mentor harnesses. That exclusion
was first written into the public docs on 2026-08-31 (`edecdce8`, part of the pre-0.1.0 "narrow
the release contract" pass) and reaffirmed by the 2026-09-10 Stage-1 adapter-scope ruling, whose
own exhaustive, case-insensitive, word-boundary search for the literal `antigravity` across the
whole tree found exactly one hit beyond that exclusion sentence and the receipt's own citation of
it: no adapter module, no exporter, no test fixture, and no other code-level reference anywhere.
Antigravity was a pure documentation exclusion, never implemented.

The owner asked for that reversed, for the CLI only, and for the session tools to also ingest
Antigravity Desktop sessions — the first time a seventh-harness request has named a specific
product explicitly rather than asking "what else is out there." `docs/contributor-harnesses-agents.md`
("Why additions are declined") requires a seventh-harness proposal to answer seven questions
(persona mechanism, launch/resume, session store, exporter, health check, failure behaviour, live
acceptance path) before it is in scope; a four-model design council reviewed an independent brief
against those seven questions and a live terminal probe before this ADR was written.

The council's unanimous, load-bearing recommendation on one point was to **defer Antigravity
Desktop entirely** from this change: no Desktop install was reachable by any council seat or by
the live probe, community reports describe a real transcript-persistence bug indistinguishable
from an ordinary empty session unless specifically handled, and `docs/contributor-harnesses-agents.md`'s
own governance principle is "don't register claims nobody verified." The owner's request named
Antigravity Desktop sessions explicitly, overriding that recommendation — the decision this ADR
exists to record most carefully, because it is the one place this change knowingly ships ahead of
its own evidence.

## Decision

1. **The CLI-only exclusion is reversed.** `antigravity` joins `PREVIEW_HARNESSES` — not core —
   with harness id `antigravity`, label "Antigravity CLI", binary `agy`,
   `SESSION_SOURCE_BY_HARNESS["antigravity"] = "antigravity_cli"`. Gemini CLI stays excluded;
   nothing in this change touches that sentence beyond removing "Antigravity" from it. The
   Antigravity **IDE** store (`~/.gemini/antigravity-ide`) stays out of scope entirely — a third,
   unverified store with no product rationale for folding it into either label below.
2. **Trust is per-session, with no global write.** The adapter launches
   `agy --settings '{"trustedWorkspaces": ["<session_dir>"]}'`, confirmed live to suppress the
   interactive trust prompt while leaving the global `settings.json` byte-identical (diffed
   before/after). The session directory string must be the **exact, non-canonicalized** spelling
   that will be the process's reported cwd — confirmed live on macOS, `/tmp/...` suppresses the
   prompt and `/private/tmp/...` (its realpath) does not, because `agy` does an exact string
   match, not a symlink-resolved one. No opt-in environment variable exists or is needed for this
   harness — a genuine simplification over Grok's precedent, made possible only because the live
   probe proved `--settings` works; the design council's Q5 answers (which had asked for either
   the probe or an opt-in global write as a safe default) are resolved by that same probe meeting
   the precondition they themselves set.
3. **MCP is registered once, at install time.** `studyloop install agents` is itself the
   explicit, opt-in action; no second gate is added, mirroring Grok's
   `register_grok_mcp_servers` exactly. New hardening beyond that precedent: an explicit
   `timeout=` on every `subprocess.run` call (Grok's has none today), and an existence-only check
   of `~/.gemini/antigravity-cli/antigravity-oauth-token` before registering, so an
   unauthenticated `agy` — documented to block for up to 60 seconds before exiting 1, a
   single-report finding never independently reconfirmed — cannot stall `studyloop install
   agents`.
4. **ACP is deferred.** `agy acp` exists, but `ACP_CAPABLE_AGENTS` is unchanged this change;
   unanimous across all four seated council members, additive later, not required now.
5. **`transcript.jsonl` is the read surface; protobuf is not read.** Each conversation's
   `brain/<id>/.system_generated/logs/transcript.jsonl` carries clean, documented step records
   (`step_index`, `source`, `type`, `created_at`, `content`, plus `model`/token counts on
   assistant steps) — independently verified sufficient against 25/25 real CLI conversations. The
   sibling `transcript_full.jsonl`/`chunks/` and the plaintext-protobuf `conversations/<id>.db`
   are not read this change. A one-time, read-only diff of `transcript.jsonl` against
   `transcript_full.jsonl` was run as a sanity check before merge, not as a blocking redesign: 28
   conversations that had both files were byte-identical except `tool_calls[].args` value typing
   (`transcript.jsonl` stores every arg as a JSON string; `transcript_full.jsonl` keeps the
   original types) — irrelevant here, since this exporter never reads `tool_calls` (see
   `exporters/antigravity.py`'s module docstring).
6. **Two source labels; Desktop is export-only and unverified.** `antigravity_cli` is
   harness-backed (via `SESSION_SOURCE_BY_HARNESS`); `antigravity_desktop` joins
   `EXPORT_ONLY_SOURCES` — the `kirocrew` precedent: exporter and search only, no adapter, no
   installer row, no study extraction. Both are read by one `AntigravityExporter` class against
   Google's documented `transcript.jsonl`/`conversation_summaries.db` layout. **Desktop has not
   been run against a real Desktop store**: no install was reachable by this change's research or
   live probe. It is tested only against fixtures built to the documented shape. This is the
   point where the owner's request overrode the council's unanimous Desktop-deferral
   recommendation (see Context); the mitigation for shipping ahead of verification is maximal
   honesty, repeated everywhere the claim could otherwise be read as stronger than it is: this
   ADR, `docs/agent-install.md`, the exporter module's own docstring, and the changelog entry.
   Desktop's `conversations/*.pb` are not read. A Desktop session whose transcript is empty is
   counted as empty and is not recoverable by this exporter — a reported product-side
   persistence bug, not something to work around here.

7. **The xTiles wind-down and session-memory skills reach `agy` via the hub, not a link.**
   `antigravity` joins the hub-served set (`codex`, `opencode`, `pi`, `grok`) rather than the
   linked set (`kiro`, `claude`): no per-harness symlink is installed, on the theory that `agy`
   reads `~/.agents/skills/` directly, the same hub directory Codex and OpenCode already read.
   The only evidence for that is a single secondary web source (not an official doc, never
   live-probed), reporting cross-tool skill discovery at `~/.agents/skills/` since `agy` v1.5.16 —
   weaker than this ADR's own evidentiary bar for every other claim above, but specific enough
   (it names this exact path and a version threshold) to be worth relying on at zero marginal
   cost: if it is wrong, `agy` simply does not see the skill, the same silent-miss failure mode
   `pi`'s self-gated paragraph already accepts for a harness with no evidence at all. Recorded
   here, in `agents/skills/studyloop-xtiles-wind-down/references/harnesses.md`, and in the two
   test literals (`_XTILES_HUB_SERVED_HARNESSES`,
   `test_install_agent_contracts.py::test_session_memory_skill_is_canonical_and_reaches_every_release_harness`)
   that assert it, so a later live probe can find and correct it in one place.

## Alternatives considered

- **Defer the whole change, including the CLI, until a real Desktop install is reachable.**
  Rejected by the owner: the request was explicit and scoped to now; the CLI half has its own
  independent, live-verified evidence (§1–5 above) that does not depend on Desktop at all.
- **Ship the CLI now, write a Desktop exporter class but gate its registration behind a
  not-yet-flipped flag** (codex's and opencode's proposed middle ground). Rejected: a
  parameterized-but-dead class that was never run against real Desktop data is exactly how a
  silent, unforced error enters the tree — if it is going to exist, it should be registered,
  exercised by fixtures, and marked unverified everywhere, not half-shipped.
- **Trust via an opt-in global-write environment variable, Grok's `STUDYLOOP_GROK_TRUST_SESSION_DIR`
  pattern** (pi's proposed safe default, conditioned on the live test proving `--settings`
  works). Superseded by the live probe itself: the condition pi set was met, so pi's own fallback
  flips to the simpler, non-persistent mechanism.
- **Keep `SYSTEM_MESSAGE` as an imported role** (pi's dissent on Q6). Rejected: `schema.sql`'s
  documented `role` column has no `system` value anywhere in this product, and both of the
  closest precedents (`kirocrew.py`, `pi.py`) exclude it rather than inventing a role.

## Consequences

- A learner with `agy` installed sees Antigravity CLI offered as a preview harness; nothing about
  Antigravity Desktop or the IDE store is advertised or selectable from `studyloop study`.
- Antigravity CLI has no native lifecycle-hook surface (no launch-time or session-end mechanism
  was found for `agy`); `studyloop doctor` reports this as a documented N/A, not a silent gap, and
  names `studyloop install sweep` (2026-12-07, `d3e89581`) as the scheduled-export mitigation —
  the first harness this repository has shipped without a native export hook.
- A future contributor reading a green Antigravity CLI receipt must not infer that Antigravity
  Desktop is equally covered; the Desktop half of this ADR exists specifically to prevent that
  inference.
- `agy mcp add/list/remove` conflict handling, exit codes, and the not-logged-in timeout's
  interaction with MCP registration are inferred from Grok's pattern, not confirmed for `agy` —
  no live probe exercised MCP itself, only its binary-strings-level presence.
- `cache/conversation_metadata.json` is documented in code and tests as a weak, possibly-stale
  fallback only (observed, live, not to refresh across an entire probing session while
  `conversation_summaries.db` grew) — no test may assert freshness against it.

## Verification

The live terminal probe (one run, one machine, one account/entitlement tier — not this
repository's own five-item `harness-evidence.py` receipt) is recorded in this change's governance
receipt, `docs/architecture/plan-integration/receipts/antigravity-evidence-2026-12-07.md`, which
also records which of `judge.md` §F's three acceptance checks (live launch, real export, search
finds it) are still pending a later, working build. Code-level verification —
`test_adapter_parity.py`'s seven-member contract, `test_exporter_antigravity.py`'s parametrized
fixture table, `test_exporters_registry.py`'s seven-key check, and `just preflight` — belongs to
the packages that implement the adapter and exporter, cited here rather than restated.
