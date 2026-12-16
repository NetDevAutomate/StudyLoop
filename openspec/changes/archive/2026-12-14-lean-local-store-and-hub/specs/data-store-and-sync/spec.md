## ADDED Requirements

### Requirement: The message index stores no second copy of message text
From schema 50 `messages_fts` SHALL be an external-content FTS5 index over `messages`, kept in
step by triggers on insert, update and delete, so message text is stored once.

#### Scenario: A database is migrated to schema 50
- **WHEN** a schema 49 database is migrated
- **THEN** `messages_fts` is declared with `content='messages'`, the table
  `messages_fts_content` no longer exists, and a search returns the same sessions as before

### Requirement: The evidence index covers conversation messages only
From schema 50 `context_evidence_fts` SHALL index only evidence rows whose `origin` is
`conversation_message`. Evidence of other origins SHALL remain stored and readable by id.

#### Scenario: Tool output is not matched by evidence search
- **WHEN** a session holds a conversation message and a tool result that both contain a word
- **THEN** a full-text match on `context_evidence_fts` for that word returns the conversation
  evidence only

### Requirement: Migration 51 completes the conversation-only evidence index
When `context_evidence_fts` holds a different number of documents than there are conversation
evidence rows, migration 51 SHALL empty the index and fill it from the conversation evidence
rows. An index that is already in line SHALL be left as it is.

#### Scenario: A store of more than 20,000 evidence rows
- **WHEN** a schema 49 database with 20,001 evidence rows, one of them a conversation message,
  is migrated to schema 51
- **THEN** the index holds one document, a match on a tool row's text returns nothing, and
  deleting a tool evidence row leaves the index consistent

### Requirement: session-maint slim compacts a database in place
`session-maint slim --no-dry-run` SHALL migrate the database to the current schema, cap uncited
non-conversation evidence above `--max-tool-bytes` (default `database.max_tool_evidence_bytes`),
compact the replication ledgers and retention origins, and convert the file to
`auto_vacuum=INCREMENTAL`. Without `--no-dry-run` it SHALL report what it would change and write
nothing.

#### Scenario: The configured cap applies
- **WHEN** `database.max_tool_evidence_bytes` is 0 and `session-maint slim --no-dry-run` runs
  without `--max-tool-bytes`
- **THEN** no evidence row is capped

#### Scenario: Dry run
- **WHEN** `session-maint slim` runs without `--no-dry-run`
- **THEN** it prints the rows and bytes it would reclaim, and the database file is unchanged

#### Scenario: Cited evidence is kept whole
- **WHEN** `session-maint slim --no-dry-run` runs and an assertion cites an oversized tool result
- **THEN** that evidence row keeps its full body and its id

### Requirement: session-maint slim never replaces the database file
`session-maint slim` SHALL compact the database file itself and SHALL NOT replace it with another
file, so a process that has the database open stays on the live file. While another process is
writing to the database, slim SHALL refuse with a message and replace nothing.

#### Scenario: Another process has the database open
- **WHEN** `session-maint slim --no-dry-run` runs while a second connection is open, and that
  connection commits a row afterwards
- **THEN** the database is the same file as before and the row is in it

#### Scenario: Another process is writing
- **WHEN** `session-maint slim --no-dry-run` runs while a second connection holds a write
  transaction
- **THEN** slim fails with a message that the database is in use, and the second connection's
  commit succeeds

### Requirement: Ledger compaction keeps what replica sync still needs
Ledger compaction SHALL keep the row bases of the newest completed offer for each peer and scope
and of every prepared or accepted offer. It SHALL remove retention origins only for deleted
records and duplicate receipts.

#### Scenario: Superseded bases are removed
- **WHEN** a peer and scope has three completed offers and one prepared offer
- **THEN** after a slim the row bases of the newest completed offer and of the prepared offer
  remain, and those of the two older completed offers are gone

### Requirement: session-maint prune --local removes old sessions without a mirror
`session-maint prune --days N --local --no-dry-run` SHALL delete sessions older than N days
without a full-tier database. It SHALL keep undated sessions, sessions that own learner records
and, unless `--include-cited` is given, sessions cited by an assertion or observation. It SHALL
write no tombstone, and SHALL refuse `N` below 1.

#### Scenario: A cited session is kept
- **WHEN** an old session is cited by an assertion and `prune --days 90 --local --no-dry-run` runs
- **THEN** the session remains and the output counts it as skipped

#### Scenario: Dry run is the default
- **WHEN** `session-maint prune --days 90 --local` runs without `--no-dry-run`
- **THEN** it reports the sessions it would delete and deletes none

### Requirement: A local prune is one transaction and its dry run only reads
A local prune SHALL select the sessions, delete them and record the retention floor in one write
transaction. Its dry run SHALL open the database read-only, SHALL NOT migrate it, and SHALL say
when the schema is older than the current one.

#### Scenario: A failure after the deletion
- **WHEN** a local prune fails after it deleted its sessions and before it recorded the floor
- **THEN** the sessions are still in the database and no floor is recorded

#### Scenario: A dry run on an older schema
- **WHEN** `session-maint prune --days 90 --local` runs on a schema 50 database
- **THEN** the database is still at schema 50 and byte-for-byte unchanged, and the output names
  both schema versions

### Requirement: A local prune records a retention floor
A local prune that deletes SHALL record its cutoff in `local_retention_state.pruned_before`.
Exporters and `session-sync hub pull` SHALL NOT bring back sessions older than that cutoff.

#### Scenario: A hub pull after a local prune
- **WHEN** a local prune recorded a cutoff and `session-sync hub pull --full` runs
- **THEN** no session older than the cutoff is written to the local database

### Requirement: Replica and retention guards are explicit definitions from schema 51
Migration 51 SHALL drop and recreate the seven replica and retention guard triggers that
migration 50 rewrote, each from a definition written in code. Each guard SHALL refuse its write
in ordinary operation. Migration 51 SHALL leave every row of every table unchanged (it may
rebuild the evidence index, which is derived), and replaying it SHALL change nothing.

#### Scenario: A guard refuses its write
- **WHEN** a statement deletes a row of `context_replica_offers` on a schema 51 database
- **THEN** the statement fails and the row remains

#### Scenario: An upgraded database equals a fresh one
- **WHEN** a database that the earlier code took to schema 50 is migrated to 51
- **THEN** its tables, indexes and triggers have the same text as those of a database created at
  schema 51

### Requirement: Only three guards are lifted, and only inside a compaction window
The delete guards on `context_replica_row_bases`, `context_replica_basis_sets` and
`context_retention_origins` SHALL allow a delete only while a row exists in
`local_compaction_window`. The other four guards SHALL have no exemption. Setting
`context_lifecycle_mode.mode` to `compact` alone SHALL lift none of them.

#### Scenario: A slim deletes superseded row bases
- **WHEN** `session-maint slim --no-dry-run` compacts the replication ledgers
- **THEN** the deletes succeed inside the compaction and are refused again after it

#### Scenario: A non-exempt guard holds during a compaction
- **WHEN** a statement inside a compaction changes the scope of a row in `context_replica_offers`
- **THEN** the statement fails

### Requirement: A compaction window cannot be committed
The database SHALL refuse to commit while a `local_compaction_window` row exists. A compaction
that fails, or a process that dies inside one, SHALL leave all seven guards in force and the
lifecycle mode `ordinary`. A compaction SHALL refuse to start without an open transaction, on a
schema older than 51, or with foreign keys off.

#### Scenario: A commit inside the window
- **WHEN** code inside a compaction calls commit
- **THEN** the commit fails with a foreign key error and nothing is committed

#### Scenario: The process is killed during a compaction
- **WHEN** the process exits without cleanup while the window is open
- **THEN** on reopening, `local_compaction_window` is empty, the mode is `ordinary` and the
  guards refuse their writes

### Requirement: session-sync hub synchronises with an optional PostgreSQL hub
`session-sync hub` SHALL provide `init`, `push`, `pull`, `sync`, `status`, `prune` and `search`
against a PostgreSQL 17 hub with `pgvector`, available with the `hub` extra. The hub URL SHALL
come from `--hub-url`, `STUDYLOOP_HUB_URL` or `database.hub_url`. `hub prune` SHALL be a dry run
unless `--no-dry-run` is given. The hub commands SHALL require the local database at the current
schema.

#### Scenario: No hub URL
- **WHEN** `session-sync hub status` runs and no hub URL is configured
- **THEN** it exits 1 naming `--hub-url`, `STUDYLOOP_HUB_URL` and `database.hub_url`

#### Scenario: A session round trip
- **WHEN** one machine runs `hub push` and a second machine with the same project runs `hub pull`
- **THEN** the session, its messages and its context rows are in the second machine's database

### Requirement: A hub pull keeps the body of a message held locally
A hub pull SHALL NOT change the body or content hash of a message that exists in the local
database. It SHALL fill only columns that are NULL locally, and only for a message of the same
session.

#### Scenario: A message scrubbed locally
- **WHEN** a message was pushed, then scrubbed locally, and `hub pull --full` runs
- **THEN** the local message still holds the scrubbed text and the message index does not match
  the original text

### Requirement: Learner rows move through the hub only when the incoming copy is not older
For session notes, learning metadata, study progress, parked topics and study notes, a hub push
SHALL replace the hub's values, and a hub pull the local values, only when the incoming
`updated_at` is not older than the stored one.

#### Scenario: A note edited locally after the hub's copy
- **WHEN** a local session note has a later `updated_at` than the hub's and `hub pull` runs
- **THEN** the local note is unchanged

#### Scenario: An older learner value is not put back
- **WHEN** the hub holds a parked topic marked resolved and a machine with an older pending copy
  runs `hub push`
- **THEN** the hub's topic is still resolved

### Requirement: A hub pull does not import retired objects or merge across scopes
A hub pull SHALL NOT import evidence, an assertion, a relation or an owner record that the hub
records as retired. It SHALL NOT merge a hub parked topic into a local topic that belongs to a
session outside the allowed scopes.

#### Scenario: An object retired on the hub
- **WHEN** the hub holds an evidence row and a retirement record for it, and a machine that
  never held it runs `hub pull`
- **THEN** the evidence row is not written to that machine's database

#### Scenario: The same question parked from a work session
- **WHEN** a local pending topic of a work session has the question of a pending hub topic
- **THEN** after `hub pull` the local topic is unchanged

### Requirement: An incremental hub push does not miss a revised session
The push watermark SHALL be the time the push started. An incremental push SHALL also send an
in-scope session behind the watermark when the hub's `content_hash`, `import_fingerprint` or
`updated_at` differs from a local copy that is not older. The lookup SHALL use the scope
predicate.

#### Scenario: A session revised without a newer timestamp
- **WHEN** a session's content hash changes locally, its `updated_at` stays behind the watermark,
  and `hub push` runs
- **THEN** the session and its messages are sent

#### Scenario: The hub holds a newer copy
- **WHEN** the hub's copy of a session has a later `updated_at` than the local one
- **THEN** an incremental push does not send the session

### Requirement: A push watermark belongs to one hub
The stored push watermark SHALL be used only for the hub URL it was recorded for. The first push
to a hub, or to a hub URL that changed, SHALL be a full push.

#### Scenario: A push to another hub
- **WHEN** a machine pushed to one hub and then runs `hub push` against another URL
- **THEN** every in-scope session is sent

### Requirement: A hub push sends no reference the hub cannot hold or should not see
An incremental push SHALL send the evidence rows that carried citations and observation sources
name. A concept relation whose evidence session or message is not carried SHALL NOT be sent.

#### Scenario: A citation added to an unchanged session
- **WHEN** an assertion is added that cites evidence of a session behind the watermark, and
  `hub push` runs
- **THEN** the push sends the citation and the evidence row it names

#### Scenario: A relation derived from a work session
- **WHEN** two personal concepts are linked by a relation whose evidence session is a work
  session and `hub push --full` runs with the default setting
- **THEN** the relation is not on the hub

### Requirement: The hub carries only allowed scopes
Hub push, pull, search, status counts and prune SHALL act only on sessions whose scope, resolved
by the local scope policy, is listed in `database.hub_allowed_scopes`, and on rows that belong to
those sessions. The setting SHALL default to `personal`. A value that is empty, repeats a scope
or names an unknown scope SHALL be refused with a message naming the key.

#### Scenario: Only the personal session is pushed
- **WHEN** a database holds a personal, a work and an unclassified session and `hub push --full`
  runs with the default setting
- **THEN** every hub table holds rows of the personal session only

#### Scenario: A pull does not cross scopes
- **WHEN** the hub holds a session whose project the local policy classifies as work
- **THEN** `hub pull` does not write it, `hub search` does not return it, `hub status` does not
  count it and `hub prune` does not delete it

### Requirement: Nothing is sent to the hub without an applied scope policy
When no scope policy is configured or applied, or no project has an allowed scope, each hub
command SHALL open no hub connection, print the reason and exit 1.

#### Scenario: No scope policy
- **WHEN** `session-sync hub push` runs on a database with no scope policy
- **THEN** no connection is opened, the output starts `Nothing sent to or read from the hub.`
  and gives the reason, and the exit code is 1

### Requirement: Rows that belong to no session stay local
A hub push SHALL NOT send a row that has no key path to a carried session, and SHALL report how
many such rows it withheld. It SHALL report in-scope sessions that are unchanged and absent from
the hub, and `hub push --full` SHALL send them.

#### Scenario: Study rows without a session
- **WHEN** the database holds a `card_reviews` row and `hub push` runs
- **THEN** the row is not on the hub and the output counts it among rows that stay local

### Requirement: The hub client refuses an unencrypted connection to another machine
Before opening any hub connection the client SHALL require that the host and host address, from
the URL or else from `PGHOST` and `PGHOSTADDR`, are loopback, or that the URL itself carries
`sslmode=require`, `verify-ca` or `verify-full`. Otherwise it SHALL refuse without connecting.
The message SHALL name both remedies, the SSH local port-forward and `sslmode=require`, and SHALL
NOT echo the URL.

#### Scenario: A LAN address without TLS
- **WHEN** `session-sync hub status` runs with a hub URL whose host is a LAN address and no
  `sslmode`
- **THEN** no connection is attempted and the command exits 1 with a message naming the SSH
  port-forward and `sslmode=require`

#### Scenario: The environment does not satisfy the rule
- **WHEN** the URL names a remote host and only `PGSSLMODE=require` is set
- **THEN** the connection is refused

#### Scenario: A loopback URL
- **WHEN** the hub URL host is `127.0.0.1` and `PGHOSTADDR` is unset
- **THEN** the connection proceeds without `sslmode`

### Requirement: The name localhost is loopback only when it resolves to loopback
The hub client SHALL treat the host name `localhost` as loopback only when every address it
resolves to is a loopback address, and SHALL refuse it when it does not resolve.

#### Scenario: A hosts file points localhost at another machine
- **WHEN** `localhost` resolves to a LAN address and the hub URL names `localhost` without
  `sslmode`
- **THEN** no connection is attempted and the command is refused

### Requirement: The shipped hub deployment is published on loopback
`docker/hub/docker-compose.yml` SHALL publish the PostgreSQL port on `127.0.0.1` only and SHALL
take the password from an environment reference that stops compose when it is unset. It SHALL
hold no credential value. `docs/hub-deployment.md` SHALL describe the SSH local port-forward and
how to move an existing deployment onto the file while keeping its named volume.

#### Scenario: The password is not set
- **WHEN** `docker compose config` runs on the file without `STUDYLOOP_HUB_PASSWORD`
- **THEN** it fails naming the variable

#### Scenario: The rendered publish address
- **WHEN** the file is rendered with the password set
- **THEN** the only published port has host address `127.0.0.1`
