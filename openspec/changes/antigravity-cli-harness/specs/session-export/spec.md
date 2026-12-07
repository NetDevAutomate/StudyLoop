## ADDED Requirements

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
