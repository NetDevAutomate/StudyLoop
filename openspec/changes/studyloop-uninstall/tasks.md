# Implementation Tasks

- [x] **1** `uninstall.py`: the plan. Link ownership, named files, config entries, schedulers, data
      and tools (`test_uninstall_command.py`, plan tests).
- [x] **2** `uninstall.py`: apply integrations, links, files and set-aside moves; leftovers check.
- [x] **3** `uninstall.py`: checked backup, free-space refusal, purge with the directory-name guard
      and the `backups/` rule.
- [x] **4** `cli/_uninstall.py`: the command, its options, the prompt, exit status; registered in
      `cli/__init__.py`.
- [x] **5** Docs: CLI reference, agent install guide ("Removing StudyLoop"), changelog.
- [ ] **6** `just preflight` green; dry run on the work Mac shown to the owner.
- [ ] **7** Owner: review, then merge into the single branch.
- [ ] **8** Archive this change and fold the delta into `openspec/specs/uninstall`.
