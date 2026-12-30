"""Deny/allow fixtures for denial-class `coordinator_core.bash_guards` modules.

Keyed by dotted module name; the contract is in `__init__.py`. Guards that read
host state (registry, process table, free disk, git status) are driven by
patching the guard's own reader so the case stays in-process and under `tmp_path`.

Guards ruled advisory (`deny_registry.ADVISORY_BY_RULING`) are driven with `resolved_level`
forced to `floor`, so their deny predicate runs and returns the deny. A guard with no deny leg is
listed in the test's `_ADVISORY_ONLY`, not given fixtures.
"""

from __future__ import annotations

import shutil
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest

from coordinator_core.tests.fleet_mode_independence_fixtures import Case, GuardFixtures

_G = "coordinator_core.bash_guards."


def _cmd(command: str, tool: str = "Bash", **extra: Any) -> dict:
    payload: dict = {"tool_name": tool, "tool_input": {"command": command}, "session_id": "sess-fmi"}
    payload.update(extra)
    return payload


def _plain(command: str, tool: str = "Bash", **extra: Any) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        return _cmd(command, tool, cwd=str(root), **extra)

    return case


def _guard(name: str) -> Any:
    import importlib

    return importlib.import_module(_G + name)


_ALLOW_LS = _plain("git status && ls -la")

# --- registry-driven guards -------------------------------------------------


def _external_workspace(command: str, *, inside: bool) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        from coordinator_core import machine_resolver as mr

        reg = root / "ml"
        reg.mkdir()
        slice_dir = root / "slice"
        slice_dir.mkdir()
        (root / "sibling").mkdir()
        (reg / "registry.local.toml").write_text(
            f'[external_workspaces.p4_x]\npath = "{slice_dir.as_posix()}"\nvcs = "p4"\n', encoding="utf-8"
        )
        mp.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
        mr._external_ws_cache.clear()
        return _cmd(command, cwd=str(slice_dir if inside else root / "sibling"))

    return case


_PUSH_CONFIG = (
    '[remote "origin"]\n\turl = git@github.com:mine/engine.git\n'
    '[remote "upstream"]\n\turl = https://github.com/Theirs/Repo.git\n'
)


def _push(command: str) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        repo = root / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_text(_PUSH_CONFIG, encoding="utf-8")
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        reg = root / "registry"
        reg.mkdir()
        (reg / "registry.local.toml").write_text(
            '[policy]\nnon_owned_remotes = ["github.com/theirs/"]\n', encoding="utf-8"
        )
        mp.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
        return _cmd(command, cwd=str(repo))

    return case


# --- config-file driven guards ---------------------------------------------


# --- identity-stubbed guards -------------------------------------------------


def _identity_stubbed(module: str, command: str, subagent_type: str, *, agent_id: str | None = "deadbeef0123") -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        guard = _guard(module)
        mp.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
        mp.setattr(guard, "_resolve_subagent_identity", lambda raw, session: agent_id or "")
        mp.setattr(guard, "_read_backpointer_subagent_type", lambda git_root, aid, **kw: subagent_type)
        if hasattr(guard, "_write_block_log"):
            mp.setattr(guard, "_write_block_log", lambda *a, **kw: None)
        if hasattr(guard, "is_confined_by_roster_absence"):
            mp.setattr(guard, "is_confined_by_roster_absence", lambda effective_type: False)
        extra: dict = {"agent_type": subagent_type}
        if agent_id is not None:
            extra["agent_id"] = agent_id
        return _cmd(command, cwd=str(root), **extra)

    return case


# --- stateful / host-stubbed guards -----------------------------------------

_Usage = namedtuple("_Usage", "total used free")
_GiB = 1024**3


def _disk(command: str, tool: str = "Bash", *, free: int) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        (root / "big").mkdir()
        (root / "big" / "a.bin").write_bytes(b"x" * 4096)
        mp.delenv("COORDINATOR_DISK_BUDGET_VOLUME_FREE_FLOOR", raising=False)
        mp.setattr(shutil, "disk_usage", lambda p: _Usage(100 * _GiB, 0, free))
        return _cmd(command, tool, cwd=str(root))

    return case


def _deploy(dirty: list[str]) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        mp.setattr(_guard("guard_deploy_dirty_tree"), "_dirty_paths", lambda cwd: list(dirty))
        return _cmd("firebase deploy", cwd=str(root))

    return case


def _hazard_repo(command: str, *, hazard: bool) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        mp.setattr(_guard("block_noncanonical_branch_creation"), "_is_hazard_repo", lambda git_root: hazard)
        return _cmd(command, cwd=str(root))

    return case


def _p4_policy(command: str, *, armed: bool) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        from coordinator_core import machine_resolver as mr

        reg = root / "registry"
        reg.mkdir()
        flag = "true" if armed else "false"
        (reg / "registry.local.toml").write_text(f"[policy]\np4_no_submit = {flag}\n", encoding="utf-8")
        mp.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
        mr._external_ws_cache.clear()
        return _cmd(command, cwd=str(root))

    return case


def _p4_gated(command: str, *, gated: bool) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        mp.setattr(_guard("p4_verb_fence"), "_is_p4_gated", lambda cwd: gated)
        return _cmd(command, cwd=str(root))

    return case


def _heavy_identity(command: str, *, agent_id: str | None) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        guard = _guard("guard_heavy_command_admission")
        mp.setattr(guard, "_workflow_runs_of", lambda payload: [])
        mp.setattr(guard, "_deny_log_path", lambda: root / "would-deny.jsonl")
        extra: dict = {"agent_type": "general-purpose"} if agent_id else {}
        if agent_id:
            extra["agent_id"] = agent_id
        payload = _cmd(command, cwd=str(root), **extra)
        payload["tool_input"]["run_in_background"] = False
        return payload

    return case


# --- advisory-by-ruling guards: the deny logic runs, the guard level is forced to floor ---


def _floor(mp: pytest.MonkeyPatch) -> None:
    from coordinator_core import machine_profile

    mp.setattr(machine_profile, "resolved_level", lambda *a, **kw: "floor")


def _floored(command: str, **extra: Any) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        _floor(mp)
        return _cmd(command, cwd=str(root), **extra)

    return case


def _in_work_tree(command: str, *, module: str = "", platform: str = "") -> Case:
    """`command` run with cwd a tmp git work tree; `platform` pins a win32-only guard's `sys.platform`."""

    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        (root / ".git").mkdir(exist_ok=True)
        if platform:
            mp.setattr(_guard(module).sys, "platform", platform)
        return _cmd(command, cwd=str(root))

    return case


def _under_root(template: str, *, drive: bool = False, existing: bool = False, descendant: bool = False) -> Case:
    """`template` formatted with `{top}` = a not-yet-existing entry directly under a tmp home/drive root.

    `existing` pre-creates the entry; `descendant` nests it one level deeper. Home and drive roots are
    re-pointed at tmp_path so the real ones are never touched.
    """

    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        _floor(mp)
        top = root / "top"
        top.mkdir()
        home = root / "home"
        home.mkdir()
        home_dir = home if drive else top
        mp.setenv("HOME", str(home_dir))
        mp.setenv("USERPROFILE", str(home_dir))
        mp.setenv("COORDINATOR_DRIVE_ROOTS", str(top) if drive else str(home))
        mp.delenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", raising=False)
        entry = top / "entry"
        if existing:
            entry.mkdir()
        target = entry / "nested" if descendant else entry
        return _cmd(template.format(top=target.as_posix()), cwd=str(root))

    return case


def _doctrine_surface(command: str) -> Case:
    """`check` takes the governed-surface list as a second positional the harness never passes."""

    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        _floor(mp)
        guard = _guard("guard_doctrine_surface_bash_write")
        original = guard.check
        mp.setattr(guard, "check", lambda payload: original(payload, []))
        return _cmd(command, cwd=str(root))

    return case



def _clone_shape(command: str) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        (root / "repo" / ".git").mkdir(parents=True)
        return _cmd(command, cwd=str(root), agent_id="deadbeef0123")

    return case


def _held_push(command: str) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        git = root / ".git"
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/work/probe/day\n", encoding="utf-8")
        (git / "config").write_text('[branch "work/probe/day"]\n\tcoordinatorPushHold = hold\n', encoding="utf-8")
        return _cmd(command, cwd=str(root))

    return case


def _symlink_escape(command: str) -> Case:
    def case(root: Path, mp: pytest.MonkeyPatch) -> dict:
        (root / "repo" / ".git").mkdir(parents=True)
        (root / "repo" / "scratch").mkdir()
        outside = root / "python3"
        outside.write_text("py", encoding="utf-8")
        mp.setattr(_guard("block_symlink_escape_bash_write"), "_shared_roots", lambda: [])
        mp.setattr(shutil, "which", lambda name: str(outside) if name == "python3" else None)
        return _cmd(command, cwd=str(root / "repo"))

    return case


FIXTURES: dict[str, GuardFixtures] = {
    _G + "block_clone_shaped_cruft": {
        "deny": [_clone_shape("cp -r repo repo-copy")],
        "allow": [_clone_shape("git status && ls -la")],
    },
    _G + "block_doctrine_guard_lowering": {
        "deny": [_plain("doctrine-guard-break-glass")],
        "allow": [_ALLOW_LS, _plain("machine-local get coordinator.guard_level.guard-doctrine-surface-edits")],
    },
    _G + "block_empty_source_push": {
        "deny": [_plain("git push origin :refs/heads/x")],
        "allow": [_ALLOW_LS, _plain("git push origin HEAD")],
    },
    _G + "block_held_push": {
        "deny": [_held_push("git push origin HEAD")],
        "allow": [_held_push("git status"), _plain("git push origin HEAD")],
    },
    _G + "block_kill_by_port_or_tree": {
        "deny": [_plain("taskkill /PID 4242 /T /F"), _plain("kill -9 $(lsof -ti :3000)")],
        "allow": [_ALLOW_LS, _plain("kill -9 1234")],
    },
    _G + "block_symlink_escape_bash_write": {
        "deny": [_symlink_escape("ln -s $(command -v python3) scratch/agy && cp /bin/bash scratch/agy")],
        "allow": [_symlink_escape("cp /bin/bash scratch/agy")],
    },
    _G + "deny_subagent_engine_fire": {
        "deny": [_plain("coordinator-invoke engine_ask.submit", agent_id="deadbeef0123")],
        "allow": [_plain("coordinator-invoke engine_ask.submit"), _plain("git status", agent_id="deadbeef0123")],
    },
    _G + "refuse_unrecordable_detached_spawn": {
        "deny": [_plain("nohup $CMD &")],
        "allow": [_ALLOW_LS, _plain("nohup sleep 1 &")],
    },
    _G + "block_approval_sentinel_creation": {
        "deny": [_floored("touch .coordinator-doctrine-edit-approved")],
        "allow": [_floored("git status && ls -la"), _floored("touch unrelated.txt")],
    },
    _G + "block_dev_repo_sentinel_removal": {
        "deny": [_plain("rm .coordinator-dev-repo"), _plain("git rm .coordinator-dev-repo")],
        "allow": [_ALLOW_LS, _plain("rm unrelated.txt")],
    },
    _G + "block_drive_root_new_dir_bash_write": {
        "deny": [_under_root("mkdir {top}", drive=True)],
        "allow": [
            _under_root("mkdir {top}", drive=True, existing=True),
            _under_root("mkdir -p {top}", drive=True, descendant=True, existing=True),
        ],
    },
    _G + "block_editor_kill_by_name": {
        "deny": [_plain("taskkill /IM UnrealEditor.exe /F")],
        "allow": [_plain("echo hi")],
    },
    _G + "block_external_workspace_vcs_write": {
        "deny": [_external_workspace("git commit -m x", inside=True)],
        "allow": [_external_workspace("git commit -m x", inside=False), _external_workspace("git status", inside=True)],
    },
    _G + "block_noncanonical_branch_creation": {
        "deny": [_hazard_repo("git checkout -b foo", hazard=True)],
        "allow": [_hazard_repo("git checkout -b foo", hazard=False), _hazard_repo("git status", hazard=True)],
    },
    _G + "block_perforce_submit": {
        "deny": [_p4_policy("p4 submit -d x", armed=True)],
        "allow": [_p4_policy("p4 submit -d x", armed=False), _p4_policy("p4 sync", armed=True)],
    },
    _G + "block_push_pr_non_owned_remote": {
        "deny": [_push("git push upstream main")],
        "allow": [_push("git push origin main"), _push("git status")],
    },
    _G + "block_reviewer_bash_outside_allowlist": {
        "deny": [_identity_stubbed("block_reviewer_bash_outside_allowlist", "rm -rf /", "coordinator:code-reviewer")],
        "allow": [_identity_stubbed("block_reviewer_bash_outside_allowlist", "rm -rf /", "coordinator:enricher")],
    },
    _G + "block_stash_destruction": {
        "deny": [_plain("git stash drop")],
        "allow": [_plain("ls")],
    },
    _G + "block_subagent_commit": {
        "deny": [_plain("git commit -m x", agent_id="a1", agent_type="general-purpose")],
        "allow": [_plain("git commit -m x"), _plain("git status", agent_id="a1", agent_type="general-purpose")],
    },
    _G + "block_whole_filesystem_scan": {
        "deny": [_plain("find / -name foo")],
        "allow": [_plain("ls")],
    },
    _G + "block_worktree_creation": {
        "deny": [_plain("git worktree add ../x")],
        "allow": [_plain("ls")],
    },
    _G + "check_raw_pid_liveness": {
        "deny": [_plain("kill -0 1234")],
        "allow": [_plain("ls")],
    },
    _G + "check_test_suite_invocation": {
        "deny": [_plain("pytest")],
        "allow": [_plain("ls")],
    },
    _G + "guard_recursive_grep_repo_root": {
        "deny": [_in_work_tree("grep -rn needle .")],
        "allow": [_in_work_tree("grep needle file.txt"), _in_work_tree("git status")],
    },
    _G + "guard_self_clone_into_repo": {
        "deny": [_in_work_tree("git clone https://example.invalid/x.git sub/x")],
        "allow": [_in_work_tree("git clone https://example.invalid/x.git scratch/x"), _in_work_tree("git status")],
    },
    _G + "guard_msys_ps_wait": {
        "deny": [
            _in_work_tree(
                "until ! ps -ef | grep -q runner; do sleep 5; done",
                module="guard_msys_ps_wait",
                platform="win32",
            )
        ],
        "allow": [
            _in_work_tree("ps -ef | grep runner", module="guard_msys_ps_wait", platform="win32"),
            _in_work_tree(
                "until ! ps -ef | grep -q runner; do sleep 5; done",
                module="guard_msys_ps_wait",
                platform="linux",
            ),
        ],
    },
    _G + "guard_codex_exec_windows_sandbox": {
        "deny": [
            _in_work_tree("codex exec --json x", module="guard_codex_exec_windows_sandbox", platform="win32")
        ],
        "allow": [
            _in_work_tree(
                'codex exec -c windows.sandbox="unelevated" --json x',
                module="guard_codex_exec_windows_sandbox",
                platform="win32",
            ),
            _in_work_tree("codex exec --json x", module="guard_codex_exec_windows_sandbox", platform="linux"),
        ],
    },
    _G + "guard_deploy_dirty_tree": {
        "deny": [_deploy(["peer.txt"])],
        "allow": [_deploy([]), _plain("git status")],
    },
    _G + "guard_disk_fill": {
        "deny": [_disk("cp -r big dst", free=10 * _GiB), _disk("dd if=/dev/zero of=out.img bs=1M count=100", free=10 * _GiB)],
        "allow": [_disk("cp -r big dst", free=90 * _GiB), _disk("ls", free=10 * _GiB)],
    },
    _G + "guard_doctrine_surface_bash_write": {
        "deny": [_doctrine_surface("echo x > state/sizings/foo.yaml")],
        "allow": [_doctrine_surface("git status && ls -la"), _doctrine_surface("echo x > scratch/notes.txt")],
    },
    _G + "guard_heavy_command_admission": {
        "deny": [_heavy_identity("tsc --noEmit", agent_id="deadbeef0123")],
        "allow": [_heavy_identity("git status", agent_id=None), _heavy_identity("git status", agent_id="deadbeef0123")],
    },
    _G + "guard_ue_automation_nullrhi": {
        "deny": [_plain('UnrealEditor-Cmd.exe proj.uproject -ExecCmds="Automation RunTests Foo"')],
        "allow": [
            _plain('UnrealEditor-Cmd.exe proj.uproject -ExecCmds="Automation RunTests Foo" -nullrhi'),
            _plain('UnrealEditor-Cmd.exe proj.uproject -ExecCmds="Automation RunTests Foo" --render-reason screenshots'),
        ],
    },
    _G + "guard_uncapped_pytest_plugin": {
        "deny": [_plain("pytest -p evilplug tests/")],
        "allow": [
            _plain("pytest -p no:cacheprovider tests/"),
            _plain("python -m coordinator_core.testing.scoped_pytest --allow t -- -p evilplug"),
        ],
    },
    _G + "guard_subagent_heavy_ue_launch": {
        "deny": [_plain("UnrealEditor-Cmd.exe proj.uproject -run=Foo", agent_id="agent-abc123")],
        "allow": [
            _plain("UnrealEditor-Cmd.exe proj.uproject -run=Foo"),
            _plain("grep -n UnrealBuildTool foo.txt", agent_id="agent-abc123"),
        ],
    },
    _G + "p4_verb_fence": {
        "deny": [_p4_gated("p4 submit -d x", gated=True)],
        "allow": [_p4_gated("p4 submit -d x", gated=False), _p4_gated("ls", gated=True)],
    },
}
