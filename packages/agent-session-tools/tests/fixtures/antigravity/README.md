# Antigravity exporter fixtures

## `conversation_summaries.schema.sql`

The real `CREATE TABLE`/`CREATE INDEX`/`CREATE VIRTUAL TABLE` statements for
`conversation_summaries.db`, captured read-only from a live `agy` (Antigravity
CLI) install's `~/.gemini/antigravity-cli/conversation_summaries.db` via
`sqlite3 ... .schema`. No data, so there is nothing to sanitize.

Tests build a throwaway SQLite database from this file **at test time**
(`_build_summaries_db` in `test_exporter_antigravity.py`) and insert fixture
rows into it; the binary `.db` file itself is never committed.

## `cli_root/` and `desktop_root/`

Each contains `brain/3994a461-71a6-4c34-9d3f-f090ae1b1243/.system_generated/logs/transcript.jsonl`
— a real two-step conversation captured from a live `agy` run (a throwaway
`mktemp -d` workspace under `/tmp`, trust-accepted, one `hello` turn). It is
the "clean conversation" fixture, and it already carries the real-shape
`USER_INPUT` wrapper (`<USER_REQUEST>` + `<ADDITIONAL_METADATA>` +
`<USER_SETTINGS_CHANGE>` — all three blocks observed live, the third being a
block no prior design anticipated) and a real `MODEL`/`PLANNER_RESPONSE` step
with `model`/token-count fields.

Sanitization check (per `final-rulings.md` R4): no email addresses; the one
workspace path in the content (`/tmp/agyprobe3.GIP0ZB`) is a `/tmp` path, not
a home directory, so it needed no replacement.

Both directories hold **the same conversation id** deliberately: it is the
fixture for R2 (cross-source UUID collision) — `AntigravityExporter` namespaces
session ids by `source_name`, so the same `brain/<id>` UUID present in both the
CLI root and the Desktop root must still produce two distinct, non-colliding
sessions (`antigravity_cli_<id>` and `antigravity_desktop_<id>`).

Every other case in `test_exporter_antigravity.py`'s parametrized table
(exclusion of `SYSTEM_MESSAGE`/`GENERIC` steps, the unknown-4th-wrapper-tag
case, missing/malformed `workspace_uris`, a locked or missing summaries DB, a
zero-byte or missing transcript, a malformed line, a sub-conversation, and the
literal-`</USER_REQUEST>`-in-the-prompt case) is synthetic and constructed
directly from the documented schema inside the test module itself, written
into `tmp_path` rather than committed here — there is no real-world source for
most of them, and committing one throwaway file per synthetic edge case would
scatter the case table's logic across the filesystem instead of keeping each
case's inputs next to its expectations.
