"""fleet.scratch_hygiene is bounded by time: past the budget an entry is reported, not walked."""

from __future__ import annotations

import json
import os
import time

from coordinator_core.ops.fleet import scratch_hygiene as op
from coordinator_core.ops.fleet import scratch_hygiene_plan as plan_module
from coordinator_core.ops.fleet.scratch_hygiene_plan import classify_entry
from pathlib import Path
import pytest


def _old_tree(root, name, files: int = 3):
    d = root / "scratch" / name
    d.mkdir(parents=True)
    old = time.time() - 30 * 86400
    for i in range(files):
        f = d / f"f{i}.txt"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old, old))
    os.utime(d, (old, old))
    return d


def test_entry_past_the_deadline_is_reported_unwalked(tmp_path: Path) -> None:
    entry = _old_tree(tmp_path, "a")
    rec = classify_entry(entry, repo_root=tmp_path, deadline=time.monotonic() - 1)
    assert (rec["action"], rec["reason"], rec["files"]) == ("skipped-budget", "budget-exhausted", 0)
    assert entry.exists()


def test_zero_budget_apply_deletes_nothing_and_exits_one(tmp_path: Path) -> None:
    entry = _old_tree(tmp_path, "a")
    out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": True, "budget_secs": 0})
    assert [r["action"] for r in out["records"] if r.get("kind") == "purge" and r["path"] == "scratch/a"] == ["skipped-budget"]
    assert out["contract_exit"] == 1
    assert entry.exists()


def test_apply_within_budget_deletes_the_gated_entry(tmp_path: Path) -> None:
    entry = _old_tree(tmp_path, "a")
    out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": True, "budget_secs": 30})
    assert [r["action"] for r in out["records"] if r.get("kind") == "purge" and r["path"] == "scratch/a"] == ["deleted"]
    assert not entry.exists()


def test_negative_budget_is_a_bad_argument(tmp_path: Path) -> None:
    out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "budget_secs": -1})
    assert out["exit_code"] == 2


def _limited(monkeypatch, per_call) -> list[str]:
    """Make each run_hygiene call gate only ``per_call`` entries; the rest report skipped-budget."""
    real = plan_module.classify_entry
    seen: list[str] = []

    def limited(entry, **kw):
        if len(seen) >= per_call:
            kw["deadline"] = time.monotonic() - 1
        else:
            seen.append(os.path.basename(entry))
        return real(entry, **kw)

    monkeypatch.setattr(op, "classify_entry", limited)
    monkeypatch.setattr(plan_module, "classify_entry", limited)
    return seen


def _fixture(tmp_path, kept: int = 5, old: int = 15) -> None:
    for i in range(kept):
        d = tmp_path / "scratch" / f"a{i:02d}-kept"
        d.mkdir(parents=True)
        (d / "f.txt").write_text("x", encoding="utf-8")
    for i in range(old):
        _old_tree(tmp_path, f"b{i:02d}-old", files=1)


def _call(tmp_path, apply):
    return op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": apply, "budget_secs": 30})


def test_successive_apply_calls_drain_past_kept_leading_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path)
    seen = _limited(monkeypatch, 4)
    walked_per_call = []
    for _ in range(8):
        seen.clear()
        out = _call(tmp_path, True)
        walked_per_call.append(list(seen))
        if not any((tmp_path / "scratch").glob("b*-old")):
            break
    assert not list((tmp_path / "scratch").glob("b*-old"))
    assert len(list((tmp_path / "scratch").glob("a*-kept"))) == 5
    flat = [n for call in walked_per_call for n in call]
    assert len(flat) == len(set(flat)) == 20


def test_no_entry_is_walked_twice_before_all_are_walked_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, old=0)
    seen = _limited(monkeypatch, 2)
    order = []
    for _ in range(3):
        seen.clear()
        _call(tmp_path, True)
        order.extend(seen)
    assert order == [f"a{i:02d}-kept" for i in range(5)] + ["a00-kept"]


def test_cursor_names_an_entry_so_deletions_do_not_shift_the_resume_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=0, old=6)
    seen = _limited(monkeypatch, 3)
    _call(tmp_path, True)
    assert seen == ["b00-old", "b01-old", "b02-old"]
    seen.clear()
    _call(tmp_path, True)
    assert seen == ["b03-old", "b04-old", "b05-old"]
    assert not list((tmp_path / "scratch").glob("b*-old"))


def test_missing_or_garbled_cursor_starts_from_the_top(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=3, old=0)
    seen = _limited(monkeypatch, 1)
    (tmp_path / "scratch" / ".scratch-hygiene-cursor").write_text("{not json", encoding="utf-8")
    _call(tmp_path, True)
    assert seen == ["a00-kept"]


def test_dry_run_advances_the_cursor_and_deletes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=2, old=4)
    seen = _limited(monkeypatch, 4)
    dry = _call(tmp_path, False)
    assert (tmp_path / "scratch" / ".scratch-hygiene-cursor").exists()
    assert seen == ["a00-kept", "a01-kept", "b00-old", "b01-old"]
    assert dry["walk"] == {"eligible": 2, "walked": 4, "skipped_budget": 2}
    assert len(list((tmp_path / "scratch").glob("b*-old"))) == 4
    seen.clear()
    wet = _call(tmp_path, True)
    assert seen == ["b02-old", "b03-old", "a00-kept", "a01-kept"]
    assert wet["walk"]["eligible"] == wet["walk"]["deleted"] == 2
    assert wet["walk"]["recheck_kept"] == 0


def _default_call(tmp_path, apply):
    return op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": apply})


def test_default_call_walks_a_slow_first_entry_and_moves_the_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for apply in (False, True):
        root = tmp_path / str(apply)
        root.mkdir()
        _fixture(root, kept=0, old=3)
        real = plan_module._walk
        monkeypatch.setattr(op, "DEFAULT_BUDGET_SECS", 0.01)

        def slow(top, cutoff, deadline=None, _real=real):
            time.sleep(0.05)
            return _real(top, cutoff)

        monkeypatch.setattr(plan_module, "_walk", slow)
        # The fake walk outlives the entry allowance without reporting it; the Windows handle probe honours
        # that allowance and would cut the entry, so these budget tests pin the probe off on every platform.
        monkeypatch.setattr(plan_module, "_has_open_handle", lambda *a, **k: False)
        out = _default_call(root, apply)
        assert out["walk"]["walked"] >= 1
        assert out["walk"]["skipped_budget"] == 2
        assert json.loads((root / "scratch" / ".scratch-hygiene-cursor").read_text(encoding="utf-8"))["after"] == str(
            root / "scratch" / "b00-old"
        )
        assert (root / "scratch" / "b00-old").exists() is (not apply)


def test_default_calls_cover_the_whole_backlog_and_wrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=4, old=0)
    real = plan_module._walk
    order: list[str] = []

    def slow(top, cutoff, deadline=None):
        order.append(os.path.basename(top))
        time.sleep(0.05)
        return real(top, cutoff, deadline)

    monkeypatch.setattr(op, "DEFAULT_BUDGET_SECS", 0.01)
    monkeypatch.setattr(plan_module, "_walk", slow)
    # The fake walk outlives the entry allowance without reporting it; the Windows handle probe honours
    # that allowance and would cut the entry, so these budget tests pin the probe off on every platform.
    monkeypatch.setattr(plan_module, "_has_open_handle", lambda *a, **k: False)
    for _ in range(5):
        _default_call(tmp_path, False)
    assert order == [f"a{i:02d}-kept" for i in range(4)] + ["a00-kept"]


def test_an_entry_cut_off_by_the_deadline_is_never_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=0, old=3)
    real = plan_module._walk

    def cut(top, cutoff, deadline=None):
        w = real(top, cutoff, deadline)
        if deadline is not None:
            w.out_of_time = True
        return w

    monkeypatch.setattr(plan_module, "_walk", cut)
    out = _default_call(tmp_path, True)
    assert out["walk"]["deleted"] == 0
    assert len(list((tmp_path / "scratch").glob("b*-old"))) == 3


def test_progressing_budget_deferred_call_exits_zero_and_other_skips_still_exit_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=0, old=4)
    seen = _limited(monkeypatch, 2)
    for apply in (False, True):
        seen.clear()
        out = _call(tmp_path, apply)
        assert out["walk"]["walked"] >= 1 and out["walk"]["skipped_budget"] >= 1
        assert any(r.get("action") == "skipped-budget" for r in out["records"])
        assert out["contract_exit"] == 0
    # A progressing call with a non-budget skip still exits 1.
    real = plan_module.classify_entry

    def active(entry, **kw):
        rec = real(entry, **kw)
        rec["action"], rec["reason"] = "skipped-active", "active"
        return rec

    monkeypatch.setattr(op, "classify_entry", active)
    monkeypatch.setattr(plan_module, "classify_entry", active)
    seen.clear()
    out = _call(tmp_path, False)
    assert out["walk"]["walked"] >= 1
    assert out["contract_exit"] == 1


def test_default_call_on_a_large_backlog_with_slow_first_entry_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture(tmp_path, kept=0, old=60)
    real = plan_module._walk
    monkeypatch.setattr(op, "DEFAULT_BUDGET_SECS", 0.01)

    def slow(top, cutoff, deadline=None):
        time.sleep(0.05)
        return real(top, cutoff)

    monkeypatch.setattr(plan_module, "_walk", slow)
    # The fake walk outlives the entry allowance without reporting it; the Windows handle probe honours
    # that allowance and would cut the entry, so these budget tests pin the probe off on every platform.
    monkeypatch.setattr(plan_module, "_has_open_handle", lambda *a, **k: False)
    out = _default_call(tmp_path, False)
    assert out["walk"]["walked"] >= 1
    assert out["walk"]["skipped_budget"] > 0
    assert out["contract_exit"] == 0


def test_cursor_file_is_never_a_purge_candidate(tmp_path: Path) -> None:
    _fixture(tmp_path, kept=0, old=1)
    _call(tmp_path, True)
    cursor = tmp_path / "scratch" / ".scratch-hygiene-cursor"
    assert cursor.exists()
    old = time.time() - 30 * 86400
    os.utime(cursor, (old, old))
    out = _call(tmp_path, True)
    assert cursor.exists()
    assert all(r["path"] != "scratch/.scratch-hygiene-cursor" for r in out["records"] if r.get("kind") == "purge")


def _huge_first_fixture(root, stale=5):
    _old_tree(root, "a00-huge", files=1)
    for i in range(stale):
        _old_tree(root, f"b{i:02d}-stale", files=2)


def _huge_walk_is_slow(monkeypatch):
    """The huge entry's walk runs until its limit; a limitless walk would run a full second."""
    real = plan_module._walk

    def walk(top, cutoff, deadline=None):
        if os.path.basename(top) == "a00-huge":
            time.sleep(max(deadline - time.monotonic(), 0) if deadline is not None else 1.0)
            w = plan_module._Walk()
            w.out_of_time = deadline is not None
            return w
        return real(top, cutoff, deadline)

    monkeypatch.setattr(plan_module, "_walk", walk)


def test_one_huge_first_entry_does_not_starve_the_entries_behind_it(tmp_path, monkeypatch):
    for apply in (False, True):
        root = tmp_path / str(apply)
        root.mkdir()
        _huge_first_fixture(root)
        _huge_walk_is_slow(monkeypatch)
        out = _default_call(root, apply)
        purge = {r["path"]: r for r in out["records"] if r.get("kind") == "purge"}
        assert purge["scratch/a00-huge"]["reason"] == "entry-over-allowance"
        for i in range(5):
            assert purge[f"scratch/b{i:02d}-stale"]["action"] == ("deleted" if apply else "would-delete")
        assert out["walk"]["skipped_budget"] == 0
        assert (root / "scratch" / "a00-huge").exists()


def test_a_cut_entry_is_passed_by_the_cursor_and_queued_for_a_resume(tmp_path, monkeypatch):
    _huge_first_fixture(tmp_path, stale=2)
    _huge_walk_is_slow(monkeypatch)
    _default_call(tmp_path, False)
    state = json.loads((tmp_path / "scratch" / ".scratch-hygiene-cursor").read_text(encoding="utf-8"))
    assert state["after"] == str(tmp_path / "scratch" / "b01-stale")
    assert state["retry"] == {str(tmp_path / "scratch" / "a00-huge"): 1}


def _cursor_state(root):
    return json.loads((root / "scratch" / ".scratch-hygiene-cursor").read_text(encoding="utf-8"))


def test_an_explicit_zero_budget_still_moves_the_cursor_one_entry_per_call(tmp_path):
    for apply in (False, True):
        root = tmp_path / str(apply)
        root.mkdir()
        _fixture(root, kept=0, old=4)
        visited = []
        for _ in range(4):
            out = op.run_hygiene({"repo_root": str(root), "cadence": "distill", "apply": apply, "budget_secs": 0})
            visited.append(os.path.basename(_cursor_state(root)["after"]))
            assert out["walk"]["walked"] == 1
        assert visited == [f"b{i:02d}-old" for i in range(4)]
        assert len(list((root / "scratch").glob("b*-old"))) == 4


def _walk_needing_a_long_allowance(monkeypatch, floor=0.15):
    """a00-huge's walk completes only when its limit is at least ``floor`` seconds away."""
    real = plan_module._walk

    def walk(top, cutoff, deadline=None):
        if os.path.basename(top) == "a00-huge" and deadline is not None and deadline - time.monotonic() < floor:
            w = plan_module._Walk()
            w.out_of_time = True
            return w
        return real(top, cutoff, deadline)

    monkeypatch.setattr(plan_module, "_walk", walk)


def test_a_tombstoned_over_allowance_entry_is_resumed_until_it_is_reclaimed(tmp_path, monkeypatch):
    _old_tree(tmp_path, "a00-huge", files=1)
    _old_tree(tmp_path, "b00-old", files=1)
    _walk_needing_a_long_allowance(monkeypatch)
    huge = tmp_path / "scratch" / "a00-huge"
    calls = 0
    while huge.exists() and calls < 8:
        op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": True, "budget_secs": 0.1})
        calls += 1
        if huge.exists():
            assert _cursor_state(tmp_path)["retry"] == {str(huge): calls}
    assert not huge.exists()
    assert calls == 3
    assert _cursor_state(tmp_path)["retry"] == {}


def test_a_dry_run_resumes_a_tombstone_without_deleting_it(tmp_path, monkeypatch):
    _old_tree(tmp_path, "a00-huge", files=1)
    _walk_needing_a_long_allowance(monkeypatch)
    huge = tmp_path / "scratch" / "a00-huge"
    actions = []
    for _ in range(3):
        out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": False, "budget_secs": 0.1})
        actions.append(_purge(out)["scratch/a00-huge"]["action"])
    assert actions == ["skipped-budget", "skipped-budget", "would-delete"]
    assert huge.exists() and _cursor_state(tmp_path)["retry"] == {}


def test_a_resumed_entry_is_still_gated_and_a_gone_one_leaves_the_queue(tmp_path, monkeypatch):
    _old_tree(tmp_path, "a00-huge", files=1)
    _old_tree(tmp_path, "b00-old", files=1)
    huge = tmp_path / "scratch" / "a00-huge"
    (tmp_path / "scratch" / ".scratch-hygiene-cursor").write_text(
        json.dumps({"retry": {str(huge): 1, str(tmp_path / "scratch" / "gone"): 2}}), encoding="utf-8"
    )
    young = time.time()
    os.utime(huge, (young, young))
    out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": True, "budget_secs": 30})
    assert _purge(out)["scratch/a00-huge"]["action"] == "skipped-young"
    assert huge.exists()
    assert _cursor_state(tmp_path)["retry"] == {}


def test_an_entry_past_the_shared_deadline_is_still_budget_exhausted(tmp_path):
    entry = _old_tree(tmp_path, "a")
    rec = classify_entry(entry, repo_root=tmp_path, deadline=time.monotonic() - 1, entry_allowance=5)
    assert rec["reason"] == "budget-exhausted"


def _small_files_plus_one_large_dir(root, small=800, subdirs=10, per_dir=50):
    old = time.time() - 30 * 86400
    warp = root / "scratch" / "warp"
    warp.mkdir(parents=True)
    for i in range(small):
        f = warp / f"run{i:04d}.workflow.mjs"
        f.write_text("x", encoding="utf-8")
        os.utime(f, (old, old))
    big = root / "scratch" / "zbig"
    for d in range(subdirs):
        sub = big / f"d{d}"
        sub.mkdir(parents=True)
        for i in range(per_dir):
            f = sub / f"f{i}"
            f.write_text("y" * 10, encoding="utf-8")
            os.utime(f, (old, old))
        os.utime(sub, (old, old))
    os.utime(big, (old, old))
    return subdirs * per_dir * 10


def _purge(out):
    return {r["path"]: r for r in out["records"] if r.get("kind") == "purge"}


def test_a_large_directory_is_walked_before_many_small_files_spend_the_budget(tmp_path, monkeypatch):
    big_bytes = _small_files_plus_one_large_dir(tmp_path)
    real = plan_module._open_run_state

    def costly(entry, repo_root, now):
        time.sleep(0.002)
        return real(entry, repo_root, now)

    monkeypatch.setattr(plan_module, "_open_run_state", costly)
    out = _default_call(tmp_path, False)
    big = _purge(out)["scratch/zbig"]
    assert (big["action"], big["bytes"]) == ("would-delete", big_bytes)
    # The small files behind it are what the budget cuts; the cursor rests on the last one walked.
    assert out["walk"]["skipped_budget"] > 0
    cursor = json.loads((tmp_path / "scratch" / ".scratch-hygiene-cursor").read_text(encoding="utf-8"))
    walked_files = [p for p, r in _purge(out).items() if p != "scratch/zbig" and r["action"] != "skipped-budget"]
    assert cursor["dir"] is False
    assert cursor["after"].endswith(max(walked_files).replace("/", os.sep))


def test_the_large_directory_call_stays_under_the_brightline(tmp_path):
    _small_files_plus_one_large_dir(tmp_path)
    started = time.process_time()
    out = _default_call(tmp_path, False)
    assert time.process_time() - started < 0.5
    assert _purge(out)["scratch/zbig"]["action"] == "would-delete"


def test_files_follow_directories_and_the_cursor_rotates_through_both(tmp_path):
    for name in ("a-file", "b-file"):
        f = tmp_path / "scratch" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x", encoding="utf-8")
    (tmp_path / "scratch" / "z-dir").mkdir()
    def names(scan):
        return [os.path.basename(p) for p, _d in scan]

    assert names(plan_module.ordered_candidate_scan(tmp_path)) == ["z-dir", "a-file", "b-file"]
    after_dir = plan_module.ordered_candidate_scan(tmp_path, str(tmp_path / "scratch" / "z-dir"))
    assert names(after_dir) == ["a-file", "b-file", "z-dir"]
    gone = plan_module.ordered_candidate_scan(tmp_path, str(tmp_path / "scratch" / "a-file"), False)
    assert [os.path.basename(p) for p, _d in gone] == ["b-file", "z-dir", "a-file"]


def _aged_files(root, count):
    old = time.time() - 30 * 86400
    d = root / "scratch"
    d.mkdir(parents=True)
    for i in range(count):
        f = d / f"e{i:05d}.txt"
        f.write_text("y" * 10, encoding="utf-8")
        os.utime(f, (old, old))


def _deleted(out):
    return [r for r in out["records"] if r.get("kind") == "purge" and r["action"] == "deleted"]


def test_one_time_setup_cost_does_not_spend_the_budget_of_a_large_backlog(tmp_path, monkeypatch):
    backlog = 8000
    _aged_files(tmp_path, backlog)
    real = plan_module._plan_scratch_citations

    def costly(repo_root):
        time.sleep(0.6)
        return real(repo_root)

    monkeypatch.setattr(plan_module, "_plan_scratch_citations", costly)
    real_classify = op.classify_entry

    def paced(entry, **kw):
        time.sleep(0.001)
        return real_classify(entry, **kw)

    monkeypatch.setattr(op, "classify_entry", paced)
    cursor_file = tmp_path / "scratch" / ".scratch-hygiene-cursor"
    first = _default_call(tmp_path, True)
    gone_first = _deleted(first)
    assert len(gone_first) > 1 and all(r["bytes"] > 0 for r in gone_first)
    assert not all(r["action"] == "skipped-budget" for r in first["records"] if r.get("kind") == "purge")
    after = json.loads(cursor_file.read_text(encoding="utf-8"))["after"]
    assert os.path.basename(after) >= max(os.path.basename(r["path"]) for r in gone_first)
    second = _default_call(tmp_path, True)
    assert _deleted(second)
    assert {r["path"] for r in _deleted(second)}.isdisjoint(r["path"] for r in gone_first)
    assert len(list((tmp_path / "scratch").glob("e*.txt"))) < backlog - len(gone_first)


def test_a_top_level_file_entry_is_deleted(tmp_path: Path) -> None:
    (tmp_path / "scratch").mkdir()
    f = tmp_path / "scratch" / "probe.txt"
    f.write_text("x", encoding="utf-8")
    old = time.time() - 30 * 86400
    os.utime(f, (old, old))
    out = op.run_hygiene({"repo_root": str(tmp_path), "cadence": "distill", "apply": True, "budget_secs": 30})
    assert [r["action"] for r in out["records"] if r.get("kind") == "purge"] == ["deleted"]
    assert not f.exists()
