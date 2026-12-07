"""Antigravity CLI / Desktop exporter: ``brain/*/.../transcript.jsonl`` into the sessions DB.

See ``exporters/antigravity.py``'s module docstring for the full design
rationale (the ``transcript.jsonl`` vs ``transcript_full.jsonl`` one-time
check, the greedy-regex justification for ``<USER_REQUEST>`` extraction, the
metadata degrade chain, and the fingerprint design). This module tests all of
it against both registered sources -- ``antigravity`` (source
``antigravity_cli``) and ``antigravity_desktop`` (source
``antigravity_desktop``) -- sharing one ``AntigravityExporter`` class.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

import agent_session_tools.exporters.antigravity as antigravity_module
from agent_session_tools.exporters import EXPORTERS
from agent_session_tools.exporters.antigravity import (
    AntigravityExporter,
    _extract_user_request,
    _project_path_from_uri,
    _project_path_from_workspace_uris_json,
)
from agent_session_tools.exporters.base import ExportStats

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "antigravity"
SCHEMA_SQL = FIXTURES_DIR / "conversation_summaries.schema.sql"
CLI_ROOT_FIXTURE = FIXTURES_DIR / "cli_root"
DESKTOP_ROOT_FIXTURE = FIXTURES_DIR / "desktop_root"

#: The real conversation id captured live (see fixtures/antigravity/README.md).
REAL_CONVERSATION_ID = "3994a461-71a6-4c34-9d3f-f090ae1b1243"

_SOURCE_NAME_BY_ROOT_KIND = {"cli": "antigravity_cli", "desktop": "antigravity_desktop"}


# ---------------------------------------------------------------------------
# Fixture-building helpers
# ---------------------------------------------------------------------------


def _row(conversation_id: str, **overrides: object) -> dict:
    """One ``conversation_summaries`` row. Every NOT-NULL-without-default
    column (``conversation_id``, ``workspace_uris``, ``last_modified_time``,
    ``last_user_input_time``) gets a default here; every other column falls
    through to the schema's own ``DEFAULT`` clause.
    """
    row: dict[str, object] = {
        "conversation_id": conversation_id,
        "title": "",
        "workspace_uris": "[]",
        "last_modified_time": "2026-11-01T09:00:00+00:00",
        "last_user_input_time": "2026-11-01T09:00:00+00:00",
        "parent_conversation_id": "",
        "app_data_dir": "antigravity-cli",
    }
    row.update(overrides)
    return row


def _schema_statements_in_dependency_order() -> list[str]:
    """The real schema's statements, tables/views before the indexes on them.

    The captured ``.schema`` dump orders two ``CREATE INDEX`` statements
    *before* the ``CREATE TABLE`` they index (``sqlite_master``'s own order,
    not a dependency order), which fails ``executescript`` outright. Every
    statement's text is used verbatim; only the execution order is adjusted.
    """
    statements = [
        statement.strip()
        for statement in SCHEMA_SQL.read_text(encoding="utf-8").split(";")
        if statement.strip()
    ]
    # fts5's shadow tables (conversations_fts_config/_content/_data/_docsize/
    # _idx) are auto-created the moment ``conversations_fts`` itself is
    # created; the dump's own explicit CREATE TABLE for each then collides.
    statements = [s for s in statements if "conversations_fts_" not in s]
    indexes = [s for s in statements if s.upper().startswith("CREATE INDEX")]
    others = [s for s in statements if not s.upper().startswith("CREATE INDEX")]
    return [*others, *indexes]


def _build_summaries_db(path: Path, rows: list[dict]) -> Path:
    """Build a throwaway ``conversation_summaries.db`` from the real schema.

    Per ``final-rulings.md`` R4: the schema is a committed fixture (``.sql``);
    the binary database is always built at test time, never committed.
    """
    conn = sqlite3.connect(path)
    try:
        for statement in _schema_statements_in_dependency_order():
            conn.execute(statement)
        for row in rows:
            columns = list(row.keys())
            placeholders = ",".join("?" for _ in columns)
            conn.execute(
                f"INSERT INTO conversation_summaries ({','.join(columns)}) "
                f"VALUES ({placeholders})",
                [row[c] for c in columns],
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _write_transcript(root: Path, conversation_id: str, steps: list[dict]) -> Path:
    path = (
        root
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8"
    )
    return path


def _user_step(
    step_index: int, text: str, *, extra: str = "", created_at: str | None = None
) -> dict:
    content = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>{extra}"
    return {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": created_at or f"2026-11-01T09:00:{step_index:02d}Z",
        "content": content,
    }


def _assistant_step(
    step_index: int,
    text: str,
    *,
    model: str = "gemini-4-neon-high",
    input_tokens: int = 10,
    output_tokens: int = 5,
    cache_read_tokens: int = 0,
    created_at: str | None = None,
) -> dict:
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": created_at or f"2026-11-01T09:00:{step_index:02d}Z",
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "content": text,
    }


def _system_step(step_index: int) -> dict:
    return {
        "step_index": step_index,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": f"2026-11-01T09:00:{step_index:02d}Z",
        "content": "internal system note",
    }


def _generic_step(step_index: int, source: str = "MODEL") -> dict:
    return {
        "step_index": step_index,
        "source": source,
        "type": "GENERIC",
        "status": "DONE",
        "created_at": f"2026-11-01T09:00:{step_index:02d}Z",
        "content": "generic housekeeping step",
    }


def _message_rows(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, role, content, model, metadata FROM messages "
        "WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()


def _session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT project_path, created_at, updated_at, metadata, import_fingerprint "
        "FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()


def _require_session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    """``_session_row``, asserting the row exists -- keeps every call site a
    plain subscript instead of an ``Optional`` one."""
    row = _session_row(conn, session_id)
    assert row is not None, f"no session row for {session_id}"
    return row


def _session_metadata(conn: sqlite3.Connection, session_id: str) -> dict:
    return json.loads(_require_session_row(conn, session_id)["metadata"])


# ---------------------------------------------------------------------------
# Main parametrized case table -- judge section F, run for BOTH sources.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    id: str
    setup: Callable[[Path], dict[str, object]]
    check: Callable[[sqlite3.Connection, ExportStats, str, dict[str, object]], None]


def _setup_clean(root: Path) -> dict[str, object]:
    conversation_id = REAL_CONVERSATION_ID
    (root / "brain").mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        CLI_ROOT_FIXTURE / "brain" / conversation_id,
        root / "brain" / conversation_id,
    )
    _build_summaries_db(
        root / "conversation_summaries.db",
        [
            _row(
                conversation_id,
                title="Casual Greeting",
                workspace_uris='["file:///tmp/agyprobe3.GIP0ZB"]',
                last_modified_time="2026-12-07T18:59:14.096544+00:00",
            )
        ],
    )
    return {"conversation_id": conversation_id}


def _check_clean(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert (stats.added, stats.errors, stats.empty) == (1, 0, 0)
    rows = _message_rows(conn, session_id)
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "hello"),
        ("assistant", "MENTOR-OK Hello! How can I help you today?"),
    ]
    assistant_metadata = json.loads(rows[1]["metadata"])
    assert assistant_metadata["model"] == "gemini-4-neon-high"
    assert assistant_metadata["input_tokens"] == 23420
    assert assistant_metadata["output_tokens"] == 68
    assert assistant_metadata["cache_read_tokens"] == 0
    session = _require_session_row(conn, session_id)
    assert session["project_path"] == "/tmp/agyprobe3.GIP0ZB"


def _setup_system_and_generic(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000001"
    _write_transcript(
        root,
        conversation_id,
        [
            _user_step(0, "please help"),
            _system_step(1),
            _generic_step(2),
            _assistant_step(3, "sure, here is help"),
        ],
    )
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_system_and_generic(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert stats.added == 1
    roles = [r["role"] for r in _message_rows(conn, session_id)]
    assert roles == ["user", "assistant"]
    metadata = _session_metadata(conn, session_id)
    assert metadata["system_message_count"] == 1
    assert metadata["generic_count"] == 1
    assert metadata["unknown_type_count"] == 0


def _setup_unknown_wrapper(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000002"
    extra = (
        "\n<ADDITIONAL_METADATA>\nThe current local time is: "
        "2026-11-01T09:00:00Z.\n</ADDITIONAL_METADATA>"
        "\n<USER_SETTINGS_CHANGE>\nThe user changed a setting.\n</USER_SETTINGS_CHANGE>"
        "\n<FUTURE_WRAPPER>\nsomething no current design anticipated\n</FUTURE_WRAPPER>"
    )
    _write_transcript(
        root,
        conversation_id,
        [
            _user_step(0, "what is the plan", extra=extra),
            _assistant_step(1, "the plan is..."),
        ],
    )
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_unknown_wrapper(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    content = next(
        r["content"] for r in _message_rows(conn, session_id) if r["role"] == "user"
    )
    assert content == "what is the plan"
    assert "FUTURE_WRAPPER" not in content
    assert "ADDITIONAL_METADATA" not in content
    assert "USER_SETTINGS_CHANGE" not in content


def _setup_no_wrapper(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000003"
    step = _user_step(0, "placeholder")
    # Overwrite with content that carries no <USER_REQUEST> wrapper at all --
    # not observed in real data, but the decision ("keep it verbatim") must
    # be tested per final-rulings.md R4's data-driven requirement.
    step["content"] = "no wrapper here, just the raw text"
    _write_transcript(root, conversation_id, [step, _assistant_step(1, "ok")])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_no_wrapper(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    content = next(
        r["content"] for r in _message_rows(conn, session_id) if r["role"] == "user"
    )
    assert content == "no wrapper here, just the raw text"


_LITERAL_TAG_RAW_TEXT = (
    "Please explain what </USER_REQUEST> means, and also what "
    "<ADDITIONAL_METADATA> usually contains, in agy's own transcript format."
)


def _setup_literal_tag_in_prompt(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000004"
    step = _user_step(
        0,
        _LITERAL_TAG_RAW_TEXT,
        extra=(
            "\n<ADDITIONAL_METADATA>\nThe current local time is: "
            "2026-11-01T09:00:00Z.\n</ADDITIONAL_METADATA>"
        ),
    )
    _write_transcript(root, conversation_id, [step, _assistant_step(1, "explained")])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_literal_tag_in_prompt(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    content = next(
        r["content"] for r in _message_rows(conn, session_id) if r["role"] == "user"
    )
    # Must be the FULL learner text, including the embedded literal
    # "</USER_REQUEST>" -- a non-greedy match would have truncated it there.
    assert content == _LITERAL_TAG_RAW_TEXT


def _setup_empty_file(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000005"
    _write_transcript(root, conversation_id, [])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_empty_file(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert (stats.empty, stats.added, stats.errors) == (1, 0, 0)
    assert (
        conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        is None
    )


def _setup_missing_row_falls_back_to_cache(root: Path) -> dict[str, object]:
    conversation_id = "c1000000-0000-0000-0000-000000000006"
    _write_transcript(
        root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
    )
    # The database exists but has no row for THIS conversation.
    _build_summaries_db(
        root / "conversation_summaries.db",
        [_row("c1000000-0000-0000-0000-00000000ffff")],
    )
    cache_path = root / "cache" / "conversation_metadata.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "conversations": {
                    conversation_id: {
                        "summary": {
                            "Title": "From The Cache",
                            "WorkspaceURIs": ["file:///tmp/from-cache-project"],
                        },
                        "last_modified_time": "2026-11-02T00:00:00Z",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return {"conversation_id": conversation_id}


def _check_missing_row_falls_back_to_cache(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert stats.added == 1
    session = _require_session_row(conn, session_id)
    assert session["project_path"] == "/tmp/from-cache-project"
    assert json.loads(session["metadata"])["title"] == "From The Cache"


def _setup_sub_conversation(root: Path) -> dict[str, object]:
    parent_id = "c1000000-0000-0000-0000-0000000000f0"
    child_id = "c1000000-0000-0000-0000-0000000000f1"
    _write_transcript(
        root,
        child_id,
        [_user_step(0, "child question"), _assistant_step(1, "child answer")],
    )
    _build_summaries_db(
        root / "conversation_summaries.db",
        [_row(child_id, parent_conversation_id=parent_id)],
    )
    return {"conversation_id": child_id, "parent_id": parent_id}


def _check_sub_conversation(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert stats.added == 1
    metadata = _session_metadata(conn, session_id)
    assert metadata["parent_conversation_id"] == setup["parent_id"]


def _setup_duplicate_step_index(root: Path) -> dict[str, object]:
    """Two role-mapped steps sharing the same (missing) ``step_index``.

    Real possibility per the module docstring's own id-derivation note: the
    product could re-number after a retry or crash recovery, or simply omit
    the field. Neither the user's own words nor the assistant's reply may be
    silently dropped because they happen to collide on this untrusted field.
    """
    conversation_id = "c1000000-0000-0000-0000-000000000007"
    user_step = _user_step(0, "q1")
    user_step["step_index"] = None
    assistant_step = _assistant_step(1, "a1")
    assistant_step["step_index"] = None
    _write_transcript(root, conversation_id, [user_step, assistant_step])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_duplicate_step_index(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert stats.errors == 0
    rows = _message_rows(conn, session_id)
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "q1"),
        ("assistant", "a1"),
    ]


def _setup_duplicate_integer_step_index(root: Path) -> dict[str, object]:
    """The same collision with a real (non-``None``) duplicate integer."""
    conversation_id = "c1000000-0000-0000-0000-000000000008"
    user_step = _user_step(0, "q1")
    user_step["step_index"] = 0
    assistant_step = _assistant_step(1, "a1")
    assistant_step["step_index"] = 0
    _write_transcript(root, conversation_id, [user_step, assistant_step])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_duplicate_integer_step_index(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert stats.errors == 0
    rows = _message_rows(conn, session_id)
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "q1"),
        ("assistant", "a1"),
    ]


def _setup_leaked_nested_tag_in_sibling_block(root: Path) -> dict[str, object]:
    """A sibling block (``<ADDITIONAL_METADATA>``) whose own body happens to
    contain the literal ``<USER_REQUEST>...</USER_REQUEST>`` string -- the
    greedy regex must not extend past the REAL closing tag into this block.
    """
    conversation_id = "c1000000-0000-0000-0000-000000000009"
    extra = (
        "<ADDITIONAL_METADATA>Earlier you said: <USER_REQUEST>super secret "
        "internal note</USER_REQUEST> -- echoing it back for "
        "context.</ADDITIONAL_METADATA>"
    )
    step = _user_step(0, "please summarize", extra=extra)
    _write_transcript(root, conversation_id, [step, _assistant_step(1, "ok")])
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_leaked_nested_tag_in_sibling_block(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    content = next(
        r["content"] for r in _message_rows(conn, session_id) if r["role"] == "user"
    )
    assert content == "please summarize"
    assert "ADDITIONAL_METADATA" not in content
    assert "super secret internal note" not in content


def _setup_out_of_order_timestamps(root: Path) -> dict[str, object]:
    """File order does not match timestamp order: the first line in the file
    has the LATER timestamp. ``created_at`` must never end up after
    ``updated_at`` in the stored session row. No summaries DB/cache is
    provided, so ``updated_at`` falls through to the transcript's own
    timestamps -- the exact degrade path that otherwise masks this bug.
    """
    conversation_id = "c1000000-0000-0000-0000-00000000000a"
    later_first = _user_step(
        5, "later by file position", created_at="2026-01-01T09:00:00Z"
    )
    earlier_second = _assistant_step(
        0, "earlier by file position", created_at="2026-01-01T08:00:00Z"
    )
    _write_transcript(root, conversation_id, [later_first, earlier_second])
    return {"conversation_id": conversation_id}


def _check_out_of_order_timestamps(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    session = _require_session_row(conn, session_id)
    assert session["created_at"] <= session["updated_at"]


def _setup_malformed_workspace_uri_does_not_block_import(
    root: Path,
) -> dict[str, object]:
    """A ``workspace_uris`` value that makes ``urlparse`` itself raise (an
    unbalanced IPv6-literal-looking scheme) must degrade ``project_path`` to
    ``None``, never fail the whole conversation's import."""
    conversation_id = "c1000000-0000-0000-0000-00000000000b"
    _write_transcript(
        root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
    )
    _build_summaries_db(
        root / "conversation_summaries.db",
        [_row(conversation_id, workspace_uris='["https://["]')],
    )
    return {"conversation_id": conversation_id}


def _check_malformed_workspace_uri_does_not_block_import(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert (stats.errors, stats.added) == (0, 1)
    session = _require_session_row(conn, session_id)
    assert session["project_path"] is None
    roles = [r["role"] for r in _message_rows(conn, session_id)]
    assert roles == ["user", "assistant"]


def _setup_invalid_utf8_cache_does_not_block_import(root: Path) -> dict[str, object]:
    """A secondary cache file that is not valid UTF-8 must degrade to
    ``(None, None, None)``, never raise past the exporter."""
    conversation_id = "c1000000-0000-0000-0000-00000000000c"
    _write_transcript(
        root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
    )
    # No summaries DB at all, so metadata resolution falls through to the cache.
    cache_path = root / "cache" / "conversation_metadata.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(b"\xff\xfe not valid utf-8")
    return {"conversation_id": conversation_id}


def _check_invalid_utf8_cache_does_not_block_import(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert (stats.errors, stats.added) == (0, 1)
    session = _require_session_row(conn, session_id)
    assert session["project_path"] is None


def _setup_nel_character_in_content_is_valid_jsonl(root: Path) -> dict[str, object]:
    """A literal U+0085 (NEL) inside a JSON string value is valid JSON and a
    valid JSONL record; it must not be treated as a line boundary."""
    conversation_id = "c1000000-0000-0000-0000-00000000000d"
    transcript = (
        root
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    user_line = json.dumps(_user_step(0, "q"))
    # Build the assistant line by hand so the literal NEL character (not a
    # ``\u0085`` escape sequence) lands inside the JSON string value, exactly
    # as a non-``ensure_ascii`` JSON encoder would write it.
    assistant_line = (
        '{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", '
        '"status": "DONE", "created_at": "2026-11-01T09:00:01Z", '
        '"model": "gemini-4-neon-high", "input_tokens": 1, "output_tokens": 1, '
        '"cache_read_tokens": 0, "content": "first\u0085second"}'
    )
    transcript.write_text(user_line + "\n" + assistant_line + "\n", encoding="utf-8")
    _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
    return {"conversation_id": conversation_id}


def _check_nel_character_in_content_is_valid_jsonl(
    conn: sqlite3.Connection, stats: ExportStats, session_id: str, setup: dict
) -> None:
    assert (stats.errors, stats.added) == (0, 1)
    content = next(
        r["content"]
        for r in _message_rows(conn, session_id)
        if r["role"] == "assistant"
    )
    assert content == "first\u0085second"


CASES: list[Case] = [
    Case("clean-conversation", _setup_clean, _check_clean),
    Case(
        "system-and-generic-excluded",
        _setup_system_and_generic,
        _check_system_and_generic,
    ),
    Case("unknown-wrapper-tag-dropped", _setup_unknown_wrapper, _check_unknown_wrapper),
    Case("no-wrapper-kept-verbatim", _setup_no_wrapper, _check_no_wrapper),
    Case(
        "literal-tag-in-prompt-not-truncated",
        _setup_literal_tag_in_prompt,
        _check_literal_tag_in_prompt,
    ),
    Case("empty-transcript-file", _setup_empty_file, _check_empty_file),
    Case(
        "missing-summaries-row-falls-back-to-cache",
        _setup_missing_row_falls_back_to_cache,
        _check_missing_row_falls_back_to_cache,
    ),
    Case(
        "sub-conversation-records-parent-id",
        _setup_sub_conversation,
        _check_sub_conversation,
    ),
    Case(
        "duplicate-step-index-none-keeps-both-messages",
        _setup_duplicate_step_index,
        _check_duplicate_step_index,
    ),
    Case(
        "duplicate-step-index-integer-keeps-both-messages",
        _setup_duplicate_integer_step_index,
        _check_duplicate_integer_step_index,
    ),
    Case(
        "leaked-nested-tag-in-sibling-block-not-leaked",
        _setup_leaked_nested_tag_in_sibling_block,
        _check_leaked_nested_tag_in_sibling_block,
    ),
    Case(
        "out-of-order-timestamps-never-invert",
        _setup_out_of_order_timestamps,
        _check_out_of_order_timestamps,
    ),
    Case(
        "malformed-workspace-uri-does-not-block-import",
        _setup_malformed_workspace_uri_does_not_block_import,
        _check_malformed_workspace_uri_does_not_block_import,
    ),
    Case(
        "invalid-utf8-cache-does-not-block-import",
        _setup_invalid_utf8_cache_does_not_block_import,
        _check_invalid_utf8_cache_does_not_block_import,
    ),
    Case(
        "nel-character-in-content-is-valid-jsonl",
        _setup_nel_character_in_content_is_valid_jsonl,
        _check_nel_character_in_content_is_valid_jsonl,
    ),
]

_CASE_PARAMS = [(case, root_kind) for case in CASES for root_kind in ("cli", "desktop")]
_CASE_IDS = [f"{case.id}[{root_kind}]" for case, root_kind in _CASE_PARAMS]


@pytest.mark.parametrize(("case", "root_kind"), _CASE_PARAMS, ids=_CASE_IDS)
def test_case_matrix(case: Case, root_kind: str, tmp_path: Path, migrated_db) -> None:
    """Every judge-section-F row, run against both registered sources."""
    conn, _ = migrated_db
    root = tmp_path / root_kind
    source_name = _SOURCE_NAME_BY_ROOT_KIND[root_kind]
    setup = case.setup(root)
    stats = AntigravityExporter(source_name, root).export_all(conn)
    session_id = f"{source_name}_{setup['conversation_id']}"
    case.check(conn, stats, session_id, setup)


# ---------------------------------------------------------------------------
# R3: the workspace_uris degrade chain (project_path resolution)
# ---------------------------------------------------------------------------
#
# This is a single, source-agnostic table: the degrade chain lives entirely
# in _project_path_from_workspace_uris_json, which neither exporter
# registration touches, so doubling it over both root kinds would only
# duplicate assertions about the same pure function without exercising
# anything new.


@pytest.mark.parametrize(
    ("workspace_uris_value", "expected_project_path"),
    [
        ("", None),  # the known `agy -i` quirk (final-rulings.md R3)
        ("[]", None),
        ("{not valid json", None),
        ('["http://example.com/project"]', None),  # non-file:// scheme
        ('["file:///tmp/my%20project"]', "/tmp/my project"),  # percent-decoded
    ],
    ids=[
        "empty-string",
        "empty-array",
        "invalid-json",
        "non-file-uri",
        "percent-encoded",
    ],
)
def test_workspace_uris_degrade_chain_end_to_end(
    workspace_uris_value: str,
    expected_project_path: str | None,
    tmp_path: Path,
    migrated_db,
) -> None:
    conn, _ = migrated_db
    root = tmp_path / "cli"
    conversation_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    _write_transcript(
        root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
    )
    _build_summaries_db(
        root / "conversation_summaries.db",
        [_row(conversation_id, workspace_uris=workspace_uris_value)],
    )
    AntigravityExporter("antigravity_cli", root).export_all(conn)
    session = _require_session_row(conn, f"antigravity_cli_{conversation_id}")
    assert session["project_path"] == expected_project_path


class TestProjectPathHelpersDirectly:
    """Fast, isolated coverage of the two pure helpers R3's table exercises
    end-to-end above."""

    def test_non_string_uri_is_none(self) -> None:
        assert _project_path_from_uri(None) is None
        assert _project_path_from_uri(123) is None

    def test_malformed_json_array_shapes_are_none(self) -> None:
        assert _project_path_from_workspace_uris_json("null") is None
        assert _project_path_from_workspace_uris_json('"just a string"') is None
        assert _project_path_from_workspace_uris_json("[1, 2]") is None


# ---------------------------------------------------------------------------
# R2: cross-source UUID collision
# ---------------------------------------------------------------------------


class TestCrossSourceUuidCollision:
    """The same conversation UUID in both stores must never collide."""

    def test_same_conversation_id_in_both_roots_does_not_collide(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        conversation_id = REAL_CONVERSATION_ID
        cli_root = tmp_path / "cli"
        desktop_root = tmp_path / "desktop"
        shutil.copytree(CLI_ROOT_FIXTURE / "brain", cli_root / "brain")
        shutil.copytree(DESKTOP_ROOT_FIXTURE / "brain", desktop_root / "brain")
        for root in (cli_root, desktop_root):
            _build_summaries_db(
                root / "conversation_summaries.db",
                [
                    _row(
                        conversation_id,
                        title="Casual Greeting",
                        workspace_uris='["file:///tmp/agyprobe3.GIP0ZB"]',
                    )
                ],
            )

        cli_stats = AntigravityExporter("antigravity_cli", cli_root).export_all(conn)
        desktop_stats = AntigravityExporter(
            "antigravity_desktop", desktop_root
        ).export_all(conn)

        assert (cli_stats.added, desktop_stats.added) == (1, 1)
        session_ids = {
            row["id"]
            for row in conn.execute(
                "SELECT id FROM sessions WHERE id LIKE ?", (f"%{conversation_id}",)
            ).fetchall()
        }
        assert session_ids == {
            f"antigravity_cli_{conversation_id}",
            f"antigravity_desktop_{conversation_id}",
        }
        cli_message_ids = {
            r["id"] for r in _message_rows(conn, f"antigravity_cli_{conversation_id}")
        }
        desktop_message_ids = {
            r["id"]
            for r in _message_rows(conn, f"antigravity_desktop_{conversation_id}")
        }
        assert cli_message_ids, "fixture must actually produce messages"
        assert cli_message_ids.isdisjoint(desktop_message_ids)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_registered_twice_with_distinct_source_names(self) -> None:
        assert isinstance(EXPORTERS["antigravity"], AntigravityExporter)
        assert isinstance(EXPORTERS["antigravity_desktop"], AntigravityExporter)
        assert EXPORTERS["antigravity"].source_name == "antigravity_cli"
        assert EXPORTERS["antigravity_desktop"].source_name == "antigravity_desktop"
        assert EXPORTERS["antigravity"] is not EXPORTERS["antigravity_desktop"]

    def test_is_available_requires_the_brain_directory(self, tmp_path: Path) -> None:
        missing = AntigravityExporter("antigravity_cli", tmp_path / "missing")
        assert not missing.is_available()
        present = tmp_path / "present"
        (present / "brain").mkdir(parents=True)
        assert AntigravityExporter("antigravity_cli", present).is_available()


# ---------------------------------------------------------------------------
# Content-extraction unit tests (fast, isolated)
# ---------------------------------------------------------------------------


class TestExtractUserRequest:
    def test_extracts_only_the_wrapped_span(self) -> None:
        content = (
            "<USER_REQUEST>\nhello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
            "The current local time is: 2026-12-07T18:59:10Z.\n"
            "</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>\nsetting change\n"
            "</USER_SETTINGS_CHANGE>"
        )
        assert _extract_user_request(content) == "hello"

    def test_no_wrapper_is_kept_verbatim_stripped(self) -> None:
        assert (
            _extract_user_request("  plain unwrapped text  ") == "plain unwrapped text"
        )

    def test_literal_closing_tag_inside_the_prompt_is_not_truncated(self) -> None:
        content = (
            f"<USER_REQUEST>\n{_LITERAL_TAG_RAW_TEXT}\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nreal metadata\n</ADDITIONAL_METADATA>"
        )
        assert _extract_user_request(content) == _LITERAL_TAG_RAW_TEXT

    def test_non_string_content_yields_empty_string(self) -> None:
        assert _extract_user_request(None) == ""
        assert _extract_user_request(42) == ""


# ---------------------------------------------------------------------------
# transcript.jsonl vs transcript_full.jsonl (Q2's one-time check)
# ---------------------------------------------------------------------------


class TestTranscriptFullIsNeverRead:
    """Documents and locks in the Q2 finding (see the exporter module
    docstring): transcript_full.jsonl is never read, only transcript.jsonl."""

    def test_transcript_full_jsonl_sibling_is_ignored(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        transcript = _write_transcript(
            root,
            conversation_id,
            [_user_step(0, "from transcript.jsonl"), _assistant_step(1, "ok")],
        )
        full_sibling = transcript.with_name("transcript_full.jsonl")
        full_sibling.write_text(
            json.dumps(_user_step(0, "from transcript_full.jsonl -- must not be read"))
            + "\n",
            encoding="utf-8",
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
        AntigravityExporter("antigravity_cli", root).export_all(conn)
        content = next(
            r["content"]
            for r in _message_rows(conn, f"antigravity_cli_{conversation_id}")
            if r["role"] == "user"
        )
        assert content == "from transcript.jsonl"


# ---------------------------------------------------------------------------
# Discovery edge cases
# ---------------------------------------------------------------------------


class TestBrainDirWithoutTranscript:
    def test_conversation_dir_missing_transcript_is_silently_skipped(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        transcriptless_id = "55555555-5555-5555-5555-555555555555"
        (root / "brain" / transcriptless_id).mkdir(parents=True)
        # A sibling that DOES have a transcript must still be processed --
        # one missing conversation must not stop discovery of the others.
        conversation_id = "66666666-6666-6666-6666-666666666666"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
        stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        assert (stats.errors, stats.added) == (0, 1)
        # Discovery globs for the full transcript.jsonl path (judge section D):
        # a brain/<id> dir with no transcript file is never matched at all, so
        # it produces no error and no session row -- it was never counted, not
        # silently dropped after being counted.
        assert (
            conn.execute(
                "SELECT 1 FROM sessions WHERE id=?",
                (f"antigravity_cli_{transcriptless_id}",),
            ).fetchone()
            is None
        )

    def test_transcript_vanishing_between_glob_and_stat_counts_as_empty(
        self, tmp_path: Path, migrated_db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``export_all``'s glob can match a transcript that is gone by the
        time ``_export_conversation`` stats it (a real race, however narrow).
        The guard's ``not transcript.is_file()`` half exists for exactly this
        and must count it as ``stats.empty`` with no error -- the same
        outcome a zero-byte transcript gets."""
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "88888888-8888-8888-8888-888888888888"
        transcript = _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])

        real_is_file = Path.is_file

        def fake_is_file(self: Path) -> bool:
            if self == transcript:
                return False
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", fake_is_file)
        stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        assert (stats.empty, stats.added, stats.errors) == (1, 0, 0)
        assert (
            conn.execute(
                "SELECT 1 FROM sessions WHERE id=?",
                (f"antigravity_cli_{conversation_id}",),
            ).fetchone()
            is None
        )


class TestMissingSummariesDb:
    def test_missing_summaries_db_and_cache_falls_back_to_none(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        # No conversation_summaries.db at all, and no cache file either.
        stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        assert (stats.errors, stats.added) == (0, 1)
        session = _require_session_row(conn, f"antigravity_cli_{conversation_id}")
        assert session["project_path"] is None


class TestLockedSummariesDb:
    def test_locked_db_falls_back_without_raising(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "11111111-1111-1111-1111-111111111111"
        _write_transcript(
            root,
            conversation_id,
            [_user_step(0, "locked db question"), _assistant_step(1, "a")],
        )
        db_path = root / "conversation_summaries.db"
        _build_summaries_db(
            db_path,
            [
                _row(
                    conversation_id,
                    title="Should never be read",
                    workspace_uris='["file:///tmp/should-not-be-seen"]',
                )
            ],
        )
        locker = sqlite3.connect(db_path)
        locker.execute("BEGIN EXCLUSIVE")
        try:
            stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        finally:
            locker.rollback()
            locker.close()
        assert stats.errors == 0
        assert stats.added == 1
        session = _require_session_row(conn, f"antigravity_cli_{conversation_id}")
        # mode=ro, timeout=0: the busy lock is never waited on, so the row
        # that only the locked connection could see is never surfaced.
        assert session["project_path"] is None


class TestMalformedLine:
    def test_malformed_line_is_an_error_and_commits_nothing(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "77777777-7777-7777-7777-777777777777"
        transcript = _write_transcript(root, conversation_id, [_user_step(0, "q")])
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write('{"step_index": 1, "source": "MODEL", "content": "half-wri')
        stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        assert (stats.errors, stats.added) == (1, 0)
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


class TestChangedMidRead:
    def test_file_changed_during_read_raises_and_commits_nothing(
        self, tmp_path: Path, migrated_db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )

        real_fingerprint = antigravity_module.file_fingerprint
        calls = {"n": 0}

        def flaky_fingerprint(path: Path) -> str:
            calls["n"] += 1
            # First call: the pre-read "before" snapshot. Second call: the
            # post-read re-verify. Simulate a concurrent writer between them.
            if calls["n"] == 2:
                return "changed:does-not-match"
            return real_fingerprint(path)

        monkeypatch.setattr(antigravity_module, "file_fingerprint", flaky_fingerprint)
        stats = AntigravityExporter("antigravity_cli", root).export_all(conn)
        assert (stats.errors, stats.added) == (1, 0)
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Incremental behaviour: idempotency, appends, metadata-only changes
# ---------------------------------------------------------------------------


class TestIdempotentRerun:
    def test_unchanged_conversation_is_skipped_on_rerun(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "44444444-4444-4444-4444-444444444444"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
        exporter = AntigravityExporter("antigravity_cli", root)
        exporter.export_all(conn)
        stats = exporter.export_all(conn)
        assert (stats.skipped, stats.added, stats.updated) == (1, 0, 0)

    def test_full_reexport_reimports_without_duplicating(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "44444444-4444-4444-4444-444444444445"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
        exporter = AntigravityExporter("antigravity_cli", root)
        exporter.export_all(conn)
        stats = exporter.export_all(conn, incremental=False)
        assert (stats.updated, stats.skipped) == (1, 0)
        assert len(_message_rows(conn, f"antigravity_cli_{conversation_id}")) == 2


class TestAppendedTurns:
    def test_appended_turn_updates_session_and_keeps_earlier_message_ids(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "33333333-3333-3333-3333-333333333333"
        transcript = _write_transcript(
            root,
            conversation_id,
            [_user_step(0, "first"), _assistant_step(1, "first answer")],
        )
        _build_summaries_db(root / "conversation_summaries.db", [_row(conversation_id)])
        exporter = AntigravityExporter("antigravity_cli", root)
        exporter.export_all(conn)
        session_id = f"antigravity_cli_{conversation_id}"
        first_ids = [r["id"] for r in _message_rows(conn, session_id)]

        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_user_step(2, "second")) + "\n")
        os.utime(transcript, (time.time() + 5, time.time() + 5))

        stats = exporter.export_all(conn)
        assert (stats.updated, stats.added) == (1, 0)
        all_ids = [r["id"] for r in _message_rows(conn, session_id)]
        assert all_ids[:2] == first_ids
        assert len(all_ids) == 3


class TestMetadataOnlyChange:
    def test_title_change_without_transcript_change_is_picked_up(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        conversation_id = "22222222-2222-2222-2222-222222222222"
        _write_transcript(
            root, conversation_id, [_user_step(0, "q"), _assistant_step(1, "a")]
        )
        db_path = root / "conversation_summaries.db"
        _build_summaries_db(db_path, [_row(conversation_id, title="Original Title")])
        exporter = AntigravityExporter("antigravity_cli", root)
        exporter.export_all(conn)
        session_id = f"antigravity_cli_{conversation_id}"
        assert _session_metadata(conn, session_id)["title"] == ("Original Title")

        # Change ONLY the DB row -- the transcript file's mtime:size is
        # untouched, so a fingerprint that ignored metadata would skip this.
        update_conn = sqlite3.connect(db_path)
        update_conn.execute(
            "UPDATE conversation_summaries SET title=? WHERE conversation_id=?",
            ("Renamed Title", conversation_id),
        )
        update_conn.commit()
        update_conn.close()

        stats = exporter.export_all(conn)
        assert (stats.updated, stats.skipped) == (1, 0)
        assert _session_metadata(conn, session_id)["title"] == ("Renamed Title")


# ---------------------------------------------------------------------------
# Read-only DB access leaves the store untouched
# ---------------------------------------------------------------------------


def _hash_tree(root: Path) -> dict[str, str]:
    import hashlib

    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class TestReadOnlyAccessLeavesStoreUntouched:
    def test_store_is_byte_identical_after_export(
        self, tmp_path: Path, migrated_db
    ) -> None:
        conn, _ = migrated_db
        root = tmp_path / "cli"
        shutil.copytree(CLI_ROOT_FIXTURE, root)
        _build_summaries_db(
            root / "conversation_summaries.db",
            [
                _row(
                    REAL_CONVERSATION_ID,
                    title="Casual Greeting",
                    workspace_uris='["file:///tmp/agyprobe3.GIP0ZB"]',
                )
            ],
        )
        before = _hash_tree(root)
        AntigravityExporter("antigravity_cli", root).export_all(conn)
        after = _hash_tree(root)
        assert after == before
        assert not any(name.endswith(("-wal", "-shm")) for name in after)
