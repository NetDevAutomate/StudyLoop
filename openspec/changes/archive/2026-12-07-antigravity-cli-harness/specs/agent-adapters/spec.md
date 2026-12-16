## MODIFIED Requirements

### Requirement: Agent detection respects STUDYLOOP_AGENT env var and configured priority order
`detect_agents()` in `registry.py` SHALL return agent names filtered
to those whose `binary` is resolvable via `shutil.which`. Priority
order: (1) if `STUDYLOOP_AGENT` env var is set and its binary is on
PATH, return only that agent; (2) otherwise walk `agents.priority`
from `AgentsConfig` (default: `harnesses.RELEASE_HARNESSES` in order —
kiro, codex, claude, pi, opencode, grok, antigravity), then append any registry
entries not in the priority list.

#### Scenario: STUDYLOOP_AGENT=kiro with kiro-cli on PATH
- **WHEN** the env var is set to `"kiro"` and `shutil.which("kiro-cli")`
  succeeds
- **THEN** `detect_agents()` returns `["kiro"]` only — the env var
  acts as an exclusive override

#### Scenario: STUDYLOOP_AGENT set but binary missing
- **WHEN** the env var names an agent whose binary is not on PATH
- **THEN** `detect_agents()` returns an empty list rather than
  falling through to priority order (explicit intent honoured)

#### Scenario: antigravity is last in the default priority order
- **WHEN** no `agents.priority` override is configured and both `kiro-cli` and
  `agy` resolve on PATH
- **THEN** `detect_agents()` lists `kiro` before `antigravity`, matching
  `harnesses.RELEASE_HARNESSES`'s order

### Requirement: studyloop install agents — the CLI surface: --tool and --uninstall
The CLI surface SHALL be `studyloop install agents` (`cli/_install.py`),
accepting `--tool` (repeatable, constrained to `_AGENT_CHOICES` =
`harnesses.RELEASE_HARNESSES`: kiro, codex, claude, pi, opencode, grok,
antigravity -- the core tier is kiro, codex, claude and pi; opencode, grok
and antigravity are preview) and `--uninstall`.

#### Scenario: The --tool choices are exactly the installer's choices
- **WHEN** the `tools` option of the `install agents` click command is
  inspected
- **THEN** it is a `click.Choice` whose choices equal `_AGENT_CHOICES`

#### Scenario: The installer's choices are the release harnesses
- **WHEN** `installers._AGENT_CHOICES` is compared with
  `harnesses.RELEASE_HARNESSES`
- **THEN** they are equal

#### Scenario: --tool codex dispatches to the installer with that tool
- **WHEN** `studyloop install agents --tool codex` is invoked
- **THEN** `install_agent_definitions` is called once with `tools=["codex"]`
  and `uninstall=False`, and the command exits 0

#### Scenario: --tool antigravity installs no definition and writes no manifest row
- **WHEN** `studyloop install agents --tool antigravity` is invoked
- **THEN** it completes without error, `agents/manifest.json` gains no entry,
  and only the install-time MCP registration (see the registration
  requirement below) and the detection probe for `agy` run

## ADDED Requirements

### Requirement: Antigravity CLI's adapter writes only a persona file, per session
`adapters/antigravity.py` SHALL export an `AgentAdapter` named
`"antigravity"`, binary `"agy"`. `setup()` SHALL write the rendered persona
to `<session_dir>/AGENTS.md` and return that path, writing nothing else. The
adapter SHALL define neither `teardown` nor `mcp_setup`.

#### Scenario: setup writes only AGENTS.md
- **WHEN** `setup(canonical_content, session_dir)` is called
- **THEN** `session_dir / "AGENTS.md"` exists with `canonical_content`, no
  `GEMINI.md` is written, and no file outside `session_dir` is touched

#### Scenario: The adapter declares no teardown and no mcp_setup
- **WHEN** the antigravity `AgentAdapter` instance is inspected
- **THEN** `teardown is None` and `mcp_setup is None`

### Requirement: Antigravity CLI's launch command grants per-session trust with no persistent write
`launch_cmd()` SHALL return
`agy --settings '{"trustedWorkspaces": ["<session_dir>"]}'` for a fresh
session, and the same string with `--continue` appended to resume, using
`<session_dir>` exactly as passed in, never `.resolve()`'d — `agy` matches
the cwd string it reports, not a symlink-resolved realpath.

#### Scenario: Fresh launch command carries the exact session directory, unresolved
- **GIVEN** a session directory `/tmp/studyloop-session-abc123`
- **WHEN** `launch_cmd(persona_path, resume=False)` is called with that
  directory as `persona_path.parent`
- **THEN** the returned string is
  `agy --settings '{"trustedWorkspaces": ["/tmp/studyloop-session-abc123"]}'`
  with no `--continue` flag, and the directory string is not canonicalized
  (no `/private/...` rewrite on macOS)

#### Scenario: Resume appends --continue to the same settings string
- **WHEN** `launch_cmd(persona_path, resume=True)` is called for the same
  session directory
- **THEN** the returned string is the fresh-launch string with `--continue`
  appended, safe to run even if that directory has no prior conversation

### Requirement: Antigravity's StudyLoop MCP server is registered once at install time, not per session
`installers.py` SHALL provide `register_antigravity_mcp_servers()` and
`unregister_antigravity_mcp_servers()`, wired into `register_mcp_servers()`/
`unregister_mcp_servers()` and `_MCP_HARNESSES`, calling `agy mcp add`/
`agy mcp remove` with an explicit `timeout=` on every `subprocess.run` call.
Registration SHALL be skipped, not attempted, when
`~/.gemini/antigravity-cli/antigravity-oauth-token` does not exist
(existence check only — its contents are never read).

#### Scenario: studyloop install agents registers the server once, with a timeout
- **WHEN** `studyloop install agents` runs with `agy` on PATH and the oauth
  token file present
- **THEN** `register_antigravity_mcp_servers()` runs exactly once, every
  `subprocess.run` call it makes carries a `timeout=`, and a second
  `studyloop install agents` run leaves the registration unchanged
  (idempotent)

#### Scenario: Unauthenticated agy does not stall install
- **GIVEN** `~/.gemini/antigravity-cli/antigravity-oauth-token` does not
  exist
- **WHEN** `studyloop install agents` runs
- **THEN** `register_antigravity_mcp_servers()` returns without invoking
  `agy mcp add`, and `studyloop install agents` still exits 0 for every
  other harness it processes

#### Scenario: studyloop install agents --uninstall removes the registration
- **WHEN** `studyloop install agents --uninstall --tool antigravity` runs
- **THEN** `unregister_antigravity_mcp_servers()` runs and any StudyLoop MCP
  entry it previously added is removed
