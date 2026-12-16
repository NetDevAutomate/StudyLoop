## ADDED Requirements

### Requirement: studyloop uninstall prints its plan and changes nothing without consent
`studyloop uninstall` SHALL print every path and entry it will remove, move or edit, grouped by
kind, before it changes anything. `--dry-run` SHALL stop after the plan. Without `--yes` the
command SHALL ask for confirmation and SHALL change nothing when the answer is no.

#### Scenario: A dry run leaves the machine as it was
- **WHEN** `studyloop uninstall --dry-run` runs on a machine with StudyLoop installed
- **THEN** the plan is printed, the exit status is 0 and no file, link or setting has changed

#### Scenario: A declined prompt changes nothing
- **WHEN** `studyloop uninstall` runs and the confirmation is answered with no
- **THEN** no file, link or setting has changed and the exit status is not 0

### Requirement: Integrations are removed for every release harness without a source checkout
The command SHALL remove StudyLoop's session-end hooks, MCP server entries, steering mandates,
Claude status line and scheduled export sweep for every release harness, whether or not the
harness is detected and whether or not a source checkout is present. It SHALL keep every other
byte of a file it edits.

#### Scenario: A learner's own hooks and servers survive
- **WHEN** `studyloop uninstall --yes` runs after an install on a machine whose harness files
  also hold the learner's own hooks and MCP servers
- **THEN** StudyLoop's hooks and its `session-db` and `studyloop` servers are gone and the
  learner's entries are byte for byte what they were before the install

#### Scenario: No checkout is needed
- **WHEN** the command runs with no source checkout reachable
- **THEN** the hooks, MCP entries and links are still removed

### Requirement: A link is removed when it leads into a StudyLoop agents tree
The command SHALL remove a symbolic link in a harness directory when its target lies in the
`agents/` tree of a StudyLoop checkout, whichever checkout made it, when its target is an entry
this run removes or moves, or when it dangles at a path the installer manages. It SHALL NOT
remove any other link.

#### Scenario: A link from another checkout is removed
- **WHEN** a harness directory holds a link into the `agents/` tree of a second StudyLoop checkout
- **THEN** the link is removed

#### Scenario: A link through the skills hub is removed
- **WHEN** `~/.kiro/skills/studyloop-session-memory` links to the hub entry in `~/.agents/skills`
- **THEN** both the hub entry and the link to it are removed

#### Scenario: A learner's own link is kept
- **WHEN** a harness skills directory holds a link to a directory outside any StudyLoop checkout
- **THEN** the link is still there after the command

### Requirement: A file that only carries a StudyLoop name is moved, not deleted
An entry that is not a link, sits in a directory the installer writes to and has a name the
installer uses, with or without a `.bak`, `.bak.N` or `.lock` suffix, SHALL be moved into the
`kept` folder of the uninstall folder under its path below the home directory. The command SHALL
delete outright only a file it can recognise as written by StudyLoop and unedited.

#### Scenario: A hand-made skill directory is moved
- **WHEN** `~/.agents/skills/study-mentor` is a real directory and a harness links to it
- **THEN** the directory is at `<uninstall folder>/kept/.agents/skills/study-mentor` with its
  content intact, and the link to it is removed

#### Scenario: An installer backup file is moved
- **WHEN** `~/.kiro/agents/study-mentor.json.bak` exists
- **THEN** it is in the `kept` folder and no longer in `~/.kiro/agents`

### Requirement: Learner data is kept unless a purge is asked for
Without `--purge-data` the command SHALL leave the configuration directory, the state directory
and the databases in place and SHALL say so in the plan. With `--purge-data` it SHALL remove
them. It SHALL remove a whole directory only when the directory is named `studyloop`, and
otherwise only the configuration file and the database files.

#### Scenario: Default run keeps the database
- **WHEN** `studyloop uninstall --yes` runs
- **THEN** `sessions.db` and `config.yaml` are unchanged

#### Scenario: A config file in a shared directory does not take the directory with it
- **WHEN** `STUDYLOOP_CONFIG` names a file in a directory not named `studyloop` and the command
  runs with `--purge-data --no-backup-db --yes`
- **THEN** the configuration file is removed and every other file in that directory remains

### Requirement: A purge is preceded by a checked copy of the session database
With `--purge-data` or `--backup-db` the command SHALL first copy `sessions.db`, `review.db` and
`config.yaml` into the `data` folder of the uninstall folder, outside the configuration
directory, and SHALL check the database copy with `PRAGMA quick_check`. When free space is
short, the copy fails or the check fails, it SHALL stop before changing anything.
`--no-backup-db` SHALL skip the copy.

#### Scenario: The copy holds what the database held
- **WHEN** `studyloop uninstall --purge-data --yes` runs on a database holding uncommitted WAL pages
- **THEN** the copy opens, passes the check and holds every row, and the original is gone

#### Scenario: A failed copy stops the purge
- **WHEN** the copy cannot be written
- **THEN** the command exits non-zero and the database, the links and the hooks are unchanged

### Requirement: Earlier backups survive a purge
With `--purge-data` the command SHALL leave the `backups` directory of the configuration
directory in place, and SHALL remove it only when `--purge-backups` is also given.

#### Scenario: Purge keeps earlier backups
- **WHEN** `studyloop uninstall --purge-data --yes` runs and `backups/` holds a file
- **THEN** that file is still there and the rest of the configuration directory is gone

### Requirement: The tools are removed last and the result is checked
The command SHALL run `uv tool uninstall` for `studyloop` and `agent-session-tools` as its last
change. It SHALL then report anything it owns that is still present and SHALL exit non-zero when
there is any.

#### Scenario: Clean removal exits 0
- **WHEN** every step succeeds
- **THEN** the exit status is 0 and a second `studyloop uninstall --dry-run` reports nothing to remove

#### Scenario: A leftover is named
- **WHEN** a hook cannot be removed because its file is malformed
- **THEN** the command finishes the other steps, names the file and exits non-zero
