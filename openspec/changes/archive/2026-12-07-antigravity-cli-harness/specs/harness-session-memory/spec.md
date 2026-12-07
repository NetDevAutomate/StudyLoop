## MODIFIED Requirements

### Requirement: Every release harness has a native automatic export hook

The installer SHALL provide a real lifecycle hook for every release harness
that has a documented lifecycle-hook surface -- Kiro, Codex, Claude Code and
pi (core) and OpenCode and Grok Build (preview). The hooks SHALL run the
matching `session-export --<harness>-only` command best-effort and SHALL NOT
block session close. Prompt or steering mandates MAY reinforce export but
SHALL NOT count as automatic hooks.

#### Scenario: Installer wires all detected harnesses
- **WHEN** `studyloop install agents` detects any release harness
- **THEN** that harness receives its verified hook strategy: Kiro custom-agent
  `stop`, Codex global `SessionEnd`, Claude Code global `Stop`, OpenCode global
  plugin `session.idle`, pi global extension `session_shutdown`, or Grok Build
  global `SessionEnd` (`$GROK_HOME/hooks/studyloop.json`)

#### Scenario: Existing user hook configuration is present
- **WHEN** Claude or Codex already has unrelated hook groups
- **THEN** StudyLoop merges its owned hook idempotently without replacing those
  groups

## ADDED Requirements

### Requirement: Antigravity CLI has no native export hook; the scheduled sweep covers it
Antigravity CLI (preview) has no documented lifecycle-hook surface --
no launch-time, session-end, or equivalent mechanism was found for `agy`.
It SHALL be excluded from the native-hook requirement by name, not
silently, and `studyloop doctor` SHALL report the absence as a documented
N/A rather than a missing/auto-fixable warning. Its sessions rely on
`studyloop install sweep`'s scheduled export instead.

#### Scenario: Doctor reports the gap honestly, not as a failure
- **WHEN** `studyloop doctor --category harness` runs with `agy` detected
- **THEN** the antigravity row names the absent native hook as a documented
  N/A and names `studyloop install sweep` as the mitigation, rather than
  reporting an auto-fixable warning or staying silent

#### Scenario: install sweep is the stated mitigation
- **WHEN** `studyloop install agents` installs the antigravity adapter and
  `studyloop install sweep` is not yet scheduled
- **THEN** `docs/agent-install.md`'s Antigravity CLI section names
  `studyloop install sweep` as the recommended way to keep its sessions
  exported without a native hook

### Requirement: Antigravity Desktop support is evidence-gated like Codex Desktop
Antigravity Desktop SHALL be modeled only as an export-only session
source (`antigravity_desktop`), reusing the CLI's exporter class against
Google's documented `transcript.jsonl`/`conversation_summaries.db` layout.
It SHALL NOT be presented as verified: no Desktop install was reachable by
this change's research or live probe, and its tests SHALL run only against
fixtures built to the documented shape, never a real store.

#### Scenario: Documentation names the Desktop gap explicitly
- **WHEN** installation or export documentation mentions Antigravity Desktop
- **THEN** it states plainly that the reader is built to Google's documented
  layout and tested against fixtures of that shape, and has not been run
  against a real Desktop store
