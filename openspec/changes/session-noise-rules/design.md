## Decisions

### 1. Noise is defined by provenance, not by content

A rule may read a session's `source`, its `project_path`, and whether its user messages all
belong to a closed list of canned prompts. It may not classify meaning. A provenance rule gives
the same answer on every run and every machine, and can be tested with invented data; a content
classifier misses some records and flags others, which is unacceptable for a permanent delete.

Rejected: a PII or topic classifier as a deletion rule. It may flag records for review in a
later change. It never deletes.

### 2. Three outcomes, and this change implements one

| Outcome | Applies to | Where |
| --- | --- | --- |
| Remove the session | the five rules below | this change |
| Remove or strip a message | empty messages, harness-injected blocks, health-check exchanges | later change |
| Keep and label | sub-agent, workflow, cron and heartbeat sessions | the ontology change |

### 3. The rules (list version `noise-v1`)

| Rule | Condition | Counted 2026-12-10 |
| --- | --- | --- |
| `retired-source` | `source` is `aider`, `kilocode_cli`, `gemini_cli`, `omp` or `bedrock_proxy` | 800 |
| `observer-session` | `claude_code`, project path under `.claude-mem/observer-sessions` (either spelling Claude Code stores) | 100 |
| `test-path` | project path has a `pytest-of-<user>` component | 2 |
| `probe-session` | at most three user messages, every one of them on the canned list | 741 |
| `empty-session` | no message with any text | 11 |

The canned list is closed and lives in code: `Warmup`, `Hello`, `Hello!`, `Hi`, `Hi!`, `hi`,
`test`, `Test`, `say OK`, `say OK and nothing else`, `reply with exactly: OK`,
`What is 2+2? Reply with just the number.` A session with one real message beside a canned one
is kept. `study_mentor` is first-party and is exempt from every rule.

### 4. Removal is the existing forget

`--apply` calls the same purge that `session-context forget` uses: rows, evidence and derived
indexes go, a tombstone stays, and retirement control tells peers. A session that owns learner
records is skipped and reported, as `session-maint delete` already does. Nothing new is invented
for deletion; the rule that matched is written to the run's report and log.

### 5. Dry run by default; a backup before the first delete

Without `--apply` the command prints, per rule, sessions, messages and bytes, and exits 0. With
it, `studyloop backup --tag noise-v1` must succeed first. `--rule NAME` limits a run to one rule.

### 6. Every machine runs it

Rules are deterministic, so each machine removes its own copies; retirement control is the
backstop for a copy on a machine that has not run it yet.

## Open questions for implementation

- Whether the purge lets the caller set the tombstone's `deletion_id` to
  `noise-v1:<rule>:<id>`. If not, the rule name is kept in a local log only.
- Retirement control batches are bounded. About 1,650 retirements per machine must be shown to
  travel in several batches before `--apply` is run on a real database.
- `docs/session-memory.md` lists peer-propagated forgetting as outside the release, while the
  coordinator sends retirements. The first task is to establish which is true, with a test.

## Not in this change

- Message-level removal (20,816 empty Claude Code messages; `<system-reminder>` blocks that are
  58 % of Claude Code's user-message bytes; `litellm-proxy` health checks and the 83
  document-analysis prompts of 2025-12-16, which sit inside sessions that are otherwise kept).
  A removed message has no tombstone today, so a peer would send it back. That needs its own
  design, after the sync bookkeeping fix.
- De-duplicating evidence bodies and capping large tool output.
- Labelling delegated and scheduled sessions.
