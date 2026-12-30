"""Darwin pool workers run from a non-bundle interpreter; other OSes are unchanged.

macOS raises its crash dialog for a crashed `Python.app` bundle process. The
framework `bin/pythonX.Y` stub execs that bundle, so `_select_darwin_worker_
executable` points multiprocessing at a copy of the bundle Mach-O placed under
`<svc_dir>/worker-exe`.

Negative-spec:
    - Never sets a user-global CrashReporter default.
    - Windows' `console_python` selection is pinned by
      `test_pool_worker_console_suppression.py`, not here.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm import server


def _fake_framework(root: Path, payload: bytes = b"\x7fMACHO-A") -> tuple[Path, Path]:
    version = root / "Frameworks" / "Python.framework" / "Versions" / "3.15"
    (version / "bin").mkdir(parents=True)
    stub = version / "bin" / "python3.15"
    stub.write_bytes(b"stub")
    bundle = version / "Resources" / "Python.app" / "Contents" / "MacOS"
    bundle.mkdir(parents=True)
    exe = bundle / "Python"
    exe.write_bytes(payload)
    exe.chmod(0o755)
    return stub, exe


def test_copy_lands_outside_any_bundle_with_the_sources_bytes(tmp_path: Path) -> None:
    stub, bundle_exe = _fake_framework(tmp_path / "fw")
    chosen = server._darwin_non_bundle_executable(str(stub), tmp_path / "svc" / "worker-exe")

    assert chosen is not None
    assert ".app" not in Path(chosen).parts and not any(p.endswith(".app") for p in Path(chosen).parts)
    assert Path(chosen).read_bytes() == bundle_exe.read_bytes()
    assert (os.name == "nt" or os.access(chosen, os.X_OK))


def test_a_changed_source_refreshes_the_copy(tmp_path: Path) -> None:
    stub, bundle_exe = _fake_framework(tmp_path / "fw")
    dest = tmp_path / "svc" / "worker-exe"
    first = server._darwin_non_bundle_executable(str(stub), dest)
    bundle_exe.write_bytes(b"\x7fMACHO-B-longer")
    second = server._darwin_non_bundle_executable(str(stub), dest)

    assert first == second
    assert Path(second).read_bytes() == b"\x7fMACHO-B-longer"
    assert [p.name for p in dest.iterdir()] == ["python-worker"], "a staged temp file was left behind"


def test_no_framework_bundle_keeps_the_executable(tmp_path: Path) -> None:
    plain = tmp_path / "pyenv" / "bin" / "python3"
    plain.parent.mkdir(parents=True)
    plain.write_bytes(b"x")
    assert server._darwin_non_bundle_executable(str(plain), tmp_path / "svc") is None
    assert not (tmp_path / "svc").exists()


def test_framework_with_plist_keeps_the_bundle_executable(tmp_path: Path) -> None:
    stub, bundle_exe = _fake_framework(tmp_path / "fw")
    (bundle_exe.parent.parent / "Info.plist").write_text("<plist/>")
    dest = tmp_path / "svc" / "worker-exe"
    dest.mkdir(parents=True)
    (dest / "python-worker").write_bytes(bundle_exe.read_bytes())

    assert server._darwin_non_bundle_executable(str(stub), dest) is None


def test_darwin_selection_sets_the_copy(monkeypatch, tmp_path: Path) -> None:
    stub, _ = _fake_framework(tmp_path / "fw")
    recorded: list[str] = []
    monkeypatch.setattr(server.multiprocessing, "set_executable", recorded.append)
    monkeypatch.setattr(server.sys, "platform", "darwin")
    monkeypatch.setattr(server.sys, "_base_executable", str(stub), raising=False)
    monkeypatch.setattr(server.sys, "prefix", server.sys.base_prefix)

    server._select_darwin_worker_executable(tmp_path / "svc")

    assert recorded == [str(tmp_path / "svc" / server._DARWIN_WORKER_EXE_DIRNAME / "python-worker")]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_other_platforms_keep_their_executable(monkeypatch, tmp_path: Path, platform: str) -> None:
    stub, _ = _fake_framework(tmp_path / "fw")
    recorded: list[str] = []
    monkeypatch.setattr(server.multiprocessing, "set_executable", recorded.append)
    monkeypatch.setattr(server.sys, "platform", platform)
    monkeypatch.setattr(server.sys, "_base_executable", str(stub), raising=False)

    server._select_darwin_worker_executable(tmp_path / "svc")

    assert recorded == []
    assert not (tmp_path / "svc").exists()


def test_a_venv_keeps_its_executable(monkeypatch, tmp_path: Path) -> None:
    stub, _ = _fake_framework(tmp_path / "fw")
    recorded: list[str] = []
    monkeypatch.setattr(server.multiprocessing, "set_executable", recorded.append)
    monkeypatch.setattr(server.sys, "platform", "darwin")
    monkeypatch.setattr(server.sys, "_base_executable", str(stub), raising=False)
    monkeypatch.setattr(server.sys, "prefix", str(tmp_path / "venv"))

    server._select_darwin_worker_executable(tmp_path / "svc")

    assert recorded == []


def test_server_entry_selects_the_executable_before_any_pool() -> None:
    import ast

    main = next(
        n for n in ast.parse(Path(server.__file__).read_text(encoding="utf-8")).body
        if isinstance(n, ast.FunctionDef) and n.name == "_run_guarded"
    )
    lines: dict[str, int] = {}
    for node in ast.walk(main):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if name in {"_select_darwin_worker_executable", "ProcessPoolExecutor"}:
                lines[name] = min(lines.get(name, node.lineno), node.lineno)
    assert "_select_darwin_worker_executable" in lines
    assert lines.get("ProcessPoolExecutor", 10**9) > lines["_select_darwin_worker_executable"]


def _real_framework_stub() -> str | None:
    base = getattr(sys, "_base_executable", sys.executable)
    probe = Path(os.path.realpath(base))
    bundle = probe.parent.parent / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    return base if sys.platform == "darwin" and bundle.is_file() else None


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(_real_framework_stub() is None, reason="needs a macOS framework Python")
def test_a_real_crash_runs_outside_a_bundle_and_keeps_its_fatal_record(tmp_path: Path) -> None:
    chosen = server._darwin_non_bundle_executable(_real_framework_stub(), tmp_path / "worker-exe")
    if chosen is None:
        done = subprocess.run(
            [_real_framework_stub(), "-c", "import multiprocessing"], capture_output=True, timeout=2
        )
        assert done.returncode == 0, done.stderr
        return
    log = tmp_path / "crash.log"
    code = (
        "import faulthandler, os, signal, subprocess, sys;"
        f"fh = open({str(log)!r}, 'w', buffering=1); faulthandler.enable(file=fh, all_threads=True);"
        "comm = subprocess.run(['ps', '-o', 'comm=', '-p', str(os.getpid())], capture_output=True, text=True).stdout.strip();"
        "print(comm, flush=True);"
        "os.kill(os.getpid(), signal.SIGSEGV)"
    )
    done = subprocess.run([chosen, "-c", code], capture_output=True, text=True, timeout=60)

    assert done.returncode == -11
    assert ".app/" not in done.stdout and done.stdout.strip().endswith("python-worker")
    assert "Fatal Python error" in log.read_text()
