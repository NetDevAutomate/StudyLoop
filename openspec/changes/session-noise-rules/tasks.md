# Implementation Tasks

- [ ] **1** Establish, with a two-database test, that a forgotten session is retired on a peer
      and is not sent back, and that 2,000 retirements travel. Correct `docs/session-memory.md`.
- [ ] **2** `noise.py`: the rule list, `plan()` (counts per rule, read-only) and the learner-record
      guard (`test_noise_rules.py`, one invented session per rule plus one near miss per rule).
- [ ] **3** `noise.py`: `apply()` through the existing purge, backup first, `--rule`
      (`test_noise_apply.py`: nothing is deleted without `--apply`; a failed backup deletes nothing).
- [ ] **4** `session-maint noise` command and its output (`test_noise_cli.py`).
- [ ] **5** Exporters skip a session a rule would remove (`test_exporter_noise.py`).
- [ ] **6** Docs: CLI reference, session-memory guide, changelog. An ADR for decision 1.
- [ ] **7** Dry run on all five machines; the owner reviews the counts before any `--apply`.
- [ ] **8** `--apply` on one machine, sync, confirm peers; then the rest.
- [ ] **9** Archive this change and fold the delta into the living specs.
