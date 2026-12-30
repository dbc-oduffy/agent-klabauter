"""Tests for the disk-only example-retrieval-repo fleet registration detector."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.install import rag_fleet_registration as rfr
from coordinator_core.install.provisioned_interpreter import ProvisionedInterpreter


@pytest.fixture
def no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)


def _fleet(monkeypatch, flat):
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "merged_flat_registry", lambda: flat)


def _registry(tmp_path, monkeypatch, paths):
    reg = tmp_path / "projects.json"
    reg.write_text(
        json.dumps({"version": 2, "sources": [{"name": p.name, "path": str(p), "kind": "python"} for p in paths]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PROJECT_RAG_REGISTRY_PATH", str(reg))


def _rag(tmp_path):
    root = tmp_path / "project-rag"
    root.mkdir(exist_ok=True)
    return rfr.RagInstall(root=root, interpreter="/pin/python")


def test_detect_none_when_unset(monkeypatch, capsys):
    monkeypatch.setattr(
        "coordinator_core.install.provisioned_interpreter.resolve_provisioned_interpreter",
        lambda *a, **k: ProvisionedInterpreter(None, "repos.project_rag unset or missing"),
    )
    assert rfr.detect_example_retrieval_repo() is None
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_detect_returns_install(monkeypatch, tmp_path):
    root = tmp_path / "rag"
    root.mkdir()
    monkeypatch.setattr(
        "coordinator_core.install.provisioned_interpreter.resolve_provisioned_interpreter",
        lambda *a, **k: ProvisionedInterpreter("/pin/python", "", str(root)),
    )
    assert rfr.detect_example_retrieval_repo() == rfr.RagInstall(root=root, interpreter="/pin/python")


def test_detect_none_when_root_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "coordinator_core.install.provisioned_interpreter.resolve_provisioned_interpreter",
        lambda *a, **k: ProvisionedInterpreter("/pin/python", "", str(tmp_path / "gone")),
    )
    assert rfr.detect_example_retrieval_repo() is None


def test_fleet_roots_dedupe_skip_empty_and_missing(monkeypatch, tmp_path, no_spawn):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _fleet(
        monkeypatch,
        {
            "repos.a": str(a),
            "repos.a_alias": str(a),
            "repos.b": str(b),
            "repos.empty": "",
            "repos.gone": str(tmp_path / "gone"),
            "repos.nested.key": str(b),
            "other.x": str(b),
        },
    )
    assert rfr.fleet_repo_roots() == {"a": a.resolve(), "b": b.resolve()}


def test_unregistered_repos_reads_json_only(monkeypatch, tmp_path, no_spawn):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _fleet(monkeypatch, {"repos.a": str(a), "repos.b": str(b)})
    _registry(tmp_path, monkeypatch, [a.resolve()])
    assert rfr.unregistered_repos(_rag(tmp_path)) == [("b", b.resolve())]


def test_missing_registry_means_all_unregistered(monkeypatch, tmp_path, no_spawn):
    a = tmp_path / "a"
    a.mkdir()
    _fleet(monkeypatch, {"repos.a": str(a)})
    monkeypatch.setenv("PROJECT_RAG_REGISTRY_PATH", str(tmp_path / "nope.json"))
    assert rfr.registered_roots(_rag(tmp_path)) == set()
    assert [s for s, _ in rfr.unregistered_repos(_rag(tmp_path))] == ["a"]


@pytest.mark.parametrize("body", ["not json", "[]", '{"sources": 3}'])
def test_malformed_registry_is_empty(monkeypatch, tmp_path, body):
    reg = tmp_path / "projects.json"
    reg.write_text(body, encoding="utf-8")
    monkeypatch.setenv("PROJECT_RAG_REGISTRY_PATH", str(reg))
    assert rfr.registered_roots(_rag(tmp_path)) == set()


def test_default_registry_is_under_settings_home_not_the_old_file(monkeypatch, tmp_path):
    home, settings = tmp_path / "home", tmp_path / "settings"
    listed, stale = tmp_path / "listed", tmp_path / "stale"
    for d in (listed, stale, home / ".project-rag", settings / "project-rag"):
        d.mkdir(parents=True)
    for path, root in ((home / ".project-rag", stale), (settings / "project-rag", listed)):
        (path / "projects.json").write_text(json.dumps({"sources": [{"path": str(root)}]}), encoding="utf-8")
    monkeypatch.delenv("PROJECT_RAG_REGISTRY_PATH", raising=False)
    monkeypatch.delenv("PROJECT_RAG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))

    assert rfr.registered_roots(_rag(tmp_path)) == {listed.resolve()}

    (settings / "project-rag" / "projects.json").unlink()
    assert rfr.registered_roots(_rag(tmp_path)) == set()

    monkeypatch.setenv("PROJECT_RAG_DATA_HOME", str(home / ".project-rag"))
    assert rfr.registered_roots(_rag(tmp_path)) == {stale.resolve()}


def test_remedy_line_is_runnable_script():
    line = rfr.remedy_line("foo")
    assert line == "unregistered with example-retrieval-repo: foo — fix: python scripts/setup.py"


def test_fleet_languages_depth_capped(tmp_path):
    (tmp_path / "x.py").write_text("")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "m.ts").write_text("")
    deep = tmp_path / "d1" / "d2" / "d3" / "d4" / "d5"
    deep.mkdir(parents=True)
    (deep / "z.rs").write_text("")
    skipped = tmp_path / "node_modules"
    skipped.mkdir()
    (skipped / "q.go").write_text("")
    assert rfr.fleet_languages([tmp_path]) == {"python", "typescript"}


def _pin(monkeypatch, value):
    """Configure `coordinator.python` through the registry only (None: unconfigured)."""
    from coordinator_core import machine_resolver

    monkeypatch.delenv("COORDINATOR_PYTHON", raising=False)
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **k: value)


def test_extractor_installs_target_both_interpreters_when_setup_python_has_it(monkeypatch, tmp_path, no_spawn):
    (tmp_path / "symbol_extract.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    _pin(monkeypatch, "/coord/python")
    rag = _rag(tmp_path)
    package = f"{rag.root / 'packaging' / 'symbol-extract'}[tree-sitter]"
    assert rfr.extractor_install_argv(rag, {"typescript"}) == [
        ["/pin/python", "-m", "pip", "install", package],
        ["/coord/python", "-m", "pip", "install", package],
    ]


def test_extractor_targets_env_pin_wins_and_duplicates_collapse(monkeypatch, tmp_path):
    rag = _rag(tmp_path)
    _pin(monkeypatch, "/registry/python")
    monkeypatch.setenv("COORDINATOR_PYTHON", "/pin/../pin/python")
    assert [a[0] for a in rfr.extractor_install_argv(rag, {"typescript"})] == ["/pin/python"]
    monkeypatch.setenv("COORDINATOR_PYTHON", "/env/python")
    assert [a[0] for a in rfr.extractor_install_argv(rag, {"typescript"})] == ["/pin/python", "/env/python"]


def test_extractor_targets_only_rag_when_none_configured(monkeypatch, tmp_path):
    _pin(monkeypatch, None)
    assert [a[0] for a in rfr.extractor_install_argv(_rag(tmp_path), {"typescript"})] == ["/pin/python"]


def test_extractor_argv_none_when_unneeded(monkeypatch, tmp_path):
    _pin(monkeypatch, "/coord/python")
    assert rfr.extractor_install_argv(_rag(tmp_path), {"python"}) is None


def test_registration_plan_is_json_covers_every_root_and_spawns_nothing(monkeypatch, tmp_path, no_spawn):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (b / "x.ts").write_text("")
    _fleet(monkeypatch, {"repos.a": str(a), "repos.b": str(b)})
    _pin(monkeypatch, None)
    rag = _rag(tmp_path)
    plan = rfr.registration_plan(rag)
    json.dumps(plan)
    assert set(plan["roots"]) == {"a", "b"}
    for slug, root in plan["roots"].items():
        assert plan["register_argv"][slug][-3:] == ["--register-only", "--project-root", root]
        assert "--non-interactive" in plan["index_argv"][slug]
        assert Path(plan["index_argv"][slug][1]).name == f"{plan['module_prefix']}_cli.py"
    assert [a[:4] for a in plan["extractor_argvs"]] == [["/pin/python", "-m", "pip", "install"]]


@pytest.mark.parametrize(
    "flat,expected",
    [
        ({"remote_serving.role": "host"}, True),
        ({"remote_serving.role": " Host "}, True),
        ({"remote_serving.role": "client"}, False),
        ({"remote_serving.role": ""}, False),
        ({}, False),
    ],
)
def test_is_index_host_true_only_for_role_host(flat, expected):
    assert rfr.is_index_host(flat) is expected


def test_registration_plan_carries_index_host(monkeypatch, tmp_path):
    _fleet(monkeypatch, {"repos.a": str(tmp_path), "remote_serving.role": "host"})
    assert rfr.registration_plan(_rag(tmp_path))["index_host"] is True
    _fleet(monkeypatch, {"repos.a": str(tmp_path)})
    assert rfr.registration_plan(_rag(tmp_path))["index_host"] is False


def _write_lock(work, pid, birth=None, owner="dead:1"):
    work.mkdir(parents=True, exist_ok=True)
    (work / "runner.lock").write_text(json.dumps({"pid": pid, "birth": birth, "owner": owner}), encoding="utf-8")


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_lock_acquire_release_roundtrip(tmp_path):
    work = tmp_path / "w"
    assert rfr.live_runner(work) is None
    assert rfr.acquire_runner_lock(work) is True
    assert rfr.live_runner(work) == os.getpid()
    rfr.release_runner_lock(work)
    assert not (work / "runner.lock").exists()


def test_lock_refused_while_live_holder_exists(tmp_path):
    work = tmp_path / "w"
    _write_lock(work, os.getpid(), None)
    assert rfr.acquire_runner_lock(work) is False
    assert rfr.live_runner(work) == os.getpid()


def test_lock_taken_over_when_holder_dead_and_owner_reaped(tmp_path, monkeypatch):
    from coordinator_core.ops import engine_children

    reaped = []
    monkeypatch.setattr(engine_children, "reap_owner", lambda o: reaped.append(o) or {})
    work = tmp_path / "w"
    _write_lock(work, _dead_pid(), None, owner="dead-owner")
    assert rfr.live_runner(work) is None
    assert rfr.acquire_runner_lock(work) is True
    assert reaped == ["dead-owner"]
    assert rfr.live_runner(work) == os.getpid()


def test_lock_taken_over_on_birth_mismatch(tmp_path):
    from coordinator_core.ops import engine_children

    birth = engine_children.process_birth(os.getpid())
    if birth is None:
        pytest.skip("psutil unavailable")
    work = tmp_path / "w"
    _write_lock(work, os.getpid(), birth - 10000)
    assert rfr.live_runner(work) is None
    assert rfr.acquire_runner_lock(work) is True


def test_concurrent_taker_losing_replace_race_returns_false(tmp_path, monkeypatch):
    work = tmp_path / "w"
    _write_lock(work, _dead_pid(), None, owner="")
    real_replace = os.replace

    def lose(src, dst):
        real_replace(src, dst)
        (work / "runner.lock").write_text(json.dumps({"pid": os.getpid() + 1, "birth": None, "owner": "x"}))

    monkeypatch.setattr(os, "replace", lose)
    assert rfr.acquire_runner_lock(work) is False


def test_lock_refused_while_another_taker_holds_the_guard(tmp_path, monkeypatch) -> None:
    from coordinator_core import locked_write

    work = tmp_path / "w"
    work.mkdir()
    guard, state = locked_write._guard_acquire(work / "runner.lock.guard", 1.0)
    assert state == "held"
    monkeypatch.setattr(rfr, "_GUARD_WAIT_S", 0.05)
    try:
        assert rfr.acquire_runner_lock(work) is False
        assert not (work / "runner.lock").exists()
    finally:
        locked_write._guard_release(guard)
    assert rfr.acquire_runner_lock(work) is True


def test_release_leaves_a_foreign_lock(tmp_path):
    work = tmp_path / "w"
    _write_lock(work, os.getpid() + 1, None)
    rfr.release_runner_lock(work)
    assert (work / "runner.lock").exists()
