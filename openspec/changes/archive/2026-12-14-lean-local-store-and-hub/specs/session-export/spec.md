## ADDED Requirements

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
