"""Each converted registry read site answers from registry files while every process start raises."""

import importlib.util
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from coordinator_core import run_engine_module as rem

COORDINATOR = Path(__file__).resolve().parents[2] / "coordinator"
READER = COORDINATOR / "templates" / "bin" / "_machine_local.py"


def _load(relative: str, name: str, monkeypatch) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, COORDINATOR / relative)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def box(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    (home / "bin").mkdir(parents=True)
    shutil.copy2(READER, home / "bin" / "_machine_local.py")
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    for name in ("COORDINATOR_ENGINE_ROOT", "MACHINE_LOCAL_IMPL", "REPO_DEMO", "REPO_AGENT_KLABAUTER"):
        monkeypatch.delenv(name, raising=False)

    def put(**values) -> None:
        lines = [f"'{key.replace('__', '.')}' = '{value}'" for key, value in values.items()]
        (registry / "registry.local.toml").write_text("\n".join(["schema = 1", *lines]) + "\n", encoding="utf-8")

    return types.SimpleNamespace(home=home, registry=registry, put=put, tmp=tmp_path)


@pytest.fixture()
def no_process(monkeypatch):
    started = []

    def refuse(self, args, *a, **kw):
        started.append(args)
        raise AssertionError(f"process start: {args}")

    def arm() -> None:
        monkeypatch.setattr(subprocess.Popen, "__init__", refuse)
        monkeypatch.setattr(os, "system", lambda command: refuse(None, command))

    arm()
    yield started
    _assert_no_start(started)


def _assert_no_start(started: list) -> None:
    assert started == []


PROCESS_LOAD_STOP_FOR = {"cli-and-background-jobs": "test_a_start_put_back_turns_the_check_red"}


def test_a_start_put_back_turns_the_check_red(box, monkeypatch):
    # A reader without resolve_one cannot be read in-process, so `read_registry_key` starts it.
    reader = box.home / "bin" / "_machine_local.py"
    reader.write_text("", encoding="utf-8")
    mlir = _load("bin/lib/machine_local_impl_resolve.py", "mlir_put_back", monkeypatch)
    started: list = []

    def refuse(self, args, *a, **kw):
        started.append(args)
        raise OSError("process start")

    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)
    with pytest.raises(OSError, match="process start"):
        mlir.read_registry_key("demo.key", reader, lambda: sys.executable, 10.0, subprocess.run)
    with pytest.raises(AssertionError):
        _assert_no_start(started)


def _roster(home: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(settings_home=lambda: home, no_window=lambda: 0, refuse_real=lambda *a: None)


@pytest.mark.parametrize("script", ["publish-repo-bundle-at-ceremony", "scip-rebuild-at-ceremony"])
def test_ceremony_script_reads_the_key(script, box, no_process, monkeypatch):
    box.put(example_retrieval_repo__bin__project_rag_cli="/some/cli")
    tool = _load(f"bin/{script}.py", script.replace("-", "_"), monkeypatch)
    assert tool._resolve_registry_key("project_rag.bin.project_rag_cli") == ("/some/cli", None)
    value, reason = tool._resolve_registry_key("example_retrieval_repo.bin.absent")
    assert value is None and "not found in registry" in reason


def test_autolink_reads_every_key(box, no_process, monkeypatch):
    pin = box.tmp / "python"
    pin.write_text("")
    box.put(unimatrix__python=pin.as_posix(), unimatrix__far_boxes="machine-a,machine-b",
            unimatrix__keys__machine_a="/k/relay", unimatrix__addresses__one="10.0.0.1")
    al = _load("bin/unimatrix-autolink.py", "unimatrix_autolink_reads", monkeypatch)
    roster = _roster(box.home)
    assert al.pin_key_value(roster) == pin.as_posix()
    assert al.far_boxes_status(roster) == (["machine-a", "machine-b"], None)
    assert al.machine_local_key(roster, "machine_a") == "/k/relay"
    assert al.machine_local_value(roster, "unimatrix.addresses.one") == "10.0.0.1"
    assert al.machine_local_key(roster, "absent") is None
    assert al.machine_local_value(roster, "unimatrix.addresses.absent") == ""


def test_autolink_far_boxes_unset_and_malformed_registry(box, no_process, monkeypatch):
    al = _load("bin/unimatrix-autolink.py", "unimatrix_autolink_unset", monkeypatch)
    roster = _roster(box.home)
    assert al.far_boxes_status(roster) == ([], al.NO_ALIAS_REASON)
    (box.registry / "registry.local.toml").write_text("not = [toml", encoding="utf-8")
    aliases, reason = al.far_boxes_status(roster)
    assert aliases == [] and "rc=2" in reason
    assert al.machine_local_value(roster, "unimatrix.far_boxes") == ""


def test_control_reads_the_repo_key(box, no_process, monkeypatch):
    repo = box.tmp / "demo"
    repo.mkdir()
    box.put(repos__demo=repo.as_posix())
    control = _load("bin/unimatrix-control.py", "unimatrix_control_reads", monkeypatch)
    found = control.resolve_repo_key("demo")
    assert found is not None and Path(found) == repo
    box.put(repos__demo=(box.tmp / "gone").as_posix())
    assert control.resolve_repo_key("demo") is None


def test_installer_inherits_a_registered_value(box, no_process, monkeypatch):
    box.put(coordinator__guard_level="warn")
    ci = _load("lib/install/coordinator_install.py", "coordinator_install_reads", monkeypatch)
    monkeypatch.setattr(ci, "forwarder", lambda name: "fwd")
    assert ci._machine_local_set("coordinator.guard_level", "warn").status == ci.INHERITED


@pytest.mark.parametrize("beside", [True, False])
def test_run_engine_module_resolves_the_root(beside, box, no_process, monkeypatch):
    engine = box.tmp / "engine"
    (engine / "coordinator_core").mkdir(parents=True)
    box.put(repos__agent_klabauter=engine.as_posix())
    bin_dir = box.home / "bin" if beside else box.tmp / "checkout-bin"
    bin_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(rem.shutil, "which", lambda name: str(bin_dir / name))
    monkeypatch.setattr(rem, "util", types.SimpleNamespace(
        find_spec=lambda name: None,
        spec_from_file_location=importlib.util.spec_from_file_location,
        module_from_spec=importlib.util.module_from_spec,
    ))
    assert Path(rem._resolve_root("some.module")) == engine
    (box.registry / "registry.local.toml").write_text("not = [toml", encoding="utf-8")
    with pytest.raises(SystemExit, match="engine root unresolved"):
        rem._resolve_root("some.module")


@pytest.mark.parametrize("case", ["present", "missing", "keyref", "dead-repo", "live-repo", "malformed"])
def test_in_process_read_answers_as_the_program_does(case, box, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("mlir_parity", COORDINATOR / "bin/lib/machine_local_impl_resolve.py")
    mlir = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mlir)
    key = "repos.demo" if case.endswith("repo") else "demo.key"
    if case == "present":
        box.put(demo__key="value")
    elif case == "keyref":
        box.put(demo__base="/base", demo__key="${demo.base}/tail")
    elif case == "dead-repo":
        box.put(repos__demo=(box.tmp / "gone").as_posix())
    elif case == "live-repo":
        box.put(repos__demo=box.tmp.as_posix())
    elif case == "malformed":
        (box.registry / "registry.local.toml").write_text("not = [toml", encoding="utf-8")
    reader = box.home / "bin" / "_machine_local.py"
    program_spec = importlib.util.spec_from_file_location("reader_program", reader)
    program = importlib.util.module_from_spec(program_spec)
    program_spec.loader.exec_module(program)
    monkeypatch.setattr(sys, "argv", [str(reader), "get", key])
    try:
        expected_rc = program.main()
    except SystemExit as exc:
        expected_rc = exc.code
    expected_out = capsys.readouterr().out.strip()
    rc, out, _ = mlir.read_registry_key(key, reader, lambda: sys.executable, 10.0, None)
    assert (rc, out.strip()) == (expected_rc, expected_out)
