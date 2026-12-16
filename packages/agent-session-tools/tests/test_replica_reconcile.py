"""The merge truth table and native immutable identity boundary."""

import pytest
from agent_session_tools.replication.reconcile import decide, Reconciler


@pytest.mark.parametrize(
    "base,local,incoming,expected",
    [
        (None, "same", "same", "identical"),
        (None, "a", "b", "conflict"),
        ("old", "old", "new", "advance"),
        ("old", "new", "old", "keep_local"),
        ("old", "left", "right", "conflict"),
        ("old", "new", "new", "identical"),
    ],
)
def test_exact_three_way_decision(base, local, incoming, expected):
    assert decide(base, local, incoming) == expected


@pytest.mark.parametrize(
    "table,local,incoming",
    [
        (
            "messages",
            {"id": "m", "session_id": "s", "role": "user", "content": "old"},
            {"id": "m", "session_id": "s", "role": "user", "content": "new"},
        ),
        (
            "sessions",
            {"id": "s", "source": "codex", "project_path": "a"},
            {"id": "s", "source": "codex", "project_path": "b"},
        ),
        ("context_evidence", {"id": "e", "body": "old"}, {"id": "e", "body": "new"}),
    ],
)
def test_hash_basis_never_authorizes_immutable_text_or_identity(table, local, incoming):
    reconciler = Reconciler(None, "peer", "local", "personal", None)
    assert reconciler.action(table, local, incoming) == "conflict"


def _session(**overrides):
    row = {
        "id": "s",
        "source": "kiro_cli",
        "project_path": "/home/u/code/personal/tool",
        "git_branch": None,
        "created_at": "2026-10-01T10:00:00",
        "updated_at": "2026-10-01T11:00:00",
        "metadata": '{"source_path": "/home/u/.kiro/x.jsonl", "fingerprint": "kiro-v2:1"}',
        "content_hash": None,
        "import_fingerprint": "kiro-v2:1",
        "session_type": "study",
    }
    row.update(overrides)
    return row


def _message(**overrides):
    row = {
        "id": "m",
        "session_id": "s",
        "parent_id": None,
        "role": "user",
        "content": "same words",
        "model": "claude",
        "timestamp": "2026-10-01T10:00:01.123",
        "metadata": '{"channel": "chat"}',
        "content_hash": None,
        "seq": 3,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    "local",
    [
        # The legacy SQL copy: empty metadata, no import fingerprint, default type.
        _session(metadata="{}", import_fingerprint=None, session_type="work"),
        # Every receiver value NULL where the sender has one.
        _session(created_at=None, updated_at=None, import_fingerprint=None),
        # The exporter cache key may differ in format; every other key must match.
        _session(
            metadata='{"fingerprint": "1", "source_path": "/home/u/.kiro/x.jsonl"}'
        ),
        # A receiver metadata subset with equal values.
        _session(metadata='{"source_path": "/home/u/.kiro/x.jsonl"}'),
    ],
)
def test_legacy_copy_that_is_an_information_subset_advances(local):
    reconciler = Reconciler(None, "peer", "local", "personal", None)
    assert reconciler.action("sessions", local, _session()) == "advance"


@pytest.mark.parametrize(
    "local",
    [
        # A genuine fork: different project path.
        _session(project_path="/home/u/code/personal/other"),
        # The receiver holds a value the sender lacks.
        _session(git_branch="main"),
        # A receiver metadata key the sender does not carry.
        _session(metadata='{"source_path": "/home/u/.kiro/x.jsonl", "title": "mine"}'),
        # The same key with a different value.
        _session(metadata='{"source_path": "/home/u/.kiro/other.jsonl"}'),
        # A non-default classification the sender would overwrite.
        _session(session_type="personal"),
        # Timestamps carry no authority: a different value is a difference.
        _session(updated_at="2026-10-02T11:00:00"),
    ],
)
def test_receiver_information_the_sender_lacks_stays_a_conflict(local):
    reconciler = Reconciler(None, "peer", "local", "personal", None)
    assert reconciler.action("sessions", local, _session()) == "conflict"


def test_legacy_message_with_identical_role_and_content_advances():
    reconciler = Reconciler(None, "peer", "local", "personal", None)
    local = _message(
        model=None, timestamp="2026-10-01T10:00:01", metadata="{}", seq=None
    )
    assert reconciler.action("messages", local, _message()) == "advance"
    assert (
        reconciler.action("messages", _message(content="other"), _message())
        == "conflict"
    )
