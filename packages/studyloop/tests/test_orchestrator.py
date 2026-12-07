"""Tests for session/orchestrator.py's shell-command-building helpers.

``build_wrapped_agent_cmd`` is shared by every harness's CLI/tmux launch path
(including the new Antigravity one): a session dir containing a shell
metacharacter must not corrupt or abort the wrapped command.
"""

from __future__ import annotations

import shlex
import subprocess
from typing import TYPE_CHECKING

import pytest

import studyloop.session.orchestrator as orchestrator_module
from studyloop.session.orchestrator import build_wrapped_agent_cmd

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "session_dir_name",
    [
        "plain",
        "has space",
        "has'quote",
        "has$dollar",
        "has;semicolon",
        'has"doublequote',
    ],
)
def test_build_wrapped_agent_cmd_quotes_session_dir_in_path_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_dir_name: str
) -> None:
    """``export PATH={session_dir}:$PATH`` interpolated session_dir with no
    quoting at all: an unquoted space breaks ``export``'s own parsing and
    silently truncates $PATH for the rest of the wrapped command, while a
    stray single quote aborts the whole wrapped command with a syntax error
    before the agent even starts. Both must now round-trip through a real
    shell cleanly, with $PATH actually containing the (possibly-odd) dir.
    """
    # The cleanup tail invokes `{python} -c "from studyloop.session.cleanup
    # import cleanup_on_exit; cleanup_on_exit()"` -- neutralize it with
    # ``true`` so this test exercises the PATH-export quoting in isolation,
    # without needing the real package importable as a bare subprocess.
    monkeypatch.setattr(orchestrator_module.sys, "executable", "/usr/bin/true")
    session_dir = tmp_path / session_dir_name
    session_dir.mkdir()
    marker = session_dir / "ran"

    cmd = build_wrapped_agent_cmd(session_dir, f'echo -n "$PATH" > {shlex.quote(str(marker))}')
    result = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True)

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == "", result.stderr
    assert marker.exists(), "agent command never ran -- PATH export broke the wrapped command"
    assert str(session_dir) in marker.read_text(encoding="utf-8")
