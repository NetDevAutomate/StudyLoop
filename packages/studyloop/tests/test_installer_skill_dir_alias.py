"""A harness skills directory that IS the hub must not cost the hub its link.

On the work Mac ``~/.claude/skills`` is a symlink to ``~/.agents/skills``. The
Claude spec links ``~/.claude/skills/<name>`` to the hub entry
``~/.agents/skills/<name>``, so through that alias its target and its source are
one directory entry. ``_link_paths`` compared link TEXT only: it removed the good
hub link (which points at the repository) and wrote ``hub -> hub``, a link that
never resolves. The skill then vanished from every harness, and ``rsync -L``
over the home directory exited 23 every night (docs/issues/0015).

Every test builds its own home and repository under ``tmp_path``.
"""

import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from studyloop.installers import LinkSpec, _link_paths

_SKILL = "demo-skill"


@dataclass(frozen=True)
class _Layout:
    repo: Path
    repo_skill: Path
    hub: Path
    harness_dir: Path
    shared: tuple[LinkSpec, ...]
    harness: tuple[LinkSpec, ...]


def _layout(tmp_path: Path, *, alias: bool) -> _Layout:
    """A repository skill, the hub directory and one harness skills directory.

    ``alias=True`` makes the harness directory a symlink to the hub directory;
    ``alias=False`` makes it an ordinary directory of its own.
    """
    repo = tmp_path / "repo"
    repo_skill = repo / "agents" / "skills" / _SKILL
    repo_skill.mkdir(parents=True)
    (repo_skill / "SKILL.md").write_text("# demo\n", encoding="utf-8")

    hub_dir = tmp_path / "home" / ".agents" / "skills"
    hub_dir.mkdir(parents=True)
    harness_dir = tmp_path / "home" / ".claude" / "skills"
    harness_dir.parent.mkdir(parents=True)
    if alias:
        harness_dir.symlink_to(hub_dir)
    else:
        harness_dir.mkdir()

    hub = hub_dir / _SKILL
    return _Layout(
        repo=repo,
        repo_skill=repo_skill,
        hub=hub,
        harness_dir=harness_dir,
        shared=(LinkSpec(f"agents/skills/{_SKILL}", str(hub)),),
        harness=(LinkSpec(str(hub), str(harness_dir / _SKILL)),),
    )


def test_install_through_an_aliased_skills_dir_keeps_the_hub_link(tmp_path: Path) -> None:
    lay = _layout(tmp_path, alias=True)

    assert _link_paths(lay.repo, lay.shared, uninstall=False) == 1
    assert _link_paths(lay.repo, lay.harness, uninstall=False) == 0

    assert os.readlink(lay.hub) == str(lay.repo_skill)
    assert (lay.hub / "SKILL.md").is_file()
    # The harness reads the same skill through its own directory.
    assert (lay.harness_dir / _SKILL / "SKILL.md").is_file()


def test_reinstall_through_an_aliased_skills_dir_is_stable(tmp_path: Path) -> None:
    lay = _layout(tmp_path, alias=True)

    for _ in range(2):
        _link_paths(lay.repo, lay.shared, uninstall=False)
        _link_paths(lay.repo, lay.harness, uninstall=False)

    assert os.readlink(lay.hub) == str(lay.repo_skill)


def test_harness_uninstall_through_an_alias_leaves_the_hub_link(tmp_path: Path) -> None:
    """Removing the harness link must not remove the hub link another spec owns."""
    lay = _layout(tmp_path, alias=True)
    _link_paths(lay.repo, lay.shared, uninstall=False)

    assert _link_paths(lay.repo, lay.harness, uninstall=True) == 0

    assert os.readlink(lay.hub) == str(lay.repo_skill)


def test_a_self_link_left_by_the_old_installer_is_repaired(tmp_path: Path) -> None:
    lay = _layout(tmp_path, alias=True)
    lay.hub.symlink_to(lay.hub)  # the state found on 2026-12-12
    assert not lay.hub.exists()

    _link_paths(lay.repo, lay.shared, uninstall=False)
    _link_paths(lay.repo, lay.harness, uninstall=False)

    assert os.readlink(lay.hub) == str(lay.repo_skill)
    assert (lay.hub / "SKILL.md").is_file()


@pytest.mark.parametrize("uninstall_first", [False, True])
def test_a_separate_harness_dir_still_gets_and_loses_its_own_link(
    tmp_path: Path, uninstall_first: bool
) -> None:
    """The ordinary layout is unchanged: one link in the harness directory, to the hub."""
    lay = _layout(tmp_path, alias=False)
    harness_link = lay.harness_dir / _SKILL
    _link_paths(lay.repo, lay.shared, uninstall=False)

    if uninstall_first:
        assert _link_paths(lay.repo, lay.harness, uninstall=True) == 0
    assert _link_paths(lay.repo, lay.harness, uninstall=False) == 1
    assert os.readlink(harness_link) == str(lay.hub)
    assert (harness_link / "SKILL.md").is_file()

    assert _link_paths(lay.repo, lay.harness, uninstall=True) == 1
    assert not harness_link.is_symlink()
    assert os.readlink(lay.hub) == str(lay.repo_skill)
