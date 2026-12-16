# Implementation Tasks

- [x] **1** Merge the lean local store and hub line into `feat/lean-db-v50-integration`, keeping
      main's migration 49, Kiro CLI readers, peer commands and Antigravity exporter.
- [x] **2** Migration 51: explicit guard triggers and the compaction window
      (`test_migration_51.py`, including the 50-to-51 schema equivalence).
- [x] **3** Hub transport rule, loopback deployment and runbook (`test_hub_transport.py`,
      `docker/hub/docker-compose.yml`, `docs/hub-deployment.md`).
- [x] **4** Hub scope filter for push, pull, search, status and prune (`test_hub_scope.py`,
      `test_hub.py`).
- [x] **5** Records: this change, changelog, CLI reference, session memory and tiering docs.
- [x] **6** Cross-model review of `hub/sync.py`, `local_maintenance.py` and migrations 50 and 51;
      fix or file each confirmed finding (`test_hub_merge.py`, and additions to
      `test_local_maintenance.py`, `test_migration_51.py` and `test_hub_transport.py`).
- [x] **7** Owner: deploy to each machine (backup first; every machine before the next sync).
      Done 2026-12-13: six machines at `f15589f0`, each database at schema 51.
- [x] **8** Owner: move the running hub onto `docker/hub/docker-compose.yml`.
      Done 2026-12-13: published on `127.0.0.1` only.
- [x] **9** Archive this change and fold the deltas into `openspec/specs/data-store-and-sync` and
      `openspec/specs/session-export`.
