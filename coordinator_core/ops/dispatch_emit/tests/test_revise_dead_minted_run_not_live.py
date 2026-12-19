"""workflow.revise run_live: an unredeemed token with no proven runner or an abandoned halt is not live."""

from __future__ import annotations

import yaml

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.warp_run_deliverable import ABANDONED_AT_MINTED
from pathlib import Path
import pytest

RUN = "ask-20261102T212555-a24ad1"
SIBLING = "warp-2026-11-02-x-20261102T224849-178ba8"
REL = "state/sizings/2026-11-02-dead-minted.yaml"


def _repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase

    stamp_plan_phase(tmp_path, RUN)
    return tmp_path


def _tokens(monkeypatch, *, own: bool, sibling: bool) -> None:
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda _r, _id: True)
    monkeypatch.setattr(run_token, "is_live", lambda _r, run_id: own and run_id == RUN)
    records = [{"run_id": SIBLING, "sizing_rel": REL}] if sibling else []
    monkeypatch.setattr(run_token, "live_records", lambda _r: iter(records))


def _revise(root):
    return rl._handler({"run_id": RUN, "verbatim": "also cover Windows"}, repo_root=root)


def test_sibling_token_with_unproven_runner_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, run_id: run_id == SIBLING)
    assert _revise(root)["run_live"] is False


def test_sibling_token_with_runner_not_disproven_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    assert _revise(root)["run_live"] is True


def test_sibling_token_whose_run_is_abandoned_at_minted_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    halted_run.write_halt_marker(record_dir(root, SIBLING), halted=ABANDONED_AT_MINTED, sizing_rel=REL)
    assert _revise(root)["run_live"] is False


def test_sibling_token_whose_halt_reason_is_abandoned_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    halted_run.write_halt_marker(
        record_dir(root, SIBLING), halted="stalled", sizing_rel=REL, reason=ABANDONED_AT_MINTED
    )
    assert _revise(root)["run_live"] is False


def test_sibling_token_halted_minted_without_dispatch_with_no_fire_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    halted_run.write_halt_marker(record_dir(root, SIBLING), halted="minted_without_dispatch", sizing_rel=REL)
    assert _revise(root)["run_live"] is False


def test_sibling_token_resumed_with_no_fire_is_not_live_and_a_fire_keeps_it_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    halted_run.write_halt_marker(record_dir(root, SIBLING), halted="stalled", sizing_rel=REL)
    assert halted_run.mark_resumed(record_dir(root, SIBLING))
    (record_dir(root, SIBLING) / "run-stage.json").write_text('{"stage": "minted"}', encoding="utf-8")
    assert _revise(root)["run_live"] is False
    monkeypatch.setattr(warp_live, "_fire_hosts_run", lambda _r, _id: True)
    assert _revise(root)["run_live"] is True


def test_sibling_token_with_an_ordinary_halt_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=True)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    halted_run.write_halt_marker(record_dir(root, SIBLING), halted="stalled", sizing_rel=REL)
    assert _revise(root)["run_live"] is True


def test_own_token_with_unproven_runner_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=True, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, run_id: run_id == RUN)
    assert _revise(root)["run_live"] is False


def test_own_token_with_runner_not_disproven_stays_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=True, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    assert _revise(root)["run_live"] is True


def test_unproven_own_runner_note_never_says_finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=True, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, run_id: run_id == RUN)
    out = _revise(root)
    assert out["run_live"] is False
    assert "run finished" not in out["note"]
    assert "runner unproven" in out["note"] and "will not be applied" in out["note"]


def test_unproven_own_runner_gets_a_recheck_next_never_a_refire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=True, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, run_id: run_id == RUN)
    out = _revise(root)
    assert out["next"]["kind"] == "recheck" and out["next"]["run_id"] == RUN
    assert "refire" not in out["note"].replace("no refire is offered", "")


def test_a_finished_run_still_gets_a_refire_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: True)
    assert _revise(root)["next"]["kind"] == "refire"


def test_run_with_no_token_still_reads_finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: True)
    out = _revise(root)
    assert out["run_live"] is False
    assert "run finished" in out["note"]
    assert "runner unproven" not in out["note"]


def _stamp_stage(root, **fields) -> None:
    import json
    from datetime import datetime, timezone

    stage_path = record_dir(root, RUN) / "run-stage.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    stage.update({"stage": "plan", "plan_started_at": "2026-12-19T10:00:00Z", "session_id": "sess-owner",
                  "last_activity_at": datetime.now(timezone.utc).isoformat(), **fields})
    stage_path.write_text(json.dumps(stage), encoding="utf-8")


def _live_owner(monkeypatch, live: bool = True) -> None:
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "owner_live", lambda session_id, memo=None: live and session_id == "sess-owner")
    monkeypatch.setattr(live_runs, "_owner_live", lambda session_id, memo=None: live and session_id == "sess-owner")


def test_a_token_less_run_with_a_fresh_stage_and_a_live_owner_is_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    _stamp_stage(root)
    _live_owner(monkeypatch)
    out = _revise(root)
    assert out["run_live"] is True
    assert "run finished" not in out.get("note", "") and "refire" not in str(out.get("next"))
    assert not (record_dir(root, RUN) / "halted.json").exists()


def test_a_token_less_run_with_a_stale_stage_or_a_dead_owner_or_a_halt_marker_is_not_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: False)
    _stamp_stage(root, last_activity_at="2026-12-19T00:00:00+00:00")
    _live_owner(monkeypatch)
    assert _revise(root)["run_live"] is False
    _stamp_stage(root)
    _live_owner(monkeypatch, live=False)
    assert _revise(root)["run_live"] is False
    _live_owner(monkeypatch)
    halted_run.write_halt_marker(record_dir(root, RUN), halted="stalled", sizing_rel=REL)
    assert _revise(root)["run_live"] is False


def test_a_token_less_live_stage_with_no_runner_proof_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=False, sibling=False)
    monkeypatch.setattr(warp_live, "runner_unproven", lambda _r, _id: True)
    _stamp_stage(root)
    _live_owner(monkeypatch)
    assert _revise(root)["run_live"] is False


def test_a_read_failure_keeps_the_token_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _tokens(monkeypatch, own=True, sibling=False)

    def boom(*_a, **_k):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(warp_live, "runner_unproven", boom)
    assert _revise(root)["run_live"] is True


def test_a_real_own_token_past_the_grace_with_no_launch_is_not_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)
    root = _repo(tmp_path)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda _r, _id: True)
    run_token.mint(root, RUN, "s.mjs", session_id="sess-real")
    stage_path = record_dir(root, RUN) / "run-stage.json"
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    stage.pop("plan_started_at", None)
    stage_path.write_text(json.dumps(stage), encoding="utf-8")
    assert _revise(root)["run_live"] is False
    token = run_token._record_path(root, RUN)
    record = json.loads(token.read_text(encoding="utf-8"))
    record["minted_at"] = record["minted_at"] - warp_live.MINTED_RUNNER_GRACE_SECONDS - 60
    token.write_text(json.dumps(record), encoding="utf-8")
    assert _revise(root)["run_live"] is False


def test_unstarted_raw_ask_keeps_emitted_handle(tmp_path, monkeypatch):
    import hashlib
    import json

    root = _repo(tmp_path)
    raw = "ask-20261124T124801-52a3c8"
    rl.start(root, raw)
    run_dir = record_dir(root, raw)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": "minted"}))
    script = root / "scratch" / "warp" / (raw + ".workflow.mjs")
    script.parent.mkdir(parents=True)
    script.write_text("// original issued script")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    script.with_suffix(".mjs.emitted.json").write_text(json.dumps({"sha256": digest}))
    _tokens(monkeypatch, own=False, sibling=False)

    out = rl._handler({"run_id": raw, "verbatim": "keep the original run"}, repo_root=root)
    assert out["run_live"] is False
    assert out["next"] == {"kind": "reconcile_mint", "run_id": raw,
                           "script_path": str(script), "expected": digest}
    assert out["item"] == "Q1"
