# Tasks — session memory relevance

Plan: `design.md` (decisions D1 to D16, order of work). Evidence: `docs/issues/0017`, `0018`, `0019`.

Conventions for every task:

- Behaviour is written test-first: the named test file fails before the change and passes after.
  Tasks marked *(config)* or *(measure)* have no test-first step.
- `unset VIRTUAL_ENV` before `uv` or `just`. Targeted runs:
  `uv run --package agent-session-tools pytest packages/agent-session-tools/tests/<file>.py`.
- One conventional commit per task, local only. Nothing is pushed and no peer is touched without
  the owner saying so.
- The live `~/.config/studyloop/sessions.db` is read-only for sections 0 to 3. Measurements and
  scoring run on the clone from 0.1.
- Migration numbers are "the next free number" at the time the task is done.
- Merging to `main` is a deployment: the installed session tools are an editable install of the
  main checkout, so the next export migrates the live database, and sync then refuses peers on
  the previous schema. Work stays on its branch until the owner says to merge.
- Committed receipts hold ids, counts and scores. Message or evidence text from a session outside
  the `personal` scope is never written to a tracked file.

## 0. Setup

- [ ] 0.1 *(config)* Clone the live database for scoring: `sqlite3 "file:…/sessions.db?mode=ro"
      ".backup …"` into `~/.local/share/studyloop/eval-clones/relevance-<date>/`, with the vector
      sidecar copied beside it. Verify row counts of `sessions`, `messages`, `context_evidence` and
      `message_embeddings` equal the source and `PRAGMA quick_check` returns `ok`.
- [ ] 0.2 *(measure)* Settle the two open questions in design.md: what `type=api-request-blob`
      marks in Claude Code rows (read `exporters/claude.py` and ten raw transcript lines), and
      whether `ledger.acknowledge_content` refuses a `retired` offer. Verify both answers are
      written into design.md "Open Questions" with file and line.
- [ ] 0.3 *(measure)* Baseline receipts on the clone: `python -m agent_session_tools.eval gold
      --arms mcp,cli,frozen`, plus word-search and vector-search timings for the five queries in
      issue 0018. Verify the receipt and timings are saved under
      `docs/architecture/session-memory/receipts/relevance/`.

## 1. Labels (D1)

- [ ] 1.1 Layer: library. Files: `agent_session_tools/labels.py`, `tests/test_labels.py`.
      `classify()` returning label and deciding rule: marker-only and empty content, Claude Code
      structural flags (`isCompactSummary`, `toolUseResult`, `isMeta`), then versioned prefix
      patterns. Verify table-driven tests cover each of the six labels, a person's message that
      quotes harness text stays `authored`, and the same input always gives the same output.
- [ ] 1.2 Layer: library. Files: `labels.py`, `tests/test_labels.py`. `classify_evidence()` for
      `context_evidence` rows (injected instruction text against everything else). Verify with
      fixtures for `message:user/text` instruction bodies and for tool results.
- [ ] 1.3 Layer: exporters. Files: `exporters/{claude,codex,grok,kiro,kirocrew,opencode,pi}.py`,
      their `tests/test_exporter_*.py`. Audit which harness flags each exporter drops and keep them
      in `metadata` for new messages. Verify one test per exporter that has such a flag, and a
      written note in design.md for exporters whose transcripts carry none.

## 2. Derived tables and the derive step (D2, D3, D11)

- [ ] 2.1 Layer: schema. Files: `migrations.py`, `exporters/base.py`, `repair.py`,
      `tiering_registry.py`, `tiering.py` (`compact_database`), `docs/session-memory.md` (the
      schema number its contract test pins), `tests/test_search_index_schema.py`. Migration
      creating `search_texts`, `search_texts_fts`, `message_labels`, `message_label_queue` (with
      `queued_at`, OD-3), the index and the triggers. The three new tables are named in one
      shared constant; `_message_is_referenced` skips them (OD-1); they are registered as derived
      and `compact_database` leaves them out (OD-2). Verify: a `messages` insert or content
      update queues the id; a delete removes the label; deleting the last occurrence removes the
      text and its index entry; deleting the anchor re-anchors; the migration changes no
      `messages` row (row hashes equal before and after); a message that has only a label or
      queue row is not "referenced" and `tests/test_exporter_kiro.py` still passes; compacting a
      database whose queue is not empty succeeds.
- [ ] 2.2 Layer: library. Files: `agent_session_tools/search_index.py`,
      `tests/test_search_index.py`. `derive(budget_seconds)`, `rebuild()`, `pending()`. Verify:
      identical text in several messages yields one `search_texts` row; non-searchable labels get
      no `text_id`; `rebuild` after dropping the tables reproduces the same labels; a classifier
      version bump re-queues older rows; a budget stops the run and leaves the rest queued; a
      compacted database rebuilds the same labels with `rebuild` (OD-2).
- [ ] 2.3 Layer: export and sync. Files: `export_sessions.py`, `replication/content.py` (apply
      path), `tests/test_export_auto_label.py`. Call `derive` after a successful export commit
      and after replica content is applied, inside the same never-fail wrapper as auto-embed.
      Verify an export exits 0 when `derive` raises, and a message received by sync is labelled.
- [ ] 2.4 Layer: CLI. Files: `maintenance.py`, `tests/test_maintenance_labels.py`.
      `session-maint labels derive|rebuild|report`. Verify exit codes and JSON output.
- [ ] 2.5 Layer: library. Files: `search_index.py`, `tests/test_search_index_report.py`.
      `report(top, sample)`: most repeated searchable texts, and a seeded sample per excluded
      label with message id, session and rule. Verify a text repeated across sessions is listed
      first and the sample is the same for the same seed.
- [ ] 2.6 Layer: sync and tiering. Files: `tiering.py`, `tests/test_labels_not_replicated.py`.
      Add the new tables to `_DERIVED_TABLES`. Verify they are absent from
      `replication.snapshot.TABLES`, and that two databases holding the same messages, each
      labelled locally, sync with no conflict (uses `_replica_fixtures.py`).
- [ ] 2.7 Layer: doctor. Files: `packages/studyloop/src/studyloop/doctor/database.py`,
      `packages/studyloop/tests/test_doctor_database.py`. Warn when the label queue holds entries
      older than a day, measured from `queued_at` (OD-3), with `session-maint labels derive` as
      the fix command. Verify with a fixture queue.

## 3. Acceptance on the clone (D12) — gate for section 4

- [ ] 3.1 Layer: eval. Files: `eval/arms.py`, `tests/test_eval_arms.py`. A `text` arm that
      searches `search_texts_fts` and returns one hit per text. Verify on the toy corpus.
- [ ] 3.2 *(measure)* Build the section 2 tables on the clone and score `frozen` against `text` on
      the gold DEV set with the ruler's frozen constants. Verify a committed receipt that states
      the paired delta against `NON_INFERIORITY_MARGIN` and lists gold items whose answer message
      is no longer searchable. **Stop and report to the owner if the arm is inferior.**
- [ ] 3.3 *(measure)* Label audit on the clone: run `labels report`, read 50 sampled messages per
      excluded label, record how many were wrongly excluded, add patterns for repeated harness
      text still searchable, bump `CLASSIFIER_VERSION`, re-run 3.2 if labels changed. Verify the
      counts are recorded beside the receipt.
- [ ] 3.4 Layer: eval. Files: `docs/architecture/session-memory/receipts/relevance/`. Write at
      least 12 questions whose answer exists only in text labelled `summary` or `tool_output`,
      frozen with a SHA-256. Verify each cites the message id that holds its answer.

## 4. Switch search (D4, D5, D6, D8)

- [ ] 4.1 Layer: retrieval. Files: `retrieval.py`, `tests/test_retrieval_text_space.py`.
      `_search_sql` over `search_texts_fts` with the per-occurrence window. Verify: one result per
      text; `copies` and sessions count only occurrences in the caller's scope; a project filter
      drops texts with no occurrence in that project; the caller's project is preferred, then the
      newest; `exclude_message_ids` excludes the whole text.
- [ ] 4.2 Layer: retrieval. Files: `retrieval.py`, `mcp_server.py`, `query_sessions.py`, their
      tests. `_hydrate_sql` and `_fuse` keyed by text; `RetrievalHit` gains `copies`,
      `session_ids`, `label`; CLI and MCP rows show them. Verify hybrid results contain each text
      once when the lexical and semantic arms return different copies of it.
- [ ] 4.3 Layer: embeddings. Files: `embedding_alignment.py`, `embedding_store.py`,
      `tests/test_embedding_anchor_eligibility.py`. Only anchors are eligible. Verify the sweep
      removes vectors of non-anchors, a re-anchored text shows as backlog, and the alignment
      report is clean after `embed`.
- [ ] 4.4 Layer: retrieval. Files: `retrieval.py`, `query_sessions.py`, `mcp_server.py`,
      `tests/test_retrieval_include_excluded.py`. `include_excluded` / `--all`: term scan over
      `summary`, `tool_output` and `injected`, labelled, with the same filters. Verify the default
      never returns those labels, `--all` does, and scope still applies. *(measure)* Record the
      scan time on the clone.
- [ ] 4.5 *(measure)* Score the 3.4 questions on the default and `--all` arms. Verify a receipt
      that reports them separately.
- [ ] 4.6 Layer: retrieval. Files: `retrieval.py`, `query_sessions.py`,
      `tests/test_retrieval_timings.py`. Phase timings and `pending` in `retrieval_status`;
      `session-query search --timings`. Verify every phase is present and the sum is within the
      wall time.
- [ ] 4.7 *(measure)* On the clone: word search and vector search for the five queries after the
      switch. Verify the numbers are recorded against the 0.3 baseline and the prototype
      (0.0 to 6.5 ms, 61 ms); investigate if a common-term query is slower than before.
- [ ] 4.8 Layer: schema. Files: `migrations.py`, `sync.py`, `context/lifecycle.py`, `tiering.py`,
      `maintenance.py`, `doctor/database.py` (`_check_fts_drift`), `eval/arms.py`, their tests.
      Migration dropping `messages_fts` and its three triggers; the four rebuild paths rebuild the
      text index instead; the `frozen` eval arm reports clearly when the old index is absent.
      Verify each rebuild path yields the same entries as a fresh `rebuild()`, and the 0.1 clone
      (which keeps the old index) still scores the `frozen` arm.
- [ ] 4.9 *(measure)* Retune fusion weights and candidate counts on the frozen gold and 3.4 sets
      only after 3.2 and 4.5 are committed. Verify a receipt for the chosen values and that no
      question set changed after tuning began.

## 5. Evidence index for `memory_search` (D7)

- [ ] 5.1 Layer: eval. Files: `eval/evidence_sample.py`, `tests/test_eval_evidence_sample.py`.
      Seeded sampler: about 90 rows, `personal` scope only, spread over harness and kind, injected
      text excluded. Verify the same seed selects the same rows and no row is outside `personal`.
- [ ] 5.2 *(measure)* Write a keyword wording and a paraphrase for each sampled row; save the set
      with its SHA-256 under `~/.config/studyloop/eval/`. ⚠️ BLOCKED for commit: the owner reviews
      the file before it enters the repository.
- [ ] 5.3 *(measure)* Baseline `memory_search` receipt on the clone, keyword and paraphrase
      reported separately.
- [ ] 5.4 Layer: schema. Files: `migrations.py`, `tests/test_evidence_index_schema.py`.
      `evidence_labels`, `evidence_texts`, the `body_sha256` index; the insert trigger queues, the
      delete trigger removes the entry and re-anchors. Verify no `context_evidence` row changes
      and deleting one of two rows with the same body keeps the other findable.
- [ ] 5.5 Layer: library. Files: `search_index.py`, `tests/test_search_index_evidence.py`. Derive
      evidence labels and anchors; index only anchors of non-injected bodies. Verify an
      instruction body captured in several sessions is not indexed and identical command output
      is indexed once.
- [ ] 5.6 Layer: context. Files: `context/collection.py`, `context/store.py`,
      `tests/test_memory_search_bodies.py`. Join from the matched anchor to every row with that
      `body_sha256` before the scope clause. Verify a result cites each visible row and none
      outside the caller's scope.
- [ ] 5.7 *(measure)* Score after the change on the 5.2 set. Verify a receipt; stop and report if
      the paraphrase wording is worse than the 5.3 baseline.

## 6. Doctor (D9, issue 0019)

- [ ] 6.1 Layer: doctor. Files: `doctor/models.py`, `doctor/core.py`,
      `packages/studyloop/tests/test_doctor_core.py`. `duration_seconds` on every result and the
      status `cut_short`. Verify text and `--json` output list each check with its duration.
- [ ] 6.2 Layer: doctor. Files: `doctor/core.py`, `doctor/database.py`, `cli/_doctor.py`,
      `tests/test_doctor_database.py`. A 10 s limit per database check through a SQLite progress
      handler, `--check-timeout` to change it. Verify a deliberately slow statement is reported
      `cut_short` and the next check still runs.
- [ ] 6.3 Layer: doctor. Files: `doctor/database.py`, `cli/_doctor.py`,
      `tests/test_doctor_database.py`. No `integrity_check` in the default run; `doctor --deep`
      runs it with progress and reads every row, for the sessions and the review database. Verify
      with a database file whose index page is overwritten: deep mode fails and shows the finding;
      a healthy file passes; the default run executes no whole-file check.
- [ ] 6.4 *(config)* Files: `docs/contributor-doctor.md`. Document durations, the limit and deep
      mode. Verify `just docs` passes.

## 7. Exporters store one event once (D10)

- [ ] 7.1 Layer: exporters. Files: `exporters/kiro.py`, `tests/test_exporter_kiro.py`. Reproduce
      the stored-twice rows from a fixture of a real history entry, then fix the cause. Verify the
      fixture yields one message per event.
- [ ] 7.2 Layer: exporters. Files: `exporters/base.py`, `tests/test_exporter_base_integrity.py`.
      `commit_batch` drops a message when the batch or the session already holds the same role,
      text and timestamp, and counts it in `ExportStats`. Verify: the duplicate is dropped; the
      same text at a different time is kept; a `--full` re-export over a session with existing
      stored-twice rows deletes nothing and adds nothing.

## 8. Row-base retention and terminal offers (D13) — local to each machine

- [ ] 8.1 Layer: replication. Files: `tests/test_replica_basis_retention.py`. Two-database test:
      sync, change rows on both sides, record the outcome; repeat with pruning between the syncs.
      Verify applied rows and reported conflicts are identical.
- [ ] 8.2 Layer: replication. Files: `replication/reconcile.py`, `replication/ledger.py`. Delete
      row bases of every other offer for the peer and scope in the transaction that records a new
      basis. Verify 8.1 and the existing replication suites pass.
- [ ] 8.3 Layer: replication. Files: `replication/ledger.py`,
      `tests/test_replica_basis_retention.py`. Preparing an outbound offer retires earlier
      `accepted` outbound offers for that peer and scope and removes their row bases. Verify a
      late acknowledgement for a retired offer is refused and the newer offer completes.
- [ ] 8.4 *(measure)* Establish why the six newest offers on the work Mac never completed and
      whether syncs since 2026-11-29 succeeded. Verify the finding is written to issue 0017, with
      a new issue if it is a defect.
- [ ] 8.5 Layer: schema. Files: `migrations.py`, `tests/test_replica_basis_retention.py`. One-time
      migration applying 8.2 and 8.3 to existing rows; `offer_json` is kept. Verify on the clone:
      row bases remain only for the newest completed offer per peer and scope, and `dbstat` sizes
      before and after are recorded.

## 9. `WITHOUT ROWID` by measurement (D14) — local to each machine

- [ ] 9.1 *(measure)* On the clone, after 8.5: rebuild `context_retention_origins`,
      `context_replica_row_bases` and `context_replica_objects` as `WITHOUT ROWID`; compare
      `dbstat` bytes and the replication suites' run time. Verify the table of results is in
      issue 0017.
- [ ] 9.2 Layer: schema. Files: `migrations.py`, `replication/*_schema.py`,
      `tests/test_bookkeeping_without_rowid.py`. Convert only the tables 9.1 showed smaller,
      recreating their triggers verbatim. Verify trigger SQL is unchanged, row counts are equal
      and the replication suites pass.

## 10. Each evidence body stored once (D15) — coordinated release

- [ ] 10.1 ⚠️ BLOCKED: detailed design deferred by the owner until the rest is in place. Write it
      then, examining first the option that keeps the wire format unchanged (bodies in a local
      table, read through one view).
- [ ] 10.2 ⚠️ BLOCKED on 10.1. Implement, with a test that reading any evidence row returns the
      same body as before and that forgetting one of two rows keeps the other's body.
- [ ] 10.3 ⚠️ BLOCKED on 10.1. If the wire format changes: refuse to sync with a peer on an older
      release, naming both releases, with no row changed on either side.

## 11. Compaction (D16)

- [ ] 11.1 Layer: CLI. Files: `maintenance.py`, `tests/test_maintenance_compact.py`.
      `session-maint compact`: free-space check, export lock, `VACUUM`, sidecar rebuild, sizes
      before and after. Verify it refuses before writing when space is short and that a search
      succeeds afterwards.
- [ ] 11.2 *(config)* Owner runs it on each machine after sections 4, 8 and 9 have landed there.
      Verify the sizes are recorded in issue 0017.

## 12. Documentation and close-out

- [ ] 12.1 *(config)* Files: `docs/session-memory.md`, `docs/context-memory.md`, `CHANGELOG.md`
      (`## [Unreleased]`), `agents/mcp/README.md`. Describe labels, what is searchable, `--all`,
      `copies`, timings and the doctor changes. Verify `just docs` and `test_docs_drift.py` pass.
- [ ] 12.2 *(config)* `just spec-check` passes; update `.openspec.yaml` (`x-deferred` names what
      remains, or is removed when nothing does).
- [ ] 12.3 *(config)* Full gate: `just preflight`, started in the background (about 33 minutes).
      Verify the pass and fail counts are reported.
- [ ] 12.4 *(config)* Close issues 0018 and 0019 with links to the receipts; update 0017 with what
      section 10 still holds. Archive the change when sections 0 to 9, 11 and 12 are done and
      section 10 is either done or moved to its own change.
