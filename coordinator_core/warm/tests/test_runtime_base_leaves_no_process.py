"""The runtime-base fixture stops everything it, or the code under test, spawned.

A detached server, its supervisor and its pool workers outlive the test that provoked them, so the
fixture finds them by the exact `COORDINATOR_WARM_RUNTIME_BASE` in their environment, stops them and
their descendants, rescans until a quiet interval passes, and only then removes the directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from coordinator_core.warm.door.tests.test_hook_cold_leg_verdict_during_restart import (
    _OP,
    _payload,
    cold_engine,  # noqa: F401 -- fixture
)
from coordinator_core.warm.tests import test_door_read_deadline_posix as door_posix
from coordinator_core.warm.tests.test_door_read_deadline_posix import (
    _RUNTIME_BASE_ENV,
    _scan_base,
    runtime_base_scope,
    stop_everything_under_base,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name == "nt", reason="the detached tree is built with POSIX signals"),
]

_SLEEPER = "import time; time.sleep(120)"

#: Detached tree: a respawner holding a child whose environment lacks the base, which on SIGTERM spawns
#: a late detached child and exits, the shape of a supervisor restarting what it was told to stop.
_RESPAWNER = textwrap.dedent(
    """
    import json, os, signal, subprocess, sys, time
    pidfile, key = sys.argv[1], "COORDINATOR_WARM_RUNTIME_BASE"
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
    bare = {k: v for k, v in os.environ.items() if k != key}
    descendant = subprocess.Popen(sleeper, env=bare)
    def on_term(signum, frame):
        late = subprocess.Popen(sleeper, start_new_session=True)
        with open(pidfile + ".late", "w") as fh:
            json.dump({"late": late.pid}, fh)
        os._exit(0)
    signal.signal(signal.SIGTERM, on_term)
    with open(pidfile, "w") as fh:
        json.dump({"respawner": os.getpid(), "descendant": descendant.pid}, fh)
    time.sleep(120)
    """
)

_LAUNCHER = (
    "import subprocess, sys;"
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], start_new_session=True,"
    " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
)


def _spawn_tree(base: Path, pidfile: Path) -> dict:
    """Launches the detached tree under `base`, returns the pids it wrote once it is up."""
    env = {**os.environ, _RUNTIME_BASE_ENV: str(base)}
    subprocess.run(
        [sys.executable, "-c", _LAUNCHER, _RESPAWNER, str(pidfile)], env=env, check=True, timeout=30,
        **no_console_creationflags(),
    )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if pidfile.exists():
            try:
                return json.loads(pidfile.read_text(encoding="utf-8"))
            except ValueError:
                pass
        time.sleep(0.05)
    raise AssertionError("the detached tree never wrote its pids")


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _all_gone(pidfile: Path) -> list[int]:
    pids = json.loads(pidfile.read_text(encoding="utf-8"))
    late = Path(str(pidfile) + ".late")
    if late.exists():
        pids.update(json.loads(late.read_text(encoding="utf-8")))
    return [pid for pid in pids.values() if _alive(pid)]


class _InnerFailure(Exception):
    pass


@pytest.mark.parametrize("inner_raises", [False, True], ids=["passing-test", "raising-test"])
def test_the_scope_stops_a_detached_tree_with_a_late_child_on_pass_and_on_failure(tmp_path, inner_raises):
    pidfile = tmp_path / "pids.json"
    bystander_base = tmp_path / "other-base"
    bystander = subprocess.Popen(
        [sys.executable, "-c", _SLEEPER], env={**os.environ, _RUNTIME_BASE_ENV: str(bystander_base)},
        **no_console_creationflags(),
    )
    seen: dict = {}

    def inner_test() -> None:
        with runtime_base_scope(prefix="dr-c5tree-") as base:
            seen["base"] = base
            seen["pids"] = _spawn_tree(base, pidfile)
            if inner_raises:
                raise _InnerFailure

    try:
        if inner_raises:
            with pytest.raises(_InnerFailure):
                inner_test()
        else:
            inner_test()
        assert _all_gone(pidfile) == []
        assert not seen["base"].exists()
        assert _scan_base(seen["base"], ())[0] == {}
        assert bystander.poll() is None, "a process of another base was stopped"
    finally:
        bystander.kill()
        bystander.wait(timeout=10)
        for pid in seen.get("pids", {}).values():
            if _alive(pid) and "base" in seen:
                stop_everything_under_base(seen["base"])


def test_a_survivor_is_named_and_the_directory_is_kept(tmp_path, monkeypatch):
    sleeper_env = None
    with runtime_base_scope(prefix="dr-c5surv-") as base:
        sleeper_env = {**os.environ, _RUNTIME_BASE_ENV: str(base)}
        sleeper = subprocess.Popen([sys.executable, "-c", _SLEEPER], env=sleeper_env, **no_console_creationflags())
        monkeypatch.setattr(door_posix, "_signal_owned", lambda owned, sig: None)
        with pytest.raises(AssertionError, match=str(sleeper.pid)):
            stop_everything_under_base(base, bound_secs=1.0, quiet_secs=0.2)
        assert base.exists()
        monkeypatch.undo()
    assert sleeper.poll() is not None
    assert not base.exists()


def test_a_live_process_naming_the_base_with_an_unreadable_environment_fails_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(door_posix, "_scan_base", lambda base, also: ({}, {424242: f"python {base}"}))
    with pytest.raises(AssertionError, match="424242"):
        stop_everything_under_base(tmp_path, bound_secs=1.0, quiet_secs=0.1)


_INNER_TEST = textwrap.dedent(
    """
    import json, os, subprocess, sys, time
    from pathlib import Path

    import coordinator_core.conftest  # noqa: F401 -- installs the foreign-kill tripwire
    from coordinator_core.warm.tests.test_door_read_deadline_posix import runtime_base  # noqa: F401
    from coordinator_core.warm.tests.test_runtime_base_leaves_no_process import _LAUNCHER, _RESPAWNER


    def test_inner(runtime_base):
        out = Path(os.environ["C5_INNER_OUT"])
        out.with_suffix(".base").write_text(str(runtime_base), encoding="utf-8")
        env = {**os.environ, "COORDINATOR_WARM_RUNTIME_BASE": str(runtime_base)}
        subprocess.run([sys.executable, "-c", _LAUNCHER, _RESPAWNER, str(out)], env=env, check=True)
        deadline = time.monotonic() + 15
        while not out.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if os.environ.get("C5_INNER_RAISES"):
            raise RuntimeError("the test body fails")
    """
)


@pytest.mark.parametrize("inner_raises", [False, True], ids=["passing-test", "raising-test"])
def test_the_runtime_base_fixture_itself_leaves_nothing_after_a_pytest_run(tmp_path, inner_raises):
    inner = tmp_path / "test_inner_probe.py"
    inner.write_text(_INNER_TEST, encoding="utf-8")
    out = tmp_path / "inner-pids.json"
    env = {k: v for k, v in os.environ.items() if k != _RUNTIME_BASE_ENV}
    env["C5_INNER_OUT"] = str(out)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[3]), *filter(None, [env.get("PYTHONPATH")])]
    )
    if inner_raises:
        env["C5_INNER_RAISES"] = "1"
    base_file = out.with_suffix(".base")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", str(inner), "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path)],
            env=env, capture_output=True, timeout=120, cwd=str(tmp_path), **no_console_creationflags(),
        )
        report = "\n".join(
            line for line in proc.stdout.decode("utf-8", "replace").splitlines()
            if "PytestUnknownMarkWarning" not in line and "pytest.mark." not in line
        )
        assert proc.returncode == (1 if inner_raises else 0), report[:3000]
        base = Path(base_file.read_text(encoding="utf-8"))
        assert _all_gone(out) == []
        assert _scan_base(base, ())[0] == {}
        assert not base.exists()
    finally:
        if base_file.exists():
            stop_everything_under_base(Path(base_file.read_text(encoding="utf-8")))


def test_a_real_cold_hook_with_autostart_at_its_default_leaves_no_process(cold_engine):
    entry, env = cold_engine
    clone = entry.parents[2]
    quiet_keys = ("COORDINATOR_WARM_LISTENER_AUTOSTART", "COORDINATOR_WARM_SERVER_AUTOSTART")
    with runtime_base_scope(prefix="dr-c5hook-", also_named=(clone,)) as base:
        hook_env = {k: v for k, v in env.items() if k not in quiet_keys}
        hook_env.update({_RUNTIME_BASE_ENV: str(base), "COORDINATOR_DOOR_STDIN_MODE": "hook"})
        proc = subprocess.run(
            [sys.executable, str(entry), _OP], input=_payload("echo hi"), capture_output=True, env=hook_env,
            cwd=str(clone), timeout=60, **no_console_creationflags(),
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.decode("utf-8", "replace")) == {}
        deadline = time.monotonic() + 60
        spawned: dict = {}
        while not spawned and time.monotonic() < deadline:
            spawned = _scan_base(base, ())[0]
            time.sleep(0.2)
        assert spawned, "the detached engine ask spawned nothing under the base, so this run proves nothing"
    assert not base.exists()
    assert _scan_base(base, ())[0] == {}
