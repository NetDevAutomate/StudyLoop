# kiro-cli session-store fixtures (synthetic) -- StudyLoop issue #49

All content below is INVENTED for this fixture set. The on-disk STRUCTURE
(key names, nesting, `kind`/`version` tags) mirrors kiro-cli 3.8.2 session
files observed on a real `~/.kiro/sessions/cli/` store (a schema walk across
~300 real files, sampling only key paths and types -- never real prose), but
no file here contains real conversation text, a real path under anyone's
home directory, or an account identifier.

Each fixture is a `<uuid>.json` (+ `<uuid>.jsonl`, matching the real store's
one-metadata-file-plus-one-transcript-file-per-session layout). Sessions are
numbered by their first hex digit for easy reference.

| uuid prefix | Scenario | What it exercises |
|---|---|---|
| `11111111-...` | Normal interactive session: `Prompt` -> `AssistantMessage` (one `thinking` block + one `text` block) -> `AssistantMessage` (`toolUse`) -> `ToolResults` (both the `content` list shape and the parallel `results` map keyed by `toolUseId`) | The full happy-path record shapes for all three `kind`s; the `thinking` block that must be excluded from exported message text; the two parallel tool-result representations |
| `22222222-...` | Metadata-only / empty session: `.json` present, `.jsonl` is a zero-byte file; `session_created_reason` and `session_state.agent_name` both ABSENT (older/pre-field schema) | The "no conversation yet" case that should count as `stats.empty`, not `stats.errors`; schema drift (missing optional keys) |
| `33333333-...` | A `Prompt` with no `AssistantMessage` reply yet, plus a `.lock` sidecar naming a PID that is not running | The in-flight-or-truncated-write case; verifies the reader does not need a live PID to decide whether to import -- on the real store 178/573 `.lock` files were stale (pid not running) |
| `44444444-...` | `session_created_reason: subagent`, `session_state.agent_name` starts with `kirocrew-`, `cwd` under `~/.kiro/crew/workspace/...` | KiroCrew-driven automation session that ALSO exists in KiroCrew's own `~/.kiro/crew/sessions/*.jsonl` store (exported today as `source=kirocrew`) -- the overlap a naive "import everything" would duplicate |
| `55555555-...` | `session_created_reason: subagent`, `session_state.agent_name` ABSENT, `cwd` under `~/.config/studyloop/sessions/acp-sql-...` | StudyLoop's own web-ACP-launched Kiro session. Verified on the real machine: `agent_name` is `None` here even though `kiro-cli acp --agent studyloop` was the launch command -- `cwd` (not `agent_name`) is the reliable StudyLoop-session signal, because both the ACP and PTY launch paths set `cwd=str(session_dir)` to the per-session StudyLoop directory |
| `66666666-...` | `.json` is truncated (invalid JSON) | Corrupt-metadata handling: must count as `stats.errors` for that session only, not abort the run |
| `77777777-...` | `.jsonl` has one well-formed line followed by one invalid JSON line | Partial/corrupt transcript: per KiroCrewExporter's own precedent (`_read_transcript`), a bad line should make the WHOLE transcript unreadable for this run (retried later), not a half-import |
| `88888888-...` | A normal session, PLUS a sibling `<uuid>/tasks/` directory (empty) and a sibling `<uuid>.history` file | Sidecar artefacts the reader must skip: a bare-uuid directory (kiro-cli's own tool-call task state, seen empty in 14/14 samples on the real store) and a `.history` file (plain-text readline history, not JSON) |
| `99999999-...` | A `Prompt`, then one record with an unrecognised top-level `kind` (`FutureRecordKind`), then an `AssistantMessage` whose `content` includes one recognised `text` item and one item with an unrecognised content-item `kind` (`futureContentKind`) | Forward compatibility: an unknown record `kind` or content-item `kind` is ignored and counted in session metadata, never raised, and does not stop the rest of the session importing |
| `aaaaaaaa-...` | A single transcript line with `"version": "v2"` instead of `"v1"` | The conservative rule for a transcript version this reader has never seen: skip the whole session as an error (counted in `stats.errors`) rather than guess at an unknown shape |
| `bbbbbbbb-...` | `.json` present, no sibling `.jsonl` at all (not even empty) | Must count as `stats.empty`, not `stats.errors` -- distinct from `22222222-...`'s zero-byte `.jsonl` |
| `cccccccc-...` | One `AssistantMessage` whose `content` has a `thinking` block followed by TWO `text` blocks | Multiple `text` blocks in one record are joined, in order, into a single assistant message -- not two messages and not the last block only |
| `dddddddd-...` | One `AssistantMessage` with two `toolUse` blocks (one `BuiltIn.ExecuteCmd`, one `Mcp`), then one `ToolResults` record whose `results` map holds one `Error.Custom` outcome and one `Success` outcome, then the assistant's prose reply | Native-evidence pairing of a `toolUse` with its result by `toolUseId` via the `results` map for both `BuiltIn` and `Mcp` tool kinds, and capturing an `Error` result without crashing |

Also present in the real store but NOT fixtured here (out of scope for the
reader, structural notes only):
- `~/.kiro/sessions/<workspace id>/sess_<uuid>/` (`session.json` with
  `schemaVersion`, `workspacePaths`, `agentMode`, `specWorkflow`, ... and a
  `messages.jsonl`): first noted here as the Kiro IDE's store, but it is the
  store kiro-cli 3.8.2 and 3.9.0 write every chat to (`kiro-cli chat --v3`).
  `KiroCliExporter` reads it as its workspace store;
  `tests/test_exporter_kiro_sessions.py` covers it, with its records built in
  the test file rather than fixtured here.
- `~/.kiro/sessions/cli/.index/` (`.lock` + `index.json`): a search-index
  cache for the `cli/` directory itself, not a session.
