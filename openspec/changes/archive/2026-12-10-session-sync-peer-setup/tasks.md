# Implementation Tasks

- [x] **1** `replication/config_edit.py`: in-place additions, backup, whole-file fallback
      (`test_replica_config_edit.py`).
- [x] **2** `replication/peering.py`: `add`, `accept`, key, host-key pin, `authorized_keys`
      (`test_sync_peer_setup.py`).
- [x] **3** `replication/diagnose.py`: ordered checks and connection classification
      (`test_sync_peer_check.py`).
- [x] **4** `sync.py`: `peer add|accept|check`, `--debug` on `push`/`pull`/`sync`, hints in the
      missing-grant and handshake errors.
- [x] **5** Docs: setup guide, troubleshooting, CLI reference, changelog.
- [x] **6** Archive this change and fold the delta into `openspec/specs/data-store-and-sync`.

## Follow-up found during this change (fixed in a separate commit)

- [x] **7** `session-sync serve` reports a startup refusal as plain text on stdout, and the client
      reads it as a frame. Found 2026-12-09. Fixed 2026-12-09 as its own `fix(sync)` commit, on the
      client side as recommended below; the serve side still prints to stdout.
      - **Diagnosis.** `serve_replica` lets a `ReplicaError` from `Endpoint(peer)` (no reciprocal
        grant, `db_path` mismatch, unapplied policy, missing forced command) reach `sync.main`,
        which prints it with `console.print` to stdout. Over SSH that text is the first thing on
        the wire. `Frames.read` takes its first four bytes as a length (`Peer` is 1.3 GB), so
        `ProcessConnection.call` raises "Replica frame or connection byte limit exceeded" and the
        handshake hint is never shown. Reproduce with a `ProcessConnection` whose command prints
        one line and exits.
      - **Impact.** `push`, `pull` and `sync` show a misleading error for the most common setup
        mistakes. No data is at risk: nothing is negotiated. Fresh clones, CI and transfers
        between correctly configured peers are unaffected. `peer check` reads the text correctly.
      - **Recommended fix.** In `ProcessConnection.call`, when the first reply cannot be a frame
        (no reply has been answered yet and the length exceeds `MAX_FRAME`), raise the handshake
        hint instead. Printing the refusal to stderr on the serve side is the complement, but an
        older peer would still send text, so the client-side change is the one that matters.
      - **Decision needed.** Whether this ships in this change or as its own fix; it deserves a
        GitHub issue either way.
