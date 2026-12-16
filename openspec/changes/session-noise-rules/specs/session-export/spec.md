## ADDED Requirements

### Requirement: Exporters do not store a session a noise rule would remove
An exporter SHALL evaluate the noise rules on a session before storing it, and SHALL NOT store a
session that a rule selects. The export SHALL count it separately from skipped and empty
sessions.

#### Scenario: A warm-up session in a transcript directory
- **WHEN** an export reads a transcript whose only user message is `Warmup`
- **THEN** no session is stored for it and the results show one session excluded as noise
