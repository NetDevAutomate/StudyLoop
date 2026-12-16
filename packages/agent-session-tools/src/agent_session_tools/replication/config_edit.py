"""Add keys to the shared config.yaml and leave the rest of the file as written.

Peer setup adds a grant, a host entry or a project. A learner's config.yaml is
hand-edited and carries comments, so the new block is inserted into the text
where it belongs; the result is parsed again and must equal the old content
plus the additions. Only when that cannot be done (a flow-style parent, tabs,
a JSON file) is the whole file rewritten, and the caller is told so. Either
way the previous file is kept beside it as ``<name>.bak-<timestamp>``.

Nothing here replaces a value: an addition that disagrees with what the file
already says is an error for the caller to explain.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from ..config_loader import _expand_dotted_keys
from .policy import ReplicaError


class _Dumper(yaml.SafeDumper):
    """Block mappings, inline lists: the shape the setup guide shows."""


_Dumper.add_representer(
    list,
    lambda dumper, data: dumper.represent_sequence(
        "tag:yaml.org,2002:seq", data, flow_style=True
    ),
)


class _Unsupported(Exception):
    """The text cannot take the addition in place; rewrite the file instead."""


@dataclass(frozen=True)
class Written:
    path: Path
    backup: Path | None
    #: True when the file was rewritten whole, which drops its comments.
    rewritten: bool


def load(path: Path) -> dict[str, Any]:
    """The file's own content (no defaults), dotted keys expanded; {} when absent."""
    return _parse(path.read_text() if path.is_file() else "", path)


def _parse(text: str, path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ReplicaError(f"{path} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ReplicaError(f"{path} must hold a mapping")
    return _expand_dotted_keys(data)


def merged(data: dict[str, Any], additions: dict[str, Any]) -> dict[str, Any]:
    """``data`` with ``additions`` added; an existing value is never replaced."""
    result = copy.deepcopy(data)
    _merge(result, additions, ())
    return result


def _merge(base: dict[str, Any], additions: dict[str, Any], where: tuple[str, ...]):
    for key, value in additions.items():
        path = (*where, key)
        if base.get(key) is None:  # absent, or a bare `key:` with nothing under it
            base[key] = copy.deepcopy(value)
        elif isinstance(base[key], dict) and isinstance(value, dict):
            _merge(base[key], value, path)
        elif base[key] != value:
            raise ReplicaError(
                f"{'.'.join(path)} is already set to a different value; "
                "edit the config by hand to change it"
            )


def write(path: Path, additions: dict[str, Any]) -> Written | None:
    """Add ``additions`` to ``path``; None when the file already says all of it."""
    text = path.read_text() if path.is_file() else ""
    data = _parse(text, path)
    expected = merged(data, additions)
    if expected == data:
        return None
    rewritten = False
    try:
        new_text = _insert(text, additions)
        if _parse(new_text, path) != expected:
            raise _Unsupported
    except (_Unsupported, ReplicaError):
        new_text, rewritten = _dump(expected), bool(text.strip())
    backup = None
    if path.is_file():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        shutil.copy2(path, backup)
    _replace(path, new_text)
    return Written(path, backup, rewritten)


def _dump(data: dict[str, Any]) -> str:
    return yaml.dump(
        data, Dumper=_Dumper, default_flow_style=False, sort_keys=False, width=10_000
    )


def _replace(path: Path, text: str) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(text)
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# -- in-place insertion ------------------------------------------------------

_BLANK = re.compile(r"\s*(#.*)?$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_key(line: str, indent: int, key: str) -> bool:
    if _indent(line) != indent:
        return False
    rest = line[indent:]
    return any(
        rest.startswith(form) and rest[len(form) :][:1] in ("", " ")
        for form in (f"{key}:", f'"{key}":', f"'{key}':")
    )


def _insert(text: str, additions: dict[str, Any]) -> str:
    if "\t" in text:
        raise _Unsupported
    lines = text.splitlines()
    _insert_block(lines, additions, 0, len(lines), 0)
    return "\n".join(lines) + "\n"


def _insert_block(
    lines: list[str], additions: dict[str, Any], start: int, end: int, indent: int
) -> int:
    """Add ``additions`` to the block mapping in ``lines[start:end]``; lines added."""
    added = 0
    for key, value in additions.items():
        found = next(
            (i for i in range(start, end) if _is_key(lines[i], indent, key)), None
        )
        if found is None:
            content = [i for i in range(start, end) if not _BLANK.match(lines[i])]
            at = content[-1] + 1 if content else start
            block = [" " * indent + line for line in _dump({key: value}).splitlines()]
            lines[at:at] = block
            count = len(block)
        elif not isinstance(value, dict):
            continue  # Already present; the caller's merge proved it equal.
        else:
            tail = lines[found][indent:].split(":", 1)[1]
            if not _BLANK.match(tail):
                raise _Unsupported  # `key: {flow}` or a scalar: no block to extend.
            stop = next(
                (
                    i
                    for i in range(found + 1, end)
                    if not _BLANK.match(lines[i]) and _indent(lines[i]) <= indent
                ),
                end,
            )
            children = [i for i in range(found + 1, stop) if not _BLANK.match(lines[i])]
            child_indent = _indent(lines[children[0]]) if children else indent + 2
            if children and lines[children[0]].lstrip().startswith("- "):
                raise _Unsupported
            count = _insert_block(lines, value, found + 1, stop, child_indent)
        end += count
        added += count
    return added
