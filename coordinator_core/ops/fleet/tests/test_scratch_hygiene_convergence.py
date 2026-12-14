"""Repeated bounded fleet.scratch_hygiene passes converge on a backlog and never delete a protected entry.

Budgets are forced deterministically (budget_secs 0, or a classify wrapper that expires the shared
deadline after a fixed number of entries); the over-allowance tombstone is a patched walk that is cut
a fixed number of times. Every fixture lives under tmp_path.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import session_registry
from coordinator_core.ops.fleet import scratch_hygiene as op
from coordinator_core.ops.fleet import scratch_hygiene_plan as plan_module

OLD_OK = 30 * 86400
CURSOR = ".scratch-hygiene-cursor"
HUGE = "a00-huge"
OLD_COUNT = 12


def _age(path: Path, seconds: float = OLD_OK) -> None:
    stamp = time.time() - seconds
    for dirpath, dirnames, filenames in os.walk(path):
        for n in dirnames + filenames:
            os.utime(Path(dirpath) / n, (stamp, stamp))
    os.utime(path, (stamp, stamp))


def _tree(path: Path, files: int = 1, age: float = OLD_OK) -> Path:
    path.mkdir(parents=True)
    for i in range(files):
        (path / f"f{i}.txt").write_text("x", encoding="utf-8")
    _age(path, age)
    return path


class Backlog:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.scratch = repo / "scratch"
        self.reclaimable = [self.scratch / HUGE] + [self.scratch / f"b{i:02d}-old" for i in range(OLD_COUNT)]
        self.protected: list[Path] = []


@pytest.fixture
def backlog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Backlog:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    repo = tmp_path / "repo"
    bl = Backlog(repo)
    for path in bl.reclaimable:
        _tree(path)

    kept = _tree(bl.scratch / "c00-kept")
    (repo / "state").mkdir()
    (repo / "state" / "scratch-keep.yaml").write_text(
        "keep:\n  - path: scratch/c00-kept\n    keep_until: 2099-01-01\n    reason: convergence test\n",
        encoding="utf-8",
    )
    live_cwd = _tree(bl.scratch / "d00-livecwd")
    row = session_registry.RegistryRow("live-sid", "live", os.getpid(), str(live_cwd), "busy")
    monkeypatch.setattr(plan_module.session_registry, "read_rows", lambda directory=None: [row])
    open_run = _tree(bl.scratch / "warp" / "run-open", age=2 * 86400)
    young = _tree(bl.scratch / "e00-young", age=60)

    # Untagged: aged entries outside every candidate root, which scratch_hygiene must never list.
    untagged = [
        _tree(repo / "loose-old-dir"),
        _tree(repo / "scratch-hold" / "held-old"),
        _tree(repo / "state" / "other-old"),
    ]
    bl.protected = [kept, live_cwd, open_run, young, *untagged]
    return bl


class Passes:
    """Run bounded passes, recording every entry the gate saw and every deleted path."""

    def __init__(self, bl: Backlog, monkeypatch: pytest.MonkeyPatch, per_call: int | None, cuts: int) -> None:
        self.bl = bl
        self.per_call = per_call
        self.cuts_left = cuts
        self.seen: list[str] = []
        self.deleted: set[str] = set()
        self.records: list[dict] = []
        real_walk = plan_module._walk
        real_classify = plan_module.classify_entry

        def walk(top, cutoff, deadline=None):
            if os.path.basename(top) == HUGE and self.cuts_left > 0:
                self.cuts_left -= 1
                w = plan_module._Walk()
                w.out_of_time = True
                return w
            return real_walk(top, cutoff, deadline)

        def classify(entry, **kw):
            if self.per_call is not None and kw.get("deadline") is not None and self._entries_this_call >= self.per_call:
                kw["deadline"] = time.monotonic() - 1
            else:
                self._entries_this_call += 1
            rec = real_classify(entry, **kw)
            if rec["action"] != "skipped-budget" or rec.get("reason") == plan_module.ENTRY_OVER_ALLOWANCE:
                self.seen.append(os.path.basename(entry))
            return rec

        self._entries_this_call = 0
        monkeypatch.setattr(plan_module, "_walk", walk)
        monkeypatch.setattr(op, "classify_entry", classify)
        monkeypatch.setattr(plan_module, "classify_entry", classify)

    def run(self, apply: bool, budget: float) -> dict:
        self._entries_this_call = 0
        out = op.run_hygiene(
            {"repo_root": str(self.bl.repo), "cadence": "distill", "apply": apply, "budget_secs": budget}
        )
        for r in out["records"]:
            if r.get("kind") == "purge":
                self.records.append(r)
                if r["action"] == "deleted":
                    self.deleted.add(r["path"])
        return out

    def cursor(self) -> dict:
        return json.loads((self.bl.scratch / CURSOR).read_text(encoding="utf-8"))


def _assert_protected_intact(bl: Backlog, passes: Passes) -> None:
    for path in bl.protected:
        assert path.exists(), f"protected entry was deleted: {path}"
        assert any(f.is_file() for f in path.rglob("*")), f"protected entry lost files: {path}"
    protected_rel = {p.relative_to(bl.repo).as_posix() for p in bl.protected}
    assert not (passes.deleted & protected_rel)


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_n_bounded_passes_cover_the_whole_backlog_including_an_over_allowance_tombstone(
    backlog: Backlog, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    passes = Passes(backlog, monkeypatch, per_call=4, cuts=2)
    universe = {os.path.basename(p) for p, _d in plan_module.candidate_scan(backlog.repo)}
    assert {HUGE, "c00-kept", "d00-livecwd", "run-open", "e00-young"} <= universe
    bound = len(universe)
    calls = 0
    while calls < bound:
        passes.run(apply, budget=0.1)
        calls += 1
        classified = {r["path"]: r["action"] for r in passes.records}
        huge_rel = f"scratch/{HUGE}"
        if set(passes.seen) >= universe and classified.get(huge_rel) in {"deleted", "would-delete"}:
            break
    assert set(passes.seen) >= universe, f"unwalked after {calls} passes: {universe - set(passes.seen)}"
    final = {}
    for r in passes.records:
        final[r["path"]] = r["action"]
    assert final[f"scratch/{HUGE}"] == ("deleted" if apply else "would-delete")
    assert passes.seen.count(HUGE) >= 3
    assert passes.cursor()["retry"] == {}
    for path in backlog.reclaimable:
        assert path.exists() is (not apply)
    _assert_protected_intact(backlog, passes)


def test_apply_passes_reclaim_every_old_entry_and_only_those(backlog: Backlog, monkeypatch: pytest.MonkeyPatch) -> None:
    passes = Passes(backlog, monkeypatch, per_call=3, cuts=1)
    for _ in range(len(backlog.reclaimable) + len(backlog.protected)):
        passes.run(True, budget=0.1)
        if not any(p.exists() for p in backlog.reclaimable):
            break
    assert not any(p.exists() for p in backlog.reclaimable)
    assert len(passes.deleted) == len(backlog.reclaimable)
    _assert_protected_intact(backlog, passes)


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_zero_budget_passes_each_move_the_cursor_and_cover_the_backlog(
    backlog: Backlog, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    passes = Passes(backlog, monkeypatch, per_call=None, cuts=0)
    universe = {os.path.basename(p) for p, _d in plan_module.candidate_scan(backlog.repo)}
    cursors: list[str] = []
    for _ in range(len(universe)):
        out = passes.run(apply, budget=0)
        assert out["walk"]["walked"] >= 1
        cursors.append(passes.cursor()["after"])
    assert len(set(cursors)) == len(cursors), "a zero-budget pass left the cursor where it was"
    assert set(passes.seen) == universe
    _assert_protected_intact(backlog, passes)


def test_the_over_allowance_tombstone_is_revisited_not_passed_over(backlog: Backlog, monkeypatch: pytest.MonkeyPatch) -> None:
    passes = Passes(backlog, monkeypatch, per_call=None, cuts=2)
    huge = backlog.scratch / HUGE
    retries = []
    for _ in range(6):
        passes.run(True, budget=0.1)
        retries.append(passes.cursor()["retry"])
        if not huge.exists():
            break
    assert not huge.exists()
    assert retries[0] == {str(huge): 1}
    assert retries[1] == {str(huge): 2}
    assert retries[-1] == {}
    _assert_protected_intact(backlog, passes)


def test_protected_entries_survive_zero_budget_and_normal_apply_passes(backlog: Backlog, monkeypatch: pytest.MonkeyPatch) -> None:
    passes = Passes(backlog, monkeypatch, per_call=None, cuts=0)
    for budget in (0, 0, 0.1, 30, 30):
        for _ in range(len(backlog.reclaimable) + len(backlog.protected)):
            passes.run(True, budget=budget)
    assert not any(p.exists() for p in backlog.reclaimable)
    _assert_protected_intact(backlog, passes)
    reasons = {r["path"]: r.get("reason", "") for r in passes.records if r["action"].startswith("skipped")}
    assert reasons["scratch/c00-kept"].startswith("kept-by-manifest")
    assert reasons["scratch/d00-livecwd"].startswith("live-session-cwd")
    assert reasons["scratch/warp/run-open"].startswith("open-run-no-close-job")
    assert reasons["scratch/e00-young"].startswith("written-within")
