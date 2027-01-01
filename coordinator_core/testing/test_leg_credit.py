"""Tree identity, the per-file pass store and the reporter's read observation (`leg_credit`, `leg_reporter`)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.testing import git_setup
from coordinator_core.testing import leg_batch, leg_credit
from coordinator_core.testing.leg_reporter import ENGINE_ROOT_ENV, RESULTS_ENV
from coordinator_core.win_portability import no_console_creationflags

REPO = Path(__file__).resolve().parents[2]
RUN = "credit-run"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                   check=True, capture_output=True, **no_console_creationflags())


def _write(root: Path, name: str, body: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body.encode("utf-8"))


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    engine = (tmp_path / "engine-checkout").resolve()
    _write(engine, "engine.py", "E = 1\n")
    _git(engine, "init", "-q")
    _git(engine, "add", "-A")
    _git(engine, "commit", "-qm", "engine")
    monkeypatch.setenv(ENGINE_ROOT_ENV, str(engine))
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, ".gitignore", "ignored.txt\n")
    _write(root, "src/mod.py", "X = 1\n")
    _write(root, "tests/test_a.py", "def test_ok():\n    assert True\n")
    _write(root, "tests/test_b.py", "def test_ok():\n    assert True\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _credit(root: Path, cwd: Path | None = None, fire: str = f"{RUN}#1") -> leg_credit.LegCredit:
    return leg_credit.for_run(root, cwd or root, RUN, fire, ["py"])


def _digest(root: Path) -> str:
    return _credit(root).snapshot().digest


def test_a_commit_of_the_same_content_keeps_the_digest(repo):
    _write(repo, "src/mod.py", "X = 2\n")
    _write(repo, "src/new.py", "Y = 1\n")
    (repo / "tests" / "test_b.py").unlink()
    dirty = _digest(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "same content")
    assert _digest(repo) == dirty


@pytest.mark.parametrize("change", [
    lambda r: _write(r, "src/mod.py", "X = 2\n"),
    lambda r: _write(r, "src/untracked.py", "Z = 1\n"),
    lambda r: (r / "src" / "mod.py").unlink(),
], ids=["edited", "untracked", "deleted"])
def test_a_content_change_changes_the_digest(repo, change):
    before = _digest(repo)
    change(repo)
    assert _digest(repo) != before


def test_the_extra_tokens_and_pytest_addopts_are_part_of_the_digest(repo, monkeypatch):
    before = _digest(repo)
    assert leg_credit.for_run(repo, repo, RUN, "f", ["other-python"]).snapshot().digest != before
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    assert _digest(repo) != before


@pytest.mark.parametrize("prefix", leg_credit.RECORD_PREFIXES)
def test_a_write_under_a_record_prefix_keeps_the_digest_and_is_not_covered(repo, prefix):
    before = _digest(repo)
    _write(repo, prefix + "x.json", "{}")
    snap = _credit(repo).snapshot()
    assert snap.digest == before
    assert not snap.covers(prefix + "x.json") and not snap.covers(prefix.rstrip("/"))


def test_coverage_names_digested_files_and_their_directories_with_posix_separators(repo):
    snap = _credit(repo).snapshot()
    assert snap.covers("src/mod.py") and snap.covers("src") and snap.covers("")
    assert not snap.covers(".git") and not snap.covers("ignored.txt") and not snap.covers(str(repo))


def test_ignored_package_metadata_is_covered_and_part_of_the_digest(repo):
    _write(repo, ".gitignore", "*.egg-info/\nignored.txt\n")
    _write(repo, "pkg.egg-info/entry_points.txt", "[pytest11]\n")
    snap = _credit(repo).snapshot()
    assert snap.covers("pkg.egg-info/entry_points.txt") and snap.covers("pkg.egg-info")
    _write(repo, "pkg.egg-info/entry_points.txt", "[pytest11]\nx = y\n")
    assert _digest(repo) != snap.digest


def test_the_engine_checkout_is_covered_and_part_of_the_digest(repo, tmp_path):
    engine = (tmp_path / "engine-checkout").resolve()
    snap = _credit(repo).snapshot()
    assert snap.covers((engine / "engine.py").as_posix()) and snap.covers(engine.as_posix())
    assert not snap.covers((engine / "absent.py").as_posix())
    _write(engine, "engine.py", "E = 2\n")
    assert _digest(repo) != snap.digest


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="symlinks need privilege on Windows")
def test_a_symlink_is_digested_by_its_link_text(repo):
    link = repo / "src" / "link"
    link.symlink_to("mod.py")
    first = _digest(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "link")
    assert _digest(repo) == first
    link.unlink()
    link.symlink_to("../tests/test_a.py")
    assert _digest(repo) != first


def test_a_git_failure_or_a_hidden_index_entry_gives_no_snapshot(repo, monkeypatch):
    for flag in ("--skip-worktree", "--assume-unchanged"):
        _git(repo, "update-index", flag, "src/mod.py")
        assert _credit(repo).snapshot() is None
        _git(repo, "update-index", flag.replace("--", "--no-"), "src/mod.py")
    assert _credit(repo).snapshot() is not None
    (repo / ".git" / "index").write_bytes(b"not an index")
    assert _credit(repo).snapshot() is None


def _events(*files, outcome="passed", touched=()):
    ids = [f"{f}::test_ok" for f in files]
    events = [*touched, {"k": "collected", "ids": ids}]
    for node in ids:
        events += [{"k": "start", "id": node, "t": 0.0}, {"k": "done", "id": node, "outcome": outcome, "dur": 0.1}]
    return events


def _touched(phase="run", file="tests/test_a.py", paths=(), child=False):
    return {"k": "touched", "file": file, "phase": phase, "paths": list(paths), "child": child}


def _record(repo, events, targets=("tests/test_a.py",), rc=0, timed_out=False, before=None, after=None):
    credit = _credit(repo)
    snap = credit.snapshot()
    return credit.record(list(targets), events, rc, timed_out, before or snap, after or snap)


def test_a_whole_pass_is_recorded_and_credited_with_its_fire(repo):
    assert _record(repo, _events("tests/test_a.py")) == ["tests/test_a.py"]
    credit = _credit(repo, fire=f"{RUN}#2")
    found = credit.credited(["tests/test_a.py", "tests/test_b.py"], credit.snapshot())
    assert list(found) == ["tests/test_a.py"]
    assert found["tests/test_a.py"]["fire"] == f"{RUN}#1" and found["tests/test_a.py"]["passed"] == 1
    _write(repo, "src/mod.py", "X = 2\n")
    assert credit.credited(["tests/test_a.py"], credit.snapshot()) == {}


@pytest.mark.parametrize("kwargs", [
    {"events": _events("tests/test_a.py", outcome="failed"), "rc": 1},
    {"events": _events("tests/test_a.py", outcome="skipped")},
    {"events": _events("tests/test_a.py")[:-1], "timed_out": True},
    {"events": [{"k": "collected", "ids": []}]},
    {"events": _events("tests/test_a.py"), "targets": ("tests/test_a.py::test_ok",)},
    {"events": _events("tests/test_a.py"), "rc": 2},
    {"events": _events("tests/test_a.py"), "rc": 1},
    {"events": _events("tests/test_a.py", touched=[_touched(paths=["ignored.txt"])])},
    {"events": _events("tests/test_a.py", touched=[_touched(paths=["/engine/file.py"])])},
    {"events": _events("tests/test_a.py", touched=[_touched(child=True)])},
], ids=["failed", "skipped", "unfinished", "uncollected", "node-id", "exit-2", "exit-1-no-failure",
        "uncovered-read", "engine-read", "child"])
def test_record_refuses(repo, kwargs):
    assert _record(repo, **kwargs) == []


def test_record_refuses_a_changed_or_unproven_tree(repo):
    before = _credit(repo).snapshot()
    _write(repo, "src/mod.py", "X = 2\n")
    assert _record(repo, _events("tests/test_a.py"), before=before) == []
    credit = _credit(repo)
    snap = credit.snapshot()
    assert credit.record(["tests/test_a.py"], _events("tests/test_a.py"), 0, False, None, snap) == []
    assert credit.record(["tests/test_a.py"], _events("tests/test_a.py"), 0, False, snap, None) == []


def test_a_timed_out_leg_still_records_its_whole_passed_files(repo):
    events = _events("tests/test_a.py")
    events += [{"k": "collected", "ids": ["tests/test_b.py::test_ok"]},
               {"k": "start", "id": "tests/test_b.py::test_ok", "t": 0.0}]
    targets = ("tests/test_a.py", "tests/test_b.py")
    assert _record(repo, events, targets=targets, rc=124, timed_out=True) == ["tests/test_a.py"]


def test_an_uncovered_read_bars_its_file_and_every_later_one(repo):
    _write(repo, "tests/test_c.py", "def test_ok():\n    assert True\n")
    files = ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")
    events = _events(*files)
    events.insert(4, _touched(file="tests/test_b.py", paths=["ignored.txt"]))
    assert _record(repo, events, targets=files) == ["tests/test_a.py"]


@pytest.mark.parametrize("phase", ["session", "collect"])
def test_an_uncovered_read_before_the_first_test_bars_the_leg(repo, phase):
    events = _events("tests/test_a.py", touched=[_touched(phase=phase, file=None, paths=["ignored.txt"])])
    assert _record(repo, events) == []


def test_a_corrupt_store_is_a_miss(repo):
    assert _record(repo, _events("tests/test_a.py"))
    store = leg_credit.record_dir(repo, RUN) / leg_credit.STORE_FILE
    store.write_text("{", encoding="utf-8")
    credit = _credit(repo)
    assert credit.credited(["tests/test_a.py"], credit.snapshot()) == {}


def test_a_subproject_cwd_keys_by_repo_relative_path(repo):
    credit = _credit(repo, cwd=repo / "tests")
    snap = credit.snapshot()
    assert credit.record(["test_a.py"], _events("test_a.py"), 0, False, snap, snap) == ["test_a.py"]
    assert credit.credited(["test_a.py"], snap)["test_a.py"]["file"] == "tests/test_a.py"
    root_credit = _credit(repo)
    assert root_credit.credited(["tests/test_a.py"], snap)


def test_two_fires_that_record_nothing_get_different_ids(repo):
    assert leg_credit.next_fire(repo, RUN) == f"{RUN}#1"
    assert leg_credit.next_fire(repo, RUN) == f"{RUN}#2"
    assert leg_credit.next_fire(repo, "../escape") is None


def test_no_run_id_or_fire_means_no_credit(repo):
    assert leg_credit.for_run(repo, repo, None, "f", []) is None
    assert leg_credit.for_run(repo, repo, RUN, None, []) is None


def _observe(tmp_path: Path, cwd: Path, files: list[str], env: dict[str, str] | None = None) -> list[dict]:
    ids = tmp_path / "ids.txt"
    ids.write_text("\n".join(files), encoding="utf-8")
    results = tmp_path / "events.jsonl"
    inherited = {**os.environ, "PYTHONPATH": str(REPO)}
    proc = subprocess.run(
        [sys.executable, "-c", tlr._IDS_RUNNER, str(ids), "-q", "-p", "no:cacheprovider",
         f"--basetemp={tmp_path / 'bt'}"],
        cwd=cwd, env={**inherited, RESULTS_ENV: str(results), **(env or {})}, capture_output=True, text=True,
        timeout=120, **no_console_creationflags())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return leg_batch.read_events(results)


def _bad(events: list[dict], snap: leg_credit.Snapshot) -> list[dict]:
    return [e for e in events if e["k"] == "touched" and (e["child"] or not all(map(snap.covers, e["paths"])))]


def test_an_uncovered_read_in_conftest_start_up_bars_the_leg(repo, tmp_path):
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "ignored.txt", "x")
    _write(repo, "tests/conftest.py",
           "from pathlib import Path\nSEEN = (Path(__file__).parent.parent / 'ignored.txt').read_text()\n")
    events = _observe(tmp_path, repo, ["tests/test_a.py"])
    credit = _credit(repo)
    snap = credit.snapshot()
    bad = _bad(events, snap)
    assert [e["paths"] for e in bad] == [["ignored.txt"]] and bad[0]["phase"] != "run"
    assert credit.record(["tests/test_a.py"], events, 0, False, snap, snap) == []


def test_reads_and_children_are_attributed_to_their_test_file(repo, tmp_path):
    engine = tmp_path / "engine"
    _write(engine, "data.txt", "x")
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "tests/test_a.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/test_b.py",
           "import os, subprocess, sys\n\ndef test_ok():\n"
           "    open(os.path.join(os.environ['COORDINATOR_ENGINE_ROOT'], 'data.txt')).close()\n"
           "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n")
    events = _observe(tmp_path, repo, ["tests/test_a.py", "tests/test_b.py"], {ENGINE_ROOT_ENV: str(engine)})
    credit = _credit(repo)
    snap = credit.snapshot()
    bad = _bad(events, snap)
    assert {e["file"] for e in bad} == {"tests/test_b.py"}
    assert any(e["child"] for e in bad)
    assert any(p.endswith("/engine/data.txt") for e in bad for p in e["paths"])
    files = ["tests/test_a.py", "tests/test_b.py"]
    assert credit.record(files, events, 0, False, snap, snap) == ["tests/test_a.py"]


@pytest.mark.parametrize("body", [
    "import multiprocessing, os\n\ndef test_ok():\n"
    "    p = multiprocessing.get_context('spawn').Process(target=os.getpid)\n    p.start()\n    p.join()\n",
    "import sqlite3\n\ndef test_ok():\n    sqlite3.connect('ignored.txt').close()\n",
    "import sqlite3\n\ndef test_ok():\n    sqlite3.connect('file:ignored.txt', uri=True).close()\n",
], ids=["multiprocessing", "sqlite", "sqlite-uri"])
def test_a_reader_python_does_not_open_itself_bars_its_file(repo, tmp_path, body):
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "ignored.txt", "")
    _write(repo, "tests/test_b.py", body)
    files = ["tests/test_a.py", "tests/test_b.py"]
    events = _observe(tmp_path, repo, files, {ENGINE_ROOT_ENV: str(REPO)})
    snap = leg_credit.Snapshot("d", frozenset(_paths(events) - {"ignored.txt"}), frozenset({""}))
    assert _credit(repo).record(files, events, 0, False, snap, snap) == ["tests/test_a.py"]


def _paths(events: list[dict]) -> set[str]:
    return {p for e in events if e["k"] == "touched" for p in e["paths"]} | {"tests/test_a.py", "tests/test_b.py"}


def test_a_guard_observer_is_exempt_only_in_its_own_conftest(repo, tmp_path):
    body = ("import subprocess, sys\n\n"
            "def _resolve_live_doe_lessons_outbox():\n"
            "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n\n"
            "_resolve_live_doe_lessons_outbox()\n")
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "coordinator_core/conftest.py", body)
    _write(repo, "coordinator_core/test_c.py", "def test_ok():\n    assert True\n")
    _write(repo, "tests/conftest.py", body)
    exempt = _observe(tmp_path, repo, ["coordinator_core/test_c.py"])
    assert not [e for e in exempt if e["k"] == "touched" and e["child"]]
    (tmp_path / "events.jsonl").unlink()
    assert [e for e in _observe(tmp_path, repo, ["tests/test_a.py"]) if e["k"] == "touched" and e["child"]]


def test_a_real_engine_test_file_has_no_uncovered_read_and_no_child(tmp_path):
    credit = leg_credit.for_run(REPO, REPO / "coordinator_core", RUN, "f", [])
    snap = credit.snapshot()
    assert snap is not None
    events = _observe(tmp_path, REPO / "coordinator_core", ["testing/test_content_root_fixture.py"],
                      {ENGINE_ROOT_ENV: str(REPO)})
    assert any(e["k"] == "touched" for e in events)
    assert _bad(events, snap) == [], json.dumps(_bad(events, snap), indent=1)
