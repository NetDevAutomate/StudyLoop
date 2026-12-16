## ADDED Requirements

### Requirement: Noise rules are a closed, versioned list of provenance conditions
The store SHALL define noise as a versioned list of named rules. A rule SHALL decide from a
session's `source`, its `project_path`, and whether its user messages all belong to a closed
list of canned prompts. A rule SHALL NOT classify the meaning of message text.

#### Scenario: The same database gives the same answer
- **WHEN** the rules are evaluated twice over an unchanged database
- **THEN** both runs select exactly the same sessions for the same rules

### Requirement: session-maint noise reports and removes nothing by default
`session-maint noise` without `--apply` SHALL print, for each rule, the number of sessions and
messages it would remove, and SHALL NOT change the database.

#### Scenario: A dry run leaves the database unchanged
- **WHEN** `session-maint noise` runs on a database holding sessions that match three rules
- **THEN** it prints a count for each rule, exits 0, and every table is byte-for-byte unchanged

### Requirement: Applying noise rules takes a backup first
`session-maint noise --apply` SHALL create a backup of the database before it removes anything,
and SHALL remove nothing when the backup fails.

#### Scenario: The backup cannot be written
- **WHEN** `session-maint noise --apply` runs and the backup step fails
- **THEN** it exits non-zero naming the backup, and no session has been removed

### Requirement: A session removed as noise is forgotten
A session removed by a noise rule SHALL be removed through the store's forget operation, so that
its rows and derived indexes are deleted and a permanent tombstone records it.

#### Scenario: A removed session does not come back from its transcript
- **WHEN** a session is removed by a noise rule and its original transcript is exported again
- **THEN** the session is not stored and the export counts it as retired

### Requirement: Noise rules never remove a session that owns learner records
A noise rule SHALL skip a session that owns learner records, and the run SHALL report how many
sessions were skipped for that reason.

#### Scenario: A probe session with a learner record
- **WHEN** a session matches `probe-session` and owns one learner record
- **THEN** `--apply` keeps the session and the report lists one skipped session

### Requirement: The retired-source rule removes sessions of tools that are no longer used
The `retired-source` rule SHALL select every session whose `source` is `aider`, `kilocode_cli`,
`gemini_cli`, `omp` or `bedrock_proxy`, and SHALL NOT select `repoprompt` or `litellm-proxy`.

#### Scenario: A retired tool and a kept one
- **WHEN** the database holds one `aider` session and one `repoprompt` session
- **THEN** the rule selects the `aider` session only

### Requirement: The observer-session rule removes claude-mem observer sessions
The `observer-session` rule SHALL select a `claude_code` session whose project path is under
`.claude-mem/observer-sessions`, in the plain or the dash-encoded spelling, including the
sub-agent sessions beneath it.

#### Scenario: An observer session and an ordinary one
- **WHEN** one session's project path is `~/.claude-mem/observer-sessions` and another's is
  `~/code/project`
- **THEN** the rule selects the first only

### Requirement: The test-path rule removes sessions written by a test run
The `test-path` rule SHALL select a session whose project path contains a `pytest-of-<user>`
path component, and SHALL NOT select a session merely because its path is under a temporary
directory.

#### Scenario: A pytest directory and a scratch directory
- **WHEN** one session's path is `/tmp/pytest-of-ana/pytest-3/test_x0/project` and another's is
  `/tmp/scratch`
- **THEN** the rule selects the first only

### Requirement: The probe-session rule removes sessions that hold only canned prompts
The `probe-session` rule SHALL select a session with at most three user messages when every one
of them, trimmed, is on the closed canned-prompt list. A session with any other user message
SHALL be kept.

#### Scenario: A warm-up and a real question that starts with a greeting
- **WHEN** one session's only user message is `Warmup` and another's are `Hello` and
  `How do decorators work?`
- **THEN** the rule selects the first only

### Requirement: The empty-session rule removes sessions with no text
The `empty-session` rule SHALL select a session that has no message with non-whitespace
content. It SHALL NOT select a `study_mentor` session.

#### Scenario: An empty harness session and an empty checkpoint session
- **WHEN** a `claude_code` session and a `study_mentor` session both have no message text
- **THEN** the rule selects the `claude_code` session only
