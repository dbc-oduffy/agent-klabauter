"""residue_paths with 400 halted records: path-keyed index reads, no index scan, no spawn, under 50 ms process time."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_hold_release as hr
from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HALTED = 400
HOLDERS = 3
BUDGET_MS = 50.0


def _git(root: Path, *args: str, stdin: str = "") -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, input=stdin,
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _rid(age: int, tail: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - age))}-{tail}"


def _fixture(root: Path) -> tuple[list, list, str]:
    """`HALTED` indexed halted runs, one withheld file each; the first `HOLDERS` have full halt records whose kept
    blob differs from HEAD (so they hold). Returns (landing write set, holder paths, landing run id)."""
    _git(root, "init", "-q")
    kept = _git(root, "hash-object", "-w", "--stdin", stdin="x = 'kept'\n")
    paths = [f"f{i}.py" for i in range(HALTED)]
    for p in paths:
        _write(root / p, "x = 0\n")
    _git(root, "add", *paths)
    _git(root, "commit", "-q", "-m", "head")
    (root / "state" / "warp").mkdir(parents=True, exist_ok=True)
    idx.rebuild(root)
    for i, p in enumerate(paths):
        run_id = _rid(300 + i, f"{i:06x}")
        idx.add_run(root, run_id, [p])
        if i >= HOLDERS:
            continue
        _write(root / p, "# uncommitted\n")
        rec = root / "state/warp" / run_id
        sizing = f"state/sizings/s{i}.yaml"
        _write(root / sizing, "status: open\n")
        _write(rec / "run.json", json.dumps({"sizing_rel": sizing}))
        _write(rec / "halted.json", json.dumps({
            "status": "halted", "sizing_rel": sizing, "run_artifacts": {"withheld": {p: "halt-record-only"}},
        }))
        _write(rec / "kept.json", json.dumps({"chunks": {"X1": {"paths": {p: kept}}}, "plan_gate": None}))
    landing = _rid(10, "ffffff")
    return paths[: HOLDERS + 1] + ["unheld.py"], paths[:HOLDERS], landing


def _count_spawns(monkeypatch) -> list:
    calls: list = []
    real_popen = subprocess.Popen

    class CountingPopen(real_popen):
        def __init__(self, *a, **k):
            calls.append(a[0] if a else k.get("args"))
            super().__init__(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    for name in ("posix_spawn", "posix_spawnp", "spawnv", "spawnve", "spawnvp", "spawnvpe", "system"):
        real = getattr(os, name, None)
        if real is not None:
            monkeypatch.setattr(os, name, lambda *a, _r=real, _n=name, **k: calls.append(_n) or _r(*a, **k))
    return calls


def test_residue_paths_400_halted_records_under_50ms_zero_spawns_no_index_scan(tmp_path, monkeypatch):
    write_set, holders, landing = _fixture(tmp_path)
    spawns = _count_spawns(monkeypatch)
    real_scandir = os.scandir
    index_dir = os.fspath(idx._dir(tmp_path))

    def guarded_scandir(path="."):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == index_dir:
            raise AssertionError("residue_paths scanned the index directory")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", guarded_scandir)
    real_read_bytes = Path.read_bytes
    opened: list = []

    def counting_read(self):
        if os.fspath(self).startswith(index_dir):
            opened.append(self.name)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read)

    t0 = time.process_time()
    got = hr.residue_paths(tmp_path, landing, paths=write_set)
    elapsed_ms = (time.process_time() - t0) * 1000

    assert got == frozenset(holders)
    assert spawns == []
    assert elapsed_ms < BUDGET_MS
    assert len({n for n in opened if n.endswith(".json")}) <= HOLDERS + 1


def test_residue_paths_still_reports_nothing_for_a_write_set_no_run_withholds(tmp_path):
    _fixture(tmp_path)
    assert hr.residue_paths(tmp_path, _rid(10, "ffffff"), paths=["unheld.py", "elsewhere/x.py"]) == frozenset()
