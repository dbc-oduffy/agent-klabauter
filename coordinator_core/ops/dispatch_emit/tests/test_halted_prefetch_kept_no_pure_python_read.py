"""The stage-path kept-blob prefetch reads through one `git cat-file --batch`, never the pure-Python pack reader."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.git import git_objects, git_state
from coordinator_core.testing import git_setup
from coordinator_core.git import run as git_run
from coordinator_core.ops.dispatch_emit import halted_hold_release as hr
from coordinator_core.ops.dispatch_emit import landing_halted_view
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]


def _git(root: Path, *args: str, stdin: str = "") -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, input=stdin,
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(root: Path):
    """Two halted runs: f0 keeps a blob that differs from HEAD (held), f1 keeps the HEAD blob (released)."""
    _git(root, "init", "-q")
    paths = []
    for i in range(2):
        _write(root / f"f{i}.py", f"x = {i}\n")
        paths.append(f"f{i}.py")
    _git(root, "add", *paths)
    _git(root, "commit", "-q", "-m", "head")
    for i, p in enumerate(paths):
        kept = _git(root, "hash-object", "-w", "--stdin", stdin=f"x = {i + 100}\n") if i == 0 else _git(root, "rev-parse", f"HEAD:{p}")
        run_id = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 300 - i))}-{i:06x}"
        rec = root / "state/warp" / run_id
        sizing = f"state/sizings/s{i}.yaml"
        _write(root / sizing, "status: open\n")
        _write(rec / "run.json", json.dumps({"sizing_rel": sizing}))
        _write(rec / "halted.json", json.dumps({
            "status": "halted", "sizing_rel": sizing, "run_artifacts": {"withheld": {p: "halt-record-only"}},
        }))
        _write(rec / "kept.json", json.dumps({"chunks": {"X1": {"paths": {p: kept}}}, "plan_gate": None}))
    for p in paths:
        _write(root / p, "# uncommitted\n")
    return sorted(d.name for d in (root / "state/warp").iterdir())


def _forbid_pure_python_reads(monkeypatch) -> list:
    calls: list = []

    def boom(*args, **kwargs):
        calls.append(args)
        raise AssertionError("pure-Python object read on the stage path")

    monkeypatch.setattr(git_objects, "_read_object", boom)
    monkeypatch.setattr(git_state, "_read_object", boom)
    return calls


def _count_cat_file(monkeypatch) -> list:
    inputs: list = []
    real = git_run.run_git

    def counting(args, **kwargs):
        if list(args[:2]) == ["cat-file", "--batch"]:
            inputs.append(kwargs.get("input", b"").decode().split())
        return real(args, **kwargs)

    monkeypatch.setattr(git_run, "run_git", counting)
    return inputs


def test_prefetch_then_kept_at_head_reads_through_one_cat_file(tmp_path, monkeypatch):
    run_ids = _repo(tmp_path)
    reads = _forbid_pure_python_reads(monkeypatch)
    inputs = _count_cat_file(monkeypatch)
    with hr.release_scope() as state:
        hr.prefetch_kept_at_head(tmp_path, run_ids)
        assert state["blobs"] is not None
        released = set()
        for run_id in run_ids:
            record = hr._record(tmp_path, run_id)
            released |= hr.kept_at_head_paths(tmp_path, record, hr._halted_marker(record))
    assert released == {"f1.py"}
    assert len(inputs) == 1
    assert reads == []


def test_a_scope_without_a_prefetch_keeps_the_local_reader(tmp_path, monkeypatch):
    run_ids = _repo(tmp_path)
    inputs = _count_cat_file(monkeypatch)
    with hr.release_scope():
        got = hr._blob_batch(tmp_path, ["HEAD:f0.py"])
    assert got == {"HEAD:f0.py": b"x = 0\n"}
    assert inputs == []  # served in process, no spawn
    assert run_ids


def test_head_entry_equal_to_the_kept_sha_is_not_asked_of_git_when_the_spine_is_cached(tmp_path, monkeypatch):
    run_ids = _repo(tmp_path)
    head = git_state.head_sha(tmp_path)
    landing_halted_view._SPINES.clear()
    assert landing_halted_view.tree_entries(tmp_path, head, ["f0.py", "f1.py"]) is not None
    _forbid_pure_python_reads(monkeypatch)
    inputs = _count_cat_file(monkeypatch)
    with hr.release_scope():
        hr.prefetch_kept_at_head(tmp_path, run_ids)
        released = set()
        for run_id in run_ids:
            record = hr._record(tmp_path, run_id)
            released |= hr.kept_at_head_paths(tmp_path, record, hr._halted_marker(record))
    assert released == {"f1.py"}
    assert len(inputs) == 1
    assert "HEAD:f1.py" not in inputs[0]  # entry sha equals the kept sha: aliased, not read
    assert "HEAD:f0.py" in inputs[0]  # entry sha differs from the kept sha: still read


def test_a_cold_spine_is_not_read_in_process(tmp_path, monkeypatch):
    run_ids = _repo(tmp_path)
    landing_halted_view._SPINES.clear()
    _forbid_pure_python_reads(monkeypatch)
    inputs = _count_cat_file(monkeypatch)
    with hr.release_scope():
        hr.prefetch_kept_at_head(tmp_path, run_ids)
    assert landing_halted_view._SPINES == {}
    assert "HEAD:f1.py" in inputs[0]
