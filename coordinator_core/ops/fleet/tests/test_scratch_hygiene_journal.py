"""``fleet.scratch_hygiene`` records every deletion before it happens. Temporary repos only."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import psutil
import pytest

from coordinator_core.codex_runner import roster
from coordinator_core.ops import deletion_citations, deletion_log
from coordinator_core.ops.deletion_journal import trigger_scope
from coordinator_core.ops.fleet import scratch_hygiene, scratch_hygiene_apply
from coordinator_core.ops.fleet.tests._scratch_hygiene_fixture import age

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture(autouse=True)
def _isolation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setattr(roster, "live_records", lambda: [])


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)


def _entry(repo: Path, name: str) -> Path:
    entry = repo / "scratch" / name
    entry.mkdir(parents=True)
    (entry / "f.txt").write_bytes(b"data\n")
    age(entry)
    return entry


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    (root / "scratch").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "tools" / "run.py").write_text('P = "scratch/likeness/f.txt"\n', encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "tools/run.py")
    return root


def _run(repo: Path, **params) -> dict:
    return scratch_hygiene.run_hygiene(
        {"repo_root": str(repo), "cadence": "distill", "apply": True, "budget_secs": 30, **params}
    )


def _rows(repo_root) -> "list[dict]":
    path = deletion_log.log_path(repo_root)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines() if line]


def test_row_is_on_disk_when_removal_starts(repo, monkeypatch) -> None:
    entry = _entry(repo, "likeness")
    seen: "list[list[dict]]" = []
    real = scratch_hygiene_apply.remove_tree_no_follow
    monkeypatch.setattr(
        scratch_hygiene_apply, "remove_tree_no_follow", lambda p: (seen.append(_rows(repo)), real(p))
    )
    result = _run(repo, trigger="pruner-timer")
    (row,) = seen[0]
    assert (row["path"], row["bytes"], row["trigger"], row["deleter"]) == (
        "scratch/likeness", 5, "pruner-timer", "scratch_hygiene",
    )
    assert row["named_by"] == ["tools/run.py:1"]
    assert not entry.exists()
    assert result["named_inputs"] == [{"path": "scratch/likeness", "named_by": ["tools/run.py:1"]}]
    assert result["log_unwritable"] == [] and result["tracked_deleted"] == []


def test_trigger_falls_back_to_the_scope_then_the_cadence(repo) -> None:
    _entry(repo, "one")
    with trigger_scope("housekeeping-cycle"):
        _run(repo)
    _entry(repo, "two")
    _run(repo)
    assert [r["trigger"] for r in _rows(repo)] == ["housekeeping-cycle", "unlabelled:cadence=distill"]


@pytest.mark.parametrize("bad", ["", 3])
def test_a_bad_trigger_is_refused_and_deletes_nothing(repo, bad) -> None:
    entry = _entry(repo, "one")
    assert _run(repo, trigger=bad)["contract_exit"] == 2
    assert entry.exists() and _rows(repo) == []


def test_unwritable_log_does_not_keep_the_entry(repo) -> None:
    (repo / ".coordinator-local").write_text("", encoding="utf-8")
    entry = _entry(repo, "one")
    result = _run(repo)
    assert not entry.exists()
    assert result["log_unwritable"] == ["scratch/one"]
    assert [r["path"] for r in _rows(None)] == ["scratch/one"]


def test_failed_deletion_adds_a_failed_row(repo, monkeypatch) -> None:
    entry = _entry(repo, "one")

    def refuse(_path) -> None:
        raise OSError(13, "denied")

    monkeypatch.setattr(scratch_hygiene_apply, "remove_tree_no_follow", refuse)
    _run(repo)
    assert entry.exists()
    assert [(r["event"], r.get("errno")) for r in _rows(repo)] == [("deleting", None), ("failed", 13)]


def test_dry_run_writes_nothing(repo) -> None:
    entry = _entry(repo, "one")
    result = _run(repo, apply=False)
    assert entry.exists() and _rows(repo) == [] and _rows(None) == []
    assert "log_unwritable" not in result


def test_several_deletions_spawn_once_from_run_git(repo, monkeypatch) -> None:
    for name in ("one", "two", "three"):
        _entry(repo, name)
    calls: "list[object]" = []
    spawns: "list[object]" = []
    real_git = deletion_citations.run_git
    real_popen = subprocess.Popen

    class _Counted(real_popen):
        def __init__(self, args, *a, **k):
            spawns.append(args)
            super().__init__(args, *a, **k)

    monkeypatch.setattr(deletion_citations, "run_git", lambda *a, **k: (calls.append(a), real_git(*a, **k))[1])
    monkeypatch.setattr(subprocess, "Popen", _Counted)
    assert _run(repo)["walk"]["deleted"] == 3
    assert len(calls) == 1 and len(spawns) == 1


def test_slow_lookup_does_not_cut_the_run_to_one_deletion(repo, monkeypatch) -> None:
    for name in ("one", "two", "three"):
        _entry(repo, name)
    real = deletion_citations.tracked_scratch_citations

    def slow(root):
        time.sleep(1.0)
        return real(root)

    monkeypatch.setattr("coordinator_core.ops.deletion_journal.tracked_scratch_citations", slow)
    assert _run(repo, budget_secs=0.8)["walk"]["deleted"] == 3


def test_tracked_file_is_deleted_and_listed(repo) -> None:
    entry = _entry(repo, "one")
    _git(repo, "add", "scratch/one/f.txt")
    result = _run(repo)
    assert not entry.exists()
    assert _rows(repo)[0]["tracked"] == ["scratch/one/f.txt"]
    assert result["tracked_deleted"] == [
        {"path": "scratch/one", "tracked": ["scratch/one/f.txt"], "tracked_changed": []}
    ]


def test_file_added_to_the_index_after_planning_is_listed(repo, monkeypatch) -> None:
    _entry(repo, "one")
    _entry(repo, "two")
    _git(repo, "add", "scratch/one/f.txt")
    real = scratch_hygiene.classify_entry

    def classify(entry, **kwargs):
        rec = real(entry, **kwargs)
        if os.path.basename(entry) == "two":
            _git(repo, "add", "scratch/two/f.txt")
        return rec

    monkeypatch.setattr(scratch_hygiene, "classify_entry", classify)
    _run(repo)
    assert {r["path"]: r["tracked"] for r in _rows(repo)} == {
        "scratch/one": ["scratch/one/f.txt"],
        "scratch/two": ["scratch/two/f.txt"],
    }


def test_keep_manifest_entry_stays(repo) -> None:
    kept = _entry(repo, "kept")
    (repo / "state").mkdir()
    (repo / "state" / "scratch-keep.yaml").write_text(
        "keep:\n  - {path: scratch/kept, keep_until: 2999-01-01, reason: r}\n", encoding="utf-8"
    )
    _run(repo)
    assert kept.exists() and _rows(repo) == []


@pytest.mark.parametrize("name", ["codex-home", "codex-tmp"])
def test_codex_folder_stays_while_a_worker_is_live_and_goes_after(repo, monkeypatch, name) -> None:
    folder = _entry(repo, name)
    record = {"cwd": str(repo), "pid": os.getpid(), "start_epoch": psutil.Process().create_time() + 1}
    monkeypatch.setattr(roster, "live_records", lambda: [record])
    result = _run(repo)
    assert folder.exists() and _rows(repo) == []
    assert "codex-worker-running" in [r.get("reason") for r in result["records"]]
    monkeypatch.setattr(roster, "live_records", lambda: [])
    _run(repo)
    assert not folder.exists()
