## Why

StudyLoop has no way to remove itself. `studyloop install agents --uninstall` and
`studyloop install sweep --uninstall` each undo one install step, and three gaps remain:

- The first needs the source checkout and removes a link only when it points at that checkout.
  Links made from another checkout stay, as do links from an older layout.
- It covers only the harnesses it detects on the day it runs.
- Nothing removes the two uv tools, the configuration or the databases, and nothing offers to
  keep a copy of the session database first.

On the owner's work Mac this leaves two `agents/shared` links from an older layout, a
`study-mentor` skill directory with links to it from two harnesses, and sixteen `.bak` and
`.lock` files beside the Kiro agent files.

## What Changes

- New command `studyloop uninstall`. It prints a plan, asks, then removes StudyLoop's
  integrations from every release harness, with or without a source checkout.
- Links are removed by ownership: a link that leads into a StudyLoop `agents/` tree, however it
  was made. Files and directories that carry a StudyLoop name but are not links are moved to a
  dated folder and not deleted.
- Learner data stays unless `--purge-data` is given. A purge first writes a checked copy of the
  session database outside the configuration directory and stops if that copy fails.
  `--backup-db` takes the copy without a purge.
- The two uv tools are removed last, and the command exits non-zero when anything it owns is left.

## Impact

- New: `packages/studyloop/src/studyloop/uninstall.py`, `cli/_uninstall.py`, capability spec
  `uninstall`.
- Unchanged: `studyloop install agents --uninstall` and `studyloop install sweep --uninstall`.
- Docs: CLI reference, agent install guide, changelog.
- Not touched by the command: the Obsidian vault, the hub's PostgreSQL data, the source checkout.
