## ADDED Requirements

### Requirement: Doctor reports the duration of each check and bounds it

`studyloop doctor` SHALL report how long each check took. In the default run a check SHALL stop
after 10 seconds and be reported as cut short; it SHALL NOT appear to hang.

#### Scenario: A check is slow
- **WHEN** a check exceeds 10 seconds in the default run
- **THEN** doctor reports the check by name as cut short and continues with the next check

#### Scenario: A normal run
- **WHEN** doctor completes
- **THEN** its output lists each check with its duration

### Requirement: The whole-file integrity check runs only on request and its result is read

A check that must read the whole session database SHALL run only in an explicit deep mode, with
progress output. Doctor SHALL read what `PRAGMA integrity_check` returns and SHALL report the
database healthy only when the single returned row is `ok`.

#### Scenario: The default run
- **WHEN** doctor runs without the deep mode
- **THEN** no whole-file integrity check is executed

#### Scenario: A damaged database in deep mode
- **WHEN** the integrity check returns any row other than `ok`, or raises
- **THEN** doctor reports the database check as failed and shows the first finding

#### Scenario: A healthy database in deep mode
- **WHEN** the integrity check returns the single row `ok`
- **THEN** doctor reports the database healthy
