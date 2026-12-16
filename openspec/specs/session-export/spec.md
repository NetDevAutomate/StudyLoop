## Purpose

Import conversation history from AI coding tools (Claude, Kiro, Codex,
Gemini, Aider, Grok, OpenCode, Bedrock, LiteLLM, RepoPrompt, Pi) into a
shared `sessions.db`, redact secrets on export paths, and optionally write
Obsidian vault notes. This is the `agent-session-tools` package, distinct
from the `studyloop` web/CLI package.

## Requirements

### Requirement: One exporter module per supported tool, sharing a common base
The system SHALL implement each importer as a module under
`agent_session_tools/exporters/` (`claude.py`, `kiro.py`, `codex.py`,
`gemini.py`, `aider.py`, `grok.py`, `opencode.py`, `bedrock.py`,
`litellm.py`, `repoprompt.py`, `pi.py`) sharing common persistence helpers
in `exporters/base.py`.

#### Scenario: A new agent CLI is added
- **WHEN** support for a new agent CLI's session format is added
- **THEN** it is implemented as a new module in `exporters/` reusing
  `base.py`'s shared persistence helpers, not a parallel storage path

### Requirement: kiro exporter drops non-dict history entries
`exporters/kiro.py`'s `_extract_text` SHALL handle only dict-shaped
history entries as of `61a15fc`; string-shaped entries hit a `continue`
and their content is silently dropped from the export.

#### Scenario: Kiro session history containing string-shaped entries
- **WHEN** a real Kiro session's history array contains string entries
  (not the usual dict shape)
- **THEN** those entries are skipped without error or warning, and their
  content is absent from `sessions.db` (confirmed against live Kiro data
  shapes; ~19% content loss measured on one real session)

### Requirement: gemini/aider incremental re-import has divergent failure modes
`exporters/gemini.py` (and three sibling exporters) SHALL delete existing
messages for a session before re-inserting on incremental re-export.
`exporters/aider.py` instead assigns a fresh `uuid4()` message ID on every
parse with no delete-before-reinsert step, so every incremental re-export
duplicates all prior messages for that session.

#### Scenario: Re-exporting a scrubbed Gemini session
- **WHEN** `session-export` runs again on a Gemini session that
  `session_clean` previously scrubbed
- **THEN** the delete-before-reinsert step raises an FK `IntegrityError`
  that is swallowed, and that session stops receiving updates from future
  exports

#### Scenario: The DELETE on a previously scrubbed Gemini session is swallowed
- **WHEN** the delete-before-reinsert step of an incremental re-export runs
  against a Gemini session
- **THEN** if `session_clean` has already scrubbed that session, the DELETE
  raises an `IntegrityError` (FK from `scrub_log`) that is currently
  swallowed, silently halting further updates to that session

#### Scenario: Re-exporting the same Aider session twice
- **WHEN** `session-export` runs twice against an unchanged Aider log
- **THEN** every message from that session appears twice in `sessions.db`
  (message IDs are freshly generated per parse, not stable)

### Requirement: Secret scrubbing targets known key formats but misses unquoted assignment
`session_clean` (`scrubber.py`) SHALL match secrets via the
`SECRET_PATTERNS` regex table (AWS access/secret key, GitHub PAT,
OpenAI/Anthropic key, JWT, private key header, DB connection string, GCP
API key, and more). The `aws_secret_key` pattern SHALL require the value
to be quoted (`['\"][0-9a-zA-Z/+]{40}['\"]`), which does not match the
common unquoted shell/env-var assignment shape
`AWS_SECRET_ACCESS_KEY=...`.

#### Scenario: Unquoted AWS secret key in session text
- **WHEN** a session transcript contains
  `export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY`
  with no surrounding quotes
- **THEN** `session_clean`'s `aws_secret_key` pattern does not match this
  occurrence and the value is not redacted (confirmed live miss; other
  quoted-value shapes are still caught)

### Requirement: Obsidian export is opt-in and idempotent
`obsidian_writer.py` SHALL write one note per session to the configured
vault only when `--obsidian` is passed to `session-export` or
`obsidian.export_enabled: true` is set. Writes SHALL be idempotent via
content-hash comparison, and paths SHALL be hardened against traversal.

#### Scenario: Running session-export twice with --obsidian
- **WHEN** `session-export --obsidian` runs twice against the same
  unchanged session
- **THEN** the second run detects the content hash is unchanged and does
  not rewrite the note

### Requirement: Antigravity CLI and Desktop sessions import through one exporter class, two source labels
`EXPORT_ONLY_SOURCES` SHALL gain `antigravity_desktop`. One exporter class,
`AntigravityExporter(source_name, root)`, SHALL be registered twice in
`EXPORTERS`: key `antigravity` -> source `antigravity_cli`, root
`~/.gemini/antigravity-cli`; key `antigravity_desktop` -> source
`antigravity_desktop`, root `~/.gemini/antigravity`. Discovery SHALL glob
`root.glob("brain/*/.system_generated/logs/transcript.jsonl")`, one file per
session.

#### Scenario: Both sources are registered from the same class
- **WHEN** `EXPORTERS["antigravity"]` and `EXPORTERS["antigravity_desktop"]`
  are inspected
- **THEN** both are `AntigravityExporter` instances, with `source_name`
  `"antigravity_cli"` and `"antigravity_desktop"` respectively, and distinct
  `root` paths

#### Scenario: One transcript file is one session
- **GIVEN** a root containing two `brain/<id>/.system_generated/logs/transcript.jsonl` files
- **WHEN** the exporter runs
- **THEN** exactly two sessions are discovered, one per file

### Requirement: Antigravity session and message ids are namespaced to prevent cross-source collision
Each imported session's id SHALL be `f"{source_name}_{conversation_id}"`,
where `conversation_id` is the `brain/<id>/` directory name, so an identical
native UUID appearing in both the CLI and Desktop stores can never overwrite
the other's imported session. Message ids SHALL derive from the session id
plus `step_index`.

#### Scenario: The same conversation id in both stores imports as two sessions
- **GIVEN** a transcript at `brain/<uuid>/...` under both the CLI root and
  the Desktop root, with the identical `<uuid>`
- **WHEN** both sources are exported
- **THEN** `sessions.db` holds two distinct rows,
  `antigravity_cli_<uuid>` and `antigravity_desktop_<uuid>`, neither
  overwriting the other

### Requirement: A USER_INPUT step imports only the text inside its <USER_REQUEST> wrapper
A `USER_EXPLICIT`/`USER_INPUT` step SHALL import as role `user` with
content equal to the text inside its first `<USER_REQUEST>...</USER_REQUEST>`
block only. Every sibling wrapper tag in the step (`<ADDITIONAL_METADATA>`,
`<USER_SETTINGS_CHANGE>`, or any undiscovered tag) SHALL be dropped by this
extraction, never enumerated by name -- a real fixture carries a third
wrapper tag no prior research document had named.

#### Scenario: A known two-tag step keeps only the request text
- **GIVEN** a step whose content is
  `<USER_REQUEST>hello</USER_REQUEST><ADDITIONAL_METADATA>{"x":1}</ADDITIONAL_METADATA>`
- **WHEN** it is imported
- **THEN** the stored message content is exactly `hello`

#### Scenario: An unrecognized fourth wrapper tag still never leaks
- **GIVEN** a step whose content carries `<USER_REQUEST>`, `<ADDITIONAL_METADATA>`,
  `<USER_SETTINGS_CHANGE>`, and one further, undocumented wrapper tag
- **WHEN** it is imported
- **THEN** the stored message content contains only the `<USER_REQUEST>` text,
  with no trace of any of the other three tags

### Requirement: Assistant steps import verbatim; system/generic/unknown steps are excluded from messages
A `MODEL`/`PLANNER_RESPONSE` step SHALL import as role `assistant` with
`content` stored verbatim and `model`/`input_tokens`/`output_tokens`/
`cache_read_tokens` stored in message metadata. `SYSTEM_MESSAGE`, `GENERIC`,
and any other `type` SHALL be excluded from `messages` entirely and counted
in session metadata instead, never merged into a known role.

#### Scenario: An assistant step carries its token counts in metadata
- **GIVEN** a `PLANNER_RESPONSE` step with `model`, `input_tokens`,
  `output_tokens`, and `cache_read_tokens` set
- **WHEN** it is imported
- **THEN** the stored message has role `assistant`, verbatim content, and
  those four values in its metadata

#### Scenario: SYSTEM_MESSAGE and GENERIC steps never become a message
- **GIVEN** a transcript with one `SYSTEM_MESSAGE` step and one `GENERIC` step
  alongside one real `USER_INPUT`/`PLANNER_RESPONSE` exchange
- **WHEN** it is imported
- **THEN** `messages` holds exactly the two real steps, and the session's
  metadata records `system_message_count` and `generic_count` matching the
  excluded steps

### Requirement: Project path and title fall back through a documented chain, never blocking import
`project_path`, `title`, and `updated_at` SHALL be read from
`conversation_summaries.db` (opened read-only via a WAL-safe URI) by
`conversation_id`. On a missing or locked database, or a missing row, the
exporter SHALL fall back to `cache/conversation_metadata.json`, then to
`None` for all three fields; a metadata lookup failure SHALL NEVER block
message import.

#### Scenario: A workspace_uris value that is not a single file:// URI degrades to None
- **GIVEN** a `conversation_summaries.db` row whose `workspace_uris` is an
  empty string, `[]`, invalid JSON, or a non-`file://` URI
- **WHEN** the session is imported
- **THEN** `project_path` is `None` and the session still imports with its
  messages intact

#### Scenario: A locked database falls through without raising
- **GIVEN** `conversation_summaries.db` is held open (WAL-busy) by another
  process
- **WHEN** the exporter runs
- **THEN** it falls back to `cache/conversation_metadata.json` (or `None`),
  and no exception propagates out of the exporter

### Requirement: Empty, missing, and malformed transcripts are handled explicitly; re-import is fingerprint-skipped
A missing or zero-length `transcript.jsonl` SHALL record
`stats.empty`. A line that fails to parse as JSON SHALL make the whole file
unreadable for that run (`stats.errors`), not skip just that line -- a
half-written line SHALL NOT be silently truncated and still committed.
Incremental re-import SHALL skip a file whose fingerprint
(`"<parser-version>:" + mtime:size`) is unchanged since the last import, and
SHALL re-verify the fingerprint before commit.

#### Scenario: A malformed last line fails the whole run, commits nothing
- **GIVEN** a `transcript.jsonl` whose last line is truncated JSON
- **WHEN** the exporter runs
- **THEN** the run reports `stats.errors` for that file and no message from
  it is committed to `sessions.db`

#### Scenario: Unchanged transcript is skipped on the second run
- **WHEN** `session-export` runs twice against the same unchanged transcript
- **THEN** the second run reports `stats.skipped` for that session

### Requirement: --antigravity-only and --antigravity-desktop-only restrict export to one source each
`SOURCE_CHOICES` SHALL gain `"antigravity"` and `"antigravity_desktop"`.
`session-export` SHALL accept `--antigravity-only`, restricting the run to
the `antigravity_cli` source, and `--antigravity-desktop-only`, restricting
the run to the `antigravity_desktop` source -- both own, dedicated `--only`
flags (mirroring every other `--<source>-only` flag), even though Desktop is
an export-only source with no launchable harness or adapter of its own.

#### Scenario: --antigravity-only exports CLI sessions and skips Desktop
- **GIVEN** both an `antigravity_cli` and an `antigravity_desktop` session
  are importable
- **WHEN** `session-export --antigravity-only` runs
- **THEN** only the `antigravity_cli` session is written to `sessions.db`

#### Scenario: --antigravity-desktop-only exports Desktop sessions and skips CLI
- **GIVEN** both an `antigravity_cli` and an `antigravity_desktop` session
  are importable
- **WHEN** `session-export --antigravity-desktop-only` runs
- **THEN** only the `antigravity_desktop` session is written to `sessions.db`

### Requirement: Non-conversation tool evidence is capped on ingest
The native collector SHALL cap the stored body of each evidence row whose origin is not a
conversation message at `database.max_tool_evidence_bytes` bytes (default 2048). It SHALL store
conversation messages whole. A cap of 0 SHALL disable capping.

#### Scenario: A large tool result is exported
- **WHEN** `session-export` ingests a tool result of 100,000 bytes with the default configuration
- **THEN** the stored evidence body is at most 2,048 bytes, and the conversation messages of the
  same session are stored whole

#### Scenario: The cap is disabled
- **WHEN** `database.max_tool_evidence_bytes` is `0`
- **THEN** the tool result is stored whole

### Requirement: Export does not re-import locally pruned history
`session-export` SHALL skip a transcript older than `local_retention_state.pruned_before` when
that value is set.

#### Scenario: A pruned transcript is still on disk
- **WHEN** `session-maint prune --days 90 --local --no-dry-run` has run and a transcript older
  than the recorded cutoff is still in the harness directory
- **THEN** the next `session-export` does not import it

### Requirement: The hub push after export never fails the export
When `database.hub_auto_sync` is true and a hub URL is configured, `session-export` SHALL attempt
an incremental hub push after the export. A hub that is unreachable, a refused transport, an
empty scope or any other hub error SHALL be printed as `Hub auto-sync skipped` with the reason,
and SHALL NOT change the export's result or exit code.

#### Scenario: The hub is unreachable
- **WHEN** `session-export` runs with auto-sync on and nothing listens at the hub URL
- **THEN** the export completes with exit code 0 and prints `Hub auto-sync skipped`

#### Scenario: The hub URL is refused by the transport rule
- **WHEN** the hub URL names another machine without `sslmode=require`
- **THEN** no connection is attempted, the refusal is printed after `Hub auto-sync skipped`, and
  the export completes with exit code 0

#### Scenario: Nothing is in scope
- **WHEN** no scope policy is applied to the database
- **THEN** the reason is printed after `Hub auto-sync skipped` and the export completes with exit
  code 0
