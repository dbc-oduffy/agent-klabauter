"""repo.induct end to end through the coordinator-invoke CLI entry point (_dispatch_argv), isolated under tmp_path."""
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.install import rag_fleet_registration as reg
from coordinator_core.invoke.__main__ import _dispatch_argv
from coordinator_core.ops import repo_setup
from coordinator_core.ops.ceremony import detached_spawn as _detached_spawn
from coordinator_core.ops.fleet import _memo_resolver
from coordinator_core.ops.repo_induct._index import index_step
from coordinator_core.ue_project_detection import declared_project

_REAL_SPAWN = _detached_spawn.spawn_detached

KEY = "repos.fifa_main"
PROJECT_TYPE = "web-dev"
STEPS = ["register_repo_key", "receiver_inbox", "agents_md", "coordinator_local_md", "index"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    (settings / "machine-local").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "MACHINE_LOCAL_IMPL", "MACHINE_LOCAL_REPOS_FIFA_MAIN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)
    rag_registry = tmp_path / "rag" / "projects.json"
    monkeypatch.setenv("PROJECT_RAG_REGISTRY_PATH", str(rag_registry))

    root = tmp_path / "work" / "fifa_main"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

    rag = reg.RagInstall(root=tmp_path / "rag-checkout", interpreter="python")
    monkeypatch.setattr(reg, "detect_example_retrieval_repo", lambda: rag)
    monkeypatch.setattr(reg, "extractor_install_argv", lambda *_a, **_k: [])

    spawns = []

    def fake_spawn(engine_root, script, argv):
        spawns.append(argv)
        rag_registry.parent.mkdir(parents=True, exist_ok=True)
        rag_registry.write_text(json.dumps({"sources": [{"path": str(root)}]}), encoding="utf-8")
        return True

    from coordinator_core.ops.ceremony import detached_spawn

    monkeypatch.setattr(detached_spawn, "spawn_detached", fake_spawn)

    plugin = tmp_path / "plugin"
    tdir = plugin / "skills" / "repo-setup" / "templates"
    tdir.mkdir(parents=True)
    (tdir / "CLAUDE.md.template").write_text(
        "# {{PROJECT_NAME}}\n{{GLOBAL_EXTENDS_LINE}}\ntype={{PROJECT_TYPE}} subtypes=[{{SUBTYPES}}]\n{{PROJECT_TYPE_BLOCK}}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(repo_setup, "_plugin_root", lambda: plugin)
    return root, spawns, tmp_path


def _invoke_cli(op, params, tmp_path):
    out, err, code = _dispatch_argv(
        [op, json.dumps(params)], str(tmp_path), allow_warm=False
    )
    assert code == 0, (out, err)
    return json.loads(out)["result"]


def _invoke(root, tmp_path, project_type=PROJECT_TYPE):
    params = {"root": str(root), "repo_key": KEY, "project_type": project_type}
    return _invoke_cli("repo.induct", params, tmp_path)


def test_induct_registers_fills_routes_and_launches_index(box):
    root, spawns, tmp_path = box
    result = _invoke(root, tmp_path)

    assert result["ok"] is True, result
    assert [s["step"] for s in result["steps"]] == STEPS
    assert all(s["status"] == "done" for s in result["steps"])
    by_step = {s["step"]: s for s in result["steps"]}
    assert "state=launched" in by_step["index"]["detail"]
    assert len(spawns) == 1

    assert os.path.samefile(machine_resolver.registry_get(KEY), root)
    assert (root / "AGENTS.md").is_file()
    assert not (root / "CLAUDE.md").exists()
    assert (root / "coordinator.local.md").is_file()
    assert declared_project(root).project_type == PROJECT_TYPE
    declaration = _invoke_cli("repo.declared_project_type", {"root": str(root)}, tmp_path)
    assert declaration["project_type"] == PROJECT_TYPE
    inbox, repo, _ = _memo_resolver.resolve_receiver_inbox(machine_resolver.repo_key_to_em_id(KEY))
    assert Path(inbox) == root / "state" / "cross-repo" / "inbox"
    assert Path(inbox).is_dir()


def test_second_identical_call_performs_nothing(box):
    root, spawns, tmp_path = box
    _invoke(root, tmp_path)
    again = _invoke(root, tmp_path)

    assert again["ok"] is True
    assert [s["step"] for s in again["steps"]] == STEPS
    assert all(s["status"] == "skipped" for s in again["steps"])
    assert all(s["changed"] == [] for s in again["steps"])
    assert "state=registered" in again["steps"][-1]["detail"]
    assert len(spawns) == 1


def test_in_flight_build_reports_launched_without_second_spawn(box):
    root, spawns, tmp_path = box
    status = tmp_path / "settings" / "rag-fleet-registration" / "fifa_main" / "status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"verdict": "indexing", "pid": os.getpid()}), encoding="utf-8")
    result = _invoke(root, tmp_path)

    index = result["steps"][-1]
    assert index["step"] == "index"
    assert index["status"] == "skipped"
    assert "state=launched" in index["detail"]
    assert spawns == []
    assert result["ok"] is True


def test_existing_claude_md_becomes_byte_identical_agents_md(box):
    root, _, tmp_path = box
    (root / "CLAUDE.md").write_bytes(b"mine\r\n")
    result = _invoke(root, tmp_path)

    assert (root / "AGENTS.md").read_bytes() == b"mine\r\n"
    assert not (root / "CLAUDE.md").exists()
    agents = next(s for s in result["steps"] if s["step"] == "agents_md")
    assert agents["status"] == "done"
    assert agents["changed"] == [str(root / "AGENTS.md"), str(root / "CLAUDE.md")]


def test_noncanonical_project_type_is_refused(box):
    root, _, tmp_path = box
    result = _invoke(root, tmp_path, project_type="web")

    assert result["ok"] is False
    local = next(s for s in result["steps"] if s["step"] == "coordinator_local_md")
    assert local["status"] == "failed"
    assert "not canonical" in local["detail"]
    assert not (root / "coordinator.local.md").exists()


def test_real_detached_launch_runs_the_spawned_child(box, monkeypatch):
    root, spawns, tmp_path = box
    engine = tmp_path / "engine"
    (engine / "scripts").mkdir(parents=True)
    marker = tmp_path / "child-ran.txt"
    (engine / "scripts" / "rag_fleet_register.py").write_text(
        "import sys, pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'), encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_detached_spawn, "spawn_detached", _REAL_SPAWN)
    step = index_step(root, KEY, engine_root=engine)

    assert step["status"] == "done", step
    assert "state=launched" in step["detail"]
    assert spawns == []
    deadline = time.monotonic() + 15
    while not marker.is_file() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert marker.is_file(), "detached child never ran"
    assert json.loads(marker.read_text(encoding="utf-8"))["roots"] == {"fifa_main": str(root.resolve())}


def test_key_holding_another_root_is_refused(box):
    root, _, tmp_path = box
    _invoke(root, tmp_path)
    other = tmp_path / "work" / "other"
    (other / ".git").mkdir(parents=True)
    result = _invoke(other, tmp_path)

    assert result["ok"] is False
    assert result["steps"][0]["status"] == "failed"
    assert os.path.samefile(machine_resolver.registry_get(KEY), root)
