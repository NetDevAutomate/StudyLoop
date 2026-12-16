## Why

Making a machine a `memory.sync` peer takes six hand steps on two machines: a dedicated key, a
pinned host key, the `memory.sync.peers.<name>` grant, the peer's own `node_id` and reciprocal
grant, a matching `memory.projects` entry with its policy applied, and an `authorized_keys` line
with a forced command. A host listed only under `memory.sync.hosts` fails with a message that
names the three missing fields and nothing that creates them.

When a step is wrong, the transfer fails the same way whatever the cause. The peer's own refusal
does not travel back, and OpenSSH reports a rejected key, a changed host key and a missing forced
command as one closed connection, so the client can only list every possible cause.

## What Changes

- `session-sync peer add NAME --scope SCOPE` creates or reuses the replica key, pins the peer's
  host key, writes the grant, and runs the peer's side over the learner's ordinary SSH login.
- `session-sync peer accept NODE ...` is the peer's side: node name, reciprocal grant, shared
  projects (policy applied), and the forced-command `authorized_keys` entry. `peer add` runs it
  or prints it.
- `session-sync peer check NAME` tests the link in order and names the first broken step with
  its fix. `--debug` on `push`, `pull` and `sync` runs the same checks before the transfer.
- The missing-grant error and the handshake error name the command that fixes or diagnoses them.
- Config edits are inserted into `config.yaml` in place, keeping comments, with a backup beside it.

## Impact

- New: `replication/peering.py`, `replication/diagnose.py`, `replication/config_edit.py`.
- Changed: `sync.py` (the `peer` command group, `--debug`), `replication/ssh.py` (one hint).
- No protocol, schema or wire change. `serve`, the grant format and the transfer path are untouched.
- Docs: setup guide, troubleshooting, CLI reference, changelog.
