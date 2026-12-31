"""plan.record_landed: lists by default, writes only the ``mark`` group under apply, pages, and its git
spawn count and process time stay bounded as targets grow."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.benchmarks.commit_leg_profile import _ChildMeter
from coordinator_core.git import run as git_run
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import plan_record_landed as op
from coordinator_core.ops.tests.test_deliverable_cascade_kinds import _init_repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _run_id(n: int, stamp: str = "20261201T000000") -> str:
    return f"warp-fixture-{n:06x}-{stamp}-{n:06x}"


def _plan_rel(n: int) -> str:
    return f"docs/plans/p-{n:06x}.md"


def _git(root: Path, *args: str) -> str:
    done = git_run.run_git(list(args), cwd=str(root))
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A", "--", ".", ":!.coordinator-local")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _plan(n: int, disposition: str = "open") -> str:
    front = {
        "title": "p", "status": "executing", "plan_id": f"pln-fixture-{n:06x}",
        "deliverable_id": f"dlv-fixture-{n:06x}",
    }
    rows = [{"id": "C1", "title": "one", "writes": [f"src/{n}.py"], "disposition": disposition}]
    return (
        f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n\n# p\n\n## Tasks\n\n"
        f"```yaml plan-tasks\n{yaml.safe_dump(rows, sort_keys=False)}```\n"
    )


def _record(root: Path, n: int, *, tests: str = "pass", outcome: bool = True, marker: dict | None = None,
            stamp: str = "20261201T000000") -> str:
    run_id = _run_id(n, stamp)
    base = f"state/warp/{run_id}"
    _write(root, f"{base}/manifest.json", json.dumps({"plan_id": f"pln-fixture-{n:06x}", "rows": [{"id": "C1"}]}))
    if outcome:
        review = {"criterion": {"status": "met"}, "tests": {"status": tests}}
        _write(root, f"{base}/run-outcome.json", json.dumps({"inline_review": review}))
    if marker is not None:
        _write(root, f"{base}/halted.json", json.dumps(marker))
    return run_id


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-4000-8000-000000000000")
    repo = tmp_path / "repo"
    _init_repo(repo)
    return repo


def _landed(root: Path, numbers: list) -> str:
    for n in numbers:
        _write(root, _plan_rel(n), _plan(n))
        _write(root, f"src/{n}.py", "base\n")
    _commit(root, "base")
    for n in numbers:
        _write(root, f"src/{n}.py", "landed\n")
    return _commit(root, "hand land")


def _call(root: Path, **params) -> dict:
    return op._handler(params, repo_root=root / ".git")


def _at_head(root: Path, rel: str) -> str:
    return _git(root, "show", f"HEAD:{rel}")


@pytest.mark.parametrize("params", [
    {}, {"targets": []}, {"targets": "x"}, {"targets": ["x"], "apply": "yes"}, {"targets": ["x"], "limit": 51},
    {"targets": ["x"], "limit": 0}, {"targets": ["x"], "offset": -1}, {"targets": ["x"], "offset": True},
    {"targets": ["x"], "extra": 1},
])
def test_bad_params_are_refused(tmp_path, params):
    with pytest.raises(CallerFacingValidationError):
        op._handler(params, repo_root=tmp_path)


def test_only_the_mark_group_is_written_and_a_second_apply_writes_nothing(root):
    sha = _landed(root, [1, 2, 3, 4])
    mark = _record(root, 1, marker={"status": "landed", "sha": sha})
    failed = _record(root, 2, tests="fail", marker={"status": "landed", "sha": sha})
    silent = _record(root, 3, outcome=False, marker={"status": "landed", "sha": sha})
    halted = _record(root, 4, marker={"status": "halted"})
    _commit(root, "records")

    out = _call(root, targets=[mark, failed, silent, halted, "nothing-here"], apply=True)

    got = {g: [e.get("run_id") for e in v] for g, v in out["groups"].items() if v}
    assert got == {
        "mark": [mark], "tests_failed": [failed], "no_outcome": [silent], "halted_met": [halted],
        "unmatched": [None],
    }, out
    assert "dispatch.record_halted_run_landed" in out["groups"]["halted_met"][0]["next_action"]
    assert out["counts"]["landed_after_halt"] == 1 and out["commit_sha"], out
    assert "status: landed" in _at_head(root, _plan_rel(1))
    for n in (2, 3, 4):
        assert "status: executing" in _at_head(root, _plan_rel(n))

    head = _git(root, "rev-parse", "HEAD")
    again = _call(root, targets=[mark], apply=True)
    assert again["commit_sha"] is None and _git(root, "rev-parse", "HEAD") == head, again


def test_a_dirty_plan_is_skipped_and_left_alone(root):
    sha = _landed(root, [1])
    run_id = _record(root, 1, marker={"status": "landed", "sha": sha})
    _commit(root, "records")
    dirty = _plan(1) + "\na peer's edit\n"
    _write(root, _plan_rel(1), dirty)

    out = _call(root, targets=[run_id], apply=True)

    assert out["commit_sha"] is None and out["skipped"][0]["plan"] == _plan_rel(1), out
    assert (root / _plan_rel(1)).read_text(encoding="utf-8") == dirty


def test_a_sha_off_head_is_never_written(root):
    _landed(root, [1])
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    _git(root, "checkout", "-q", "-b", "side")
    _write(root, "src/1.py", "elsewhere\n")
    off = _commit(root, "off head")
    _git(root, "checkout", "-q", branch)
    run_id = _record(root, 1, marker={"status": "landed", "sha": off})
    _commit(root, "records")

    out = _call(root, targets=[run_id], apply=True)

    assert out["commit_sha"] is None and "ancestor" in out["skipped"][0]["reason"], out
    assert "disposition: open" in _at_head(root, _plan_rel(1))


@pytest.mark.parametrize("target", [_plan_rel(1), "pln-fixture-000001"])
def test_a_plan_target_finds_its_run_and_an_own_landing_is_read_from_the_log(root, target):
    _write(root, _plan_rel(1), _plan(1))
    _write(root, "src/1.py", "base\n")
    run_id = _record(root, 1, stamp="20200101T000000")
    _commit(root, "base")
    _write(root, "src/1.py", "landed\n")
    sha = _commit(root, "land\n\nDeliverable-Id: dlv-fixture-000001\nLands-Chunks: C1")
    today = _git(root, "log", "-1", "--format=%cd", "--date=format:%Y%m%dT%H%M%S")
    (root / f"state/warp/{run_id}").rename(root / f"state/warp/{_run_id(1, today)}")

    out = _call(root, targets=[target])

    [entry] = out["groups"]["mark"]
    assert (entry["landed_sha"], entry["rows"]) == (sha, ["C1"]), out


def test_a_plan_with_no_run_and_an_own_landing_with_no_commit_are_not_marked(root):
    _write(root, _plan_rel(1), _plan(1))
    _write(root, _plan_rel(2), _plan(2))
    run_id = _record(root, 2)
    _commit(root, "base")

    out = _call(root, targets=[_plan_rel(1), run_id], apply=True)

    assert [e["plan"] for e in out["groups"]["no_run"]] == [_plan_rel(1)], out
    assert [e["run_id"] for e in out["groups"]["no_landed_commit"]] == [run_id], out
    assert out["commit_sha"] is None


def test_an_executing_plan_with_no_open_row_gets_the_status_step_alone(root):
    _write(root, _plan_rel(1), _plan(1, "coded"))
    run_id = _record(root, 1)
    _commit(root, "base")

    out = _call(root, targets=[run_id], apply=True)

    assert [e["run_id"] for e in out["groups"]["mark"]] == [run_id], out
    assert "status: landed" in _at_head(root, _plan_rel(1))


def test_offset_and_limit_page_over_targets(root):
    out = _call(root, targets=["a", "b", "c"], limit=2)
    assert (out["next_offset"], [e["target"] for e in out["groups"]["unmatched"]]) == (2, ["a", "b"])
    out = _call(root, targets=["a", "b", "c"], limit=2, offset=2)
    assert (out["next_offset"], [e["target"] for e in out["groups"]["unmatched"]]) == (None, ["c"])


def _spawns(monkeypatch, fn) -> int:
    calls: list = []
    real = git_run.run_git

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(git_run, "run_git", counting)
    fn()
    monkeypatch.setattr(git_run, "run_git", real)
    return len(calls)


def test_fifty_targets_stay_under_budget_with_a_flat_spawn_count(root, monkeypatch):
    numbers = list(range(1, 51))
    sha = _landed(root, numbers)
    runs = [_record(root, n, marker={"status": "landed", "sha": sha}) for n in numbers]
    for n in range(5000):
        (root / f"state/warp/other-{n}").mkdir(parents=True)
    _commit(root, "records")
    targets = [_plan_rel(n) for n in numbers]

    few = _spawns(monkeypatch, lambda: _call(root, targets=targets[:2]))
    many = _spawns(monkeypatch, lambda: _call(root, targets=targets, limit=50))
    assert many == few

    for apply in (False, True):
        meter = _ChildMeter()
        meter.start()
        import time

        own = time.process_time()
        out = _call(root, targets=targets, limit=50, apply=apply)
        own_ms = (time.process_time() - own) * 1000.0
        total = own_ms + meter.stop_ms()
        assert out["counts"]["mark"] == len(runs), out["counts"]
        assert total < 500, (apply, own_ms, total)
    assert out["commit_sha"], out
