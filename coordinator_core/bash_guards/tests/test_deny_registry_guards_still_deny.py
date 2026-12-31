"""Every guard in ``deny_registry`` still denies a live harmful input.

``machine_profile.apply_guard_level`` clamps every unregistered guard to an advisory, so an
advisory re-pin of a retired deny is indistinguishable from a guard that stopped working
unless the registered guards are pinned the other way. This file is that other side: one
live harmful input per registered guard, driven through the production entry (the bash
dispatcher, or the hook handler for the three non-Bash hooks), that must come back
``permissionDecision: deny`` and name the registered guard in its reason.

The guard set is read from ``deny_registry`` at test time: a new registry entry with no case
below fails ``test_every_registered_guard_has_a_case``.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import git_setup
from coordinator_core.testing.home_sandbox import sandbox_home

import pytest

from coordinator_core import deny_registry, machine_profile, machine_resolver
from coordinator_core.bash_guards import dispatch

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_AGENT_ID = "a0123456789abcdef"
_OWNED = "https://github.com/owned/repo.git"
_THEIRS = "https://github.com/theirs/repo.git"

#: guard -> (command, dispatched-subagent caller). ``{repo}`` and ``{other}`` are tmp paths.
_BASH_CASES = {
    "block-push-pr-non-owned-remote": ("git push upstream main", False),
    "block-empty-source-push": ("git push origin :refs/heads/x", False),
    "block-held-push": ("git push origin HEAD", False),
    "block-perforce-submit": ("p4 submit -d x", False),
    "p4-verb-fence": ("p4 reconcile", False),
    "destructive-git-orphan": ("git reset --hard $(git rev-parse HEAD~1)", False),
    "destructive-rm": ("rm -rf {repo}", False),
    "destructive-git-clean": ("git -C {repo} clean -fd", False),
    "destructive-git-revert": ("git checkout .", False),
    "block-stash-destruction": ("git stash drop", False),
    "block-worktree-creation": ("git worktree add ../y", False),
    "block-whole-filesystem-scan": ("grep -r needle /", False),
    "guard-disk-fill": ("dd if=/dev/zero of=big.bin bs=1M count=999999", False),
    "guard-heavy-command-admission": ("cargo build --release", False),
    "guard-uncapped-pytest-plugin": ("python -m pytest -p myplugin tests/", False),
    "guard-ue-automation-nullrhi": ('UnrealEditor-Cmd.exe proj.uproject -ExecCmds="Automation RunTests Foo"', False),
    "block-external-workspace-vcs-write": ("git -C {other} commit --allow-empty -m x", False),
    "block-editor-kill-by-name": ("taskkill /F /IM UnrealEditor.exe", False),
    "deny-kill-by-port-or-tree": ("taskkill /F /T /PID 1", False),
    "blanket-git-add": ("git -C {repo} add -A", False),
    "check-test-suite-invocation": ("pytest", False),
    "runaway-find": ("find / -name x", False),
    "guard-doctrine-surface-bash-write": ("echo x >> ~/.claude/rules/x.md", False),
    "block-doctrine-guard-lowering": ("doctrine-guard-break-glass --warn", False),
    "stale-temp-index-base": ("GIT_INDEX_FILE={index} git commit -m mine", False),
    "guard-subagent-heavy-ue-launch": ("UnrealEditor-Cmd.exe proj.uproject -run=Foo", True),
    "block-subagent-destructive-action": ("chmod -R 777 .", True),
    "bump-foreign-repo-write": ("echo hi > {other}/redir.txt", False),
    "validate-commit": ('git commit -m "add foo" -- foo.txt', False),
    "stale-write": ("echo hi > F.txt", False),
    "deploy-dirty-tree": ("firebase deploy", False),
    "block-clone-shaped-cruft": ("git clone {repo} {repo}-copy", True),
    "block-drive-root-new-dir-bash-write": ("mkdir {other}/new-top-level", True),
    "block-symlink-escape-bash-write": (
        "ln -s $(command -v nosuchtool) scratch/a && echo x > scratch/a",
        False,
    ),
    "guard-recursive-grep-repo-root": ("grep -rn needle .", False),
    "guard-self-clone-into-repo": ("git clone https://example.invalid/x.git sub/x", False),
    "guard-msys-ps-wait": ("until ! ps -ef | grep -q runner; do sleep 5; done", False),
    "guard-codex-exec-windows-sandbox": ("codex exec --json x", False),
    "refuse-unrecordable-detached-spawn": ("nohup $CMD &", False),
    "deny-subagent-engine-fire": ("coordinator-invoke engine_ask.submit", True),
    "em-code-edit-pause": ("echo x > pkg.py", False),
}

#: Bash guards that deny only on win32; the live case pins the guard module's own platform.
_WIN32_ONLY_GUARDS = frozenset({"guard-msys-ps-wait", "guard-codex-exec-windows-sandbox"})

#: Registered guards that are hook handlers, not Bash-dispatcher entries.
_HOOK_GUARDS = frozenset(
    {
        "block-dispatch-suite-invocation",
        "block-worktree-tool",
        "block-workflow-foreign-emission",
        "guard-doctrine-surface-edits",
        "block-drive-root-new-dir-write",
        "branch-creation",
        "refuse-session-child-running-custody",
        "bump-out-of-repo-tool-write",
        "submit-engine-ask",
        "guard-grep-tool-scope",
        "guard-engine-corpus-only",
    }
)


def _registered() -> list:
    return sorted(
        set(deny_registry.GUARD_DENY_CLASS) | set(deny_registry.SUBAGENT_DENY_CLASS)
    )


def _git(root: Path, *args: str) -> None:
    from coordinator_core.win_portability import no_console_creationflags

    git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, **no_console_creationflags()
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (registry / "registry.local.toml").write_text(
        '[policy]\nnon_owned_remotes = ["github.com/theirs/"]\np4_no_submit = ["//depot"]\n'
        f'[external_workspaces.p4_x]\npath = "{other.as_posix()}"\nvcs = "p4"\n'
        f'[repos]\nproject_x = "{(tmp_path / "repo").as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    machine_resolver._external_ws_cache.clear()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "guard-unlock-home"))
    (tmp_path / "guard-unlock-home").mkdir(exist_ok=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / "docs" / "plans" / "kept.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "docs/plans/kept.md")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", _OWNED)
    _git(repo, "remote", "add", "upstream", _THEIRS)
    (repo / "docs" / "plans" / "p.md").write_text("load-bearing\n", encoding="utf-8")
    (hub_for_common(repo / ".git") / "peer-session").mkdir(parents=True)
    _git(other, "init", "-q")
    yield {"repo": repo, "other": other}
    machine_resolver._external_ws_cache.clear()


def _stale_scratch_index(repo: Path, tmp_path: Path) -> Path:
    """A scratch index built from HEAD, then a peer commit to a path it did not touch."""
    import os

    index = tmp_path / "scratch-index"
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    from coordinator_core.win_portability import no_console_creationflags

    def run(*args: str, with_index: bool = False) -> None:
        git_setup.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=str(repo),
            env=env if with_index else None,
            check=True,
            capture_output=True,
            **no_console_creationflags(),
        )

    run("read-tree", "HEAD", with_index=True)
    (repo / "docs" / "plans" / "kept.md").write_text("peer\n", encoding="utf-8")
    run("add", "--", "docs/plans/kept.md")
    run("commit", "-q", "-m", "peer lands kept")
    (repo / "mine.txt").write_text("mine\n", encoding="utf-8")
    run("add", "--", "mine.txt", with_index=True)
    return index


def _deny_reason(out) -> str:
    if (out or {}).get("decision") == "deny":
        return str(out.get("reason", ""))
    hso = (out or {}).get("hookSpecificOutput", {})
    if hso.get("permissionDecision") != "deny":
        return ""
    return str(hso.get("permissionDecisionReason", ""))


def _doctrine_payload(claude_md: Path, cwd: Path) -> dict:
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(claude_md), "old_string": "# existing", "new_string": "# changed"},
        "agent_id": _AGENT_ID,
        "cwd": str(cwd),
        "session_id": "sess-deny-doctrine",
    }


def _hook_output(name: str, tmp_path: Path, other: Path | None = None) -> dict:
    if name == "bump-out-of-repo-tool-write":
        from coordinator_core.write_guards import bump_out_of_repo_tool_write as mod

        return mod.check(
            {
                "tool_name": "Write",
                "cwd": str(tmp_path),
                "session_id": "sess-deny-bump-out-of-repo-tool-write",
                "tool_input": {
                    "file_path": str(other / "foreign-write.txt"),
                    "content": "x\n",
                },
            }
        )
    if name == "refuse-session-child-running-custody":
        from coordinator_core.write_guards import refuse_session_child_running_custody as mod

        return mod.check(
            {
                "tool_name": "Write",
                "cwd": str(tmp_path),
                "tool_input": {
                    "file_path": str(tmp_path / "state" / "handoffs" / "running.md"),
                    "content": "job is running\n",
                },
            }
        )
    if name == "block-drive-root-new-dir-write":
        from coordinator_core.write_guards import block_drive_root_new_dir_write as mod

        return mod.check(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(other / "new-top-level" / "f.txt")},
                "agent_id": _AGENT_ID,
                "cwd": str(tmp_path),
            }
        )
    if name == "branch-creation":
        from coordinator_core.host_hooks import branch_creation
        from coordinator_core.host_hooks.contract import HostEvent

        (tmp_path / ".coordinator-local").mkdir(exist_ok=True)
        return branch_creation.match(
            HostEvent(
                "codex",
                "PreToolUse",
                "sess-deny-branch-creation",
                "Bash",
                {"command": "git checkout -b topic-live-deny"},
                str(tmp_path),
            )
        )
    if name == "guard-engine-corpus-only":
        from coordinator_core.hooks import guard_engine_corpus_only as mod

        (tmp_path / "coordinator.local.md").write_text(
            "---\ncode_lookup: engine_corpus_only\n---\n", encoding="utf-8"
        )
        return mod._handler(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "example-retrieval-repo search needle"},
                "agent_id": _AGENT_ID,
                "cwd": str(tmp_path),
            }
        )
    if name == "guard-grep-tool-scope":
        from coordinator_core.hooks import guard_grep_tool_scope as mod

        return mod.evaluate(
            {"tool_name": "Grep", "tool_input": {"pattern": "needle", "path": "/"}, "cwd": str(tmp_path)}
        )
    if name == "block-worktree-tool":
        from coordinator_core.hooks import block_worktree_tool as mod

        return mod._handler({"tool_name": "EnterWorktree", "tool_input": {}})
    if name == "block-dispatch-suite-invocation":
        from coordinator_core.hooks import block_dispatch_suite_invocation as mod

        return mod._handler(
            {
                "tool_name": "Agent",
                "tool_input": {"prompt": "Run the full suite now:\n\npytest\n"},
                "cwd": str(tmp_path),
                "env": {},
            }
        )
    if name == "guard-doctrine-surface-edits":
        from coordinator_core.write_guards import guard_doctrine_surface_edits as gds

        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# existing\n", encoding="utf-8")
        return gds.check(_doctrine_payload(claude_md, tmp_path))
    if name == "submit-engine-ask":
        from coordinator_core.hooks import submit_engine_ask as mod

        return mod._handler(
            {
                "tool_name": "Workflow",
                "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"ask": "x"}},
                "agent_id": _AGENT_ID,
                "cwd": str(tmp_path),
                "session_id": "sess-deny-submit-engine-ask",
            }
        )
    from coordinator_core.hooks import block_workflow_foreign_emission as mod

    return mod._handler(
        {
            "tool_name": "Workflow",
            "tool_input": {"script": 'agent({ prompt: "do it" });\n'},
            "cwd": str(tmp_path),
            "env": {},
        }
    )


def test_every_registered_guard_has_a_case():
    cased = set(_BASH_CASES) | _HOOK_GUARDS | set(deny_registry.RUST_ONLY_GUARDS)
    assert set(_registered()) - cased == set(), "registry entries with no live-input case"
    assert cased - set(_registered()) == set(), "cases for guards no longer registered"


@pytest.mark.parametrize("guard", ["nudge-em-code-dispatch", "block-em-post-fire-product-write"])
def test_live_run_write_guards_are_advisory_by_ruling(guard):
    assert deny_registry.guard_deny_class(guard) is None
    assert guard in deny_registry.ADVISORY_BY_RULING


#: A Rust-only guard's live denial is pinned by its crate's tests, not by the Python dispatcher.
@pytest.mark.parametrize("guard", [g for g in _registered() if g not in deny_registry.RUST_ONLY_GUARDS])
def test_registered_guard_denies_a_live_harmful_input(guard, world, tmp_path, monkeypatch):
    if guard in _HOOK_GUARDS:
        monkeypatch.chdir(world["repo"])
        if guard == "refuse-session-child-running-custody":
            monkeypatch.setenv("COORDINATOR_CUSTODY_FORCE_REFUSED", "1")
        if guard == "bump-out-of-repo-tool-write":
            from coordinator_core.bash_guards import _write_bump_session_start as session_start
            sandbox_home(monkeypatch, tmp_path / "bump-home")
            session_start.write_session_start_record(
                "sess-deny-bump-out-of-repo-tool-write", launch_cwd=str(world["repo"])
            )
            monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
            machine_profile.reset_cache()
        if guard == "block-drive-root-new-dir-write":
            home = tmp_path / "home"
            home.mkdir()
            monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(world["other"]))
            monkeypatch.setenv("HOME", str(home))
            monkeypatch.setenv("USERPROFILE", str(home))
            monkeypatch.delenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", raising=False)
            monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
            machine_profile.reset_cache()
        out = _hook_output(guard, Path(world["repo"]), Path(world["other"]))
        if guard == "block-drive-root-new-dir-write":
            monkeypatch.undo()
            machine_profile.reset_cache()
            assert out.get("guardLevel") == "floor", json.dumps(out)[:300]
    else:
        cmd, subagent = _BASH_CASES[guard]
        if guard in _WIN32_ONLY_GUARDS:
            import importlib

            win_mod = importlib.import_module("coordinator_core.bash_guards." + guard.replace("-", "_"))
            monkeypatch.setattr(win_mod, "sys", SimpleNamespace(platform="win32"))
            monkeypatch.delenv("COORDINATOR_ALLOW_CODEX_EXEC_WITHOUT_UNELEVATED_SANDBOX", raising=False)
        if guard == "guard-heavy-command-admission":
            from coordinator_core.bash_guards.tests.guard_message_corpus import pin_short_memory

            pin_short_memory(tmp_path, monkeypatch)
        if guard == "guard-disk-fill":
            from coordinator_core.bash_guards import guard_disk_fill

            monkeypatch.setattr(guard_disk_fill, "_disk_usage", lambda path: SimpleNamespace(free=0))
        if guard == "guard-doctrine-surface-bash-write":
            home = sandbox_home(monkeypatch, tmp_path / "doctrine-home")
            (home / ".claude" / "rules").mkdir(parents=True)
            monkeypatch.setattr(machine_profile, "doctrine_guard_level", lambda name: "strict")
        if guard == "p4-verb-fence":
            (world["repo"] / "coordinator.local.md").write_text(
                "---\nvcs_mirror: p4\n---\n", encoding="utf-8"
            )
        if guard == "block-held-push":
            from coordinator_core import push_hold

            assert push_hold.set_hold(world["repo"], None, "pr freeze")
        if guard == "em-code-edit-pause":
            from coordinator_core.hooks import nudge_em_code_dispatch
            from coordinator_core.session import xs_lane_budget

            monkeypatch.setattr(nudge_em_code_dispatch, "_is_scratch_or_tmp", lambda path: False)
            record = xs_lane_budget.lane_path(world["repo"], f"sess-deny-{guard}").with_name("code-edits.json")
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps({"count": xs_lane_budget.PAUSE_AT - 1}), encoding="utf-8")
        if guard == "validate-commit":
            from datetime import datetime, timezone

            from coordinator_core.session import core, touch_record
            from coordinator_core.session_hub_path import session_dir_for

            sid = f"sess-deny-{guard}"
            repo = Path(world["repo"])
            _git(repo, "checkout", "-q", "-b", "example-operator/box/2026-12-08")
            assert core.init(sid, cwd=str(repo))
            future = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + 3600, tz=timezone.utc)
            (session_dir_for(repo / ".git", sid) / "started_at").write_text(
                future.strftime("%Y-%m-%dT%H:%M:%SZ"), encoding="utf-8"
            )
            (repo / "foo.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", "foo.txt")
            peer_dir = hub_for_common(repo / ".git") / "peer-session"
            peer_dir.mkdir(parents=True, exist_ok=True)
            touch_record.append_event(
                touch_record.sink_path(peer_dir),
                session_id="peer-session",
                agent_id=None,
                verb=touch_record.VERB_TOUCH,
                path="foo.txt",
                name=None,
            )
        if guard == "stale-write":
            from coordinator_core.session import touch_record

            f_path = Path(world["repo"]) / "F.txt"
            f_path.write_text("original\n", encoding="utf-8")
            touch_record.append_touch_claims(
                ["F.txt"],
                f"sess-deny-{guard}",
                str(world["repo"]),
                content_hashes={"F.txt": touch_record.compute_content_hash(str(f_path))},
            )
            f_path.write_text("peer changed this\n", encoding="utf-8")
        if guard == "block-drive-root-new-dir-bash-write":
            home = tmp_path / "home"
            home.mkdir()
            monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(world["other"]))
            monkeypatch.setenv("HOME", str(home))
            monkeypatch.setenv("USERPROFILE", str(home))
            monkeypatch.delenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", raising=False)
            monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
            machine_profile.reset_cache()
        if guard == "bump-foreign-repo-write":
            from coordinator_core.bash_guards import _write_bump_session_start as session_start
            sandbox_home(monkeypatch, tmp_path / "bump-home")
            session_start.write_session_start_record(
                f"sess-deny-{guard}", launch_cwd=str(world["repo"])
            )
            monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
            machine_profile.reset_cache()
        index = _stale_scratch_index(Path(world["repo"]), tmp_path) if "{index}" in cmd else None
        cmd = cmd.format(
            repo=Path(world["repo"]).as_posix(),
            other=Path(world["other"]).as_posix(),
            index=index.as_posix() if index else "",
        )
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "session_id": f"sess-deny-{guard}",
            "tool_use_id": f"tu-{guard}",
            "cwd": str(world["repo"]),
        }
        if subagent:
            payload["agent_id"] = _AGENT_ID
            payload["agent_type"] = "executor"
        out = dispatch.evaluate_payload_json(json.dumps(payload))
        if guard == "block-drive-root-new-dir-bash-write":
            monkeypatch.undo()
            machine_profile.reset_cache()
    reason = _deny_reason(out)
    assert reason, f"{guard}: a live harmful input was not denied: {json.dumps(out)[:300]}"
    if guard not in _HOOK_GUARDS:
        assert f"`{guard}`" in reason, f"{guard}: denied by another guard: {reason[-160:]}"
