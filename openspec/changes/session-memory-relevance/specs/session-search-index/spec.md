## Purpose

Decide which stored session text is searchable, how it is labelled, and how search results are
deduplicated, filtered and measured, so that a lookup returns what was written in a conversation
instead of text a harness injected. These are proposed requirements, not current product claims.

## ADDED Requirements

### Requirement: Every message has exactly one label, held outside the replicated table

The system SHALL assign each message exactly one label from `authored`, `brief`, `summary`,
`tool_output`, `injected` and `marker`. Labels and content hashes SHALL be stored in a local
derived table keyed by message id. Labelling SHALL NOT modify any column of a `messages` row.

#### Scenario: A message is labelled
- **WHEN** a message is exported or backfilled
- **THEN** the derived table holds one label and one content hash for its id
- **AND** the `messages` row is byte-for-byte unchanged

#### Scenario: Two machines label the same message
- **WHEN** two machines that hold the same message row each build their labels
- **THEN** a later replica sync reports no conflict for that row

#### Scenario: The derived table is lost
- **WHEN** the label table is dropped
- **THEN** a rebuild recreates it from `messages` alone and yields the same labels

### Requirement: Labels follow the recorded owner decisions

The classifier SHALL label a compaction summary `summary`, a task brief written by an
orchestrating agent `brief`, tool output stored as a message `tool_output`, an empty message or a
message holding only tool markers `marker`, and other harness-injected text `injected`. Every
other message SHALL be `authored`.

#### Scenario: A compaction summary
- **WHEN** a message is the harness's summary of an earlier part of the session
- **THEN** its label is `summary`

#### Scenario: A task brief
- **WHEN** a message is the task text an orchestrator computed for a worker
- **THEN** its label is `brief`

#### Scenario: A message that quotes harness text
- **WHEN** a person's message quotes part of an instruction file inside their own text
- **THEN** its label is `authored`

### Requirement: A label is computed from the stored row, structure first and patterns second

The label SHALL be a deterministic function of the stored message row: its source, role, content
and metadata. Where the metadata carries the harness's own record of who produced the message,
that record SHALL decide the label; versioned text patterns SHALL be used only where it does not.
Exporters SHALL preserve that record in the metadata of new messages. Rows already stored SHALL
be labelled by an in-place backfill. Each label SHALL record the classifier version that produced it.

#### Scenario: A harness marks a message as a compaction summary
- **WHEN** the stored metadata marks a message as a compaction summary
- **THEN** it is labelled `summary` without consulting text patterns

#### Scenario: The same row on two machines
- **WHEN** two machines running the same classifier version label the same message row
- **THEN** both give it the same label

#### Scenario: The patterns change
- **WHEN** a release carries a newer classifier version
- **THEN** rows labelled by an older version can be found and relabelled without a re-export

### Requirement: Only authored and brief text is searchable, one entry per distinct text

The message full-text index and the message embeddings SHALL contain only text labelled `authored`
or `brief`, with one entry per distinct text. Every path that fills or rebuilds either index SHALL
apply this rule.

#### Scenario: Injected text is not indexed
- **WHEN** a session contains an instruction file stored as a user message
- **THEN** a search for words that appear only in that file returns no result from it

#### Scenario: The same text in many messages
- **WHEN** identical text is held by several messages
- **THEN** the index and the embeddings hold it once

#### Scenario: An index is rebuilt
- **WHEN** any maintenance, sync, tiering or lifecycle path rebuilds the message index
- **THEN** the rebuilt index holds the same entries as one built by a fresh export

### Requirement: A result shows each distinct text once with its occurrences

`session_search` SHALL return each distinct text at most once, with the number of messages that
hold it and the sessions they belong to. The copy shown SHALL be chosen from the occurrences the
caller may read, preferring the caller's project and then the most recent.

#### Scenario: One event stored twice
- **WHEN** a session holds the same text twice with the same role and timestamp
- **THEN** a search returns one result for it

#### Scenario: The same question asked in two sessions
- **WHEN** identical text was written in two sessions
- **THEN** a search returns one result that names both sessions

### Requirement: Scope and project filters apply to each occurrence

Scope and project filters SHALL be applied to occurrences, not to index entries. A result SHALL
NOT name, count or quote from a session outside the caller's scope.

#### Scenario: A text exists in two scopes
- **WHEN** identical text is held by a `personal` session and a `work` session and the caller's
  scope is `personal`
- **THEN** the result lists only the `personal` session and counts one occurrence

#### Scenario: A project filter
- **WHEN** a search is filtered to a project and a text's only occurrences are in other projects
- **THEN** that text is not returned

### Requirement: A caller can search everything

Search SHALL offer an explicit option that also searches text labelled `summary`, `tool_output`
and `injected`, and SHALL show each such result's label.

#### Scenario: Recovering a session known only from its summary
- **WHEN** a caller searches with the option set
- **THEN** matching compaction summaries are returned, marked `summary`

#### Scenario: The default search
- **WHEN** the option is not set
- **THEN** no result has a label other than `authored` or `brief`

### Requirement: The evidence index holds each distinct body once and no injected instruction text

The index that `memory_search` reads SHALL hold one entry per distinct evidence body and SHALL
exclude evidence that is harness-injected instruction text. Building it SHALL NOT modify
`context_evidence` rows, and every evidence row SHALL remain reachable from the entry for its body.

#### Scenario: An instruction file captured in many sessions
- **WHEN** the same instruction file is stored as evidence in many sessions
- **THEN** `memory_search` does not return it

#### Scenario: The same command output captured twice
- **WHEN** two evidence rows hold identical bodies
- **THEN** `memory_search` returns one result that cites both rows

### Requirement: Mislabelled text is discoverable

The system SHALL provide a report that lists the most repeated searchable texts and a sample of
excluded messages for each excluded label, so that wrong labels can be found and the patterns
corrected.

#### Scenario: A new harness banner appears
- **WHEN** a harness starts injecting a text the classifier does not know
- **THEN** the report lists it among the most repeated searchable texts

#### Scenario: Authored text was excluded
- **WHEN** a reviewer reads the sample for the `injected` label
- **THEN** each sampled message shows its id, session and the pattern that excluded it

### Requirement: A lookup reports where its time went

Search SHALL be able to report the time spent in each phase of one lookup: process start,
database open, query encoding, word search, vector search, fusion and output.

#### Scenario: Timing a search from the command line
- **WHEN** a search is run with timings requested
- **THEN** the output lists each phase and its duration

### Requirement: A change to what is searchable is accepted on the retrieval ruler

A change to labels, to the searchable set or to result fusion SHALL be accepted only on a receipt
from the retrieval evaluation harness that compares before and after on the same database. The
question set SHALL include questions whose answer sits only in an excluded label. Fusion
parameters SHALL be retuned only against a question set frozen before tuning starts.

#### Scenario: The authored-text index is proposed
- **WHEN** the before and after arms are scored on the gold questions
- **THEN** the change is accepted only if the after arm is not inferior by the ruler's frozen
  margin
- **AND** the receipt is committed with the change

#### Scenario: An answer lives only in excluded text
- **WHEN** a question's answer exists only in a compaction summary or tool output
- **THEN** the receipt reports that question separately for the default and search-everything arms

### Requirement: The evidence index is measured with a sampled question set

`memory_search` SHALL be measured with a question set built from a random sample of stored
evidence: drawn with a recorded seed from `personal`-scope sessions only, spread across harnesses
and evidence kinds, with a keyword wording and a paraphrased wording for each item. The set SHALL
be frozen with its hash before any tuning and SHALL NOT be committed until the owner has reviewed it.

#### Scenario: Building the set
- **WHEN** the sampler runs with a seed
- **THEN** it selects the same evidence rows on every run against the same database
- **AND** no selected row belongs to a session outside the `personal` scope

#### Scenario: Scoring a change to the evidence index
- **WHEN** the before and after arms are scored on the frozen set
- **THEN** the receipt records the set's hash and reports the keyword and paraphrased wordings
  separately
