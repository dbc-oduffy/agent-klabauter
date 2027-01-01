"""Unit tests for atlas_catchup: watermark, one git log spawn, pending repairs, ACTED facts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.cartography import atlas_catchup as ac
from coordinator_core.testing import git_setup
from coordinator_core.cartography.atlas_freshness import ACTED_LEDGER_RELPATH, read_acted
from coordinator_core.git.run import GitResult
from coordinator_core.ops import check_atlas_watch_drift

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
_FILE_INDEX = """\
---
last_mapped: 2026-08-06
---

# File index

## Directory → system

### cartography — atlas tooling

`coordinator_core/cartography/`
"""
_PAGE = "docs/architecture/systems/cartography.md"
_PAGE_TEXT = "---\nsystem: cartography\nfiles: 0\nlines: 10\n---\n\n# cartography\n"
_NEW = "coordinator_core/cartography/new_mod.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, **_NO_WINDOW
    ).stdout.strip()


def _commit(repo: Path, rel: str, text: str = "x = 1\n") -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", f"touch {rel}")
    return _git(repo, "rev-parse", "HEAD")


def _remove(repo: Path, rel: str) -> str:
    _git(repo, "rm", "-q", rel)
    _git(repo, "commit", "-q", "-m", f"rm {rel}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "docs/architecture/systems").mkdir(parents=True)
    (root / "docs/architecture/file-index.md").write_text(_FILE_INDEX, encoding="utf-8")
    (root / _PAGE).write_text(_PAGE_TEXT, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "atlas")
    return root


@pytest.fixture
def spawns(monkeypatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real = ac.run_git

    def _counting(args, *a, **k):
        calls.append(["git", *args])
        return real(args, *a, **k)

    monkeypatch.setattr(ac, "run_git", _counting)
    return calls


@pytest.fixture
def no_spawn(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(ac, "run_git", _boom)


def _seed(repo: Path, folded: list[str] | None = None, sha: str | None = None) -> None:
    """Write a watermark with file reads only, so it can run under `no_spawn`."""
    ac._write_watermark(repo, sha or ac._read_head(repo), folded or [])


def _watermark(repo: Path) -> str:
    return json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))["sha"]


def test_first_run_seeds_the_watermark_at_head_without_a_spawn(repo, no_spawn):
    head = (repo / ".git/refs/heads/main").read_text(encoding="utf-8").strip()
    res = ac.catch_up(repo)
    assert (res.ran, res.spawns, res.reason) == (False, 0, "seeded")
    assert json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))["sha"] == head
    assert not (repo / ac.PENDING_RELPATH).exists()


def test_steady_state_spawns_nothing(repo, no_spawn):
    _seed(repo)
    res = ac.catch_up(repo)
    assert (res.ran, res.spawns, res.reason) == (False, 0, "up-to-date")


def test_moved_head_runs_one_log_and_one_listing_and_queues_the_repair(repo, spawns, monkeypatch):
    listings: list[list[str]] = []
    real = ac.atlas_freshness.run_git
    monkeypatch.setattr(ac.atlas_freshness, "run_git", lambda args, **k: listings.append(args) or real(args, **k))
    _seed(repo)
    head = _commit(repo, _NEW)
    spawns.clear()
    res = ac.catch_up(repo)
    assert len(spawns) == 1 and spawns[0][:4] == ["git", "-c", "core.quotepath=off", "log"]
    assert [a[0] for a in listings] == ["ls-tree"]
    assert (res.ran, res.spawns, res.pending) == (True, 2, 1)
    assert ac.read_pending(repo) == {_PAGE: 1}
    fact = read_acted(repo)[_PAGE]
    assert (fact.kind, fact.sha) == ("repair_pending", head)
    assert json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))["sha"] == head
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""


def test_second_catch_up_after_a_fold_is_a_no_op(repo, monkeypatch):
    _seed(repo)
    head = _commit(repo, _NEW)
    ac.catch_up(repo)
    monkeypatch.setattr(ac, "run_git", lambda *a, **k: pytest.fail("spawned"))
    res = ac.catch_up(repo)
    assert (res.ran, res.spawns) == (False, 0)
    assert json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))["sha"] == head


def test_a_folded_commit_records_no_second_fact(repo):
    existing = "coordinator_core/cartography/mod.py"
    _commit(repo, existing)
    _seed(repo)
    head = _commit(repo, existing, "x = 2\n")
    _seed(repo, folded=[head], sha=_git(repo, "rev-parse", "HEAD~1"))
    res = ac.catch_up(repo)
    assert res.ran and res.facts == 0
    assert read_acted(repo) == {}
    assert _watermark(repo) == head


def test_a_folded_commit_still_counts_towards_the_recount(repo):
    _seed(repo)
    head = _commit(repo, _NEW)
    _seed(repo, folded=[head], sha=_git(repo, "rev-parse", "HEAD~1"))
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {_PAGE: 1}


def test_pending_is_replaced_not_added_to(repo):
    _seed(repo)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 40, "docs/architecture/systems/gone.md": -3})
    _commit(repo, _NEW)
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {_PAGE: 1}
    _commit(repo, "coordinator_core/cartography/second_mod.py")
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {_PAGE: 2}


def test_add_then_delete_in_one_range_leaves_an_empty_queue(repo):
    _seed(repo)
    _commit(repo, _NEW)
    _remove(repo, _NEW)
    res = ac.catch_up(repo)
    assert res.ran and res.pending == 0
    assert ac.read_pending(repo) == {}
    assert (repo / _PAGE).read_text(encoding="utf-8") == _PAGE_TEXT


def test_add_then_delete_across_runs_clears_the_queued_repair(repo):
    _seed(repo)
    _commit(repo, _NEW)
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {_PAGE: 1}
    _remove(repo, _NEW)
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {}


def test_delete_of_a_counted_file_is_minus_one(repo):
    old = "coordinator_core/cartography/old_mod.py"
    _commit(repo, old)
    _commit(repo, _PAGE, _PAGE_TEXT.replace("files: 0", "files: 1"))
    _seed(repo)
    _remove(repo, old)
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {_PAGE: -1}


def test_modification_is_a_content_drift_fact_with_no_pending(repo):
    existing = "coordinator_core/cartography/mod.py"
    _commit(repo, existing)
    _seed(repo)
    _commit(repo, existing, "x = 2\n")
    ac.catch_up(repo)
    assert ac.read_pending(repo) == {}
    assert read_acted(repo)[_PAGE].kind == "content_drift"


def test_missing_watermark_commit_reseeds_and_queues_the_wrong_count(repo):
    head = _commit(repo, _NEW)
    _seed(repo, sha="f" * 40)
    res = ac.catch_up(repo)
    assert (res.ran, res.reason) == (False, "reseeded")
    assert read_acted(repo)["docs/architecture/file-index.md"].kind == "catch_up_reseeded"
    assert _watermark(repo) == head
    assert ac.read_pending(repo) == {_PAGE: 1}


@pytest.mark.parametrize("returncode,timed_out", [(128, False), (-1, True)])
def test_a_failed_git_log_keeps_the_watermark_and_the_range_is_read_again(repo, monkeypatch, returncode, timed_out):
    before = _git(repo, "rev-parse", "HEAD")
    _seed(repo)
    head = _commit(repo, _NEW)
    real = ac.run_git
    monkeypatch.setattr(ac, "run_git", lambda *a, **k: GitResult(returncode, "", "boom", timed_out))
    res = ac.catch_up(repo)
    assert (res.ran, res.reason) == (False, "log-failed")
    assert _watermark(repo) == before
    assert ac.read_pending(repo) == {} and read_acted(repo) == {}
    monkeypatch.setattr(ac, "run_git", real)
    assert ac.catch_up(repo).ran
    assert _watermark(repo) == head and ac.read_pending(repo) == {_PAGE: 1}


def test_a_failed_recount_keeps_watermark_and_queue_and_records_nothing(repo, monkeypatch):
    before = _git(repo, "rev-parse", "HEAD")
    _seed(repo)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 5})
    head = _commit(repo, _NEW)
    real = ac.atlas_freshness.recount
    monkeypatch.setattr(ac.atlas_freshness, "recount", lambda *a, **k: None)
    res = ac.catch_up(repo)
    assert (res.ran, res.reason) == (False, "recount-failed")
    assert _watermark(repo) == before
    assert ac.read_pending(repo) == {_PAGE: 5} and read_acted(repo) == {}
    monkeypatch.setattr(ac.atlas_freshness, "recount", real)
    assert ac.catch_up(repo).ran
    assert _watermark(repo) == head and ac.read_pending(repo) == {_PAGE: 1}


def test_an_empty_recount_advances_and_empties_the_queue(repo, monkeypatch):
    _seed(repo)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 5})
    head = _commit(repo, _NEW)
    monkeypatch.setattr(ac.atlas_freshness, "recount", lambda *a, **k: {})
    assert ac.catch_up(repo).ran
    assert _watermark(repo) == head and ac.read_pending(repo) == {}


def test_a_range_over_the_cap_is_read_oldest_first_over_successive_runs(repo):
    cap = ac.CATCHUP_RANGE_CAP
    existing = "coordinator_core/cartography/mod.py"
    _commit(repo, existing)
    _seed(repo)
    _git(repo, "checkout", "-q", "-b", "side")
    _commit(repo, "coordinator_core/cartography/side_mod.py")
    _git(repo, "checkout", "-q", "main")
    shas = [_commit(repo, existing, "x = 2\n")]
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    shas.append(_git(repo, "rev-parse", "HEAD"))
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    for i in range(cap + 3):
        shas.append(_git(repo, "commit-tree", tree, "-p", shas[-1], "-m", f"empty {i}"))
    _git(repo, "reset", "-q", "--hard", shas[-1])

    assert ac.catch_up(repo).ran
    assert _watermark(repo) == shas[cap - 1]
    facts = read_acted(repo)
    assert facts["docs/architecture/file-index.md"].kind == "catch_up_capped"
    assert facts[_PAGE].kind == "repair_pending"
    assert ac.read_pending(repo) == {_PAGE: 2}
    assert ac.catch_up(repo).ran
    assert _watermark(repo) == shas[-1]
    assert ac.read_pending(repo) == {_PAGE: 2}


def test_reset_past_a_page_correction_queues_the_page(repo):
    added = _commit(repo, _NEW)
    _commit(repo, _PAGE, _PAGE_TEXT.replace("files: 0", "files: 1"))
    _seed(repo)
    _git(repo, "reset", "-q", "--hard", added)
    assert ac.catch_up(repo).ran
    assert ac.read_pending(repo) == {_PAGE: 1}
    assert _watermark(repo) == added


def test_a_range_that_does_not_start_at_the_watermark_recounts(repo):
    base = _git(repo, "rev-parse", "HEAD")
    _commit(repo, _NEW)
    _commit(repo, _PAGE, _PAGE_TEXT.replace("files: 0", "files: 1"))
    _seed(repo)
    _git(repo, "reset", "-q", "--hard", base)
    head = _commit(repo, "coordinator_core/cartography/notes.txt")
    assert ac.catch_up(repo).ran
    assert _watermark(repo) == head
    assert ac.read_pending(repo) == {}
    _seed(repo, sha=base)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 9})
    assert ac.catch_up(repo).ran
    assert ac.read_pending(repo) == {}


_RACER = """
import sys, time
from pathlib import Path
from coordinator_core.cartography import atlas_catchup as ac

repo, gate, me = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
real = ac._behind


def held(*args):
    out = real(*args)
    (gate / me).touch()
    deadline = time.monotonic() + 30
    while len(list(gate.iterdir())) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    return out


ac._behind = held
print(ac.catch_up(repo).reason)
"""


def test_two_processes_racing_over_one_range_record_it_once(repo, tmp_path):
    existing = "coordinator_core/cartography/mod.py"
    _commit(repo, existing)
    _seed(repo)
    _commit(repo, existing, "x = 2\n")
    head = _commit(repo, _NEW)
    gate = tmp_path / "gate"
    gate.mkdir()
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[3]))
    racers = [
        subprocess.Popen(
            [sys.executable, "-c", _RACER, str(repo), str(gate), str(n)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **_NO_WINDOW,
        )
        for n in range(2)
    ]
    outputs = [r.communicate(timeout=60) for r in racers]
    assert [r.returncode for r in racers] == [0, 0], outputs
    assert sorted(out.strip() for out, _ in outputs) == ["folded", "superseded"]
    rows = (repo / ACTED_LEDGER_RELPATH).read_text(encoding="utf-8").splitlines()
    assert sorted(json.loads(r)["kind"] for r in rows) == ["content_drift", "repair_pending"]
    assert _watermark(repo) == head and ac.read_pending(repo) == {_PAGE: 2}


def test_a_watermark_moved_by_a_peer_is_not_overwritten(repo, monkeypatch):
    _seed(repo)
    _commit(repo, _NEW)
    real = ac._behind

    def _peer(*args):
        out = real(*args)
        _seed(repo, sha="e" * 40)
        return out

    monkeypatch.setattr(ac, "_behind", _peer)
    res = ac.catch_up(repo)
    assert (res.ran, res.reason) == (False, "superseded")
    assert _watermark(repo) == "e" * 40
    assert ac.read_pending(repo) == {} and read_acted(repo) == {}


def test_check_atlas_watch_drift_prints_acted_for_the_page(repo, monkeypatch, capsys):
    _seed(repo)
    _commit(repo, _NEW)
    ac.catch_up(repo)
    monkeypatch.chdir(repo)
    assert check_atlas_watch_drift.main([]) == 0
    assert "ACTED cartography " in capsys.readouterr().out


def test_head_resolves_from_packed_refs(repo):
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "pack-refs", "--all")
    assert not (repo / ".git/refs/heads/main").exists()
    assert ac._read_head(repo) == head


def test_head_resolves_through_a_worktree_gitfile(repo, tmp_path):
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    assert (wt / ".git").is_file()
    assert ac._read_head(wt) == _git(wt, "rev-parse", "HEAD")


def test_detached_head_resolves(repo):
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "--detach")
    assert ac._read_head(repo) == head


def test_settle_commit_replaces_the_queue_and_advances(repo):
    parent = _git(repo, "rev-parse", "HEAD")
    _seed(repo)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 1, "other.md": 2})
    head = _commit(repo, _NEW)
    ac.settle_commit(repo, {"other.md": 3, _PAGE: 0}, head, parent)
    assert ac.read_pending(repo) == {"other.md": 3}
    wm = json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))
    assert wm == {"sha": head, "folded": [head]}


def test_settle_commit_keeps_the_watermark_when_parent_differs(repo):
    _seed(repo)
    before = _git(repo, "rev-parse", "HEAD")
    head = _commit(repo, _NEW)
    ac.settle_commit(repo, {}, head, "d" * 40)
    wm = json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))
    assert wm == {"sha": before, "folded": [head]}


@pytest.mark.parametrize("case", ["behind-is-none", "head-moved", "lock-busy"])
def test_settle_commit_leaves_the_commit_to_catch_up(repo, monkeypatch, case):
    parent = _git(repo, "rev-parse", "HEAD")
    _seed(repo)
    ac._write_json(repo / ac.PENDING_RELPATH, {_PAGE: 1})
    head = _commit(repo, _NEW)
    before = (repo / ac.WATERMARK_RELPATH).read_bytes()
    if case == "behind-is-none":
        ac.settle_commit(repo, None, head, parent)
    elif case == "head-moved":
        _commit(repo, "notes.txt")
        ac.settle_commit(repo, {}, head, parent)
    else:
        monkeypatch.setattr(ac, "LOCK_WAIT_SECS", 0.05)
        with ac._state_lock(repo):
            ac.settle_commit(repo, {}, head, parent)
    assert ac.read_pending(repo) == {_PAGE: 1}
    assert (repo / ac.WATERMARK_RELPATH).read_bytes() == before


def test_settle_commit_caps_the_folded_list(repo):
    _seed(repo, folded=[f"{i:040x}" for i in range(ac.FOLDED_CAP)])
    head = _git(repo, "rev-parse", "HEAD")
    ac.settle_commit(repo, {}, head, "d" * 40)
    folded = json.loads((repo / ac.WATERMARK_RELPATH).read_text(encoding="utf-8"))["folded"]
    assert len(folded) == ac.FOLDED_CAP and folded[-1] == head


@pytest.mark.parametrize("status,expected", [("A", True), ("D", True), ("M", False)])
def test_an_ordered_prefix_atlas_counts_non_source_files(tmp_path, status, expected):
    index = tmp_path / "docs/architecture/file-index.md"
    index.parent.mkdir(parents=True)
    index.write_text(
        "## Directory \u2192 system rules\n\n| # | prefix | system |\n|---|---|---|\n| 1 | `coordinator/lib/` | lib |\n",
        encoding="utf-8",
    )
    commits = [("a" * 40, ["b" * 40], [(status, "coordinator/lib/setup.md")])]
    assert ac._can_change_counts(tmp_path, commits) is expected


def test_read_pending_tolerates_garbage(repo):
    path = repo / ac.PENDING_RELPATH
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")
    assert ac.read_pending(repo) == {}


def test_idle_tick_throttles_per_repo(repo, monkeypatch):
    ac._next_tick.pop(repo.resolve(), None)
    clock = [1000.0]
    monkeypatch.setattr(ac.time, "monotonic", lambda: clock[0])
    _seed(repo)
    _commit(repo, _NEW)
    assert ac.on_idle_tick([repo]) is True
    _commit(repo, "coordinator_core/cartography/again.py")
    assert ac.on_idle_tick([repo]) is False
    clock[0] += ac.CATCHUP_INTERVAL_SECS + 1
    assert ac.on_idle_tick([repo]) is True
    assert ac.read_pending(repo) == {_PAGE: 2}


def test_idle_tick_records_fold_error_and_never_raises(repo, monkeypatch):
    ac._next_tick.pop(repo.resolve(), None)
    monkeypatch.setattr(ac, "catch_up", lambda r: (_ for _ in ()).throw(RuntimeError("boom")))
    assert ac.on_idle_tick([repo]) is False
    assert read_acted(repo)["docs/architecture/file-index.md"].kind == "fold_error"
