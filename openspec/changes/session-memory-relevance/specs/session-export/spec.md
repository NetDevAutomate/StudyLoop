## ADDED Requirements

### Requirement: An exporter stores one event once

An exporter SHALL store a transcript event as one message. Two messages in one session with the
same role, text and timestamp SHALL NOT both be created by an export. Stored-twice rows that
already exist SHALL be left in place.

#### Scenario: A history entry is read twice
- **WHEN** an exporter meets the same transcript event under two message ids
- **THEN** it stores one message for it

#### Scenario: A person repeats themselves
- **WHEN** a person sends the same text twice at different times
- **THEN** both messages are stored

#### Scenario: A re-export of an old session
- **WHEN** a full re-export runs over a session that already has stored-twice rows
- **THEN** no row is deleted and no further copy is added
