"""A sizing resubmit through `_resume_route` finds its runs from the sizing's bound-run index, so it never
lists `state/warp` and its wall time does not grow with the number of run dirs `state/warp` retains."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit import kept_work, row_returns, run_lineage, run_token, sizing_fire
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE

SIZING = "state/sizings/2026-11-13-resubmit-scaling.yaml"
OTHER = "state/sizings/2026-10-01-other.yaml"
SESSION = "sess-resubmit-scaling"
HALTED_RUN = "warp-2026-11-13-resubmit-scaling-20261113T010101-aaaaaa"
OWN_RUN = "warp-2026-11-13-resubmit-scaling-20261113T020202-bbbbbb"
TOKEN_RUN = "warp-2026-11-13-resubmit-scaling-20261113T030303-cccccc"
SIZES = (50, 5000)
LISTERS = ("abandoned_successor_original", "halted_run_for", "_warp_stamps", "own_records_run", "_superseder", "_backfill_bound")
#: Seconds two runs of the same resubmit may differ by across corpus sizes.
TOLERANCE_S = 0.15


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "objects").mkdir(parents=True)
    (root / ".git" / "refs").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / SIZING).parent.mkdir(parents=True)
    (root / SIZING).write_text("schema: sizing-object\n", encoding="utf-8")
    return root


@pytest.fixture
def seams(monkeypatch):
    spawned: list = []
    monkeypatch.setattr(mod, "_spawn_recompose", lambda root, run_id: spawned.append(run_id) or True)
    return spawned


def _put(path: Path, doc) -> None:
    path.write_text(json.dumps(doc), encoding="utf-8")


def _foreign(root: Path, count: int) -> None:
    """`count` landed run dirs of another sizing, half dated `ask-*` on or after the target's date."""
    base = root / RECORD_DIR_ROOT
    base.mkdir(parents=True, exist_ok=True)
    for n in range(count):
        stamp = f"20261113T{n // 3600 % 24:02d}{n // 60 % 60:02d}{n % 60:02d}-{n:06x}"
        name = f"ask-{stamp}" if n % 2 else f"warp-2026-10-01-other-{stamp}"
        d = base / name
        d.mkdir()
        _put(d / RUN_STAGE_FILE, {"stage": "landed"})
        _put(d / "run.json", {"sizing_rel": OTHER})


def _halted_run(root: Path) -> str:
    d = root / RECORD_DIR_ROOT / HALTED_RUN
    d.mkdir(parents=True)
    _put(d / "run.json", {"sizing_rel": SIZING})
    _put(d / RUN_STAGE_FILE, {"stage": "commit"})
    _put(d / hr.HALTED_FILE, {"status": "halted", "halted": "commit", "sizing_rel": SIZING})
    return HALTED_RUN


def _own_records_run(root: Path) -> str:
    for rel in ("a/one.py", "a/two.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"# {rel}\n", encoding="utf-8")
    d = root / RECORD_DIR_ROOT / OWN_RUN
    d.mkdir(parents=True)
    _put(d / "manifest.json", {"rows": [{"id": "C1", "writes": ["a/one.py"]}, {"id": "C2", "writes": ["a/two.py"]}]})
    row_returns.write(d, {"C1": "DONE: C1", "C2": "DONE: C2"})
    _put(d / "kept.json", {
        "chunks": {"C2": {"paths": {"a/two.py": kept_work.fingerprint(root, "a/two.py")}}},
        "plan_gate": None, "post_checkpoint": {},
    })
    _put(d / "run-outcome.json", {
        "incomplete_chunks": [], "plan_path": "docs/plans/p.md",
        "inline_review": {"wave_reviews": [{"verdict": "WARN"}], "tests": {"status": "pass"}},
    })
    _put(d / "run.json", {"sizing_rel": SIZING})
    _put(d / hr.HALTED_FILE, {"status": "resumed", "halted": "commit", "sizing_rel": SIZING})
    _put(d / RUN_STAGE_FILE, {"stage": "commit"})
    return OWN_RUN


def _token_run(root: Path) -> str:
    d = root / RECORD_DIR_ROOT / TOKEN_RUN
    d.mkdir(parents=True)
    _put(d / "run.json", {"sizing_rel": SIZING})
    _put(d / RUN_STAGE_FILE, {"stage": "staged"})
    run_token.mint(root, TOKEN_RUN, f"scratch/warp/{TOKEN_RUN}.workflow.mjs", session_id=SESSION, sizing_rel=SIZING)
    return TOKEN_RUN


SCENARIOS = {"halted": _halted_run, "own-records": _own_records_run, "unmarked-token": _token_run}


def _fill_index(root: Path) -> None:
    """The sizing's bound-run index filled by one `bound_runs` call, its queued writes landed."""
    hr.bound_runs(root, SIZING)
    hr.earlier_runs(root, SIZING, {"resubmit-scaling"})
    hr.flush_deferred(5.0)
    assert {hr.BOUND_FILLED, hr.BOUND_EARLIER_FILLED} <= set(os.listdir(hr._bound_dir(root, SIZING)))


class _Spy:
    """Records every listing of `base` through scandir, listdir or iterdir, tagged with the lookup helper
    that made it, and every `run.json` read by run dir name."""

    def __init__(self, monkeypatch, base: Path) -> None:
        self.base = base
        self.listings: list = []
        self.run_json_reads: list = []
        real_scandir, real_listdir, real_iterdir, real_read = os.scandir, os.listdir, Path.iterdir, Path.read_text

        def helper() -> str:
            frame = sys._getframe(2)
            caller = frame.f_code.co_name
            while frame is not None:
                if frame.f_code.co_name in LISTERS:
                    return frame.f_code.co_name
                frame = frame.f_back
            return f"other:{caller}"

        def named(path) -> bool:
            return isinstance(path, (str, os.PathLike)) and Path(path) == base

        def scandir(path=".", *a, **k):
            if named(path):
                self.listings.append(("scandir", helper()))
            return real_scandir(path, *a, **k)

        def listdir(path=".", *a, **k):
            if named(path):
                self.listings.append(("listdir", helper()))
            return real_listdir(path, *a, **k)

        def iterdir(path_self):
            if path_self == base:
                self.listings.append(("iterdir", helper()))
            return real_iterdir(path_self)

        def read_text(path_self, *a, **k):
            if path_self.name == "run.json" and path_self.parent.parent == base:
                self.run_json_reads.append(path_self.parent.name)
            return real_read(path_self, *a, **k)

        monkeypatch.setattr(os, "scandir", scandir)
        monkeypatch.setattr(os, "listdir", listdir)
        monkeypatch.setattr(Path, "iterdir", iterdir)
        monkeypatch.setattr(Path, "read_text", read_text)

    def by_helper(self) -> dict:
        out: dict = {}
        for _, name in self.listings:
            out[name] = out.get(name, 0) + 1
        return out


def _payload(root: Path) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": "s1", "tool_use_id": "toolu_x",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"sizing": SIZING}},
    }


def _resubmit(root: Path, spy: _Spy) -> tuple:
    """(envelope, result, seconds) of `_resume_route` for a sizing payload with no `resume_run_id`."""
    started = time.process_time()
    envelope, result = mod._resume_route(root, SIZING, _payload(root), {}, "s1", None)
    return envelope, result, time.process_time() - started


@pytest.mark.parametrize("count", SIZES)
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_resubmit_lists_state_warp_zero_times_once_the_sizings_index_is_filled(repo, seams, monkeypatch, scenario, count):
    _foreign(repo, count)
    expected = SCENARIOS[scenario](repo)
    _fill_index(repo)
    spy = _Spy(monkeypatch, repo / RECORD_DIR_ROOT)

    envelope, result, elapsed = _resubmit(repo, spy)

    assert spy.listings == [], spy.by_helper()
    assert seams == [expected], (envelope, result)
    assert elapsed < mod._READ_DEADLINE_MS / 1000.0, elapsed


def test_resubmit_wall_time_does_not_depend_on_how_many_run_dirs_state_warp_retains(tmp_path, monkeypatch, seams):
    times, listings = {}, {}
    for count in SIZES:
        root = tmp_path / f"repo-{count}"
        (root / ".git" / "objects").mkdir(parents=True)
        (root / ".git" / "refs").mkdir()
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (root / SIZING).parent.mkdir(parents=True)
        (root / SIZING).write_text("schema: sizing-object\n", encoding="utf-8")
        _foreign(root, count)
        _halted_run(root)
        _fill_index(root)
        with monkeypatch.context() as scope:
            spy = _Spy(scope, root / RECORD_DIR_ROOT)
            _, _, times[count] = _resubmit(root, spy)
            listings[count] = len(spy.listings)
    assert listings == {count: 0 for count in SIZES}, listings
    assert times[SIZES[1]] - times[SIZES[0]] < TOLERANCE_S, times
    assert max(times.values()) < mod._READ_DEADLINE_MS / 1000.0, times


@pytest.mark.parametrize("count", SIZES)
def test_each_lookup_helper_lists_the_record_root_zero_times_on_a_filled_index(repo, monkeypatch, count):
    """Per-helper attribution: a helper that lists nothing today is dropped from the rewiring, not rewired blind."""
    _foreign(repo, count)
    _halted_run(repo)
    _fill_index(repo)
    spy = _Spy(monkeypatch, repo / RECORD_DIR_ROOT)

    run_lineage.abandoned_successor_original(repo, SIZING)
    hr.halted_run_for(repo, SIZING)
    hr.sizing_warp_stamps(repo, SIZING, "warp-2026-11-13-resubmit-scaling-")
    sizing_fire.own_records_run(repo, SIZING)
    hr.bound_runs(repo, SIZING)

    assert spy.by_helper() == {}, spy.by_helper()


@pytest.mark.parametrize("count", SIZES)
def test_an_unfilled_index_backfills_with_one_name_filtered_listing_reading_only_candidates(repo, monkeypatch, count):
    _foreign(repo, count)
    _halted_run(repo)
    assert not hr._bound_dir(repo, SIZING).exists()
    spy = _Spy(monkeypatch, repo / RECORD_DIR_ROOT)

    found = hr.bound_runs(repo, SIZING)

    assert HALTED_RUN in found
    assert spy.listings == [("scandir", "_backfill_bound")], spy.listings
    floor = "20261113"
    for name in spy.run_json_reads:
        assert name == HALTED_RUN or (name.startswith("ask-") and name[4:12] >= floor), name
    assert not any(n.startswith("warp-2026-10-01-other-") for n in spy.run_json_reads)
    hr.flush_deferred(5.0)
    assert hr.BOUND_FILLED in os.listdir(hr._bound_dir(repo, SIZING))
