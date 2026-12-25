"""A held checkout in the persisted unlanded-repos roster is neither swept nor passed to the unlanded-ask pass, and land_resume skips or parks its entries."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_resume, stranded_wait
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.warm import breadcrumb, recovery_roots

HOLD = (".coordinator-local", "automatic-recovery.hold")


def _checkout(path: Path) -> Path:
    return write_checkout_head(path)


def _hold(repo: Path) -> Path:
    marker = Path(repo, *HOLD)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("held\n", encoding="utf-8")
    return marker


@pytest.fixture
def tick(tmp_path, monkeypatch):
    held = tmp_path / "held"
    sibling = tmp_path / "sibling"
    swept: list = []
    passed: list = []
    monkeypatch.setattr(recovery_roots, "registered_roots", lambda: frozenset())
    monkeypatch.setattr(recovery_roots, "eligible", lambda root, registered: True)
    monkeypatch.setattr(stranded_wait, "sweep", lambda repo, now: swept.append(Path(repo)))
    monkeypatch.setattr(
        stranded_wait, "_roster", lambda served, registered: list(dict.fromkeys([*served, held, sibling]))
    )
    monkeypatch.setattr(stranded_wait, "_unlanded_pass", lambda repos, now: passed.extend(repos))

    def run() -> tuple:
        swept.clear()
        passed.clear()
        stranded_wait.on_idle_tick([sibling], 10.0)
        return list(swept), list(passed)

    return held, sibling, run


def test_without_a_marker_the_persisted_roster_dispatches_both_repos(tick):
    held, sibling, run = tick
    swept, passed = run()
    assert set(swept) == {sibling, held}, "a waiter parked in a repo that sent no request must start too"
    assert held in passed and sibling in passed


def test_a_held_repo_in_the_persisted_roster_is_skipped_and_its_sibling_still_advances(tick):
    held, sibling, run = tick
    _hold(held)
    swept, passed = run()
    assert swept == [sibling]
    assert passed == [sibling]


def test_a_held_served_repo_is_not_swept(tick):
    held, sibling, run = tick
    _hold(sibling)
    swept, passed = run()
    assert swept == [held] and passed == [held]


def test_removing_the_marker_makes_the_held_repo_eligible_again(tick):
    held, sibling, run = tick
    marker = _hold(held)
    assert run()[1] == [sibling]
    marker.unlink()
    _, passed = run()
    assert held in passed and sibling in passed


def test_a_scratch_root_roster_entry_is_dropped_from_rediscovery(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(scratch))
    monkeypatch.delenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", raising=False)
    inside = _checkout(scratch / "door")
    ordinary = _checkout(tmp_path / "project")
    roster = tmp_path / "unlanded-repos.json"
    roster.write_text(json.dumps({"repos": [str(inside), str(ordinary)]}), encoding="utf-8")
    monkeypatch.setattr(stranded_wait, "_roster_path", lambda: roster)
    registered = frozenset({inside, ordinary})
    assert stranded_wait._roster([], registered) == [str(ordinary)]


@pytest.fixture
def queue_root(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    return tmp_path / "engine"


def _enqueue(queue_root, repo: Path, run_id: str = "run-1") -> None:
    assert land_resume.enqueue(queue_root, run_id, {"root": str(repo), "mode": "product"}, "land_run.commit")


def test_next_due_skips_a_held_entry_and_claims_it_once_the_marker_is_removed(queue_root, tmp_path):
    repo = _checkout(tmp_path / "repo")
    marker = _hold(repo)
    _enqueue(queue_root, repo)
    assert land_resume.next_due(queue_root, time.time()) is None
    assert land_resume.load(queue_root, "run-1") is not None
    marker.unlink()
    claimed = land_resume.next_due(queue_root, time.time())
    assert claimed is not None and claimed.name == "run-1" + land_resume.CLAIMED_SUFFIX


def test_a_held_entry_does_not_block_a_sibling_entry(queue_root, tmp_path):
    held = _checkout(tmp_path / "held")
    sibling = _checkout(tmp_path / "sibling")
    _hold(held)
    _enqueue(queue_root, held, "run-a")
    _enqueue(queue_root, sibling, "run-b")
    claimed = land_resume.next_due(queue_root, time.time())
    assert claimed is not None and claimed.name == "run-b" + land_resume.CLAIMED_SUFFIX


def _pending(queue_root, run_id: str) -> bool:
    return land_resume._path(queue_root, run_id, land_resume.PENDING_SUFFIX).is_file()


def _log_text(queue_root) -> str:
    return (land_resume.queue_dir(queue_root) / land_resume.LOG_FILENAME).read_text(encoding="utf-8")


def test_an_entry_whose_checkout_was_deleted_is_parked_and_no_directory_is_created(queue_root, tmp_path):
    missing = tmp_path / "deleted-checkout"
    _enqueue(queue_root, missing)
    assert land_resume.next_due(queue_root, time.time()) is None
    assert not missing.exists()
    assert _pending(queue_root, "run-1")
    assert not land_resume._path(queue_root, "run-1", land_resume.DONE_SUFFIX).exists()
    assert land_resume.PARKED_NOTE == "repo-root-missing" and "repo-root-missing" in _log_text(queue_root)


def test_an_entry_pointing_at_a_non_git_stub_directory_is_parked_and_stays_unchanged(queue_root, tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    _enqueue(queue_root, stub)
    assert land_resume.next_due(queue_root, time.time()) is None
    assert sorted(path.name for path in stub.iterdir()) == []
    assert _pending(queue_root, "run-1")


def test_a_parked_entry_is_kept_and_resumes_once_the_checkout_returns(queue_root, tmp_path):
    missing = tmp_path / "later"
    _enqueue(queue_root, missing)
    assert land_resume.next_due(queue_root, time.time()) is None
    assert _pending(queue_root, "run-1")
    _checkout(missing)
    claimed = land_resume.next_due(queue_root, time.time())
    assert claimed is not None and claimed.name == "run-1" + land_resume.CLAIMED_SUFFIX


def test_an_entry_with_a_relative_repo_root_is_parked_with_a_reason_and_never_claimed(queue_root, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _checkout(tmp_path / "rel")
    _hold(tmp_path / "rel")
    _enqueue(queue_root, Path("rel"))
    assert land_resume.parked_reason({"repo_root": "rel"}) == land_resume.PARKED_INVALID_NOTE
    assert land_resume.next_due(queue_root, time.time()) is None
    assert _pending(queue_root, "run-1")
    assert land_resume.PARKED_INVALID_NOTE in _log_text(queue_root)


_FIRST_TICK_PROBE = """
import json, sys, time
from pathlib import Path
from coordinator_core.ops.dispatch_emit import stranded_wait
root = Path(sys.argv[1])
stranded_wait.recovery_roots.registered_roots = lambda: frozenset({root.resolve()})
before = set(sys.modules)
stranded_wait.on_idle_tick([root], time.time())
loaded = sorted(m for m in set(sys.modules) - before if m.startswith("coordinator_core"))
print(json.dumps({"loaded": loaded}))
"""


def test_the_first_idle_tick_in_a_fresh_process_loads_nothing_lazily(tmp_path):
    import os
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[4]
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"), "PYTHONPATH": str(repo_root)}
    checkout = _checkout(tmp_path / "repo")
    done = subprocess.run(
        [sys.executable, "-c", _FIRST_TICK_PROBE, str(checkout)], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout.strip().splitlines()[-1])
    assert report["loaded"] == []


def test_a_non_git_stub_in_the_persisted_roster_gets_no_unlanded_pass(tmp_path, monkeypatch):
    stub = tmp_path / "stub"
    stub.mkdir()
    sibling = _checkout(tmp_path / "sibling")
    roster = tmp_path / "unlanded-repos.json"
    roster.write_text(json.dumps({"repos": [str(stub), str(sibling)]}), encoding="utf-8")
    monkeypatch.setattr(stranded_wait, "_roster_path", lambda: roster)
    registered = frozenset({stub.resolve(), sibling.resolve()})
    assert stranded_wait._roster([], registered) == [str(sibling)]
