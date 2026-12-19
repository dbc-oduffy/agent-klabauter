"""A subagent `git apply` whose whole target is scratch or temp is admitted; every other apply keeps its verdict."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_destructive_action as guard

_PATCH = "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -1 +1 @@\n-x\n+y\n"
_SESSION = "sess-apply-scratch"


@pytest.fixture
def world(tmp_path: Path, monkeypatch) -> dict:
    """A shared repo OUTSIDE the pinned temp root, and a temp root holding scratch targets."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards import _write_bump_applicability as wba

    shared = tmp_path / "shared"
    (shared / ".git").mkdir(parents=True)
    (shared / "scratch").mkdir()
    (shared / "scratch" / "p.patch").write_text(_PATCH, encoding="utf-8")
    (shared / "sub").mkdir()
    temp = tmp_path / "tempdir"
    plain = temp / "plain"
    plain.mkdir(parents=True)
    (plain / "p.patch").write_text(_PATCH, encoding="utf-8")
    (plain / "f.txt").write_text("x\n", encoding="utf-8")
    repo = temp / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "p.patch").write_text(_PATCH, encoding="utf-8")
    monkeypatch.setattr(wba, "_all_temp_roots", lambda env=None: [os.path.realpath(str(temp)).casefold()])
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(tmp_path / "machine-scratch") if key == "paths.scratch_root" else None
    )
    (tmp_path / "machine-scratch").mkdir()
    (tmp_path / "machine-scratch" / "p.patch").write_text(_PATCH, encoding="utf-8")
    return {"shared": shared, "temp": temp, "plain": plain, "repo": repo, "machine": tmp_path / "machine-scratch"}


def _payload(command: str, cwd: Path | None) -> dict:
    p = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": _SESSION,
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    if cwd is not None:
        p["cwd"] = str(cwd)
    return p


def _denied(command: str, cwd: Path | None) -> bool:
    result = guard.check(_payload(command, cwd))
    return bool(result) and "git apply" in str(result)


def test_apply_from_scratch_cwd_not_a_repo_admitted(world) -> None:
    assert not _denied("git apply p.patch", world["plain"])


def test_apply_from_scratch_standalone_repo_cwd_admitted(world) -> None:
    assert not _denied("git apply p.patch", world["repo"])


def test_apply_after_leading_literal_cd_admitted(world) -> None:
    assert not _denied(f"cd {world['plain'].as_posix()} && git apply p.patch", world["shared"])


def test_apply_with_dash_c_admitted(world) -> None:
    assert not _denied(f"git -C {world['plain'].as_posix()} apply p.patch", world["shared"])


def test_apply_into_machine_scratch_root_admitted(world) -> None:
    sub = world["machine"] / "work"
    sub.mkdir()
    (sub / "p.patch").write_text(_PATCH, encoding="utf-8")
    assert not _denied(f"git -C {sub.as_posix()} apply p.patch", world["shared"])


def test_apply_into_session_scratchpad_admitted(world) -> None:
    pad = world["temp"] / "claude" / "proj" / _SESSION / "scratchpad"
    pad.mkdir(parents=True)
    (pad / "p.patch").write_text(_PATCH, encoding="utf-8")
    assert not _denied(f"git -C {pad.as_posix()} apply p.patch", world["shared"])


def test_patch_file_in_session_repo_is_only_read(world) -> None:
    patch = (world["shared"] / "scratch" / "p.patch").as_posix()
    assert not _denied(f"git -C {world['plain'].as_posix()} apply {patch}", world["shared"])


def test_apply_reverse_and_check_flags_admitted(world) -> None:
    assert not _denied(f"git -C {world['plain'].as_posix()} apply -R -p1 --whitespace=nowarn p.patch", world["shared"])


def test_apply_in_shared_tree_cwd_keeps_verdict(world) -> None:
    assert not _denied("git apply scratch/p.patch", world["shared"])
    assert _denied("git apply scratch/missing.patch", world["shared"])


@pytest.mark.parametrize("target", ["", "scratch", "sub", "."])
def test_apply_targeting_shared_tree_denied(world, target) -> None:
    shared = world["shared"]
    path = (shared / target).as_posix() if target != "." else shared.as_posix()
    assert _denied(f"cd {path} && git apply scratch/p.patch", shared)
    assert _denied(f"git -C {path} apply scratch/p.patch", shared)


def test_apply_target_in_repo_scratch_dir_denied(world) -> None:
    path = (world["shared"] / "scratch").as_posix()
    assert _denied(f"git -C {path} apply p.patch", world["shared"])


@pytest.mark.parametrize(
    "tail",
    ["$HOME/x", "~/x", "`pwd`", "$(pwd)", "*", "{a,b}"],
)
def test_unresolvable_target_denied(world, tail) -> None:
    base = world["temp"].as_posix()
    assert _denied(f"git -C {base}/{tail} apply p.patch", world["shared"])
    assert _denied(f"cd {base}/{tail} && git apply p.patch", world["shared"])


def test_relative_target_without_cwd_denied(world) -> None:
    assert _denied("git -C plain apply p.patch", None)


def test_several_or_mixed_repoints_denied(world) -> None:
    plain = world["plain"].as_posix()
    assert _denied(f"git -C {plain} -C {plain} apply p.patch", world["shared"])
    assert _denied(f"cd {plain} && git -C {plain} apply p.patch", world["shared"])
    assert _denied(f"cd {plain} && cd {plain} && git apply p.patch", world["shared"])


@pytest.mark.parametrize("extra", ["--git-dir=x", "--work-tree=x"])
def test_git_dir_work_tree_denied(world, extra) -> None:
    assert _denied(f"git -C {world['plain'].as_posix()} {extra} apply p.patch", world["shared"])


@pytest.mark.parametrize("var", ["GIT_DIR", "GIT_WORK_TREE"])
def test_git_dir_assignment_denied(world, var) -> None:
    assert _denied(f"{var}={world['shared'].as_posix()} git -C {world['plain'].as_posix()} apply p.patch", world["shared"])


def test_scratch_symlink_into_shared_tree_denied(world, tmp_path) -> None:
    link = world["temp"] / "link"
    try:
        link.symlink_to(world["shared"], target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create a symlink")
    assert _denied(f"git -C {link.as_posix()} apply scratch/p.patch", world["shared"])
    assert _denied(f"cd {link.as_posix()} && git apply scratch/p.patch", world["shared"])


def test_patch_path_through_symlink_denied(world) -> None:
    link = world["plain"] / "lnk"
    try:
        link.symlink_to(world["plain"] / ".", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("host cannot create a symlink")
    assert _denied(f"git -C {world['plain'].as_posix()} apply lnk/p.patch", world["shared"])


def test_linked_worktree_target_denied(world) -> None:
    wt = world["temp"] / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {(world['shared'] / '.git').as_posix()}/worktrees/wt\n", encoding="utf-8")
    (wt / "p.patch").write_text(_PATCH, encoding="utf-8")
    assert _denied(f"git -C {wt.as_posix()} apply p.patch", world["shared"])
    assert _denied(f"cd {wt.as_posix()} && git apply p.patch", world["shared"])


def test_repo_config_naming_a_worktree_denied(world) -> None:
    cfg = world["repo"] / ".git" / "config"
    cfg.write_text(f"[core]\n\tworktree = {world['shared'].as_posix()}\n", encoding="utf-8")
    assert _denied(f"git -C {world['repo'].as_posix()} apply p.patch", world["shared"])


@pytest.mark.parametrize(
    "header",
    [
        "--- a//etc/passwd\n+++ b//etc/passwd\n@@ -1 +1 @@\n-x\n+y\n",
        "--- a/../x\n+++ b/../x\n@@ -1 +1 @@\n-x\n+y\n",
        "not a patch\n",
        "diff --git a/l b/l\nnew file mode 120000\n--- /dev/null\n+++ b/l\n@@ -0,0 +1 @@\n+/etc\n",
    ],
)
def test_bad_patch_content_denied(world, header) -> None:
    (world["plain"] / "bad.patch").write_text(header, encoding="utf-8")
    assert _denied(f"git -C {world['plain'].as_posix()} apply bad.patch", world["shared"])


@pytest.mark.parametrize(
    "tail",
    ["--index p.patch", "--3way p.patch", "--reject p.patch", "--unsafe-paths p.patch", "--directory=../x p.patch", "-", "", "../p.patch"],
)
def test_refused_flags_and_operands_denied_in_scratch(world, tail) -> None:
    assert _denied(f"git -C {world['plain'].as_posix()} apply {tail}", world["shared"])


@pytest.mark.parametrize(
    "tail",
    ["&& echo x", "; echo x", "| cat", "> out.txt", "& echo x"],
)
def test_chained_command_denied(world, tail) -> None:
    plain = world["plain"].as_posix()
    assert _denied(f"git -C {plain} apply p.patch {tail}", world["shared"])
    assert _denied(f"cd {plain} && git apply p.patch {tail}", world["shared"])
    assert _denied(f"cp x y && git -C {plain} apply p.patch", world["shared"])


def test_stdin_patch_denied(world) -> None:
    assert _denied(f"git -C {world['plain'].as_posix()} apply < p.patch", world["shared"])


def test_dispatch_entry_allows_cd_into_temp_and_denies_shared_tree(world) -> None:
    from coordinator_core.bash_guards import dispatch

    plain = world["plain"].as_posix()
    shared = world["shared"].as_posix()
    allowed = dispatch.evaluate_payload_json(json.dumps(_payload(f"cd {plain} && git apply p.patch", world["shared"])))
    denied = dispatch.evaluate_payload_json(json.dumps(_payload(f"cd {shared}/sub && git apply ../scratch/p.patch", world["shared"])))
    assert allowed is None or allowed["hookSpecificOutput"]["permissionDecision"] != "deny"
    assert denied is not None and denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "git apply" in json.dumps(denied)
