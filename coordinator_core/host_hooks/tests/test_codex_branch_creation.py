"""Codex sessions are refused non-day-branch creation (local and pushed) at the host shim, warm engine or not."""
from __future__ import annotations

import subprocess
import pytest

from coordinator_core.host_hooks import branch_creation, shim
from coordinator_core.testing import git_setup

DAY = "example-operator/machine-a/2026-11-20"


@pytest.fixture(autouse=True)
def no_engine(monkeypatch):
    # Engine dial misses: the degrade path that used to leave a Codex session with no signal.
    monkeypatch.setattr(shim, "_budgeted", lambda request, budget: (None, True))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "refs" / "remotes" / "origin" / "example-operator" / "machine-a").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/%s\n" % DAY)
    (root / ".git" / "config").write_text("[core]\n")
    (root / ".git" / "refs" / "remotes" / "origin" / "main").write_text("x\n")
    (root / ".git" / "refs" / "remotes" / "origin" / "example-operator" / "machine-a" / "2026-11-20").write_text("x\n")
    (root / ".coordinator-local").mkdir()
    return root


def _run(cwd, command, host="codex"):
    return shim.decide(host, {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "exec_command",
                              "tool_input": {"command": command}, "cwd": str(cwd)})


def _denied(out) -> bool:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("command", [
    "git checkout -b example-operator/machine-a/codex-grant-alias",
    "git switch -c topic",
    "git -C . branch topic",
    "cd x && git checkout -B example-operator/machine-a/windows-verify-xs",
    "git push -u origin topic-y",
    "git push origin HEAD:refs/heads/new-topic",
    "git push origin example-operator/machine-a/topic:example-operator/machine-a/topic",
])
def test_codex_creation_is_denied(repo, command):
    assert _denied(_run(repo, command))


@pytest.mark.parametrize("command", [
    "git checkout -b %s" % "example-operator/machine-a/2026-11-21",
    "git checkout -b release/1.0",
    "git switch main",
    "git branch -d old",
    "git branch --list",
    "git push",
    "git push origin %s" % DAY,
    "git push origin HEAD:refs/heads/main",
    "git status",
])
def test_codex_ordinary_work_passes(repo, command):
    assert not _denied(_run(repo, command))


def test_pushing_an_existing_tag_by_bare_name_passes(repo):
    (repo / ".git" / "refs" / "tags").mkdir(parents=True)
    (repo / ".git" / "refs" / "tags" / "v1.0").write_text("x\n")
    assert not _denied(_run(repo, "git push origin v1.0"))
    assert _denied(_run(repo, "git push origin v2.0"))


def test_foreign_repo_is_never_judged(repo):
    (repo / ".coordinator-local").rmdir()
    assert not _denied(_run(repo, "git checkout -b topic"))


def test_claude_hosts_are_untouched(repo):
    from coordinator_core.host_hooks import branch_creation  # noqa: F401
    out = _run(repo, "git checkout -b topic", host="grok")
    assert not _denied(out)


@pytest.mark.parametrize("key", ["command", "cmd"])
def test_every_codex_command_shape_reaches_the_shared_chain(repo, monkeypatch, key):
    """Live Codex denied through the shared chain with `command` (rollout 01a1f58c, guard-heavy-command-admission);
    the exec_command schema names `cmd`. Both must reach the full chain (worktree-creation deny), not just the branch check."""
    out = shim.decide("codex", {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "exec_command",
                                "tool_input": {key: "git worktree add ../wt-x HEAD"}, "cwd": str(repo)})
    assert _denied(out)


def _clone(path, with_marker=True):
    import subprocess

    path.mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if with_marker:
        (path / ".coordinator-local").mkdir()
    return path


def test_command_cwd_not_session_root_decides_the_repo(repo, tmp_path):
    foreign = _clone(tmp_path / "fresh-clone", with_marker=False)
    assert not _denied(_run(repo, "cd %s && git push origin topic-y" % foreign))
    assert not _denied(_run(repo, "git -C %s push origin topic-y" % foreign))
    assert _denied(_run(foreign, "cd %s && git push origin topic-y" % repo))
    assert _denied(_run(foreign, "git -C %s checkout -b topic" % repo))


def _mirror_registry(monkeypatch, dests):
    from coordinator_core.bash_guards import block_noncanonical_branch_creation as bash_guard

    monkeypatch.setattr(bash_guard, "_registered_publish_dests", lambda: [str(d) for d in dests])
    monkeypatch.setattr(bash_guard, "resolve_git_root", lambda cwd=None: str(cwd))


def test_candidate_admitted_in_publish_mirror_and_sharing_clone(repo, tmp_path, monkeypatch):
    import subprocess

    url = "https://example.invalid/pub.git"
    mirror = _clone(tmp_path / "mirror")
    clone = _clone(tmp_path / "clone")
    for path in (mirror, clone):
        git_setup.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _mirror_registry(monkeypatch, [mirror])
    for where in (mirror, clone):
        assert not _denied(_run(repo, "cd %s && git push origin HEAD:refs/heads/candidate" % where))
        assert not _denied(_run(where, "git switch -c candidate"))
    assert _denied(_run(clone, "git push origin topic-y"))


def test_candidate_admitted_from_published_engine_shape_via_doe_repo_setup(repo, tmp_path, monkeypatch):
    import subprocess
    from coordinator_core.bash_guards import block_noncanonical_branch_creation as bash_guard

    engine = tmp_path / "engine" / "coordinator_core" / "bash_guards"
    engine.mkdir(parents=True)
    assert not (engine.parents[1] / "setup").exists()
    monkeypatch.setattr(bash_guard, "__file__", str(engine / "block_noncanonical_branch_creation.py"))
    mirror = _clone(tmp_path / "agent-coordinator")
    git_setup.run(["git", "-C", str(mirror), "remote", "add", "origin",
                    "https://github.com/example/agent-coordinator.git"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    clone = _clone(tmp_path / "release-clone")
    git_setup.run(["git", "-C", str(clone), "remote", "add", "origin",
                    "git@github.com:Example/agent-coordinator"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ordinary = _clone(tmp_path / "work")
    git_setup.run(["git", "-C", str(ordinary), "remote", "add", "origin",
                    "https://github.com/example/unrelated.git"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    doe = tmp_path / "coordinator-content-repo"
    (doe / "setup").mkdir(parents=True)
    (doe / "setup" / "publish-targets.portable").write_text(
        "agent-coordinator|flat-mirror|dist|%s|\n" % mirror)
    monkeypatch.delenv("PORTABLE_TARGETS_FILE", raising=False)
    monkeypatch.setattr(bash_guard, "_machine_local_registry", lambda: {"repos.content_root": str(doe)})
    monkeypatch.setattr(bash_guard, "resolve_git_root", lambda cwd=None: str(cwd))
    assert str(mirror) in bash_guard._registered_publish_dests()
    assert not _denied(_run(clone, "git push origin HEAD:refs/heads/candidate"))
    assert _denied(_run(clone, "git push origin topic-y"))
    assert _denied(_run(ordinary, "git push origin HEAD:refs/heads/candidate"))


def test_candidate_still_refused_in_ordinary_repo(repo, tmp_path, monkeypatch):
    import subprocess

    mirror = _clone(tmp_path / "mirror")
    git_setup.run(["git", "-C", str(mirror), "remote", "add", "origin", "https://example.invalid/pub.git"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ordinary = _clone(tmp_path / "work")
    git_setup.run(["git", "-C", str(ordinary), "remote", "add", "origin", "https://example.invalid/other.git"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _mirror_registry(monkeypatch, [mirror])
    assert _denied(_run(ordinary, "git push origin HEAD:refs/heads/candidate"))
    assert _denied(_run(repo, "git -C %s checkout -b candidate" % ordinary))
    _mirror_registry(monkeypatch, [])
    assert _denied(_run(mirror, "git push origin HEAD:refs/heads/candidate"))


def test_a_backslash_is_part_of_a_powershell_path() -> None:
    assert branch_creation._words(r"cd C:\work\repo", "PowerShell") == ["cd", r"C:\work\repo"]
    assert branch_creation._words(r"cd my\ repo # x", "Bash") == ["cd", "my repo", "#", "x"]
