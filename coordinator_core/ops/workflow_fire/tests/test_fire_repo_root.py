
from __future__ import annotations

import subprocess

import pytest
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.testing import git_setup


def _git_init(repo_dir) -> None:
    cnw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run(["git", "init", "-q", str(repo_dir)], check=True, creationflags=cnw)
    git_setup.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        creationflags=cnw,
    )
    git_setup.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "test"],
        check=True,
        creationflags=cnw,
    )


@pytest.fixture
def wrong_repo(tmp_path: Path) -> Path:
    wrong_dir = tmp_path / "wrong-repo"
    wrong_dir.mkdir()
    _git_init(wrong_dir)
    return wrong_dir


@pytest.fixture
def target_repo(tmp_path: Path) -> Path:
    target_dir = tmp_path / "target-repo"
    target_dir.mkdir()
    _git_init(target_dir)
    return target_dir


@pytest.fixture
def script(target_repo):
    p = target_repo / "workflow.mjs"
    p.write_text("// emitted workflow\n", encoding="utf-8")
    return p


def _fail_if_spawned(*args, **kwargs):
    raise AssertionError(
        "fire_workflow spawned a child before the repo-root containment "
        "check ran -- the refusal must happen at fire time, before Popen"
    )


class _ScriptOutsideRepoRootError_direct_unit_check:
    pass


def test_assert_script_under_repo_root_passes_when_script_is_under_root(script, target_repo) -> None:
    fire._assert_script_under_repo_root(script, str(target_repo))


def test_assert_script_under_repo_root_refuses_when_script_lives_elsewhere(script, wrong_repo) -> None:
    with pytest.raises(fire.ScriptOutsideRepoRootError):
        fire._assert_script_under_repo_root(script, str(wrong_repo))


def test_fire_workflow_refuses_before_spawn_when_explicit_cwd_is_wrong_tree(
    monkeypatch: pytest.MonkeyPatch, script, wrong_repo
) -> None:
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": "/plugins/coordinator")
    monkeypatch.setattr(fire.subprocess, "Popen", _fail_if_spawned)

    with pytest.raises(fire.ScriptOutsideRepoRootError):
        fire.fire_workflow(str(script), cwd=str(wrong_repo))


def _fake_spawn(monkeypatch) -> None:
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": "/plugins/coordinator")

    class _FakePopen:
        def __init__(self, *a, **k) -> None:
            self.pid = 4242

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)


def test_fire_workflow_with_dotgit_cwd_fires_against_worktree_root(monkeypatch: pytest.MonkeyPatch, script, target_repo) -> None:
    import os

    _fake_spawn(monkeypatch)
    record = fire.fire_workflow(str(script), cwd=str(target_repo / ".git"))
    assert os.path.realpath(record["repo_root"]) == os.path.realpath(str(target_repo))


def test_fire_workflow_dotgit_of_unrelated_repo_still_refused(monkeypatch: pytest.MonkeyPatch, script, wrong_repo) -> None:
    monkeypatch.setattr(fire.subprocess, "Popen", _fail_if_spawned)
    # a .git cwd is discarded, not trusted: the root comes from the script's own tree
    record_root = fire._resolve_target_repo(script, str(wrong_repo / ".git"))
    assert record_root != str(wrong_repo)
    with pytest.raises(fire.ScriptOutsideRepoRootError):
        fire.fire_workflow(str(script), cwd=str(wrong_repo))


def test_fired_child_cwd_is_the_resolved_repo_root_and_relative_paths_resolve_under_it(
    monkeypatch: pytest.MonkeyPatch, script, target_repo, tmp_path: Path
) -> None:
    import os

    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": "/plugins/coordinator")
    seen = {}

    class _CapturePopen:
        def __init__(self, command, **kwargs) -> None:
            seen.update(kwargs)
            self.pid = 4242

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", _CapturePopen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    record = fire.fire_workflow(str(script), cwd=str(target_repo))

    assert os.path.realpath(seen["cwd"]) == os.path.realpath(str(target_repo))
    assert seen["cwd"] == record["repo_root"]
    assert os.path.realpath(os.path.join(seen["cwd"], "state/sizings")) == os.path.realpath(
        str(target_repo / "state" / "sizings")
    )


def test_fire_workflow_records_resolved_repo_root_on_success(monkeypatch: pytest.MonkeyPatch, script, target_repo) -> None:
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda claude_bin="claude": "/plugins/coordinator")

    class _FakePopen:
        def __init__(self, *a, **k) -> None:
            self.pid = 4242

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(fire.time, "sleep", lambda *_: None)

    record = fire.fire_workflow(str(script), cwd=str(target_repo))

    import os

    assert os.path.realpath(record["repo_root"]) == os.path.realpath(str(target_repo))



def test_fire_workflow_relative_script_path_resolves_against_cwd_not_process_cwd(
    monkeypatch: pytest.MonkeyPatch, script, target_repo, tmp_path: Path
) -> None:
    import os

    _fake_spawn(monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    record = fire.fire_workflow(script.name, cwd=str(target_repo))

    assert os.path.realpath(record["script_path"]) == os.path.realpath(str(script))
    assert os.path.realpath(record["repo_root"]) == os.path.realpath(str(target_repo))


def test_fire_workflow_relative_script_path_missing_under_cwd_still_not_found(
    monkeypatch: pytest.MonkeyPatch, target_repo, tmp_path: Path
) -> None:
    monkeypatch.setattr(fire.subprocess, "Popen", _fail_if_spawned)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(fire.ScriptNotFoundError):
        fire.fire_workflow("absent.workflow.mjs", cwd=str(target_repo))


def test_fire_workflow_relative_script_path_escaping_cwd_still_refused(
    monkeypatch: pytest.MonkeyPatch, wrong_repo, target_repo
) -> None:
    monkeypatch.setattr(fire.subprocess, "Popen", _fail_if_spawned)
    (wrong_repo / "other.workflow.mjs").write_text("// x\n", encoding="utf-8")
    with pytest.raises(fire.ScriptOutsideRepoRootError):
        fire.fire_workflow("../wrong-repo/other.workflow.mjs", cwd=str(target_repo))


def test_fire_plan_anchors_relative_script_path_before_drift_guard(
    monkeypatch: pytest.MonkeyPatch, script, target_repo, tmp_path: Path
) -> None:
    from coordinator_core.ops.dispatch_emit.op import FiredDriftError
    from coordinator_core.ops.workflow_fire import op

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    with pytest.raises(FiredDriftError):
        op._fire_plan({"script_path": script.name, "expected": "0" * 64}, target_repo)
    plan = op._fire_plan({"script_path": script.name}, target_repo)
    assert plan["script_path"] == str(target_repo / script.name)
    absolute = op._fire_plan({"script_path": str(script)}, target_repo)
    assert absolute["script_path"] == str(script)
    assert op._fire_plan({"script_path": script.name})["script_path"] == script.name


def test_anchor_script_path_joins_relative_under_cwd(tmp_path: Path) -> None:
    assert fire.anchor_script_path("a/b.js", str(tmp_path)) == str(tmp_path / "a" / "b.js")


def test_anchor_script_path_dotgit_cwd_anchors_at_parent(tmp_path: Path) -> None:
    got = fire.anchor_script_path("a/b.js", str(tmp_path / ".git"))
    assert got == str(tmp_path / "a" / "b.js")


def test_anchor_script_path_absolute_tilde_and_no_cwd_pass_through(tmp_path: Path) -> None:
    absolute = str(tmp_path / "x.js")
    assert fire.anchor_script_path(absolute, str(tmp_path / "other")) == absolute
    assert fire.anchor_script_path("~/x.js", str(tmp_path)) == "~/x.js"
    assert fire.anchor_script_path("a/b.js", None) == "a/b.js"
    assert fire.anchor_script_path("a/b.js", "") == "a/b.js"
