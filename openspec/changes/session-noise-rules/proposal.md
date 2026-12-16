## Why

The session database holds sessions that say nothing about what the learner asked, decided or
learned. On the largest database (8,536 sessions, 2026-12-10) a read-only count found 1,654 of
them, 19 %: 800 from five tools that are no longer used, 741 one-line probes (739 are Claude
Code's own `Warmup`), 100 from the claude-mem plugin's observer sessions, whose replies are
"Not logged in" 2,569 times, 11 with no text at all and 2 written by a test run.

Retired tools are hidden from search but never removed, and nothing stops the next export from
importing a probe or an observer session again. There is no written definition of noise, so
each cleanup is a one-off judgement that cannot be repeated on the next machine.

## What Changes

- A fixed, versioned list of noise rules. Each rule is a condition on where a session came from
  (its source, its project path, a closed list of canned prompts), never on what its text means.
- `session-maint noise` reports what each rule would remove and removes nothing. `--apply` takes
  a backup, then forgets the matching sessions through the existing forget path, so they are
  retired on peers and are not imported again.
- The exporters apply the same rules, so a session a rule would remove is never stored.
- Sessions from `repoprompt` and `litellm-proxy` stay as they are: retired and hidden.

## Impact

- New: `agent_session_tools/noise.py` (rules, plan, apply), the `session-maint noise` command.
- Changed: `exporters/base.py` (one rule check before a session is committed), `sources.py`
  (the removed labels leave the retired list once no database holds them).
- No schema, protocol or wire change. Forgetting, tombstones and retirement control are reused.
- Removal is permanent on every machine that syncs. The backup is the only way back.
- Space: these sessions are small. This change removes clutter, not gigabytes; the large
  savings are message-level and sync bookkeeping, which are separate changes (see design.md).
