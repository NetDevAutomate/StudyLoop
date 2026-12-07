# Implementation Tasks

Checkboxes reflect what exists on disk, verified by this governance package (P6) at the moment it
finished -- not a plan for what other packages will do next. Several packages of this change
land in parallel on `feat/antigravity-harness`; re-run the verification commands named below
before trusting an unchecked box to still be unchecked.

## Phase 1 — Hub + adapter (owner: harness/adapter package) · files: `harnesses.py`, `doctor/agents.py`, `adapters/antigravity.py`, `agent_launcher.py`

Re-verified against the tree at the moment this governance package finished: all present on disk.

- [x] **T1.1** RED tests for the antigravity adapter exist (`test_adapter_builtins.py`,
      `test_adapter_parity.py`).
- [x] **T1.2** `PREVIEW_HARNESSES = ("opencode", "grok", "antigravity")`;
      `HARNESSES["antigravity"]`; `SESSION_SOURCE_BY_HARNESS["antigravity"] = "antigravity_cli"`;
      `TOOL_AGENTS["antigravity"] = ("agy", "")` in `doctor/agents.py` — confirmed on disk by
      `grep` (`harnesses.py` lines 32/43/71, `doctor/agents.py` line 43).
- [x] **T1.3** `adapters/antigravity.py` exists: `_antigravity_setup`, `_antigravity_launch`, the
      `AgentAdapter` export, matching `design.md` §3 closely (confirmed by reading the file).
- [x] **T1.4** `agent_launcher.py` imports and re-exports both functions.
- [x] **T1.5** `uv run --group dev pytest packages/studyloop/tests/test_adapter_parity.py
      packages/studyloop/tests/test_adapter_builtins.py -q` → **1 failed, rest passed** at the
      time this package finished: `test_launch_layers_enumerate_the_same_six` fails because
      `installers._TOOL_LINKS` has no `antigravity` entry yet — that is Phase 3's file, not this
      phase's; everything Phase 1 itself owns is green.

## Phase 2 — Exporter (owner: session-tools package) · files: `exporters/antigravity.py`, `exporters/__init__.py`, new test module

- [x] **T2.1** RED `test_exporter_antigravity.py` exists with a parametrized case table matching
      `design.md`/`judge.md` §F (clean conversation, system+generic exclusion, unknown wrapper
      tag, empty file, malformed last line, missing summaries row, locked DB, sub-conversation,
      idempotent rerun, cross-source UUID collision, `transcript_full.jsonl` never read).
- [x] **T2.2** `exporters/antigravity.py` exists: `AntigravityExporter`, role mapping, metadata
      fallback chain, fingerprint-skip, matching `design.md` §4 closely (confirmed by reading the
      file, including the one-time `transcript.jsonl`/`transcript_full.jsonl` diff this change's
      design required before merge — see the design.md update to Q2's disposition).
- [x] **T2.3** `exporters/__init__.py`: `EXPORTERS["antigravity"]` and
      `EXPORTERS["antigravity_desktop"]`, both `AntigravityExporter` instances (confirmed by
      `grep`).
- [x] **T2.4** `uv run --group dev pytest packages/agent-session-tools/tests/test_exporter_antigravity.py
      packages/agent-session-tools/tests/test_exporters_registry.py
      packages/agent-session-tools/tests/test_source_scope.py -q` → re-verified green by the
      fixer package (2026-12-07): **134 passed, 0 failed**. The `sqlite3.OperationalError: no
      such table: main.conversation_summaries` failure this box originally described was closed
      by a later package before the fixer package started; this box is checked with a one-line
      note rather than deleted, per this file's own preamble about re-running the verification
      commands before trusting an unchecked box.

## Phase 3 — Installer / MCP (owner: installer package, after Phase 1) · files: `installers.py`

- [x] **T3.1** `_TOOL_LINKS["antigravity"] = ()`; `_MCP_HARNESSES` gains `"antigravity"`. Closed
      by a later package before the fixer package started; re-verified (2026-12-07) by reading
      `installers.py`: `_TOOL_LINKS["antigravity"] = ()` (line 144) and `_MCP_HARNESSES`
      including `"antigravity"` (line 366).
- [x] **T3.2** `register_antigravity_mcp_servers()` / `unregister_antigravity_mcp_servers()` with
      `timeout=` on every `subprocess.run` call and the oauth-token existence pre-check on BOTH
      (the unregister-side gate was added by the fixer package itself, 2026-12-07 — see the
      fixer package's final report). Re-verified by reading `installers.py`.
- [x] **T3.3** `detect_available_agent_tools()` gains an `agy` probe. Closed by a later package;
      re-verified (2026-12-07) by reading `installers.py` line 2612.
- [x] **T3.4** Installer test suite green. Re-verified by the fixer package (2026-12-07):
      `uv run pytest packages/studyloop/tests/test_mcp_registration.py
      packages/studyloop/tests/test_adapter_parity.py
      packages/studyloop/tests/test_docs_harness_contract.py
      packages/studyloop/tests/test_docs_harness_tier_contract.py -q` → **169 passed, 0 failed**.

## Phase 4 — CLI / query / MCP-server surface (owner: session-tools package, after Phase 2) · files: `export_sessions.py`, `query_sessions.py`, `mcp_server.py`

- [x] **T4.1** `SOURCE_CHOICES` gains `"antigravity"` and `"antigravity_desktop"`;
      `--antigravity-only`/`--antigravity-desktop-only` flags exist in `export_sessions.py`
      (confirmed by `grep`).
- [x] **T4.2** `query_sessions.py` names `antigravity_cli` in its `--source` help text (confirmed
      by `grep`).
- [x] **T4.3** `mcp_server.py` names `antigravity_cli` in its `session_search`/`session_list`
      docstrings (confirmed by `grep`).
- [x] **T4.4** `uv run --group dev pytest packages/agent-session-tools/tests/test_export_cli_sources.py -q`
      → closed by a later package; re-verified green by the fixer package (2026-12-07): **19
      passed, 0 failed**. The fixer package additionally hardened
      `TestAntigravityOnlyFlag`/`TestAntigravityDesktopOnlyFlag` to inject fixture roots instead
      of resolving through the real `Path.home()` (a hermeticity gap this box's original NOT
      green note did not describe — see the fixer package's final report).

## Phase 5 — Docs sweep (owner: docs package, independent of code once the label/tier is fixed)

Re-verified against the tree at the moment this governance package finished: every file below
already carries uncommitted changes naming Antigravity.

- [x] **T5.1** `docs/contributor-harnesses-agents.md` updated.
- [x] **T5.2** `docs/contributing.md`, `CONTRIBUTING.md` updated.
- [x] **T5.3** `docs/agent-install.md` updated.
- [x] **T5.4** `agents/shared/install-mentor.md` updated.
- [x] **T5.5** `docs/acceptance-testing.md` updated: `STUDYLOOP_ACC_HARNESS` lists `antigravity`.
      Corrected by the fixer package (2026-12-07): antigravity is INCLUDED in the CLI/tmux
      acceptance lane's `HARNESS_ORDER` (`test_harness_matrix_live.py`, last of seven entries)
      with a presence-only probe, not excluded — the harness-coverage table's own row (line 467)
      already said so correctly (✅, citing `test_harness_matrix_live.py`); this box's original
      "excluded ... for now" note was itself the stale claim.
- [x] **T5.6** `docs/architecture/current.md`, `docs/system-overview.md`, `MVP-RELEASE.md` — all
      three show as modified in `git status`.
- [x] **T5.7** `README.md`, `packages/agent-session-tools/README.md` — both modified.
- [x] **T5.8** `uv run --group dev pytest packages/studyloop/tests/test_docs_harness_contract.py
      packages/studyloop/tests/test_docs_harness_tier_contract.py -q` → re-verified green by the
      fixer package (2026-12-07): **56 passed, 0 failed** (the two failures this box originally
      described were closed along with T4.4, by a later package before the fixer package
      started).

## Phase 6 — Governance (this package, P6)

- [x] **T6.1** Read `final-rulings.md`, `judge.md`, `probe.md`; studied
      `openspec/changes/module-contract-v1` and the archived
      `openspec/changes/archive/2026-09-16-plan-application-seam` for exact structure;
      `docs/contributor-conventions.md` and `docs/contributor-changelog.md` for the governance
      rules themselves.
- [x] **T6.2** `openspec/changes/antigravity-cli-harness/{.openspec.yaml,proposal.md,design.md,tasks.md}`
      written, answering all seven of `docs/contributor-harnesses-agents.md`'s questions with
      evidence cited by verification tier (live / single-report / unverified), in `design.md` §1
      and §5.
- [x] **T6.3** Delta specs written: `specs/agent-adapters/spec.md` (adapter contract, install-time
      MCP registration, the two `RELEASE_HARNESSES` enumerations), `specs/harness-session-memory/spec.md`
      (the hookless exception, Desktop evidence-gating), `specs/session-export/spec.md` (two source
      labels, id namespacing, role mapping, metadata fallback, empty/malformed handling, the
      `--antigravity-only` flag). Every requirement body checked under the 500-character limit.
- [x] **T6.4** Fixed the pre-existing stale "Claude and Gemini installed" example at
      `openspec/specs/agent-adapters/spec.md:30` (now "Claude and Codex installed") -- unrelated
      drift this change's delta would otherwise sit next to.
- [x] **T6.5** `uv run scripts/openspec-cli.sh validate --specs --all --strict` (via
      `just spec-check`) run against the new change and the fixed base spec; result recorded in
      this package's final report.
- [x] **T6.6** `docs/adr/0022-antigravity-cli-harness.md` written: records the owner reversing the
      2026-08-31/2026-09-10 exclusion of Antigravity for the CLI only, the preview tier, the
      per-session `--settings` trust mechanism with no global write and the exact-path-spelling
      rule, install-time MCP, ACP deferred, `transcript.jsonl` as the read surface (protobuf not
      read), the two source labels with Desktop export-only and unverified against a real store,
      the IDE store out of scope, and the four-seat council (grok excluded, not counted) with the
      owner's override of the council's Desktop-deferral recommendation.
- [x] **T6.7** `docs/adr/README.md` index gains the ADR-0022 row.
- [x] **T6.8** `CHANGELOG.md` gains one `[Unreleased]` → `### Added` bullet, in the learner's
      words, following `docs/contributor-changelog.md`'s rules.
- [x] **T6.9** Found the deferral mechanism (`x-deferred:` in `.openspec.yaml`, read by
      `scripts/check-release-consistency.py`'s `validate_openspec_changes_shipped` and the
      `openspec-gate` pre-tool-use hook) and determined this change needs **no** `x-deferred`
      entry: the key exists for a change that will not ship in the next release, and this one is
      intended to ship and be archived before any release tag is cut -- an open, undeferred
      change only warns on commits and only blocks a release action
      (`git tag`/`prepare-release.py`), per `test_openspec_gate_hook.py`'s own contract. Recorded
      the reasoning inline in `.openspec.yaml`'s comment and in this package's final report.
- [x] **T6.10** Evidence receipt written at
      `docs/architecture/plan-integration/receipts/antigravity-evidence-2026-12-07.md`, honestly
      scoped as one probe run on one machine/account -- not the repository's full five-item
      `harness-evidence.py` receipt -- with an "Acceptance run (pending)" section for the three
      checks (`judge.md` §F) that need a later, working build to execute.
- [x] **T6.11** `just spec-check` and the strict docs build run; results recorded in this
      package's final report, including anything that fails because another package's files
      (adapter, exporter, docs sweep) do not exist on disk yet.

## Phase 7 — Fixer pass (this package, 2026-12-07): review findings and acceptance report

Independent review (confirmed findings + three council reviews) plus a live acceptance run
against the real, signed-in `agy` surfaced real defects introduced by this change. Fixed at
root, test-first, within this change's scope:

- [x] **T7.1** Exporter: two role-mapped steps sharing a missing/duplicate `step_index` no
      longer silently clobber one another via the message-id upsert — ids now derive from each
      message's own position among the kept messages (`exporters/antigravity.py`), matching
      codex.py/grok.py's convention.
- [x] **T7.2** Exporter: the `<USER_REQUEST>` extraction regex no longer leaks a later sibling
      block's own body when that body happens to contain a literal
      `<USER_REQUEST>...</USER_REQUEST>` pair — a closing tag is only accepted when immediately
      followed by another top-level wrapper tag or end-of-string.
- [x] **T7.3** Exporter: `first_created_at`/`last_created_at` are now `min()`/`max()` over every
      parsed timestamp, not first-seen/last-seen by file position, so an out-of-order transcript
      can no longer store `created_at` after `updated_at`.
- [x] **T7.4** Exporter: a malformed `workspace_uris` value that makes `urlparse` itself raise,
      and a secondary cache file that is not valid UTF-8, both now degrade metadata to `None`
      instead of erroring out the whole conversation's import.
- [x] **T7.5** Exporter: JSONL parsing splits on literal `\n` instead of `str.splitlines()`,
      which was treating other valid-inside-a-JSON-string characters (NEL, line/paragraph
      separator, etc.) as record boundaries and rejecting otherwise-valid transcripts.
- [x] **T7.6** `.gitignore`'s bare `logs` pattern (Node template) was silently dropping the new
      `tests/fixtures/antigravity/**/.system_generated/logs/` fixtures from every `git add` —
      added a scoped negation.
- [x] **T7.7** `packages/studyloop/src/studyloop/session/transports/pty.py`: the PTY child's
      `PWD` is now set explicitly to the literal (pre-chdir) cwd spelling, so a session dir
      reached through a symlinked path component (macOS's `/tmp` -> `/private/tmp` is the common
      case) no longer reports a different cwd than `adapters/antigravity.py` embedded into
      `--settings trustedWorkspaces`, which was resurfacing agy's trust prompt on web-launched
      sessions.
- [x] **T7.8** `session/orchestrator.py`'s `build_wrapped_agent_cmd` now quotes `session_dir` in
      its `export PATH=...` prefix (it already quoted every `STUDYLOOP_*` value the same way) —
      a session dir containing a space silently truncated `$PATH`; one containing a single quote
      aborted the whole wrapped command.
- [x] **T7.9** `installers.py`: Antigravity MCP ownership now compares `args` as well as
      `command` (`_antigravity_entry_up_to_date`), so a future release that changes a server's
      args is detected and re-applied instead of a stale registration reading as a false "pass"
      forever; `unregister_antigravity_mcp_servers` gained the same not-logged-in skip
      `register_antigravity_mcp_servers` already had, so `--uninstall` on a logged-out machine no
      longer waits out a bounded `timeout=10` per registered name.
- [x] **T7.10** `doctor/agents.py`'s `check_mcp_registration` now reports "agy is installed but
      not logged in" as a state distinct from "genuinely not registered" for the antigravity row
      (mirroring Grok's own detail branch), since the generic message's `fix_command` would
      otherwise just no-op again for the same, otherwise-invisible reason (`register_antigravity_mcp_servers`
      only logs it via `logger.info`, and nothing in this codebase configures a logging handler).
- [x] **T7.11** `doctor/harness.py`'s `check_harness_export` now emits a real
      `session_export_hook_antigravity` row (status `info`, naming `studyloop install sweep`) —
      ADR-0022 and the harness-session-memory delta spec both already claimed doctor did this;
      it did not, until now.
- [x] **T7.12** Tests: hardened `TestAntigravityOnlyFlag`/`TestAntigravityDesktopOnlyFlag`
      (`test_export_cli_sources.py`) to inject fixture roots instead of resolving through the
      real `Path.home()` (final-rulings.md R4), and to seed real data in BOTH sources so the
      `--*-only` subset assertion is no longer vacuously satisfied by an empty result set.
      Added a test for the `is_file()`-race half of the missing-transcript guard
      (`TestBrainDirWithoutTranscript`), a known-dead/untested branch.
- [x] **T7.13** Docs/governance brought back in line with the re-verified code: `tasks.md`'s
      Phase 2–5 stale checkboxes (T2.4, T3.1–T3.4, T4.4, T5.5, T5.8); `docs/agent-install.md`'s
      two paragraphs claiming `studyloop install agents`/`--uninstall` can block up to 60 seconds
      on an unauthenticated `agy` (registration is hardened specifically against that; direct
      launch is not) and its missing `studyloop install sweep` mention;
      `specs/session-export/spec.md`'s claim that Desktop has no `--only` flag
      (`--antigravity-desktop-only` exists and is tested); `CHANGELOG.md`'s missing
      empty-transcript-limitation note; the evidence receipt's "Acceptance run (pending)" section
      filled in from a live run against the real, signed-in `agy` (dated 2026-12-07, one run on
      one machine/account).
- [x] **T7.14** Re-ran the gates: `uv run ruff check`, `uv run ruff format --check`,
      `uv run pyright`, `uv run pytest packages/agent-session-tools -q`,
      `uv run pytest packages/studyloop -q`, `just test-js`, `just docs`, `just spec-check`,
      `just release-consistency`; results recorded in this package's final report. The one
      expected failure is the manifest contract test for `agents/pi/AGENTS.md` (an unrelated
      Kiri block written by another tool) — left untouched, as instructed.
