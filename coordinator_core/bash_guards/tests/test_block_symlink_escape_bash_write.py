"""Unit tests for ``block_symlink_escape_bash_write``: a shell write whose literal target is inside the
allowed roots but whose effective target, through an on-disk or in-command link, lands outside them.

"Outside" is a ``tmp_path`` sibling of the repo stand-in; nothing here writes through a link to a real binary.
"""

from __future__ import annotations

import ntpath
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from coordinator_core import machine_profile
from coordinator_core.bash_guards import block_symlink_escape_bash_write as guard

INCIDENT = "ln -s $(command -v python3) scratch/e2e/bin/agy && cp /bin/bash scratch/e2e/bin/agy"

needs_symlink = pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlink creation unavailable")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repo stand-in with an empty shared-root set, an `outside` dir beside it, and a `python3` stand-in there."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "scratch" / "e2e" / "bin").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src" / "real.py").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    fake_python = outside / "python3"
    fake_python.write_text("py")
    monkeypatch.setattr(guard, "_shared_roots", lambda: [])
    monkeypatch.setattr(shutil, "which", lambda name: str(fake_python) if name == "python3" else None)
    monkeypatch.setattr(machine_profile, "FLOOR_GUARDS", frozenset(machine_profile.FLOOR_GUARDS | {guard.GUARD_NAME}))
    return type("World", (), {"repo": repo, "outside": outside, "python3": fake_python})


def _run(cmd: str, cwd: Path, tool: str = "Bash") -> Any:
    return guard.check({"tool_name": tool, "tool_input": {"command": cmd}, "cwd": str(cwd)})


def _text(verdict: Any) -> str:
    return getattr(verdict, "summary", None) or str(verdict)


def test_incident_sequence_is_denied(world) -> None:
    verdict = _run(INCIDENT, world.repo)
    assert verdict is not None
    assert str(world.python3) in _text(verdict)
    assert "copy it" in verdict.em_text


def test_deny_names_the_guard_and_the_safe_pattern(world) -> None:
    verdict = _run(INCIDENT, world.repo)
    assert verdict.guard_name == "block-symlink-escape-bash-write"
    assert "never symlink it" in verdict.em_text


def test_ln_sf_variant_is_denied(world) -> None:
    assert _run("ln -sf $(which python3) scratch/e2e/bin/agy && cp /bin/bash scratch/e2e/bin/agy", world.repo) is not None


def test_backtick_which_source_is_denied(world) -> None:
    assert _run("ln -s `which python3` scratch/a && cp /bin/bash scratch/a", world.repo) is not None


def test_ln_into_directory_operand_is_denied(world) -> None:
    assert _run("ln -s $(command -v python3) scratch/e2e/bin/ && cp /bin/bash scratch/e2e/bin/python3", world.repo) is not None


def test_unresolvable_source_written_through_is_denied(world) -> None:
    verdict = _run("ln -s $(command -v nosuchtool) scratch/a && cp /bin/bash scratch/a", world.repo)
    assert verdict is not None
    assert "cannot resolve" in _text(verdict)


def test_unresolvable_source_nothing_written_through_is_allowed(world) -> None:
    assert _run("ln -s $(command -v nosuchtool) scratch/a", world.repo) is None
    assert _run("ln -s $(command -v nosuchtool) scratch/a && cp /bin/bash scratch/other", world.repo) is None


def test_tee_and_redirect_through_in_command_link_are_denied(world) -> None:
    assert _run("ln -s $(command -v python3) scratch/a && echo x | tee scratch/a", world.repo) is not None
    assert _run("ln -s $(command -v python3) scratch/a && echo x > scratch/a", world.repo) is not None
    assert _run("ln -s $(command -v python3) scratch/a && echo x >> scratch/a", world.repo) is not None


def test_relative_source_is_resolved_from_the_link_directory_not_cwd(world) -> None:
    # `../../../../outside/python3` climbs from <repo>/scratch/e2e/bin to tmp_path, then into outside/.
    assert _run("ln -s ../../../../outside/python3 scratch/e2e/bin/agy && cp /bin/bash scratch/e2e/bin/agy", world.repo) is not None
    # The same text read against cwd would climb out of the repo; read against the link dir it stays in-repo.
    assert _run("ln -s ../../../src/real.py scratch/e2e/bin/agy && cp /bin/bash scratch/e2e/bin/agy", world.repo) is None


def test_hard_link_in_command_is_judged_like_a_symlink(world) -> None:
    assert _run("ln $(command -v python3) scratch/hl && cp /bin/bash scratch/hl", world.repo) is not None


@needs_symlink
@pytest.mark.parametrize(
    "cmd",
    ["cp /bin/bash scratch/link", "echo x | tee scratch/link", "echo x > scratch/link", "echo x >> scratch/link", "install /bin/bash scratch/link"],
)
def test_on_disk_link_written_through_is_denied(world, cmd: str) -> None:
    os.symlink(world.python3, world.repo / "scratch" / "link")
    assert _run(cmd, world.repo) is not None


@needs_symlink
def test_sink_under_symlinked_parent_dir_is_denied(world) -> None:
    os.symlink(world.outside, world.repo / "scratch" / "bindir")
    assert _run("cp /bin/bash scratch/bindir/new-file", world.repo) is not None


@needs_symlink
def test_mv_onto_outside_pointing_link_replaces_the_link_and_is_allowed(world) -> None:
    os.symlink(world.python3, world.repo / "scratch" / "link")
    assert _run("mv scratch/other scratch/link", world.repo) is None


@needs_symlink
def test_cp_remove_destination_replaces_the_link_and_is_allowed(world) -> None:
    os.symlink(world.python3, world.repo / "scratch" / "link")
    assert _run("cp --remove-destination /bin/bash scratch/link", world.repo) is None


def test_mv_onto_in_command_link_is_allowed(world) -> None:
    assert _run("ln -s $(command -v python3) scratch/a && mv scratch/b scratch/a", world.repo) is None


def test_mv_into_in_command_linked_parent_dir_is_denied(world) -> None:
    assert _run(f"ln -s {world.outside} scratch/d && mv scratch/b scratch/d/b", world.repo) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        "mkdir -p scratch/x && cp /bin/bash scratch/x/agy",
        "echo hi > docs/tmp.txt",
        "cp /bin/bash scratch/e2e/bin/agy",
        "ln -s src/real.py scratch/l && cp /bin/bash scratch/l",
        "ln -s $(command -v python3) scratch/e2e/bin/agy",
        "ln -s $(command -v python3) scratch/e2e/bin/agy && ls -l scratch/e2e/bin/agy",
        "cp /bin/bash /etc/some-file-already-outside",
    ],
)
def test_harmless_commands_are_allowed(world, cmd: str) -> None:
    assert _run(cmd, world.repo) is None


@needs_symlink
def test_on_disk_link_to_in_repo_file_is_allowed(world) -> None:
    os.symlink(world.repo / "src" / "real.py", world.repo / "scratch" / "link")
    assert _run("cp /bin/bash scratch/link", world.repo) is None


def test_write_into_scratch_root_is_allowed(world, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scratch = tmp_path / "scratch-root"
    scratch.mkdir()
    monkeypatch.setattr(guard, "_shared_roots", lambda: [str(scratch)])
    assert _run(f"echo hi > {scratch}/note.txt", world.repo) is None
    assert _run(f"ln -s {scratch}/a {scratch}/b && cp /bin/bash {scratch}/b", world.repo) is None


@needs_symlink
def test_link_inside_scratch_root_to_outside_is_denied(world, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scratch = tmp_path / "scratch-root"
    scratch.mkdir()
    os.symlink(world.python3, scratch / "link")
    monkeypatch.setattr(guard, "_shared_roots", lambda: [str(scratch)])
    assert _run(f"cp /bin/bash {scratch}/link", world.repo) is not None


def test_shared_roots_carry_scratch_and_build_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "scratch_root", lambda *a, **k: tmp_path / "s")
    monkeypatch.setattr(temp_layout, "build_root", lambda *a, **k: tmp_path / "b")
    roots = guard._shared_roots()
    assert str(tmp_path / "s") in roots and str(tmp_path / "b") in roots


def test_shared_roots_survive_an_unset_build_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core import temp_layout

    def boom(*_a, **_k):
        raise RuntimeError("unset")

    monkeypatch.setattr(temp_layout, "build_root", boom)
    monkeypatch.setattr(temp_layout, "scratch_root", lambda *a, **k: tmp_path / "s")
    assert str(tmp_path / "s") in guard._shared_roots()


def test_non_bash_surface_and_empty_command_are_ignored(world) -> None:
    assert _run(INCIDENT, world.repo, tool="PowerShell") is None
    assert _run(INCIDENT, world.repo, tool="Read") is None
    assert _run("", world.repo) is None


def test_garbage_payload_never_raises() -> None:
    assert guard.check({"tool_name": "Bash", "tool_input": None}) is None
    assert guard.check({"tool_name": "Bash", "tool_input": {"command": "ln -s"}, "cwd": None}) is None


def test_matchers_are_the_command_tool_names() -> None:
    from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

    assert guard.MATCHERS == COMMAND_TOOL_NAMES


@pytest.mark.parametrize(
    "mod,root,literal,inside",
    [
        (os.path, "/repo", "/repo/scratch/a", True),
        (os.path, "/repo", "/other/a", False),
        (ntpath, "C:\\Repo", "c:\\repo\\scratch\\a", True),
        (ntpath, "C:\\Repo", "D:\\elsewhere\\a", False),
    ],
)
def test_containment_is_casefolded_for_posix_and_nt_shaped_paths(mod, root: str, literal: str, inside: bool) -> None:
    from coordinator_core.write_guards._case_fold_path import casefold_path

    assert guard._inside(casefold_path(literal), [casefold_path(root)]) is inside
