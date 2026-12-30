"""scripts/test_rag_work_target_index.py — the work-target readiness worker's contract with its host.

Hermetic: nothing is written outside `tmp_path`, and only the process-tree test spawns. The host CLI is
stubbed at `worker._run`; the kind probe is executed in-process against a fake checkout.

Run: python3 -m pytest scripts/test_rag_work_target_index.py -q
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="cloud_setup runs only in Linux containers: fcntl locks and /d paths",
)

_SCRIPTS = Path(__file__).resolve().parent


@pytest.fixture()
def worker(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    spec = importlib.util.spec_from_file_location("_rag_work_target_index_under_test", _SCRIPTS / "rag_work_target_index.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATUS_PATH", tmp_path / "readiness.json")
    monkeypatch.setattr(module, "LOG_PATH", tmp_path / "index.log")
    monkeypatch.setattr(module.cloud_setup, "RETRIEVAL_ENV_LOCK", tmp_path / "interpreter.lock")
    return module


def _checkout(tmp_path: Path, name: str) -> Path:
    root = tmp_path / "mounts" / name
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture()
def mounted(worker, tmp_path, monkeypatch):
    """One mounted checkout, `repos.alpha`, a host checkout, and a registry that holds nothing."""
    alpha = _checkout(tmp_path, "alpha")
    monkeypatch.setattr(worker.cloud_setup, "mounted_sibling_checkouts", lambda: {"repos.alpha": alpha})
    monkeypatch.setattr(worker.cloud_setup, "host_precondition_met", lambda: (True, "ok"))
    monkeypatch.setattr(worker.cloud_setup, "locate_existing_checkout", lambda _name: tmp_path / "host")
    monkeypatch.setattr(worker, "_registry_root", lambda _key: None)
    return alpha


def _fake_host(tmp_path: Path, prefix: str, *, addon_kind: str | None) -> Path:
    """A checkout shaped like the host: `detect` answers `python` until addon discovery ran."""
    host = tmp_path / "host"
    core, schema = host / f"{prefix}_core", host / f"{prefix}_mcp" / "graph"
    core.mkdir(parents=True)
    schema.mkdir(parents=True)
    for package in (core, schema.parent, schema):
        (package / "__init__.py").write_text("", encoding="utf-8")
    (core / "project_type.py").write_text(
        "PROJECT_TYPES = ('unreal', 'ts', 'rust', 'python', 'generic')\n"
        "ADDON_KIND = []\n"
        "def detect(root):\n"
        "    return ADDON_KIND[0] if ADDON_KIND else 'python'\n",
        encoding="utf-8",
    )
    (core / "addon_discovery.py").write_text(
        f"from {prefix}_core import project_type\n"
        "def discover_addons(*, project_root, graph_schema_version):\n"
        f"    project_type.ADDON_KIND[:] = {[addon_kind] if addon_kind else []!r}\n",
        encoding="utf-8",
    )
    (schema / "schema.py").write_text("SCHEMA_VERSION = 1\n", encoding="utf-8")
    return host


def _run_probe(worker, host: Path, root: str, monkeypatch, capsys) -> str | None:
    prefix = worker.cloud_setup.RETRIEVAL_MODULE_PREFIX
    for name in [n for n in sys.modules if n.split(".")[0] in (f"{prefix}_core", f"{prefix}_mcp")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(host))
    monkeypatch.setattr(sys, "argv", ["-c", root])
    exec(compile(worker.rag_fleet_register.kind_probe_source(prefix), "<kind-probe>", "exec"), {"__name__": "__main__"})
    return worker.rag_fleet_register.parse_kind(capsys.readouterr().out)


def test_kind_probe_imports_the_module_the_host_checkout_ships(worker, tmp_path, monkeypatch, capsys):
    host = _fake_host(tmp_path, worker.cloud_setup.RETRIEVAL_MODULE_PREFIX, addon_kind=None)
    assert _run_probe(worker, host, str(tmp_path), monkeypatch, capsys) == "python"


def test_kind_probe_detects_after_addon_discovery_like_the_host_cross_check(worker, tmp_path, monkeypatch, capsys):
    host = _fake_host(tmp_path, worker.cloud_setup.RETRIEVAL_MODULE_PREFIX, addon_kind="unreal")
    assert _run_probe(worker, host, str(tmp_path), monkeypatch, capsys) == "unreal"


@pytest.mark.parametrize("stdout, kind", [
    ("host chatter\nKIND=python\n", "python"),
    ("KIND=\n", None),
    ("python\n", None),
    ("", None),
])
def test_only_the_marker_line_is_read_as_a_kind(worker, stdout, kind):
    assert worker.rag_fleet_register.parse_kind(stdout) == kind


def test_a_detected_kind_is_passed_and_an_undetected_one_is_never_guessed(worker):
    detected = worker.index_argv("cli.py", "/r", "unreal")
    assert detected[detected.index("--kind") + 1] == "unreal" and "--non-interactive" in detected
    undetected = worker.index_argv("cli.py", "/r", None)
    assert "--kind" not in undetected and "--non-interactive" not in undetected and "--strict" in undetected
    assert "--kind-force" not in detected + undetected


def test_bundle_pull_passes_no_flag_the_host_retired(worker, tmp_path, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(worker.cloud_setup, "_github_owner_repo", lambda _root: "owner/repo")
    monkeypatch.setattr(worker, "_run", lambda argv, _log: calls.append(argv) or 2)
    with open(tmp_path / "log", "ab") as log:
        assert worker.pull_index("cli.py", str(tmp_path), log, sleep=lambda _s: None)["state"] == "failed"
    assert "--no-scratch" not in calls[0] and "--fresh" not in calls[0]


def test_write_profile_install_builds_sdists_under_pep517(worker, tmp_path):
    argv = worker.write_profile_argv(str(tmp_path))
    assert "--use-pep517" in argv
    assert Path(argv[argv.index("-c") + 1]).parent.name == f"{worker.cloud_setup.RETRIEVAL_MODULE_PREFIX}_scripts"


@_POSIX_ONLY
def test_run_indexes_with_the_detected_kind_when_no_bundle_lands(worker, mounted, tmp_path, monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(worker, "_write_profile_missing", lambda: False)
    monkeypatch.setattr(worker.rag_fleet_register, "detect_kind", lambda *_a: "unreal")
    monkeypatch.setattr(worker, "pull_index", lambda *_a, **_k: {"state": worker.cloud_setup.INDEX_NOT_PUBLISHED})
    monkeypatch.setattr(worker, "_run", lambda argv, _log: calls.append(argv) or 0)
    status = worker.run(["repos.alpha"], str(tmp_path / "host"))
    assert status["verdict"] == "ready" and status["targets"]["repos.alpha"]["kind"] == "unreal"
    register, index = calls
    assert "--register-only" in register and "--kind" not in register
    assert index[index.index("--kind") + 1] == "unreal"


@pytest.mark.parametrize("argv", [["--bogus"], ["--status", "extra"], ["repos.alpha", "repos.beta"],
                                  ["not-a-key"], ["repos.alpha,--help"], ["repos.unmounted"],
                                  ["repos.alpha,repos.unmounted"]])
def test_an_unknown_or_flag_like_target_is_refused_without_touching_state(worker, mounted, monkeypatch, argv):
    worker.STATUS_PATH.write_text('{"verdict": "ready"}', encoding="utf-8")
    monkeypatch.setattr(worker, "run", lambda *_a, **_k: pytest.fail("indexing started on a refused target"))
    assert worker.main(argv) == 2
    assert worker.STATUS_PATH.read_text(encoding="utf-8") == '{"verdict": "ready"}'
    assert not worker.LOG_PATH.exists()


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_usage_and_touches_nothing(worker, monkeypatch, capsys, flag):
    monkeypatch.setattr(worker.cloud_setup, "host_precondition_met", lambda: pytest.fail("help reached the host check"))
    assert worker.main([flag]) == 0
    assert "--status" in capsys.readouterr().out and not worker.STATUS_PATH.exists()


def test_a_key_only_the_registry_knows_is_a_target(worker, mounted, tmp_path, monkeypatch):
    engine = _checkout(tmp_path, "engine")
    monkeypatch.setattr(worker, "_registry_root", lambda key: str(engine) if key == "repos.engine" else None)
    seen: dict = {}
    monkeypatch.setattr(worker, "run", lambda keys, rag_root, known, may_build=None: seen.update(known) or {"verdict": "ready"})
    assert worker.main(["repos.engine"]) == 0
    assert seen == {"repos.engine": str(engine)}


@pytest.mark.parametrize("states, code", [(("ready",), 0), (("ready", "failed"), 1), (("indexing",), 1), ((), 1)])
def test_status_exits_zero_only_when_every_target_is_ready(worker, capsys, states, code):
    status = {"targets": {f"repos.r{i}": {"state": state} for i, state in enumerate(states)}}
    worker.write_status(status)
    assert worker.main(["--status"]) == code
    assert json.loads(capsys.readouterr().out)["verdict"] == status["verdict"]


def test_status_without_a_readiness_file_is_not_ready(worker, capsys):
    assert worker.main(["--status"]) == 1
    assert "no readiness file" in capsys.readouterr().out


def test_the_fleet_worker_never_guesses_a_kind_the_probe_could_not_detect(worker, tmp_path, monkeypatch):
    fleet = worker.rag_fleet_register
    calls: list[list[str]] = []
    monkeypatch.setattr(fleet, "_run", lambda argv, _log, **_kw: calls.append(argv) or 0)
    kinds = {"/a": "python", "/b": None}
    monkeypatch.setattr(fleet, "detect_kind", lambda _py, _rag, root, prefix, _log: kinds[root])
    index = ["py", "cli.py", "index", "--non-interactive", "--producers=x"]
    plan = {
        "rag_root": "/rag", "interpreter": "py", "status_path": str(tmp_path / "s.json"),
        "roots": {"a": "/a", "b": "/b"}, "register_argv": {"a": ["reg"], "b": ["reg"]},
        "index_argv": {"a": index + ["--project-root", "/a"], "b": index + ["--project-root", "/b"]},
        "index_host": True, "index_needs_kind": True, "module_prefix": "host", "extractor_argvs": None,
    }
    assert fleet.run(plan)["verdict"] == "ready"
    detected, undetected = calls[1], calls[3]
    assert detected[-3:] == ["--kind", "python", "--non-interactive"]
    assert "--kind" not in undetected and "--non-interactive" not in undetected and undetected[-1] == "--strict"


_GRANDCHILD = """
import sys, time
while True:
    with open(sys.argv[1], "a") as beat:
        beat.write("x")
    time.sleep(0.05)
"""
_CHILD = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
time.sleep(120)
"""


def _assert_stopped(beat: Path) -> None:
    time.sleep(0.3)
    size = beat.stat().st_size
    assert size > 0
    time.sleep(0.5)
    assert beat.stat().st_size == size


@pytest.mark.spawns_process
def test_a_timed_out_step_ends_the_processes_it_started(worker, tmp_path):
    beat = tmp_path / "beat"
    argv = [sys.executable, "-c", _CHILD, _GRANDCHILD, str(beat)]

    def _wait_then_expire():
        while not beat.exists():
            time.sleep(0.05)

    with open(tmp_path / "log", "ab") as log:
        starter = threading.Thread(target=_wait_then_expire)
        starter.start()
        with pytest.raises(subprocess.TimeoutExpired):
            worker.run_tree(argv, log, timeout=5.0)
        starter.join(30)

    _assert_stopped(beat)


@_POSIX_ONLY
def test_the_write_profile_never_overlaps_another_install(worker, mounted, tmp_path, monkeypatch):
    held: list[bool] = []

    def _run(argv, _log):
        if argv == worker.write_profile_argv(str(tmp_path / "host")):
            with worker.cloud_setup.interpreter_install_lock() as free:
                held.append(not free)
        return 0

    monkeypatch.setattr(worker, "_write_profile_missing", lambda: True)
    monkeypatch.setattr(worker, "_run", _run)
    monkeypatch.setattr(worker, "pull_index", lambda *_a, **_k: {"state": worker.cloud_setup.INDEX_NOT_PUBLISHED})
    monkeypatch.setattr(worker.rag_fleet_register, "detect_kind", lambda *_a: "python")

    status = worker.run(["repos.alpha"], str(tmp_path / "host"))

    assert held == [True]
    assert status["verdict"] == "ready"


def test_a_registry_root_is_read_through_the_bounded_spawner(worker, monkeypatch, tmp_path):
    cli = tmp_path / "ml.py"
    cli.write_text("import sys\nprint(sys.argv[2] == 'repos.engine' and %r or '')\n" % str(tmp_path))
    monkeypatch.setattr(worker.cloud_setup, "_machine_local_argv", lambda: [sys.executable, str(cli)])
    assert worker._registry_root("repos.engine") == str(tmp_path)
    assert worker._registry_root("repos.absent") is None
    monkeypatch.setattr(worker.machine_local_spawn, "run_bounded", lambda _argv: None)
    assert worker._registry_root("repos.engine") is None
