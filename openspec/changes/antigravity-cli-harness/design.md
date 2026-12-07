# Design — Antigravity CLI as StudyLoop's seventh harness

This design answers the seven questions `docs/contributor-harnesses-agents.md` ("Why additions
are declined") requires before a new harness is in scope, cites which evidence is live-verified,
single-report, or unverified (§5), and records the design council's required changes and how
each was resolved (§6). Where this document and `docs/adr/0022-antigravity-cli-harness.md`
disagree, the ADR wins — it is immutable and this document dies with the change.

## 1. The seven questions

1. **Persona mechanism.** `agy` reads a plain `AGENTS.md` from its current working directory in
   both interactive and `-p` (print) mode — confirmed live by writing a one-line persona
   (`Begin every reply with the token MENTOR-OK`) and seeing it honoured in a fresh workspace. No
   `GEMINI.md` is written; it is additive in `agy`'s own resolution order but unneeded here. The
   adapter's `setup()` writes the rendered persona to `<session_dir>/AGENTS.md`, same shape as
   Codex and Grok Build.

2. **Launch and resume commands.** Fresh:
   `agy --settings '{"trustedWorkspaces": ["<session_dir>"]}'`. Resume: the same command with
   `--continue` appended. `--continue` resumes whichever conversation is most recent **for that
   working directory** — confirmed live in both directions: it restores real prior context in a
   directory that has one, and falls through to an ordinary fresh session with no error in a
   directory that does not, so it is safe to call unconditionally without tracking a specific
   conversation id. `session_dir` must be passed to `--settings` and to `cd` with the **exact
   string it will be the process's reported cwd** — never `.resolve()`'d. Confirmed live on
   macOS: the `/tmp/...` spelling suppresses the interactive trust prompt and leaves the global
   `settings.json` byte-identical (diffed before/after); the `/private/tmp/...` realpath of the
   identical directory does **not** suppress the prompt. This is `agy`'s own exact-string match
   against the cwd as it reports it, not a StudyLoop bug to fix — the adapter must simply never
   canonicalize the path it hands to either `cd` or `--settings`.

3. **Session store.** Three separate products, three separate roots, no environment override for
   any of them (`GEMINI_HOME` tested negative): `~/.gemini/antigravity-cli` (CLI, this change),
   `~/.gemini/antigravity` (Desktop, this change, export-only), `~/.gemini/antigravity-ide` (IDE,
   out of scope). Each conversation writes
   `<root>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` — confirmed written
   **during** the session, shortly after each turn, not deferred to process exit — plus a row in
   `<root>/conversation_summaries.db` (SQLite, WAL) and, less reliably, an entry in
   `<root>/cache/conversation_metadata.json`.

4. **The exporter.** One `AntigravityExporter(source_name, root)` class, registered twice (CLI
   and Desktop) in `EXPORTERS`, discovering sessions by
   `root.glob("brain/*/.system_generated/logs/transcript.jsonl")`. See §3 and §4 below for the
   role-mapping and metadata-fallback contract in full; the headline rule is that only the text
   inside `<USER_REQUEST>...</USER_REQUEST>` is kept from a user step — every sibling wrapper tag
   is dropped by construction, because a real fixture carries a third one
   (`<USER_SETTINGS_CHANGE>`) no prior research document had named.

5. **Health check.** `studyloop doctor` runs `agy --version`, confirmed instant and fully
   offline — it never touches the documented not-logged-in path, so doctor's own timeout budget
   is unaffected by §6's biggest open risk.

6. **Failure behaviour.** Binary missing: `shutil.which` fails closed, identical to every other
   adapter. Not logged in: `agy` blocks for up to 60 seconds before exiting 1 — **single-report**
   evidence (one research pass, never independently reconfirmed on a second account); any
   adapter-level launch timeout must budget for this rather than reuse another harness's
   fast-fail assumption. Mid-session exit: nothing persistent was written by `setup()`, so there
   is nothing to tear down.

7. **Live acceptance path.** A maintainer can run `studyloop study --agent antigravity` against
   the real installed `agy` in a scratch `HOME`/scratch directory and confirm the trust prompt
   does not block, then `session-export --antigravity-only` into a **scratch** database (never
   the real `sessions.db`) and confirm a new `antigravity_cli` row, then search for it. This
   chained check — launch → export → search — is new to this change: no prior harness proposal in
   this repository specified it, and the design council's own critique (§6, item "biggest risk")
   is that the brief it reviewed never showed how a finished session becomes searchable. It is
   specified as three acceptance checks in `judge.md` §F and is not yet run; see this package's
   evidence receipt for what is pending.

## 2. Exact names

| Thing | Value |
|---|---|
| Harness id | `antigravity` |
| Label | `Antigravity CLI` |
| Binary | `agy` |
| Tier | **PREVIEW** (`PREVIEW_HARNESSES = ("opencode", "grok", "antigravity")`) |
| `SESSION_SOURCE_BY_HARNESS["antigravity"]` | `"antigravity_cli"` |
| `HARNESSES["antigravity"]` | `Harness("antigravity", "Antigravity CLI", "agy", False)` |
| Second source (export-only) | `antigravity_desktop`, in `EXPORT_ONLY_SOURCES` |
| Exporter module | `packages/agent-session-tools/src/agent_session_tools/exporters/antigravity.py` |
| Exporter class | `AntigravityExporter` |
| Adapter module | `packages/studyloop/src/studyloop/adapters/antigravity.py` |
| `TOOL_AGENTS["antigravity"]` | `("agy", "")` — per-session persona only, no installed definition |
| `_TOOL_LINKS["antigravity"]` | `()` |
| `_MCP_HARNESSES` | adds `"antigravity"` |
| MCP register/unregister | `register_antigravity_mcp_servers()` / `unregister_antigravity_mcp_servers()` |
| CLI export flag | `--antigravity-only` |
| `SOURCE_CHOICES` addition | `"antigravity"` (the flag/choice follows the harness id, same convention as `kiro`; the exporter's own `source_name` returns `"antigravity_cli"`) |
| Trust mechanism | per-session `--settings`; no env var; no global write |
| ACP | not added to `ACP_CAPABLE_AGENTS` this change |
| `agents/manifest.json` | no entry — per-session-only persona, the Codex/Grok precedent (ADR-0013) |

## 3. The adapter contract

```python
def _antigravity_setup(canonical_content: str, session_dir: Path) -> Path:
    persona_path = session_dir / "AGENTS.md"
    persona_path.write_text(canonical_content, encoding="utf-8")
    return persona_path

def _antigravity_launch(persona_path: Path, resume: bool) -> str:
    binary = shlex.quote(shutil.which("agy") or "agy")
    session_dir = str(persona_path.parent)           # never .resolve()'d — §1.2
    settings = shlex.quote(json.dumps({"trustedWorkspaces": [session_dir]}))
    flag = "--continue" if resume else ""
    return f"{binary} --settings {settings} {flag}".strip()
```

No `teardown`, no `mcp_setup` on the adapter (MCP is registered globally at install time, §5).

## 4. The exporter contract

| source | type | → role | content |
|---|---|---|---|
| `USER_EXPLICIT` | `USER_INPUT` | `user` | text inside `<USER_REQUEST>...</USER_REQUEST>` only |
| `MODEL` | `PLANNER_RESPONSE` | `assistant` | `content` verbatim; `model`/token counts → metadata |
| `SYSTEM` | `SYSTEM_MESSAGE` | *(excluded)* | not stored; counted in session metadata |
| any | `GENERIC` | *(excluded)* | not stored; counted in session metadata |
| any | anything else | *(excluded, logged)* | unknown-type count in metadata, never merged into a known role |

Content cleaning is regex/first-match extraction of `<USER_REQUEST>(.*?)</USER_REQUEST>`
(DOTALL); everything else in the step — `<ADDITIONAL_METADATA>`, `<USER_SETTINGS_CHANGE>`, and any
undiscovered sibling tag — is dropped by construction, not by naming each tag. `project_path`,
`title`, and `updated_at` come from `conversation_summaries.db` (opened read-only via the
`kiro.py` WAL-safe URI pattern), keyed by `conversation_id`; on a missing/locked DB or missing
row, the fallback is `cache/conversation_metadata.json` (observed not to refresh across an entire
live probing session — secondary only, never asserted fresh in tests) and then `None` for all
three — metadata is enrichment, never a hard dependency for message import. Session ids are
`f"{source_name}_{conversation_id}"` so a shared native UUID across the CLI and Desktop stores can
never collide (new test required: cross-source collision). Incremental re-import is
fingerprint-skip (`"<parser-version>:" + mtime:size`), re-verified before commit, same as every
existing exporter. A conversation whose `parent_conversation_id` is non-empty is still imported
as its own session, with the parent id recorded in metadata — never silently merged.

## 5. Evidence tiers (honesty, per `judge.md` §G and ruling R1)

| Claim | Tier | Source |
|---|---|---|
| Persona delivery via `AGENTS.md`, both interactive and `-p` mode | **Verified live** | one probe run, one machine/account (`/tmp/agy-research/probe.md` §3) |
| `--settings` suppresses the trust prompt without a global write, exact-path-spelling rule | **Verified live** | same probe, §2, diff-confirmed `settings.json` byte-identical |
| `--continue` safe unconditionally, resumes most-recent-for-cwd | **Verified live** | same probe, §5 |
| Transcript step shape, wrapper tags including `<USER_SETTINGS_CHANGE>` | **Verified live** | same probe's fixtures, `/tmp/agy-fixtures-live/transcript.jsonl` |
| `conversation_summaries.db` schema and `workspace_uris` quirks | **Verified live** (CLI only) | same probe §6, plus the real `CREATE TABLE` in `/tmp/agy-fixtures-cli/conversation_summaries.schema.sql` |
| Not-logged-in 60 s block | **Single-report** | one research pass, `agy-persona-launch.md`, never reconfirmed |
| `agy mcp add/list/remove` behaviour | **Single-report, strings-level only** | no live probe exercised MCP; `agy-persona-launch.md` found only binary-strings evidence |
| Antigravity Desktop transcript/metadata layout | **Documented, unverified against a real store** | Google's own docs; no Desktop install reachable by this change |
| `cache/conversation_metadata.json` freshness | **Verified live to be unreliable** | same probe §6: stayed at 25 entries while `conversation_summaries.db` grew to 27+ |
| The probe as a whole | **One run, one machine, one account/entitlement tier** | not the repository's own `harness-evidence.py` five-item receipt; see this package's receipt |

## 6. Council required changes and disposition

Four seats answered (`codex`/`gpt-6.2-sol`, `kiro-cli`/`claude-opus-5`, `opencode`/
`zai-coding-plan glm-5.4`, `pi`/`global.anthropic.claude-opus-4-8`), all APPROVE-WITH-CHANGES;
`grok` failed to seat (spending-limit/credits block on `grok-4.7`, then a Bedrock
`Authorization header is missing` error on the account's default model) and is excluded from the
count — not an approval, not a dissent.

| # | Required change (who raised it) | Disposition |
|---|---|---|
| 1 | Namespace session/message ids by source so a shared UUID can't overwrite across stores (codex) | Done — §4, `f"{source_name}_{conversation_id}"`; cross-source collision test required |
| 2 | Diff `transcript.jsonl` against `transcript_full.jsonl`/chunks before trusting it as complete (codex) | Done — the exporter package's one-time read-only diff (28 real conversations with both files) found them byte-identical except `tool_calls[].args` typing (string vs. native), a field this exporter never reads; recorded in `exporters/antigravity.py`'s module docstring |
| 3 | Require a real Desktop capture before shipping a Desktop exporter (codex, kiro-cli, pi) | **Overridden by the owner's explicit request** naming Desktop — it ships export-only, built to the documented layout, honestly marked unverified against a real store everywhere the claim appears (ADR, docs, exporter docstring, changelog) |
| 4 | Make `agy mcp add` install-time registration explicit opt-in, not silent (codex) | `studyloop install agents` already is the explicit, opt-in action — no second gate added, matching Grok's own precedent exactly |
| 5 | Resolve trust by live test rather than shipping an unverified opt-in global write (pi, kiro-cli) | Resolved **by** the live test: `--settings` suppresses the prompt with no persistent write, satisfying the precondition pi itself set for preferring it over a global write |
| 6 | Strip only the recognized wrapper tags, test literal tags inside prompts (kiro-cli) | Implemented as "extract `<USER_REQUEST>` only, drop everything else by construction" — stronger than naming each sibling tag, and directly motivated by the newly found `<USER_SETTINGS_CHANGE>` third tag |
| 7 | Specify the launch → export → search acceptance path explicitly (codex) | Specified as three acceptance checks, `judge.md` §F; not yet run — see this package's receipt |
| 8 | Budget doctor/launch timeouts for the 60 s not-logged-in block (pi) | `doctor` is unaffected (`agy --version` is instant/offline); the adapter's own launch timeout must budget for it — carried as a task for the adapter package, not discharged by governance alone |

## 7. Risks carried forward (do not let a green receipt imply more than it proves)

1. Desktop is unverified on any machine reachable by this change. A future contributor must not
   infer Desktop coverage from the CLI's evidence.
2. The live probe is one run, one account, one machine — strong direct evidence, not the
   repository's own five-item harness-evidence receipt, and not reproduced by a second run or a
   second account/entitlement tier.
3. `agy mcp add/list/remove` has never been live-tested; conflict handling, exit codes, and its
   interaction with the not-logged-in timeout are inferred from Grok's pattern only.
4. The not-logged-in 60 s block is single-report.
5. `cache/conversation_metadata.json` is a weak, possibly-stale fallback only — never assert
   freshness against it in a test.
6. No hermetic env override exists for Antigravity (`GEMINI_HOME` tested negative) — every test
   must inject a fixture root.
