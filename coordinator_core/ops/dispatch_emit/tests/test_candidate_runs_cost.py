"""candidate_runs: the binding log keeps an unattributed edit's cost flat in the run count and loses no miss."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token, run_write_prints as rwp
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.write_guards import _repo_root, record_run_own_edit

LIVE = "liverun"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(_repo_root, "resolve_repo_root", lambda cwd=None: str(root))
    monkeypatch.setattr(run_token, "live_records", lambda r: iter([{"run_id": LIVE, "session_id": "OTHER"}]))
    return root


def _runs_file(root: Path, run_id: str, *agents: str) -> None:
    """A binding written with no log line, as an engine older than the log leaves it."""
    target = record_dir(root, run_id) / rwp.AGENT_RUNS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({a: True for a in agents}), encoding="utf-8")


def _edit(root: Path, agent_id: str = "agent1") -> None:
    payload = {
        "tool_name": "Edit", "session_id": "S1", "cwd": str(root),
        "tool_input": {"file_path": str(root / "a.py"), "old_string": "x = 1", "new_string": "x = 2"},
    }
    if agent_id != "em":
        payload["agent_id"] = agent_id
    record_run_own_edit.check(payload)


def _missed(root: Path) -> list:
    """Run ids holding a miss line, then clears the lines."""
    found = []
    for path in (root / "state" / "warp").glob(f"*/{record_run_own_edit.MISS_FILE}"):
        found.append(path.parent.name)
        path.unlink()
    return sorted(found)


def _candidates(root: Path, agent_id: str, link: str | None = None) -> list:
    return [run_id for run_id, _ in rwp.candidate_runs(root, "S1", agent_id, link)]


def _log_dir(root: Path) -> Path:
    folder = rwp._binding_dir(root)
    assert folder is not None
    return folder


def _count_ops(root: Path, monkeypatch: pytest.MonkeyPatch, action) -> int:
    """Stat, open, listdir and scandir operations under `state/warp` while `action` runs."""
    under = os.path.normcase(str(root / "state" / "warp"))
    seen = [0]

    def note(path, count: int = 1) -> None:
        if isinstance(path, (str, os.PathLike)) and os.path.normcase(os.fspath(path)).startswith(under):
            seen[0] += count

    def counted(real):
        def call(path=".", *args, **kwargs):
            note(path)
            return real(path, *args, **kwargs)

        return call

    real_listdir, real_scandir = os.listdir, os.scandir

    def listdir(path="."):
        names = real_listdir(path)
        note(path, 1 + len(names))
        return names

    class Scan:
        def __init__(self, path):
            self.path, self.inner = path, real_scandir(path)
            note(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.inner.close()

        def close(self):
            self.inner.close()

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.inner)
            note(self.path, 2)  # the entry and the stat a caller can take from it
            return entry

    import builtins
    import io

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", counted(os.stat))
        patch.setattr(os, "lstat", counted(os.lstat))
        patch.setattr(os, "open", counted(os.open))
        patch.setattr(builtins, "open", counted(builtins.open))
        patch.setattr(io, "open", counted(io.open))
        patch.setattr(os, "listdir", listdir)
        patch.setattr(os, "scandir", Scan)
        action()
    return seen[0]


def test_an_unattributed_edit_costs_the_same_with_10_and_500_old_runs(repo: Path, monkeypatch) -> None:
    _runs_file(repo, "bound-run", "agent1")

    def measure(total: int, start: int) -> int:
        for index in range(start, total):
            _runs_file(repo, f"old-{index:04d}", "someone-else")
        rwp.rebuild_binding_log(repo)
        _edit(repo)  # warms one-time import and resolve work
        _missed(repo)
        return _count_ops(repo, monkeypatch, lambda: _edit(repo))

    # "bound-run" must stay among the newest runs, which is what the log is built from.
    def touch() -> None:
        os.utime(record_dir(repo, "bound-run") / rwp.AGENT_RUNS_FILE, (4e9, 4e9))

    touch()
    few = measure(10, 0)
    assert _missed(repo) == ["bound-run"]
    many = measure(500, 10)
    assert _missed(repo) == ["bound-run"]
    assert few == many


def test_the_log_gives_the_misses_the_full_scan_gives(repo: Path) -> None:
    for agent in ("sub", "em"):
        rwp.bind_leg(repo, f"dead-{agent}", agent)
        rwp.bind_leg(repo, LIVE, agent)
        rwp.bind_leg(repo, f"gone-{agent}", agent)
    for agent in ("sub", "em"):
        gone = record_dir(repo, f"gone-{agent}")
        for path in gone.iterdir():
            path.unlink()
        gone.rmdir()
    record_dir(repo, "linked").mkdir(parents=True)

    for agent in ("sub", "em", "stranger"):
        scanned = [r for r, agents in rwp._scan_bindings(repo)[0] if agent in agents]
        rwp.rebuild_binding_log(repo)
        assert rwp._logged_runs(repo, agent) is not None
        assert _candidates(repo, agent) == sorted(scanned)
        assert _candidates(repo, agent, "linked") == sorted({*scanned, "linked"})
    assert _candidates(repo, "sub") == ["dead-sub", LIVE]
    assert _candidates(repo, "em") == ["dead-em", LIVE]
    assert _candidates(repo, "stranger") == []

    _edit(repo, "sub")
    assert _missed(repo) == ["dead-sub", LIVE]
    _edit(repo, "stranger")
    assert _missed(repo) == []


def test_the_log_read_stops_at_the_run_limit_and_the_tail_limit(repo: Path, monkeypatch) -> None:
    rwp.rebuild_binding_log(repo)
    rwp.bind_leg(repo, "early", "agent1")
    rwp.bind_leg(repo, "late", "agent1")

    with monkeypatch.context() as patch:
        patch.setattr(rwp, "BOUND_SCAN_LIMIT", 1)
        assert rwp._logged_runs(repo, "agent1") == ["late"]
    with monkeypatch.context() as patch:
        patch.setattr(rwp, "BINDING_LOG_TAIL_BYTES", len(rwp._binding_line("late", "agent1")) + 1)
        assert rwp._logged_runs(repo, "agent1") == ["late"]


def test_a_bind_that_cannot_take_the_log_lock_still_gives_the_miss(repo: Path) -> None:
    rwp.rebuild_binding_log(repo)
    (_log_dir(repo) / rwp.BINDING_LOCK).touch()

    assert rwp.bind_leg(repo, "run1", "agent1")

    assert rwp._logged_runs(repo, "agent1") is None
    assert _candidates(repo, "agent1") == ["run1"]


def test_a_first_lookup_scans_once_then_reads_the_log(repo: Path, monkeypatch) -> None:
    _runs_file(repo, "old", "agent1")
    scans = []
    real = rwp._scan_bindings
    monkeypatch.setattr(rwp, "_scan_bindings", lambda root: scans.append(1) or real(root))

    _edit(repo)
    assert _missed(repo) == ["old"]
    _edit(repo)
    assert _missed(repo) == ["old"]
    assert len(scans) == 1


@pytest.mark.parametrize("damage", ["missing", "torn", "torn-tail"])
def test_a_missing_or_corrupt_log_still_gives_the_miss(repo: Path, damage: str) -> None:
    rwp.rebuild_binding_log(repo)
    rwp.bind_leg(repo, "run1", "agent1")
    log = _log_dir(repo) / rwp.BINDING_LOG
    if damage == "missing":
        log.unlink()
    elif damage == "torn":
        log.write_bytes(b'{"agent": "agent1", "ru{"agent": "z", "run": "r"}\n')
    else:
        log.write_bytes(b'{"agent": "agent1", "ru')
        rwp.bind_leg(repo, "run2", "other")

    assert _candidates(repo, "agent1") == ["run1"]
    assert rwp._logged_runs(repo, "agent1") == ["run1"]


def _failing_append(monkeypatch) -> None:
    def fail(folder, pairs, **kwargs):
        raise OSError("append refused")

    monkeypatch.setattr(rwp, "_append_bindings", fail)


def test_a_bind_whose_append_fails_before_a_build_gives_the_miss(repo: Path, monkeypatch) -> None:
    rwp.rebuild_binding_log(repo)
    with monkeypatch.context() as patch:
        _failing_append(patch)
        assert rwp.bind_leg(repo, "run1", "agent1")

    assert rwp._logged_runs(repo, "agent1") is None
    assert _candidates(repo, "agent1") == ["run1"]
    assert rwp._logged_runs(repo, "agent1") == ["run1"]


def test_a_bind_during_a_build_is_kept_and_a_failed_one_leaves_its_marker(repo: Path, monkeypatch) -> None:
    real = rwp._scan_bindings
    seen_mid_build = []

    def scan(root):
        monkeypatch.setattr(rwp, "_scan_bindings", real)
        found = real(root)
        # both bind after the scan read the tree
        rwp.bind_leg(repo, "during", "agent1")
        seen_mid_build.append(_candidates(repo, "agent1"))
        with monkeypatch.context() as patch:
            _failing_append(patch)
            rwp.bind_leg(repo, "failed", "agent2")
        return found

    monkeypatch.setattr(rwp, "_scan_bindings", scan)
    rwp.rebuild_binding_log(repo)

    assert seen_mid_build == [["during"]]
    assert rwp._logged_runs(repo, "agent2") is None
    assert _candidates(repo, "agent2") == ["failed"]
    assert _candidates(repo, "agent1") == ["during"]
    assert rwp._logged_runs(repo, "agent2") == ["failed"]


def test_a_build_that_cannot_append_leaves_the_log_unmarked(repo: Path, monkeypatch) -> None:
    rwp.rebuild_binding_log(repo)
    _runs_file(repo, "old", "agent1")
    _failing_append(monkeypatch)

    rwp.rebuild_binding_log(repo)

    assert not (_log_dir(repo) / rwp.BINDING_COMPLETE).exists()
    assert _candidates(repo, "agent1") == ["old"]


_BIND_CHILD = """
import sys, time
from pathlib import Path
from coordinator_core.ops.dispatch_emit import run_write_prints as rwp
root, run_id, agent, go = sys.argv[1:]
while not Path(go).exists():
    time.sleep(0.005)
assert rwp.bind_leg(Path(root), run_id, agent)
"""


def test_two_processes_binding_at_once_both_give_the_miss(repo: Path, tmp_path: Path) -> None:
    rwp.rebuild_binding_log(repo)
    go = tmp_path / "go"
    package_root = Path(rwp.__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(package_root)}
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _BIND_CHILD, str(repo), run_id, agent, str(go)], env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for run_id, agent in (("run-a", "agent-a"), ("run-b", "agent-b"))
    ]
    go.touch()
    assert [child.wait(timeout=60) for child in children] == [0, 0]

    folder = _log_dir(repo)
    lines = (folder / rwp.BINDING_LOG).read_bytes().splitlines()
    dirty = [p for p in folder.iterdir() if p.name.startswith(rwp.BINDING_DIRTY_PREFIX)]
    assert len(lines) == 2 or (len(lines) == 1 and dirty)
    assert _candidates(repo, "agent-a") == ["run-a"]
    assert _candidates(repo, "agent-b") == ["run-b"]
