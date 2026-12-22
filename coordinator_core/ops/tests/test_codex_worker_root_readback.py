"""codex.worker_root_readback: the read-only readback selects the root a codex launch would, and writes nothing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.codex_runner import codex_spawn_env as cse
from coordinator_core.ops import codex_worker_root_readback as rb

_REPO = Path(__file__).resolve().parents[3]


def _plugin_root(path: Path) -> Path:
    (path / "skills").mkdir(parents=True)
    (path / "skills" / "codex-core-skills.txt").write_text("# core\nskill0\n", encoding="utf-8")
    return path


def _box(tmp_path: Path, *, breadcrumb: str = "old") -> dict[str, Path]:
    """Registry installs 0.1.13; the CRLF-terminated breadcrumb names the 0.1.10 cache (`old`) or the 0.1.13 cache (`new`)."""
    claude = tmp_path / "claude"
    cache = claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    roots = {"old": _plugin_root(cache / "0.1.10"), "new": _plugin_root(cache / "0.1.13"), "checkout": _plugin_root(tmp_path / "checkout")}
    registry = {"plugins": {"coordinator@agent-coordinator": [{"version": "0.1.13", "installPath": str(roots["new"])}]}}
    (claude / "plugins").mkdir(parents=True, exist_ok=True)
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
    (claude / ".coordinator-plugin-root").write_bytes(str(roots[breadcrumb]).encode() + b"\r\n")
    roots["claude"] = claude
    return roots


def _patched_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: str) -> dict[str, Path]:
    roots = _box(tmp_path, **kw)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(roots["claude"]))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: str(roots["new"]))
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: None)
    monkeypatch.setattr(cse, "check_pwsh_launchable", lambda env: None)
    return roots


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def _same(a: str | None, b: Path) -> bool:
    return a is not None and os.path.normcase(a) == os.path.normcase(str(b))


def test_stale_breadcrumb_is_rejected_with_reason_and_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _patched_box(tmp_path, monkeypatch)
    before = _snapshot(tmp_path)
    out = rb._handler({})
    assert out["ok"] is True and out["rung"] == "installed_cache"
    assert _same(out["root"], roots["new"]) and _same(out["child_claude_plugin_root"], roots["new"])
    rejected = [c for c in out["candidates"] if c["outcome"] == "rejected"]
    assert len(rejected) == 1 and rejected[0]["rung"] == "live_root"
    assert rejected[0]["root"] == str(roots["old"]) and rejected[0]["reason"].startswith("older-than-installed")
    assert _snapshot(tmp_path) == before


def test_crlf_breadcrumb_naming_the_installed_cache_is_read_stripped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _patched_box(tmp_path, monkeypatch, breadcrumb="new")
    raw = (roots["claude"] / ".coordinator-plugin-root").read_bytes()
    assert raw.endswith(b"\r\n")
    out = rb._handler({})
    assert out["rung"] == "live_root" and out["root"] == str(roots["new"]) and "\r" not in out["root"]
    assert out["child_claude_plugin_root"] == str(roots["new"])


def test_fresh_cache_breadcrumb_defers_to_a_configured_checkout_and_reports_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _patched_box(tmp_path, monkeypatch, breadcrumb="new")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: str(roots["checkout"]))
    before = _snapshot(tmp_path)
    out = rb._handler({})
    assert out["ok"] is True and out["rung"] == "content_root"
    assert _same(out["root"], roots["checkout"]) and _same(out["child_claude_plugin_root"], roots["checkout"])
    deferred = [c for c in out["candidates"] if c["outcome"] == "deferred"]
    assert len(deferred) == 1 and deferred[0]["rung"] == "live_root" and deferred[0]["root"] == str(roots["new"])
    assert "configured checkout" in deferred[0]["reason"]
    assert _snapshot(tmp_path) == before


def test_fresh_cache_breadcrumb_without_a_checkout_is_still_the_readback_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _patched_box(tmp_path, monkeypatch, breadcrumb="new")
    out = rb._handler({})
    assert out["rung"] == "live_root" and _same(out["root"], roots["new"])
    assert not any(c["outcome"] == "deferred" for c in out["candidates"])


def test_pin_wins_over_a_stale_ambient_root_the_same_as_a_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_agents as ha

    roots = _patched_box(tmp_path, monkeypatch)
    ambient = {"CLAUDE_PLUGIN_ROOT": str(roots["old"])}
    monkeypatch.setattr(ha, "_environment", lambda: dict(ambient))
    out = rb._handler({"pinned_root": str(roots["checkout"])})
    assert out["ok"] is True and out["rung"] == "plugin_root" and out["root"] == str(roots["checkout"])
    assert out["child_claude_plugin_root"] == str(roots["checkout"])
    assert out["trail"][0].startswith(f"CLAUDE_PLUGIN_ROOT|{roots['old']}|rejected:older-than-installed")

    real = tmp_path / "real-codex"
    real.mkdir()
    env = ha.compose_launch_env("codex")
    _, projection = cse.shape_codex_child_launch(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)}, plugin_root=roots["checkout"])
    assert projection.rung == out["rung"] and projection.root == out["root"]
    assert tuple(out["trail"]) == projection.candidates[: len(out["trail"])]


def test_pin_against_a_trusted_differing_root_is_a_root_split_refusal_equal_to_the_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_agents as ha

    roots = _patched_box(tmp_path, monkeypatch)
    monkeypatch.setattr(ha, "_environment", lambda: {"CLAUDE_PLUGIN_ROOT": str(roots["new"])})
    out = rb._handler({"pinned_root": str(roots["checkout"])})
    assert out["ok"] is False and out["status"] == cse.ROOT_SPLIT and out["child_claude_plugin_root"] is None

    real = tmp_path / "real-codex"
    real.mkdir()
    env = ha.compose_launch_env("codex")
    _, projection = cse.shape_codex_child_launch(env, writable_root=tmp_path / "run", environ={"CODEX_HOME": str(real)}, plugin_root=roots["checkout"])
    assert (projection.status, projection.reason, projection.detail) == (out["status"], out["reason"], out["detail"])
    assert "CLAUDE_PLUGIN_ROOT" not in env


def test_no_resolvable_root_is_the_launchs_typed_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patched_box(tmp_path, monkeypatch)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: "")
    out = rb.readback(child_env={})
    launch = cse.project_core_skills(tmp_path / "home", {}, child_env={})
    assert out["ok"] is False and out["child_claude_plugin_root"] is None
    assert (out["status"], out["reason"]) == (launch.status, launch.reason) == ("unavailable", "plugin-root-missing")
    assert not (tmp_path / "home").exists()


def test_a_resolver_fault_is_the_plugin_root_missing_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(cse, "select_plugin_root", boom)
    out = rb.readback(child_env={})
    assert out["ok"] is False and out["reason"] == "plugin-root-missing" and "resolution failed" in out["detail"]


def _scoped_box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, foreign_newer: bool) -> dict[str, Path]:
    """User cache 0.1.10 plus a project record for `repo` (0.1.12), or a newer record (0.1.20) for another repo."""
    claude = tmp_path / "claude"
    cache = claude / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    roots = {"user": _plugin_root(cache / "0.1.10"), "proj": _plugin_root(cache / "0.1.12"), "newer": _plugin_root(cache / "0.1.20"),
             "repo": tmp_path / "repo", "claude": claude}
    roots["repo"].mkdir()
    user = {"scope": "user", "version": "0.1.10", "installPath": str(roots["user"])}
    if foreign_newer:
        scoped = {"scope": "project", "version": "0.1.20", "installPath": str(roots["newer"]), "projectPath": str(tmp_path / "elsewhere")}
    else:
        scoped = {"scope": "project", "version": "0.1.12", "installPath": str(roots["proj"]), "projectPath": str(roots["repo"])}
    (claude / "plugins").mkdir(parents=True, exist_ok=True)
    (claude / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {"coordinator@agent-coordinator": [user, scoped]}}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(cse, "live_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "installed_cache_plugin_root", lambda env: "")
    monkeypatch.setattr(cse, "installed_plugin_root", lambda: "")
    monkeypatch.setattr(cse, "resolve_content_root_spawn_free", lambda *, environ=None, repo_root=None: None)
    monkeypatch.setattr(cse, "check_pwsh_launchable", lambda env: None)
    return roots


def test_matching_project_record_wins_through_the_handler_the_same_as_the_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_agents as ha

    roots = _scoped_box(tmp_path, monkeypatch, foreign_newer=False)
    monkeypatch.setattr(ha, "_environment", lambda: {"CLAUDE_CONFIG_DIR": str(roots["claude"])})
    out = rb._handler({}, roots["repo"])
    assert out["ok"] is True and out["rung"] == "registry_install" and _same(out["root"], roots["proj"])

    real = tmp_path / "real-codex"
    real.mkdir()
    env = ha.compose_launch_env("codex")
    _, projection = cse.shape_codex_child_launch(env, writable_root=roots["repo"], environ={"CODEX_HOME": str(real)})
    assert (projection.rung, os.path.normcase(projection.root)) == (out["rung"], os.path.normcase(out["root"]))

    monkeypatch.chdir(roots["repo"])
    assert _same(rb._handler({})["root"], roots["proj"])
    assert _same(rb._handler({}, tmp_path)["root"], roots["user"])


def test_nonmatching_newer_project_record_is_neither_selected_nor_ages_the_user_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.workflow_fire import headless_agents as ha

    roots = _scoped_box(tmp_path, monkeypatch, foreign_newer=True)
    monkeypatch.setattr(ha, "_environment", lambda: {"CLAUDE_CONFIG_DIR": str(roots["claude"])})
    out = rb._handler({}, roots["repo"])
    assert out["ok"] is True and out["rung"] == "registry_install" and _same(out["root"], roots["user"])
    assert not any(c["outcome"] == "rejected" for c in out["candidates"])
    assert not any(_same(c["root"], roots["newer"]) for c in out["candidates"])


_COLD = """
import json, sys
loaded_before = "_codex_spawn_env_installer" in sys.modules
{warm}
from coordinator_core.ops import codex_worker_root_readback as rb
out = rb._handler({{}})
print(json.dumps({{"before": loaded_before, "after": "_codex_spawn_env_installer" in sys.modules, "out": out}}))
"""


@pytest.mark.parametrize("warm", [False, True])
def test_cold_and_warm_processes_read_back_without_writing(tmp_path: Path, warm: bool) -> None:
    roots = _box(tmp_path, breadcrumb="new")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    env.update(CLAUDE_CONFIG_DIR=str(roots["claude"]), PYTHONPATH=str(_REPO), PYTHONDONTWRITEBYTECODE="1")
    code = _COLD.format(warm="from coordinator_core.codex_runner import codex_spawn_env as c; c._installer()" if warm else "")
    before = _snapshot(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-c", code], env=env, cwd=str(_REPO), capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    assert got["before"] is False and got["after"] is True
    assert got["out"]["ok"] is True and got["out"]["root"] == str(roots["new"])
    assert _snapshot(tmp_path) == before


def test_op_is_registered_read_only_and_scope_none() -> None:
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
    from coordinator_core.op_scopes import _OP_KEY_SCOPE as OP_SCOPES
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP[rb.OP_KEY] == rb.__name__
    assert OP_CLASSIFICATION[rb.OP_KEY] is OpClass.COMPUTE_ONLY
    assert OP_SCOPES[rb.OP_KEY] == "none"
