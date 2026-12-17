"""`machine-local set` lands while other processes repeatedly open registry.local.toml (Windows)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]
_WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="read/replace contention is Windows-only")

_REPO = Path(__file__).resolve().parents[3]
_IMPL = _REPO / "coordinator" / "templates" / "bin" / "_machine_local.py"

SET_COUNT = 20
READER_DEADLINE_S = 20.0  # safety cap only; readers stop on the stop flag, so they outlive every set
READY_WAIT_S = 10.0
KEY = "probe_key"

_TEMPLATE_READER = """
import importlib.util, json, sys, time
impl, target, stop, ready, deadline = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("_ml_reader", impl)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
reads = failures = 0
end = time.monotonic() + float(deadline)
while time.monotonic() < end:
    try:
        if "probe_key" in mod._load_toml(target):
            reads += 1
        else:
            failures += 1
    except BaseException:
        failures += 1
    if reads == 1:
        open(ready, "w").close()
    try:
        open(stop).close()
        break
    except OSError:
        pass
print(json.dumps({"reads": reads, "failures": failures}))
"""

_SHARED_READER = """
import json, sys, time, tomllib
repo, target, stop, ready, deadline = sys.argv[1:6]
sys.path.insert(0, repo)
from coordinator_core.shared_read import read_bytes_shared
reads = failures = 0
end = time.monotonic() + float(deadline)
while time.monotonic() < end:
    try:
        if "probe_key" in tomllib.loads(read_bytes_shared(target).decode("utf-8")):
            reads += 1
        else:
            failures += 1
    except BaseException:
        failures += 1
    if reads == 1:
        open(ready, "w").close()
    try:
        open(stop).close()
        break
    except OSError:
        pass
print(json.dumps({"reads": reads, "failures": failures}))
"""


def _load_template():
    spec = importlib.util.spec_from_file_location("_ml_under_test", _IMPL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _start_reader(code: str, first_arg: str, target: Path, stop: Path, ready: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code, first_arg, str(target), str(stop), str(ready), str(READER_DEADLINE_S)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@_WINDOWS_ONLY
@pytest.mark.spawns_process
def test_set_lands_every_time_under_repeatedly_opening_readers(tmp_path, monkeypatch):
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg_dir))
    target = reg_dir / "registry.local.toml"
    target.write_text(f'schema = 1\n{KEY} = "v-1"\n', encoding="utf-8")
    mod = _load_template()

    stop = tmp_path / "stop.flag"
    readers = []
    for code, first in ((_TEMPLATE_READER, str(_IMPL)), (_SHARED_READER, str(_REPO))):
        ready = tmp_path / f"ready{len(readers)}.flag"
        readers.append((_start_reader(code, first, target, stop, ready), ready))

    try:
        t0 = time.monotonic()
        while not all(r.exists() for _, r in readers):
            if time.monotonic() - t0 > READY_WAIT_S:
                pytest.fail("readers never completed a first read")
            time.sleep(0.01)

        rcs = []
        for i in range(SET_COUNT):
            args = argparse.Namespace(
                key=KEY, value=f"v{i}", dry_run=False, write_global=False, concern=None
            )
            rcs.append(mod.cmd_set(args))
    finally:
        stop.write_text("stop", encoding="utf-8")

    results = []
    for proc, _ in readers:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        results.append(json.loads(out.strip().splitlines()[-1]))

    assert rcs == [0] * SET_COUNT
    for res in results:
        assert res["reads"] > 0
        assert res["failures"] == 0
    assert mod._load_toml(str(target))[KEY] == f"v{SET_COUNT - 1}"
    assert not list(reg_dir.glob("*.tmp.*"))


_STORE_KEY = "stores.likeness_model_cache.path"


def _cli_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "MACHINE_LOCAL_REGISTRY_DIR"}
    env.update(COORDINATOR_SETTINGS_HOME=str(home), CLAUDE_HOME=str(home))
    return env


def _cli(env: dict, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_IMPL), *argv], env=env, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.spawns_process
def test_cli_get_never_misses_the_key_while_cli_set_loops(tmp_path):
    home = tmp_path / "home"
    (home / "machine-local").mkdir(parents=True)
    env = _cli_env(home)
    assert _cli(env, "set", _STORE_KEY, "v-1").returncode == 0

    bad: list[str] = []
    polled = [0]
    done = threading.Event()

    def _poll() -> None:
        while not done.is_set():
            proc = _cli(env, "get", _STORE_KEY)
            polled[0] += 1
            out = proc.stdout.strip()
            if proc.returncode != 0 or not out.startswith("v"):
                bad.append(f"rc={proc.returncode} out={out!r} err={proc.stderr.strip()[:200]!r}")

    poller = threading.Thread(target=_poll)
    poller.start()
    try:
        for i in range(SET_COUNT):
            proc = _cli(env, "set", _STORE_KEY, f"v{i}")
            assert proc.returncode == 0, proc.stderr
    finally:
        done.set()
        poller.join(timeout=60)

    assert polled[0] > 0
    assert bad == []
    assert _cli(env, "get", _STORE_KEY).stdout.strip() == f"v{SET_COUNT - 1}"
    assert not list((home / "machine-local").glob("*.tmp.*"))


@pytest.mark.parametrize("failure", [PermissionError("delete pending"), FileNotFoundError("gone")])
def test_load_toml_rides_out_a_replace_window_and_still_reports_real_absence(tmp_path, monkeypatch, failure):
    mod = _load_template()
    target = tmp_path / "registry.local.toml"
    target.write_text(f'{KEY} = "v1"\n', encoding="utf-8")
    monkeypatch.setattr(mod.os, "name", "nt")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    (tmp_path / "registry.local.toml.tmp.1").write_text("x", encoding="utf-8")
    real, calls = mod._read_bytes_shared, [0]

    def _flaky(path):
        calls[0] += 1
        if calls[0] <= 3:
            raise failure
        return real(path)

    monkeypatch.setattr(mod, "_read_bytes_shared", _flaky)
    assert mod._load_toml(str(target)) == {KEY: "v1"}
    assert calls[0] == 4

    (tmp_path / "registry.local.toml.tmp.1").unlink()
    assert mod._load_toml(str(tmp_path / "absent.toml")) == {}
    monkeypatch.setattr(mod, "_read_bytes_shared", lambda p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        mod._load_toml(str(target))
