"""Antigravity CLI adapter -- persona via AGENTS.md, trust via per-session --settings.

Antigravity CLI (``agy``) reads a plain ``AGENTS.md`` from its current
working directory in both interactive and ``-p``/print mode (confirmed live,
``/tmp/agy-research/probe.md`` item 3: a fresh directory with an ``AGENTS.md``
instructing "begin every reply with the token MENTOR-OK" had the model open
every reply with that token). No ``GEMINI.md`` is needed and nothing is
written anywhere but the session directory.

``agy`` otherwise gates every fresh directory behind an interactive
"Do you trust the contents of this project?" y/n prompt that would swallow
the launcher's first typed turn (probe item 1). ``--settings
'{"trustedWorkspaces": ["<dir>"]}'`` suppresses that prompt for exactly one
invocation and leaves the user's own
``~/.gemini/antigravity-cli/settings.json`` untouched -- diff-confirmed
byte-identical before and after (probe item 2). Unlike ``adapters/grok.py``'s
``STUDYLOOP_GROK_TRUST_SESSION_DIR``, there is no opt-in env var here: this
mechanism never writes anything persistent, so there is nothing to opt into.

The one load-bearing gotcha (probe item 2, confirmed both ways on macOS):
``agy`` matches the ``trustedWorkspaces`` entry against the cwd exactly as it
will report it, not a symlink-resolved realpath -- a session dir spelled
``/tmp/...`` suppresses the prompt, the same directory's ``/private/tmp/...``
realpath does not. ``_antigravity_launch`` therefore takes
``persona_path.parent`` and uses it verbatim -- never ``.resolve()``'d -- as
the literal string placed in ``trustedWorkspaces``; the caller must ``cd``
into that same unresolved spelling for the two to agree.

``--continue`` is confirmed safe to pass unconditionally for resume: run in a
brand-new directory with no prior conversation, it falls through to a normal
fresh session with no error and no hang (probe item 5), so the adapter never
needs to track or pass a specific ``agy --conversation=<uuid>``.

There is no per-session MCP mechanism to drive -- ``--settings`` rejects an
``mcpServers`` key, and no project-level MCP config file is read (confirmed
negative, ``/tmp/agy-research/agy-persona-launch.md`` section (d)) -- so MCP
is registered once, globally, at ``studyloop install agents`` time via
``register_antigravity_mcp_servers()`` (``installers.py``), not here. Since
nothing persistent is ever written by this adapter, it has no ``teardown``
and no ``mcp_setup``.
"""

from __future__ import annotations

import json
import shlex
import shutil
from typing import TYPE_CHECKING

from studyloop.adapters._protocol import AgentAdapter

if TYPE_CHECKING:
    from pathlib import Path


def _antigravity_setup(canonical_content: str, session_dir: Path) -> Path:
    """Write AGENTS.md to the session dir. agy reads plain AGENTS.md from cwd
    (confirmed live: MENTOR-OK probe, both interactive and -p mode). No
    GEMINI.md needed, no trust pre-write -- see ``_antigravity_launch``."""
    persona_path = session_dir / "AGENTS.md"
    persona_path.write_text(canonical_content, encoding="utf-8")
    return persona_path


def _antigravity_launch(persona_path: Path, resume: bool) -> str:
    """``persona_path.parent`` MUST be used verbatim (never ``.resolve()``'d):
    agy's trust check does an exact string match against the cwd as it will
    report it, not a symlink-resolved realpath (confirmed live on macOS:
    ``/tmp/...`` suppresses the prompt, ``/private/tmp/...`` of the same
    directory does not)."""
    binary = shlex.quote(shutil.which("agy") or "agy")
    session_dir = str(persona_path.parent)
    settings = shlex.quote(json.dumps({"trustedWorkspaces": [session_dir]}))
    flag = "--continue" if resume else ""
    return f"{binary} --settings {settings} {flag}".strip()


ADAPTER = AgentAdapter(
    name="antigravity",
    binary="agy",
    setup=_antigravity_setup,
    launch_cmd=_antigravity_launch,
)
