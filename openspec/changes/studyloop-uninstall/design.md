## Decisions

### 1. One command, built on the existing removers

`uninstall.py` calls the removers `installers.py` already has for hooks, MCP entries, the status
line and the sweep, for every release harness and without asking which are detected. Each of
them is a no-op when its entry is absent. Their byte-preserving edits and their tests stay the
single implementation.

### 2. A link is StudyLoop's by where it leads, not by its name

A link is removed when one of these holds:

1. Its target lies under `<root>/agents/` where `<root>` holds `agents/manifest.json` and
   `packages/studyloop`. The target itself need not exist, so a link to a definition that a later
   release deleted is still recognised.
2. `<root>` no longer exists and its directory name starts with `studyloop`.
3. Its target is something this run removes or moves (the skills hub entry, a set-aside
   directory).
4. It dangles at a path the installer manages.

Only the first hop is read. Following the whole chain would lose rule 3 once the hub entry is gone.

### 3. A name is not proof, so named files are moved

In the directories the installer writes to, an entry that is not a link and whose name is one
the installer uses (`study-mentor`, `studyloop.json`, ...), with or without a `.bak`, `.bak.N`
or `.lock` suffix, is moved to `<folder>/kept/<path below home>`. Deleted outright are only
files StudyLoop wrote and can recognise: a Kiro agent copy whose `name` is its file stem, and a
steering mandate or status-line script that is byte-identical to the shipped one. Without a
checkout the last two cannot be compared and are moved.

The name `shared` is too general to match on; `agents/shared` entries are covered by rule 2.1.

### 4. The backup comes first and gates the purge

Order: backup, integrations, links and files, data, check, tools. The backup uses SQLite's
online backup API (the WAL is included) and is then opened read-only and checked with
`PRAGMA quick_check`, reading the rows. If free space is short, the copy fails or the check
does not return `ok`, the command stops before changing anything.

The copy holds `sessions.db`, `review.db` and `config.yaml`. `sessions.vec.db` is left out: it
is rebuilt from `message_embeddings`. `.env` is left out: it can hold the hub password.

### 5. The purge deletes a directory only when it is named `studyloop`

`STUDYLOOP_CONFIG` can point the config file at any directory, a home directory included. The
purge removes the whole configuration, state or cache directory only when its name is
`studyloop`; otherwise it removes the config file and the database files and nothing else.

### 6. Earlier backups survive a purge

`<config dir>/backups/` can hold the only full copy of a database from before a migration. A
purge leaves it unless `--purge-backups` is also given.

### 7. Tools last, plain output

`uv tool uninstall` deletes the environment the command is running from. It is the last step,
and the command prints with `click.echo`, so no module is imported after the environment is gone.

## Not in this change

- Removing the hub container or its volume, and the hand-installed `com.studyloop.hub-forward`
  units. The command names them as left in place when it finds them.
- A restore command for the copy the uninstall writes. It is a plain SQLite file.
