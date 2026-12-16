## Decisions

### 1. Migration 50 is frozen; every correction is migration 51

Migration 50 is already applied to two live databases, so what `migrate_v50` does cannot change.
A test pins its source by hash. A second test takes a database built by the original branch code
to version 50, upgrades it to 51 with the integrated code, and compares every `sqlite_master`
row with a database the integrated code built alone.

### 2. The guard exemption is a row that cannot be committed

Migration 51 adds `local_compaction_window`. Its only possible row breaks a deferred
self-referencing foreign key, so with foreign keys on SQLite refuses `COMMIT` while the row
exists, and a crash rolls it back. `compaction_mode` inserts the row on entry and deletes it on
exit. It refuses to start without an open transaction, schema 51 and `PRAGMA foreign_keys = 1`.

Three guards carry the condition `WHEN NOT EXISTS (SELECT 1 FROM local_compaction_window)`,
because `local_maintenance.py` deletes through them:

| Trigger | Needed by |
| --- | --- |
| `replica_basis_context_replica_row_bases_delete` | `slim`, ledger compaction |
| `replica_basis_context_replica_basis_sets_delete` | `slim`, ledger compaction |
| `context_retention_origins_delete` | `prune --local`, and the `slim` rewrite of retention origins |

The other four (`replica_identity_context_replica_offers`,
`replica_history_context_replica_offers_delete`, `replica_history_context_replica_objects_delete`,
`context_retention_origins_update`) have the text of schemas 42 and 43 again.

Rejected: keeping the exemption on `context_lifecycle_mode.mode = 'compact'`, as migration 50
did. A commit inside the context would persist it. The mode is still set during a compaction,
because the schema 41 retirement triggers fire only in `ordinary` mode and re-keying evidence
must not record a retirement.

Limit: a connection with foreign keys off, or one that drops a trigger, can still bypass the
guards. Migration 49 states the same limit.

### 3. The hub carries sessions in allowed scopes and rows that reach one

A row is pushed, pulled, searched, counted or pruned only when it is a session in an allowed
scope or reaches one through a key path. Local sessions are selected with the replica projection
(`replication/snapshot._select`), once per allowed scope. An observation is carried when its
session owner is carried, or when it has sources and every source evidence is carried.

Rows with no key path to a session are not carried: `knowledge_bridges`, `practice_attempts`,
`card_reviews`, `review_sessions`, `study_progress` without a source session, and observations
and records owned only by a project or a fixed scope. The push reports how many it withheld. The
replica protocol does not carry these tables either.

An incremental push sends dependent rows only for sessions the hub holds after the push. A
session that entered scope without a new `updated_at` is counted and sent by `push --full`.

### 4. Hub-side scope uses the local policy's project ids

Sessions on the hub are filtered by the project ids the local policy puts in the allowed scopes,
never by the hub's own `context_projects.scope` label. A label supplied by another machine does
not reclassify local projects. Consequence: project ids must mean the same thing on every
machine that shares a hub. The hub schema is unchanged.

### 5. Allowed scopes live in `database.hub_allowed_scopes`

The key sits beside `database.hub_url` and defaults to `["personal"]`. It is not under
`memory.sync`: that mapping is hashed into each replica peer's configuration digest, so a new key
there would invalidate replica offers in flight.

### 6. Transport is checked before any connection

`check_hub_transport` runs in `_connect_pg`, so it covers every hub command. Host and host
address are judged separately (URL value, else `PGHOST` and `PGHOSTADDR`), and each must be
loopback. Otherwise the URL itself must carry `sslmode=require`, `verify-ca` or `verify-full`;
`PGSSLMODE` does not count. A service name is treated as not loopback. A URL that cannot be
parsed is refused with a fixed message, so the URL is never echoed. The transport check runs
before the scope check, so an unusable URL is reported even when nothing is in scope.

### 7. The shipped hub is published on loopback

`docker/hub/docker-compose.yml` publishes PostgreSQL on `127.0.0.1` and takes its password from
`${STUDYLOOP_HUB_PASSWORD:?...}`, so compose refuses to start without it. Another machine reaches
the hub through an SSH local port-forward. The project and volume names match the existing
deployment, so moving onto this file keeps the data.

## Known gaps (filed as issues, not fixed in this change)

Each is a numbered file under `docs/issues/` in the primary checkout (the directory is not
tracked).

- 0024: rows pushed before the scope filter, and sessions later reclassified out of an allowed
  scope, stay on the hub.
- 0025: rows with no key path to a session are not carried.
- 0026: owner records of five learner tables are keyed by a machine-local row id.
- 0027: each push re-sends all carried learner and context rows and selects the scope before it
  connects; the cost on a large database is unmeasured.
- 0028: a tombstone does not remove rows on the hub, and a pull records one without purging.
- 0029: retirements and observation tombstones are pushed for any id the hub holds, without a
  hub-side scope check.
- 0030: capped tool evidence has another id on the hub than locally.
- 0031: hub-side scope is decided by project id.
- 0032: pull omits five tables the push sends.
- 0033: an assertion whose citations span two allowed scopes is withheld.
- 0034: `hub status` lists the registry row of every spoke.
- 0035: `concept_dependencies` carry free-text evidence with no session key.
- 0036: the auto-push has no deadline once connected.
- 0037: pull holds the SQLite write lock across its PostgreSQL reads.
- 0038: slim's re-key of a capped evidence row drops its retention origins.
- 0039: `migrate()` rolls back on `Exception` only.
- 0040: hub prune deletes by saved ids after its selection.
- 0041: a push replaces session and message payload with no freshness rule.
- 0042: slim keeps only the newest completed basis per peer and scope.
- 0043: pull does not verify content-addressed ids.
- 0044: hub timestamps are compared as text.
- 0045: an unresolved withdrawal can abort a whole pull.
- 0046: dry-run figures differ from the real run.
- 0047: `hub_meta.schema_version` is stamped on every push.
- 0048: a hub parked topic is skipped when an out-of-scope local topic has the same question.
- 0049: slim needs free space in two places and checks one.
