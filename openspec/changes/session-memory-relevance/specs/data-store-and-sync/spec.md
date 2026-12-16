## ADDED Requirements

### Requirement: Replica row bases are kept only for the offer the merge reads

For each peer and scope the system SHALL keep row bases only for the newest completed offer,
which is the one the three-way merge reads. Row bases of every other offer for that peer and
scope SHALL be removed. An offer's object list SHALL be kept for as long as any query reads it.

#### Scenario: A newer exchange with the same peer completes
- **WHEN** an exchange with a peer completes and its basis is recorded
- **THEN** row bases of earlier offers for that peer and scope are removed
- **AND** the row bases of the newly completed offer remain

#### Scenario: A peer syncs after pruning
- **WHEN** two machines sync after one of them pruned its row bases
- **THEN** the exchange applies the same rows and reports the same conflicts as it would have
  without pruning

### Requirement: An unacknowledged offer reaches a terminal state

An outbound offer that was accepted and never acknowledged SHALL become terminal when a newer
offer to the same peer and scope is prepared. A terminal offer SHALL NOT be resumed, and its row
bases SHALL be removed.

#### Scenario: A push stalls and is retried
- **WHEN** a push to a peer stalls after acceptance and a later push to that peer starts
- **THEN** the stalled offer is marked terminal and its row bases are removed

#### Scenario: A late acknowledgement arrives
- **WHEN** an acknowledgement arrives for a terminal offer
- **THEN** it is refused and the newer offer is unaffected

### Requirement: Composite-key bookkeeping rows are stored once where measured to be smaller

A local bookkeeping table whose rows consist of a composite text primary key SHALL be stored
without a separate automatic primary-key index when a rebuild of a copy of a populated database
shows a smaller allocation and no slower sync. The measurement SHALL be recorded before the
migration is written. These tables are not sent between machines, so each machine migrates on
its own.

#### Scenario: The rebuild is smaller
- **WHEN** a copy rebuilt as `WITHOUT ROWID` allocates fewer bytes for a table and its index
- **THEN** a migration converts that table and recreates its triggers unchanged

#### Scenario: The rebuild is not smaller
- **WHEN** the copy shows no saving for a table
- **THEN** that table is left as it is and the measurement is recorded

### Requirement: Each distinct evidence body is stored once

The store SHALL hold one copy of each distinct evidence body, referenced by every evidence row
that carries it. Reading an evidence row SHALL return the same body as before the change.

#### Scenario: Two rows carry the same body
- **WHEN** two evidence rows have the same body hash
- **THEN** the body is stored once and both rows resolve to it

#### Scenario: One of the rows is forgotten
- **WHEN** one of those rows is removed by the retention or forget path
- **THEN** the other row still returns its body

### Requirement: A change to a table that is sent between machines ships as one coordinated release

A change to the shape or stored contents of a table in the replica snapshot set SHALL be applied
only after a backup, and a machine that has applied it SHALL refuse to sync with a peer that has
not.

#### Scenario: A peer has not been upgraded
- **WHEN** an upgraded machine syncs with a peer on the previous release
- **THEN** the exchange is refused with a message that names both releases
- **AND** no row is changed on either side

### Requirement: Space freed by a bulk reduction is returned by an explicit compaction

After a migration that removes a large amount of data, the system SHALL offer one explicit
compaction that rewrites the database and rebuilds the vector sidecar. It SHALL check free disk
space before it starts and SHALL NOT run on a schedule.

#### Scenario: Not enough free space
- **WHEN** free space is less than the compaction needs
- **THEN** it stops before writing and reports the space required

#### Scenario: Compaction completes
- **WHEN** it finishes
- **THEN** it reports the file size before and after and a search succeeds
