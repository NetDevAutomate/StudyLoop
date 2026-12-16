## ADDED Requirements

### Requirement: session-sync peer add creates the local half of a memory peer
`session-sync peer add NAME` SHALL create or reuse the replica key, pin the peer's host key under
the peer name, and add the `memory.sync.peers.NAME` grant with `allowed_scopes`,
`ssh.identity_file` and `ssh.known_hosts`. It SHALL add only what is missing and SHALL NOT
replace an existing value.

#### Scenario: A host from the inventory becomes a peer
- **WHEN** `session-sync peer add laptop --scope personal` runs and `memory.sync.hosts.laptop`
  has an address but no grant exists
- **THEN** the grant is written with scope `personal` and the two SSH paths, the key file exists,
  and the known-hosts file has an entry named `laptop`

#### Scenario: Running it again changes nothing
- **WHEN** `session-sync peer add laptop` runs a second time
- **THEN** the config file is byte-identical, no key is generated and no host is scanned

### Requirement: A new peer grant requires explicit scopes
`session-sync peer add` SHALL refuse to create a grant without `--scope`, and SHALL refuse a
`--scope` that differs from an existing grant's `allowed_scopes`.

#### Scenario: No scope for a new grant
- **WHEN** `session-sync peer add laptop` runs and no grant exists
- **THEN** it exits non-zero naming `--scope`, and no grant is written

#### Scenario: A different scope for an existing grant
- **WHEN** the grant allows `personal` and `peer add laptop --scope work` runs
- **THEN** it exits non-zero naming `session-sync permission`, and the grant is unchanged

### Requirement: A peer's host key is pinned only on existing or explicit trust
`session-sync peer add` SHALL pin a scanned host key only when the learner's own `known_hosts`
holds that key for the address, when it matches `--fingerprint`, or when the learner confirms the
fingerprint. It SHALL NOT replace an existing pin.

#### Scenario: The key is already trusted by the learner's SSH
- **WHEN** the scanned key equals the learner's `known_hosts` entry for the address
- **THEN** it is pinned without a prompt and the output says where the trust came from

#### Scenario: The key is unknown and not confirmed
- **WHEN** the scanned key is in no `known_hosts` entry, no `--fingerprint` is given and the
  prompt is declined
- **THEN** nothing is pinned, no grant is written and the command exits non-zero

### Requirement: session-sync peer accept sets up the receiving machine
`session-sync peer accept NODE` SHALL set `memory.sync.node_id` when unset, add the
`memory.sync.peers.NODE` grant, create each named project that is absent, and bind the given
public key to `session-sync serve --peer NODE` in `authorized_keys` with the `restrict` option.

#### Scenario: A machine with no memory.sync
- **WHEN** `peer accept macmini --node-id laptop --key KEY --scope personal --project
  personal=personal` runs on a machine with a database and no `memory.sync`
- **THEN** its config names it `laptop`, grants `macmini` the `personal` scope, defines project
  `personal`, the policy is applied, and `authorized_keys` has one forced-command line for KEY

#### Scenario: The key is already authorised for a shell
- **WHEN** `authorized_keys` already holds KEY without the forced command
- **THEN** `peer accept` exits non-zero naming the line, and the file is unchanged

### Requirement: peer accept adopts a project root only when it exists locally
`session-sync peer accept` SHALL add a `--root ID=PATH` to a project it creates only when PATH is
an existing directory on that machine, and SHALL NOT edit a project that already exists.

#### Scenario: One root exists and one does not
- **WHEN** `--root personal=~/code/personal --root personal=~/missing` is passed and only the
  first directory exists
- **THEN** the created project lists only the first path, expanded to an absolute path

### Requirement: peer add runs the peer's side over the learner's ordinary SSH login
Unless `--no-remote` is given, `session-sync peer add` SHALL run `session-sync peer accept` on
the peer through the learner's ordinary SSH login, and on failure SHALL print the reason and the
exact command to run there, keeping the local grant.

#### Scenario: The peer's StudyLoop has no peer accept
- **WHEN** the remote command fails with `No such command`
- **THEN** `peer add` exits non-zero, says to update StudyLoop on the peer, and prints the
  `session-sync peer accept` command

### Requirement: session-sync peer check names the first broken step
`session-sync peer check NAME` SHALL test, in order, the grant, the key, the pinned host key, the
address, the local database, the connection and the negotiation, stop at the first failure, mark
later steps skipped, and exit non-zero when a step failed.

#### Scenario: The peer rejects the key
- **WHEN** OpenSSH reports `Permission denied` for the replica key
- **THEN** the `connection` step fails naming the key's fingerprint and the peer's
  `authorized_keys`, `negotiation` is skipped, and the exit status is 1

#### Scenario: Every step passes
- **WHEN** the peer answers the hello and the two grants are reciprocal
- **THEN** all seven steps print `ok` and the exit status is 0

### Requirement: peer check reads and writes no session data
The connection step of `session-sync peer check` SHALL send exactly one `hello` request over the
SSH argv a transfer uses and SHALL NOT send any other operation.

#### Scenario: A healthy peer
- **WHEN** `session-sync peer check NAME` succeeds
- **THEN** one SSH process was started with the transfer argv and one `hello` frame was written

### Requirement: --debug checks a memory peer before transferring
`session-sync push`, `pull` and `sync` with `--debug` SHALL run the peer checks first, print
them, and transfer only when every check passed. On a failed check they SHALL print OpenSSH's
log and exit non-zero without transferring.

#### Scenario: A check fails
- **WHEN** `session-sync push NAME --debug` runs and the connection step fails
- **THEN** the checks and the OpenSSH log are printed, no transfer starts, and the exit status is 1

### Requirement: Peer setup keeps the config file's existing text
A config edit made by `session-sync peer add` or `peer accept` SHALL keep every existing line of
`config.yaml` when the new keys can be inserted in place, SHALL keep the previous file as
`config.yaml.bak-<timestamp>`, and SHALL report when it had to rewrite the whole file.

#### Scenario: A hand-written file with comments
- **WHEN** a grant is added to a block-style `config.yaml` that has comments
- **THEN** every previous line is still present and a backup with the previous content exists
