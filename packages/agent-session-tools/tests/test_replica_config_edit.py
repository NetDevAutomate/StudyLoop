"""Peer setup adds keys to config.yaml without rewriting what the owner wrote."""

from __future__ import annotations

import json
import stat

import pytest
import yaml

from agent_session_tools.replication import config_edit
from agent_session_tools.replication.policy import ReplicaError

HAND_WRITTEN = """\
# Conversation database sync targets.
memory:
  projects:
    personal:
      scope: personal
      roots:
        - /home/me/code/personal
  sync:
    node_id: macmini   # this machine
    hosts:
      laptop:
        ip_address: {primary: 192.168.1.15}
    peers:
      macbook:
        allowed_scopes: [personal]

# Trailing section the editor must not touch.
logging:
  level: INFO
"""

GRANT = {
    "allowed_scopes": ["personal"],
    "ssh": {"identity_file": "~/.ssh/replica", "known_hosts": "~/.ssh/known"},
}


@pytest.fixture
def path(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text(HAND_WRITTEN)
    return target


def _peers(additions):
    return {"memory": {"sync": {"peers": additions}}}


def test_a_new_grant_is_inserted_and_every_existing_line_survives(path):
    written = config_edit.write(path, _peers({"laptop": GRANT}))
    text = path.read_text()
    assert written is not None and not written.rewritten
    assert all(line in text.splitlines() for line in HAND_WRITTEN.splitlines())
    assert yaml.safe_load(text)["memory"]["sync"]["peers"] == {
        "macbook": {"allowed_scopes": ["personal"]},
        "laptop": GRANT,
    }
    # The block lands inside `peers`, before the comment that opens `logging`.
    assert text.index("laptop:\n        allowed_scopes") < text.index("# Trailing")


def test_an_existing_grant_gains_only_the_missing_ssh_block(path):
    config_edit.write(path, _peers({"macbook": {"ssh": GRANT["ssh"]}}))
    assert yaml.safe_load(path.read_text())["memory"]["sync"]["peers"]["macbook"] == {
        "allowed_scopes": ["personal"],
        "ssh": GRANT["ssh"],
    }
    assert "node_id: macmini   # this machine" in path.read_text()


def test_a_bare_key_with_nothing_under_it_takes_children(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("memory:\n  sync:\n    node_id: a\n    peers:\n")
    written = config_edit.write(target, _peers({"b": GRANT}))
    assert written is not None and not written.rewritten
    assert yaml.safe_load(target.read_text())["memory"]["sync"]["peers"] == {"b": GRANT}


def test_nothing_is_written_when_the_file_already_says_it(path):
    before = path.read_text()
    assert config_edit.write(path, {"memory": {"sync": {"node_id": "macmini"}}}) is None
    assert path.read_text() == before
    assert list(path.parent.glob("config.yaml.bak-*")) == []


def test_an_existing_value_is_never_replaced(path):
    before = path.read_text()
    with pytest.raises(ReplicaError, match="memory.sync.node_id is already set"):
        config_edit.write(path, {"memory": {"sync": {"node_id": "other"}}})
    assert path.read_text() == before


def test_the_previous_file_is_kept_beside_the_new_one(path):
    written = config_edit.write(path, _peers({"laptop": GRANT}))
    assert written is not None and written.backup is not None
    assert written.backup.read_text() == HAND_WRITTEN
    assert written.backup.name.startswith("config.yaml.bak-")


def test_a_file_that_cannot_be_edited_in_place_is_rewritten_and_says_so(tmp_path):
    target = tmp_path / "config.json"
    target.write_text(json.dumps({"memory": {"sync": {"node_id": "a", "peers": {}}}}))
    written = config_edit.write(target, _peers({"b": GRANT}))
    assert written is not None and written.rewritten
    assert yaml.safe_load(target.read_text()) == {
        "memory": {"sync": {"node_id": "a", "peers": {"b": GRANT}}}
    }


def test_a_missing_file_is_created_private_without_a_backup(tmp_path):
    target = tmp_path / "new" / "config.yaml"
    written = config_edit.write(target, {"memory": {"sync": {"node_id": "a"}}})
    assert written is not None and written.backup is None and not written.rewritten
    assert yaml.safe_load(target.read_text()) == {"memory": {"sync": {"node_id": "a"}}}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_the_files_mode_is_kept(path):
    path.chmod(0o640)
    config_edit.write(path, _peers({"laptop": GRANT}))
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_flat_dotted_key_counts_as_the_nested_one(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("memory.sync.node_id: a\n")
    assert config_edit.load(target) == {"memory": {"sync": {"node_id": "a"}}}
    assert config_edit.write(target, {"memory": {"sync": {"node_id": "a"}}}) is None


def test_invalid_yaml_is_refused_and_left_alone(tmp_path):
    target = tmp_path / "config.yaml"
    target.write_text("memory: [unclosed\n")
    with pytest.raises(ReplicaError, match="not valid YAML"):
        config_edit.write(target, {"memory": {"sync": {"node_id": "a"}}})
    assert target.read_text() == "memory: [unclosed\n"
