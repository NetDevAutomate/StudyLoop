## Why

Two machines run schema 50 and an optional PostgreSQL hub from a branch that was never reviewed
or merged. Schema 50 makes the local store smaller (no second copy of message text, a
conversation-only evidence index, a cap on stored tool output) and adds `session-maint slim`,
`session-maint prune --local` and `session-sync hub`. The owner adopted it for every machine with
three corrections:

- Migration 50 rewrote seven replica and retention guard triggers by editing their stored SQL as
  text. All seven were lifted whenever the lifecycle mode was `compact`, a value a commit could
  persist, and one rewrite let an offer's scope change through.
- The hub sent, returned, searched, counted and pruned every session, whatever its scope.
- The hub in use was published on every network interface, and clients connected without
  transport encryption.

## What Changes

- Schema 50, unchanged from what the two machines already applied: external-content
  `messages_fts`, `context_evidence_fts` limited to conversation messages,
  `local_retention_state`, `auto_vacuum=INCREMENTAL` after a slim.
- Schema 51: the seven guard triggers are dropped and recreated from explicit definitions. Four
  are unconditional again. Three are lifted only while a compaction window row exists, and
  SQLite refuses to commit that row.
- `database.max_tool_evidence_bytes` (default 2048) caps non-conversation tool evidence on ingest.
- `session-maint slim` and `session-maint prune --local` keep one machine's database small.
- `session-sync hub init|push|pull|sync|status|prune|search`, limited to the scopes in
  `database.hub_allowed_scopes` (default `personal`). Nothing is sent without an applied scope
  policy, and the command says why.
- The client refuses a hub host that is not loopback unless the URL requires TLS.
- The repository ships the hub deployment (`docker/hub/docker-compose.yml`, published on
  `127.0.0.1`) and a runbook (`docs/hub-deployment.md`).
- `session-export` can push to the hub afterwards (`database.hub_auto_sync`). A hub failure,
  refusal or empty scope is printed and never fails the export.

## Impact

- New: `local_maintenance.py`, `hub/` (`schema.py`, `sync.py`, `scope.py`, `transport.py`),
  `docker/hub/docker-compose.yml`, `docs/hub-deployment.md`.
- Changed: `migrations.py` (50, 51), `tiering_registry.py`, `config_loader.py`, `sync.py`
  (the `hub` command group), `maintenance.py` (`slim`, `prune --local`), `export_sessions.py`,
  `exporters/native.py`.
- Schema: 49 to 51, forward-only. Replica sync refuses a peer on another schema version, so every
  machine upgrades before the next sync between them. A database at 51 cannot be opened by the
  earlier branch code.
- Existing hub users: hub commands are refused until the hub URL is loopback (through an SSH
  local port-forward) or requires TLS, and do nothing until a project of an allowed scope exists
  and `session-context policy apply` has run.
- Rows pushed to a hub before the scope filter stay on it. The filter hides them; it does not
  remove them.
