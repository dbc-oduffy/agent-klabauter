"""Pinned guard fates from the 2026-10-28 denial census: each shape is guided or allowed, and the
kept blocks still refuse and name a route that does not itself refuse.

Registered guards (``deny_registry``) deny only their degrading shape; every other guard resolves
to a log-only advisory through ``machine_profile.apply_guard_level``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from coordinator_core import deny_registry, machine_profile
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import (
    block_approval_sentinel_creation,
    block_subagent_destructive_action as sub_guard,
    check_test_suite_invocation,
    dispatch,
    guard_disk_fill,
    guard_em_post_fire_shell_write,
)
from coordinator_core.bash_guards.tests.test_bump_foreign_repo_write import (
    _posix,
    _repo_template,  # noqa: F401 -- module-scoped autouse fixture `repos` copies from
    _reset_git_root_cache,  # noqa: F401 -- autouse fixture reused
    _set_anchor,
    repos,  # noqa: F401 -- reused fixture
)
from coordinator_core.bash_guards.tests.test_bump_outside_repo_write import (
    _clean_bump_env,  # noqa: F401 -- reused fixture
)
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.testing.home_sandbox import sandbox_home

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

SUB_ID = "a1b2c3d4e5f6a7b8"


@pytest.fixture(autouse=True)
def _resolvable_home(_clean_bump_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`_clean_bump_env` deletes HOME and USERPROFILE; the dispatched guards resolve the plugin root from the home dir and crash without one."""
    sandbox_home(monkeypatch, tmp_path / "sandbox-home")


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "init")
    (root / "scratch").mkdir()
    return root


def _payload(cmd, cwd, *, subagent: bool = False, session: str = "sess-fates"):
    p = {"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": session, "cwd": str(cwd)}
    if subagent:
        p["agent_id"] = SUB_ID
        p["agent_type"] = "coordinator:executor"
    return p


def _denies(result) -> bool:
    items = result if isinstance(result, list) else [result]
    return any(
        isinstance(r, dict) and r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        for r in items
    )


def _sub_check(cmd, cwd):
    """The subagent guard's verdict after the policy point: the deny envelope, or None."""
    record = sub_guard.check(_payload(cmd, cwd, subagent=True))
    return machine_profile.apply_guard_level(
        "block-subagent-destructive-action", envelope_of(record), subagent=True
    )


def _reason(envelope) -> str:
    assert envelope is not None, "expected a deny, got allow"
    return envelope["hookSpecificOutput"]["permissionDecisionReason"]


# --- block_subagent_destructive_action: regenerable build/cache dirs are guide-only ---------------


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf .next",
        "rm -rf .atlas-builds",
        "rm -rf .ddct/pglite-pre-20261028",
        "rm -rf raw_sources/image-hashes-cache",
        "rm -rf .next .atlas-builds .ddct/pglite-pre-1 raw_sources/image-hashes-cache",
        "cd app && rm -rf .next",
    ],
)
def test_subagent_rm_of_regenerable_dir_is_not_denied(repo, cmd) -> None:
    assert _sub_check(cmd, repo) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf src",
        "rm -rf .next src",
        "rm -rf .next/../src",
        "rm -rf $HOME/.next",
        "rm -rf .ddct",
        "echo .next | xargs rm -rf",
    ],
)
def test_subagent_rm_of_anything_else_still_denies_and_names_the_trash_op(repo, cmd) -> None:
    reason = _reason(_sub_check(cmd, repo))
    assert "run.paths_trash" in reason
    assert "workflow.revise" not in reason and "EM runs the deletes" not in reason


# --- guard_em_post_fire_shell_write: denies only writes to live-run product paths -----------------


@pytest.fixture()
def fired(repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.hooks import _em_post_fire, flag_em_poll_in_flight

    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    run = repo / "state" / "warp" / "run-1"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(
        json.dumps({"rows": [{"id": "C1", "writes": ["owned.py"]}]}), encoding="utf-8"
    )
    monkeypatch.setattr(flag_em_poll_in_flight, "session_workflow_run_ids", lambda _sid: ["run-1"])
    assert _em_post_fire.fired("sess-fates", str(repo))


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf .next",
        "rm -rf .atlas-builds .ddct/pglite-pre-1",
        "git add new_one.py new_two.py",
        "cp a.txt {sp}/copy.txt",
        "mkdir -p {sp}/tree && cp -R . {sp}/tree",
    ],
)
def test_em_own_act_after_engine_ask_is_never_denied(repo, fired, tmp_path: Path, monkeypatch, cmd) -> None:
    # guard-disk-fill refuses a tree copy on a nearly full volume, whoever asks.
    monkeypatch.setattr(guard_disk_fill, "_disk_usage", lambda _path: shutil._ntuple_diskusage(10**12, 0, 10**12))
    sp = tmp_path / "scratchpad"
    sp.mkdir()
    cmd = cmd.format(sp=f'"{sp.as_posix()}"')
    assert guard_em_post_fire_shell_write.check(cmd, "sess-fates", str(repo), {"cwd": str(repo)}) is None
    assert not _denies(dispatch.evaluate_payload_json(json.dumps(_payload(cmd, repo))))


def test_em_write_to_a_live_run_owned_path_is_advised_not_denied(repo, fired) -> None:
    assert deny_registry.guard_deny_class("block-em-post-fire-product-write") is None
    result = dispatch.evaluate_payload_json(json.dumps(_payload("echo x > owned.py", repo)))
    assert not _denies(result)
    assert "workflow.revise" in json.dumps(result)


def test_neither_leg_routes_the_delete_to_the_other(repo) -> None:
    sub_reason = _reason(_sub_check("rm -rf src", repo))
    assert "workflow.revise" not in sub_reason
    assert "run.paths_trash" in sub_reason
    em = dispatch.evaluate_payload_json(json.dumps(_payload("rm -rf .next", repo)))
    assert not _denies(em)
    assert "EM runs the deletes" not in json.dumps(em)


# --- block_subagent_destructive_action: the clone remedy must not refuse itself -------------------


def test_clone_of_a_local_repo_denies_from_every_cwd(repo, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for cmd, cwd in (
        (f"git clone {repo} scratch/head-clone-73", repo),
        (f"cd {repo} && git clone {repo} scratch/head-clone-73", elsewhere),
        (f"git clone {repo} {tmp_path / 'elsewhere' / 'c'}", repo),
    ):
        assert "local repository" in _reason(_sub_check(cmd, cwd))


def test_clone_with_a_refused_option_names_the_option(repo, tmp_path: Path) -> None:
    refused = _reason(_sub_check(f"git clone --template=/x {repo} {tmp_path / 'elsewhere' / 'd'}", repo))
    assert "--template" in refused


# --- bump_foreign_repo_write: a ff-only mirror catch-up passes, a non-ff write still routes -------

SID = "sess-fates-bump"


# --- remote delete, variable-held pytest paths: shapes, not irreversible acts ----------------------


def test_xargs_remote_delete_is_guide_only(repo) -> None:
    """A remote delete is irreversible but the engine cannot see the bucket path through `xargs`:
    the sentinel guard stays unregistered, so it logs and never denies."""
    assert deny_registry.guard_deny_class("block-approval-sentinel-creation") is None
    cmd = "cat gone.txt | xargs gcloud storage rm"
    record = block_approval_sentinel_creation.check(_payload(cmd, repo))
    resolved = machine_profile.apply_guard_level(
        "block-approval-sentinel-creation", envelope_of(record)
    )
    assert not _denies(resolved)


@pytest.mark.parametrize("cmd", ["python -m pytest $FILES", "pytest $F -q"])
def test_variable_held_pytest_path_list_is_allowed_with_an_opaque_advisory(repo, cmd) -> None:
    assert deny_registry.guard_deny_class("check-test-suite-invocation") == "box-degrading"
    record = check_test_suite_invocation.check(_payload(cmd, repo))
    resolved = machine_profile.apply_guard_level("check-test-suite-invocation", envelope_of(record))
    assert not _denies(resolved)
    assert "cannot be counted by this guard" in json.dumps(resolved)


def test_command_substituted_pytest_path_list_still_blocks(repo) -> None:
    cmd = "python -m pytest $(cat list.txt)"
    record = check_test_suite_invocation.check(_payload(cmd, repo))
    resolved = machine_profile.apply_guard_level("check-test-suite-invocation", envelope_of(record))
    assert _denies(resolved)


# --- destructive-git-orphan: an index-only unstage is not a subshell-resolved ref -----------------


def test_index_only_unstage_from_a_list_file_is_not_denied(repo) -> None:
    (repo / "list.txt").write_text("a.txt\n")
    cmd = "git reset -q HEAD -- $(cat list.txt)"
    assert not _denies(dispatch.evaluate_payload_json(json.dumps(_payload(cmd, repo))))


def test_reset_to_a_subshell_resolved_ref_still_denies(repo) -> None:
    cmd = "git reset -q $(git rev-parse HEAD~1)"
    assert _denies(dispatch.evaluate_payload_json(json.dumps(_payload(cmd, repo))))


def test_reset_with_subshell_ref_before_the_pathspec_still_denies(repo) -> None:
    cmd = "git reset -q $(git rev-parse HEAD~1) -- a.txt"
    assert _denies(dispatch.evaluate_payload_json(json.dumps(_payload(cmd, repo))))
