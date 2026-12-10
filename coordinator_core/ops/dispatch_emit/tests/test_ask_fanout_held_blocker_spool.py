"""A fan-out slice held on an out-of-fan-out blocker gets one held spool entry the held drain fires as {sizing}."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ask_spool import drain, held, record
from coordinator_core.ops.dispatch_emit import ask_fanout as mod
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.ops.sizing_intake_contract import intake_record

pytestmark = pytest.mark.complete

OUTSIDE = "ask-20261130T195833-3882a2"
SHA = "b" * 40
PLAN_A = "docs/plans/2026-12-02-a.md"
PLAN_B = "docs/plans/2026-12-02-b.md"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    monkeypatch.setattr(drain, "_refresh_commits_in_background", lambda root: None)
    return root


def _sizing(repo: Path, name: str, plan: str) -> str:
    rec = intake_record(name=name, turn={"text": "do the thing", "turn": 1}, today="2026-12-02")
    rec["interaction_mode"] = "pm"
    rec["plan"] = plan
    plan_path = repo / plan
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        "---\nrun_id: fixture\n---\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: A1\n  title: T\n  disposition: open\n  writes:\n    - some/a.py\n```\n",
        encoding="utf-8", newline="\n",
    )
    rel = f"state/sizings/2026-12-02-{name}.yaml"
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(rec, sort_keys=False), encoding="utf-8", newline="\n")
    return rel


def _fan_out(repo: Path, blocked_by: list[str]) -> tuple[dict, str, str]:
    free = _sizing(repo, "free", PLAN_A)
    slice_ = _sizing(repo, "slice", PLAN_B)
    out = mod.fanout({
        "sizings": [
            {"sizing": free, "label": "free", "writes": ["pkg/free.py"], "ids": ["free"], "blocked_by": []},
            {"sizing": slice_, "label": "slice", "writes": ["pkg/slice.py"], "ids": ["slice"], "blocked_by": blocked_by},
        ],
        c.EDGES_FROM_PARAM: c.EDGES_FROM_BLOCKED_BY,
        "session_id": "sess-fanout",
    }, repo)
    assert out["exit_code"] == 0, out
    return out, free, slice_


def _land(repo: Path, run_id: str) -> None:
    run_dir = repo / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": "landed", "sha": SHA}), encoding="utf-8")


def _entries(repo: Path) -> list[tuple[str, dict]]:
    return held.held_entries(str(repo))


def test_one_held_entry_is_spooled_for_the_out_of_fan_out_hold_and_none_for_a_ready_run(repo) -> None:
    out, _free, slice_ = _fan_out(repo, [OUTSIDE])
    entries = _entries(repo)
    assert len(entries) == 1
    spool_id, header = entries[0]
    assert header["typed_blockers"] == [{"kind": "run_landed", "ref": OUTSIDE}]
    payload = json.loads(record.read_entry(record.entry_path(str(repo), spool_id))[1])
    assert payload["tool_input"]["args"] == {"sizing": slice_}
    held_run = next(r for r in out["runs"] if r["label"] == "slice")
    assert out["held_spool"] == [{"run_id": held_run["run_id"], "spool_id": spool_id, "blocker": OUTSIDE}]


def test_no_entry_is_spooled_when_every_blocker_is_in_the_fan_out(repo) -> None:
    free = _sizing(repo, "free", PLAN_A)
    after = _sizing(repo, "after", PLAN_B)
    out = mod.fanout({
        "sizings": [
            {"sizing": free, "label": "free", "writes": ["pkg/free.py"], "ids": ["free"], "blocked_by": []},
            {"sizing": after, "label": "after", "writes": ["pkg/after.py"], "ids": ["after"], "blocked_by": ["free"]},
        ],
        c.EDGES_FROM_PARAM: c.EDGES_FROM_BLOCKED_BY,
    }, repo)
    assert out["exit_code"] == 0, out
    assert _entries(repo) == [] and "held_spool" not in out


def test_held_tick_leaves_the_entry_held_until_the_blocker_lands_then_fires_the_sizing(repo) -> None:
    _out, _free, slice_ = _fan_out(repo, [OUTSIDE])
    spool_id, header = _entries(repo)[0]
    kicks: list[Path] = []
    assert drain.held_tick([repo], kicks.append) is True
    assert held.evaluate(str(repo), {**header, "spool_id": spool_id}) == held.HELD
    assert kicks == []

    _land(repo, OUTSIDE)
    assert held.evaluate(str(repo), {**header, "spool_id": spool_id}) == held.READY
    assert drain.held_tick([repo], kicks.append) is True
    assert kicks == [repo]

    fired: list[dict] = []

    def engine(payload: dict) -> dict:
        fired.append(payload)
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "stub"}}

    drain.run(str(repo), evaluate=engine)
    assert [p["tool_input"]["args"] for p in fired] == [{"sizing": slice_}]


def test_releasing_a_held_slice_fires_its_existing_sizing_and_never_re_sizes_it(repo) -> None:
    _out, _free, slice_ = _fan_out(repo, [OUTSIDE])
    before = {p: p.read_bytes() for p in (repo / "state" / "sizings").rglob("*.yaml")}
    slice_rec = yaml.safe_load((repo / slice_).read_text(encoding="utf-8"))
    assert slice_rec["plan"] == PLAN_B
    plan_before = (repo / PLAN_B).read_bytes()

    _land(repo, OUTSIDE)
    fired: list[dict] = []

    def engine(payload: dict) -> dict:
        fired.append(payload)
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "stub"}}

    drain.run(str(repo), evaluate=engine)
    assert [p["tool_input"]["args"] for p in fired] == [{"sizing": slice_}]
    assert "ask" not in fired[0]["tool_input"]["args"] and "supersedes" not in fired[0]["tool_input"]["args"]
    after = {p: p.read_bytes() for p in (repo / "state" / "sizings").rglob("*.yaml")}
    assert after == before
    assert (repo / PLAN_B).read_bytes() == plan_before


def test_a_slice_chained_on_a_held_sibling_is_spooled_on_that_siblings_landing(repo) -> None:
    held_sz = _sizing(repo, "held", PLAN_A)
    chained = _sizing(repo, "chained", PLAN_B)
    out = mod.fanout({
        "sizings": [
            {"sizing": held_sz, "label": "held", "writes": ["pkg/held.py"], "ids": ["held"], "blocked_by": [OUTSIDE]},
            {"sizing": chained, "label": "chained", "writes": ["pkg/chained.py"], "ids": ["chained"], "blocked_by": ["held"]},
        ],
        c.EDGES_FROM_PARAM: c.EDGES_FROM_BLOCKED_BY,
        "session_id": "sess-fanout",
    }, repo)
    assert out["exit_code"] == 0, out
    held_run = next(r for r in out["runs"] if r["label"] == "held")["run_id"]
    chained_run = next(r for r in out["runs"] if r["label"] == "chained")["run_id"]
    refs = {spool_id: h["typed_blockers"] for spool_id, h in _entries(repo)}
    assert sorted(map(json.dumps, refs.values())) == sorted([
        json.dumps([{"kind": "run_landed", "ref": OUTSIDE}]),
        json.dumps([{"kind": "run_landed", "ref": held_run}]),
    ])
    assert {e["run_id"]: e["blocker"] for e in out["held_spool"]} == {held_run: OUTSIDE, chained_run: held_run}

    parent = c.ParentRecord.from_json(json.loads((repo / c.parent_record_rel(out["parent_id"])).read_text()))
    chained_rec = next(r for r in parent.runs if r.run_id == chained_run)
    assert chained_rec.held_on == held_run
    _land(repo, OUTSIDE)
    assert c.held_blocker_landed(repo, chained_rec) is False
    _land(repo, held_run)
    assert c.held_blocker_landed(repo, chained_rec) is True


def test_fire_by_hand_after_a_partial_spool_failure_excludes_the_already_spooled_slice(repo, monkeypatch) -> None:
    held_sz = _sizing(repo, "held", PLAN_A)
    chained = _sizing(repo, "chained", PLAN_B)
    real_hold = held.hold
    calls: list[int] = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return real_hold(*args, **kwargs)

    monkeypatch.setattr(held, "hold", flaky)
    out = mod.fanout({
        "sizings": [
            {"sizing": held_sz, "label": "held", "writes": ["pkg/held.py"], "ids": ["held"], "blocked_by": [OUTSIDE]},
            {"sizing": chained, "label": "chained", "writes": ["pkg/chained.py"], "ids": ["chained"], "blocked_by": ["held"]},
        ],
        c.EDGES_FROM_PARAM: c.EDGES_FROM_BLOCKED_BY,
        "session_id": "sess-fanout",
    }, repo)
    assert out["exit_code"] == 0, out
    assert [e["blocker"] for e in out["held_spool"]] == [OUTSIDE]
    assert "disk full" in out["held_spool_error"]
    assert out["held_spool_fire_by_hand"] == [chained]
