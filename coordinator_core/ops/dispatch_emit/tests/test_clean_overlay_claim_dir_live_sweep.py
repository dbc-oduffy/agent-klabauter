"""A live overlay claim dir survives every deleter candidate between `_claim_run_dirs` and the pytest launch, on the POSIX and the Windows branch of `run_scratch`: the verdict is not `claim_lost` and a pytest argv is launched."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _HELPER,
    _IMPORTER,
    _importer_repo,
    _isolated_system_temp,  # noqa: F401
    _repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _scratch_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(tmp_path / "build-root"))
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.delenv(run_scratch.BUILD_PIN_ENV, raising=False)


class _Shim:
    """A module stand-in that reads through to the real module except for the named overrides."""

    def __init__(self, real, **override):
        self._real, self._override = real, override

    def __getattr__(self, name):
        return self._override[name] if name in self._override else getattr(self._real, name)


def _native_proc_start(pid):
    if sys.platform.startswith("linux"):
        return run_scratch._proc_start_linux(pid)
    return run_scratch._proc_start_darwin(pid)


@pytest.fixture(params=["posix", "windows"])
def branch(request, monkeypatch):
    """`run_scratch` on the real POSIX branch, or on its Windows branch (`os.name`, `sys.platform`, the pid and start-token
    probes stubbed to the live pid off Windows); only `run_scratch` sees the patched platform, so pathlib stays native."""
    if request.param == "windows":
        monkeypatch.setattr(run_scratch, "os", _Shim(os, name="nt"))
        monkeypatch.setattr(run_scratch, "sys", _Shim(sys, platform="win32"))
        if sys.platform != "win32":
            monkeypatch.setattr(run_scratch, "_pid_alive_windows", run_scratch._pid_alive_posix)
            monkeypatch.setattr(run_scratch, "_proc_start_windows", _native_proc_start)
        assert run_scratch.proc_start_scheme() == "win-filetime" and run_scratch.pid_alive(os.getpid())
    return request.param


def _candidate(root):
    return _git(root, "rev-parse", "HEAD").strip()


def _watch_claim(monkeypatch, tamper):
    """`_claim_run_dirs` hands back the real claim after `tamper(holder)`."""
    real = cov._claim_run_dirs
    seen: dict = {"holders": [], "launched": []}

    def claim(root, slug):
        holder, basetemp, tmp = real(root, slug)
        seen["holders"].append(holder)
        tamper(holder)
        return holder, basetemp, tmp

    monkeypatch.setattr(cov, "_claim_run_dirs", claim)
    return seen


def _spy_launch(monkeypatch, seen):
    """Each pytest launch records its argv and whether its claim holder was a live dir marked by this pid at that moment."""
    real = cov._run_pytest_retrying

    def run(argv, dest, env):
        holder = Path(argv[argv.index("--basetemp") + 1]).parent
        mark = run_scratch.read_mark(holder) if holder.is_dir() else None
        seen["launched"].append(
            {"argv": argv, "holder": holder, "alive": holder.is_dir(), "bt": (holder / "bt").is_dir(), "pid": (mark or {}).get("pid")}
        )
        return real(argv, dest, env)

    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def _assert_survived(out, seen, branch, launches=1):
    assert out.cause != cov.CLAIM_LOST_CAUSE, out
    assert len(seen["launched"]) >= launches, (out, seen["launched"])
    for launch in seen["launched"]:
        assert launch["alive"] and launch["bt"] and launch["pid"] == os.getpid(), launch
        win = PureWindowsPath(str(launch["holder"]).replace("/", "\\"))
        assert run_scratch._NAME_RE.match(win.name) and (win / "bt").name == "bt", win


def _dead_sibling(holder):
    """A claim of an exited pid beside `holder`: the sweep must still reap it."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    sibling = holder.parent / f"dead.20200101T000000Z.{child.pid}"
    sibling.mkdir()
    run_scratch._write_mark(sibling, run_scratch._claim_mark(child.pid, run_scratch.SCRATCH))
    return sibling


def _flipped_proc_start(monkeypatch):
    """A switch that makes this process's start token read in another format (hex) than the one recorded at claim."""
    real = run_scratch.proc_start
    state = {"on": False}

    def fresh(pid):
        token = real(pid)
        return hex(int(token)) if state["on"] and token and int(pid or 0) == os.getpid() else token

    monkeypatch.setattr(run_scratch, "proc_start", fresh)
    return state


def test_a_concurrent_sweep_before_the_first_gate_keeps_the_live_claim_and_reaps_the_dead_one(tmp_path, monkeypatch, branch):
    root, _ = _repo(tmp_path)
    reaped: list = []

    def sweep(holder):
        sibling = _dead_sibling(holder)
        reaped.extend(run_scratch.sweep_kind(holder.parent))
        assert str(sibling) in reaped and not sibling.exists()

    seen = _watch_claim(monkeypatch, sweep)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    _assert_survived(out, seen, branch)


def _partial_remove(monkeypatch, holder, remark_lands):
    """`_remove` as on Windows with a locked `.owner.json`: rmtree deletes `bt` then raises; the dead re-mark lands or raises."""
    real_rmtree = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path) == holder:
            shutil.rmtree(Path(path) / "bt")
            raise PermissionError(13, "locked", str(Path(path) / run_scratch.MARK_FILE))
        return real_rmtree(path, *args, **kwargs)

    real_mark = run_scratch._write_mark

    def mark(directory, payload):
        if Path(directory) == holder and not remark_lands:
            raise PermissionError(13, "locked", str(directory))
        return real_mark(directory, payload)

    monkeypatch.setattr(run_scratch.shutil, "rmtree", rmtree)
    monkeypatch.setattr(run_scratch, "_write_mark", mark)


@pytest.mark.parametrize("remark_lands", [False, True], ids=["remark-raises", "remark-lands"])
def test_a_partial_remove_of_the_live_holder_is_healed_and_never_leaves_a_dead_mark(tmp_path, monkeypatch, branch, remark_lands):
    root, _ = _repo(tmp_path)
    flip = _flipped_proc_start(monkeypatch)

    def doomed_sweep(holder):
        _partial_remove(monkeypatch, holder, remark_lands)
        flip["on"] = True
        try:
            run_scratch.sweep_kind(holder.parent)
        finally:
            flip["on"] = False

    seen = _watch_claim(monkeypatch, doomed_sweep)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    _assert_survived(out, seen, branch)


def test_one_false_dead_verdict_on_the_live_holder_does_not_cost_the_claim(tmp_path, monkeypatch, branch):
    """The verdict reads dead once, and the remove it leads to drops `bt`, raises and cannot re-mark."""
    root, _ = _repo(tmp_path)
    real_verdict = run_scratch.owner_verdict
    first = {"flip": True}

    def flaky_verdict(mark):
        if first["flip"] and mark.get("pid") == os.getpid() and not mark.get("complete"):
            first["flip"] = False
            return "dead"
        return real_verdict(mark)

    def doomed_sweep(holder):
        _partial_remove(monkeypatch, holder, remark_lands=False)
        monkeypatch.setattr(run_scratch, "owner_verdict", flaky_verdict)
        run_scratch.sweep_kind(holder.parent, keep=0)
        assert not first["flip"]

    seen = _watch_claim(monkeypatch, doomed_sweep)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    _assert_survived(out, seen, branch)


@pytest.mark.parametrize("with_sweep", [False, True], ids=["no-sweep", "sweep"])
def test_a_start_token_read_in_another_format_does_not_lose_a_live_pid_claim(tmp_path, monkeypatch, branch, with_sweep):
    root, _ = _repo(tmp_path)
    flip = _flipped_proc_start(monkeypatch)

    def reformat(holder):
        flip["on"] = True
        if with_sweep:
            run_scratch.sweep_kind(holder.parent)

    seen = _watch_claim(monkeypatch, reformat)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    _assert_survived(out, seen, branch)


def test_owner_verdict_never_calls_a_live_pid_dead_for_a_reformatted_start_token(tmp_path, monkeypatch, branch):
    holder = run_scratch.claim("repo", cov.RUN_HOLDER_KIND, "run1")
    flip = _flipped_proc_start(monkeypatch)
    flip["on"] = True

    assert run_scratch.owner_verdict(run_scratch.read_mark(holder)) != "dead"


def test_basetemp_removed_by_pytest_between_the_seeds_and_the_shard_spawn_is_restored(tmp_path, monkeypatch, branch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _spy_launch(monkeypatch, seen)
    inner = cov._run_pytest_retrying

    def seeds_then_rm_bt(argv, dest, env):
        done = inner(argv, dest, env)
        if _IMPORTER not in argv:
            shutil.rmtree(seen["holders"][0] / "bt")
        return done

    monkeypatch.setattr(cov, "_run_pytest_retrying", seeds_then_rm_bt)

    out = cov.verify(root, "run1", head, [READER], touched=[_HELPER, READER])

    _assert_survived(out, seen, branch, launches=2)
    assert any(_IMPORTER in launch["argv"] for launch in seen["launched"])


def test_a_sweep_in_the_mkdir_to_mark_window_of_claim_keeps_the_new_claim(tmp_path, monkeypatch, branch):
    root, _ = _repo(tmp_path)
    real_mark = run_scratch._write_mark
    state = {"done": False}

    def mark(directory, payload):
        directory = Path(directory)
        if not state["done"] and directory.parent.name == cov.RUN_HOLDER_KIND and not (directory / run_scratch.MARK_FILE).exists():
            state["done"] = True
            old = time.time() - run_scratch.MARKLESS_MAX_AGE_S - 60
            os.utime(directory, (old, old))
            run_scratch.sweep_kind(directory.parent)
        return real_mark(directory, payload)

    monkeypatch.setattr(run_scratch, "_write_mark", mark)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert state["done"]
    _assert_survived(out, seen, branch)


def test_the_full_verify_path_at_default_arguments_launches_pytest_under_a_live_claim(tmp_path, monkeypatch, branch):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _candidate(root), [READER])

    assert out.verdict == "green", out
    _assert_survived(out, seen, branch)
