"""Every path that ends a blocker run wakes the stage waiters parked behind it."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, halted_run_landed, halted_run_superseded, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = pytest.mark.complete

BLOCKER = "warp-blocker-20261215T160000-aaaaaa"
WAITER = "warp-waiter-20261215T160100-bbbbbb"
SIZING = "docs/sizing/x.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    record_dir(root, BLOCKER).mkdir(parents=True)
    record_dir(root, WAITER).mkdir(parents=True)
    return root


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> list:
    """The run ids whose resume the wake handed over (the spool write itself is not under test)."""
    seen: list = []
    monkeypatch.setattr(run_token, "_resume_woken", lambda root, waiters, ended: seen.extend(w["run_id"] for w in waiters))
    return seen


def _park(root: Path) -> None:
    assert stage_wait.park(root, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING) is not None


def test_consume_wakes_the_waiter(repo, resumed) -> None:
    _park(repo)
    run_token.consume(repo, BLOCKER)
    assert resumed == [WAITER]


def test_discard_wakes_the_waiter_and_wake_false_does_not(repo, resumed) -> None:
    _park(repo)
    run_token.discard(repo, BLOCKER, wake=False)
    assert resumed == []
    run_token.discard(repo, BLOCKER)
    assert resumed == [WAITER]


def test_solo_record_halted_run_landed_wakes_the_waiter(repo, resumed, monkeypatch) -> None:
    """The solo halted route (`_record_solo`) returned without `_release_stage_waiters`: four waiters stayed parked."""
    _park(repo)
    halted_run._write(record_dir(repo, BLOCKER), {"status": halted_run.STATUS_HALTED, "halted": "x", "sizing_rel": SIZING})
    sha = "a" * 40
    monkeypatch.setattr(halted_run_landed, "_verify", lambda *a, **k: (sha, None, {}))
    monkeypatch.setattr(halted_run_landed, "_chain_off_head_problem", lambda *a, **k: None)
    monkeypatch.setattr(halted_run_landed, "_oracle_gate", lambda *a, **k: ({}, None))
    monkeypatch.setattr(halted_run_landed, "_standing_halt_problem", lambda *a, **k: None)
    monkeypatch.setattr(halted_run_landed, "_landed_without_verdict", lambda *a, **k: False)
    monkeypatch.setattr(halted_run_landed, "_commit_records", lambda *a, **k: {})
    monkeypatch.setattr(halted_run_landed, "_queue_close", lambda *a, **k: {})
    monkeypatch.setattr(halted_run, "mark_landed", lambda *a, **k: True)
    proof = halted_run_landed._HandProof({}, {}, {})
    out = halted_run_landed._record_solo(repo, BLOCKER, [sha], None, False, {}, None, frozenset(), frozenset(), {}, proof)
    assert out["ok"] is True
    assert resumed == [WAITER]


def test_landed_release_skips_a_superseded_waiter(repo, resumed) -> None:
    _park(repo)
    halted_run._write(record_dir(repo, WAITER), {"status": halted_run.STATUS_SUPERSEDED, "superseded_by": "b" * 40})
    monkeypatch_by = lambda root, rid: "newer-run" if rid == WAITER else None  # noqa: E731
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    original = contract.read_superseded_by
    contract.read_superseded_by = monkeypatch_by
    try:
        reply = halted_run_landed._release_stage_waiters(repo, BLOCKER)
    finally:
        contract.read_superseded_by = original
    assert resumed == []
    assert reply["stage_waiters"]["skipped"] == [{"run_id": WAITER, "superseded_by": "newer-run"}]


def test_close_superseded_wakes_the_waiter_and_a_refusal_wakes_nothing(repo, resumed, monkeypatch) -> None:
    _park(repo)
    monkeypatch.setattr(halted_run_superseded, "_close", lambda params, repo_root=None: {"ok": False, "error": "no"})
    assert halted_run_superseded._handler({"run_id": BLOCKER}, repo)["ok"] is False
    assert resumed == []
    monkeypatch.setattr(halted_run_superseded, "_close", lambda params, repo_root=None: {"ok": True, "run_id": BLOCKER})
    assert halted_run_superseded._handler({"run_id": BLOCKER}, repo)["ok"] is True
    assert resumed == [WAITER]


def _escrowed_waiter(monkeypatch: pytest.MonkeyPatch, stranded: bool) -> list:
    """A waiter holding an escrow; returns the spool writes `_refire_stage_waiter` makes."""
    from coordinator_core import warp_live
    from coordinator_core.ask_spool import record as spool

    writes: list = []
    monkeypatch.setattr(run_token, "escrowed", lambda root, rid: "tok")
    monkeypatch.setattr(run_token, "_start_barred", lambda root, rid: None)
    monkeypatch.setattr(run_token, "discard", lambda *a, **k: None)
    monkeypatch.setattr(warp_live, "minted_only_stranded", lambda root, rid, **k: stranded)
    monkeypatch.setattr(spool, "spool_ask", lambda *a, **k: writes.append(k.get("tool_use_id")))
    return writes


def test_escrowed_waiter_never_launched_is_spooled(repo, monkeypatch) -> None:
    """A minted run nobody launched holds an escrow too; it is not a parked launcher child."""
    writes = _escrowed_waiter(monkeypatch, stranded=True)
    outcome = run_token._refire_stage_waiter(repo, {"run_id": WAITER, "sizing_rel": SIZING, "started_at": 1})
    assert outcome == run_token.REFIRE_SPOOLED
    assert len(writes) == 1


def test_escrowed_launcher_child_still_spools_nothing(repo, monkeypatch) -> None:
    writes = _escrowed_waiter(monkeypatch, stranded=False)
    outcome = run_token._refire_stage_waiter(repo, {"run_id": WAITER, "sizing_rel": SIZING, "started_at": 1})
    assert outcome == run_token.REFIRE_ESCROW
    assert writes == []


def _mint_real_minted_run(root: Path, age: float) -> None:
    """A real token (with escrow) for a run whose run-stage reads `minted` and that no fire or emit hosts."""
    import json
    import time

    token = run_token.mint(root, WAITER, "scratch/w.mjs", session_id="s-waiter", sizing_rel=SIZING)
    assert run_token.escrow(root, WAITER, token)
    path = run_token._record_path(root, WAITER)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = time.time() - age
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    (record_dir(root, WAITER) / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    assert run_token.escrowed(root, WAITER) is not None


def test_real_stranded_minted_run_with_escrow_is_spooled_unpatched(repo) -> None:
    """No predicate is patched: the stage, the token age, the emit holder and the fire registry are the real reads."""
    from coordinator_core import warp_live
    from coordinator_core.ask_spool import record as spool

    _mint_real_minted_run(repo, warp_live.MINTED_RUNNER_GRACE_SECONDS + 600)
    assert warp_live.minted_only_stranded(repo, WAITER) is True
    outcome = run_token._refire_stage_waiter(repo, {"run_id": WAITER, "sizing_rel": SIZING, "started_at": 7})
    assert outcome == run_token.REFIRE_SPOOLED
    assert run_token.escrowed(repo, WAITER) is None
    spool_dir = repo.joinpath(*spool.SPOOL_RELPATH)
    assert spool_dir.is_dir() and any(spool_dir.iterdir())


def test_ask_id_waiter_without_sizing_refires_from_its_run_json(repo) -> None:
    """A waiter with no token and no recorded sizing still spools when its record dir names the sizing."""
    import json

    from coordinator_core.ask_spool import record as spool

    (record_dir(repo, WAITER) / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    outcome = run_token._refire_stage_waiter(repo, {"run_id": WAITER, "started_at": 3})
    assert outcome == run_token.REFIRE_SPOOLED
    assert any(repo.joinpath(*spool.SPOOL_RELPATH).iterdir())


def test_ask_id_waiter_with_no_sizing_anywhere_is_still_no_sizing(repo) -> None:
    assert run_token._refire_stage_waiter(repo, {"run_id": WAITER, "started_at": 3}) == run_token.REFIRE_NO_SIZING


def test_real_minted_run_inside_the_grace_keeps_its_escrow_and_spools_nothing(repo) -> None:
    _mint_real_minted_run(repo, 5)
    outcome = run_token._refire_stage_waiter(repo, {"run_id": WAITER, "sizing_rel": SIZING, "started_at": 7})
    assert outcome == run_token.REFIRE_ESCROW
    assert run_token.escrowed(repo, WAITER) is not None
