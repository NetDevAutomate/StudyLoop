## Decisions

### 1. Two commands, each editing only the machine it runs on

`peer add` runs where transfers start; `peer accept` runs on the receiver. `add` reaches `accept`
through the learner's ordinary SSH login (their own config, agent and keys), never through the
replica key, which can only run `serve`. A machine's `authorized_keys`, config and database are
written by that machine's own installed tool. When the ordinary login fails, or the peer's
StudyLoop predates `peer accept`, `add` prints the exact command to run there.

Rejected: writing the peer's files from the initiator with `scp`/`sed`. It would need the remote
paths, quoting and config format to be reimplemented in shell, with no validation on the far side.

### 2. Host-key trust is reused or asked for, never assumed

The scanned host key is pinned only when (a) the learner's own `known_hosts` already holds that
exact key for the address, (b) it matches `--fingerprint`, or (c) the learner confirms the
fingerprint at a prompt. An existing pin is never replaced; a changed host key is a failure the
learner resolves by hand. The pin is stored under the peer name, which is what the transport's
`HostKeyAlias` looks up.

### 3. A grant's scopes are explicit and not changed by setup

A new grant needs `--scope`. An existing grant keeps its scopes; a different `--scope` is refused
and points at `session-sync permission`, because changing scopes is a protocol event (withdraw /
regrant), not a config edit.

### 4. Shared projects travel by id and scope; roots only as home-relative candidates

Negotiation requires both sides to map the same project ids to the same scopes. `add` sends
`--project ID=SCOPE` for the projects in the granted scopes. A root is sent as `~/...` only when
it sits under the initiator's home; `accept` adopts it only for a project it creates and only
when that directory exists there. An existing project on the peer is never edited. `accept`
applies the project policy to the database only when it created a project; an older unapplied
edit is reported, not applied.

### 5. One key, one `authorized_keys` entry

`accept` writes `command="<session-sync> serve --peer <node>",restrict <key>`. If the key is
already authorised with other options it refuses rather than restrict a key the learner uses for
shell access, or loosen a restricted one.

### 6. Config is edited in place

The new block is inserted into the YAML text at the right depth and the result is re-parsed; it
must equal the old content plus the additions. Otherwise the file is rewritten whole and the
command says so. The previous file is always kept as `config.yaml.bak-<timestamp>`. Nothing is
ever replaced: a conflicting value is an error.

### 7. The check sends one hello

`peer check` runs the same SSH argv a transfer uses, with `-v`, sends one `hello` (the
content-free capability announcement) and classifies the outcome from OpenSSH's exit status, its
log and whatever the peer printed. No session body is read and nothing is written on either side.

## Not in this change

- Removing a peer, or rotating its key.
- Setting up the reverse direction: run `peer add` on the other machine for that.
- Changing `serve` to report its startup refusal as a frame.
