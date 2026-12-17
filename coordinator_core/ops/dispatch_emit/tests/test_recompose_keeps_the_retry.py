"""Rebuilding a minted retry never retires it in favour of the halted run it resumes."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit import minted_run, op, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

SIZING = "state/sizings/2026-10-16-x.yaml"
PRIOR = "warp-2026-10-16-x-20261016T010000-aaaaaa"
RETRY = "warp-2026-10-16-x-20261016T020000-bbbbbb"


def test_a_rebuilt_retry_stays_the_successor_of_its_predecessor(tmp_path, monkeypatch) -> None:
    """mac acc9e2, 2026-12-17: a start after an engine update voided the refire close of ea0f48 and superseded acc9e2."""
    prior, retry = (tmp_path / hr.RECORD_DIR_ROOT / n for n in (PRIOR, RETRY))
    prior.mkdir(parents=True)
    retry.mkdir()
    write_run_stage_at(retry, "minted")
    hr.write_halt_marker(prior, halted="dependents_unstarted", sizing_rel=SIZING)
    assert hr.mark_superseded_by_refire(prior, prior_engine=None, engine="e" * 40, at="t", successor=RETRY) is True
    looked_up = []

    def emit(_params, repo_root=None):
        looked_up.append(hr.halted_run_to_resume(repo_root, SIZING))
        return {"run_id": RETRY}

    monkeypatch.setattr(op, "_dispatch_emit", emit)
    monkeypatch.setattr(minted_run, "_recomposed_params", lambda root, rid: ({"sizing_path": SIZING}, None))
    monkeypatch.setattr(minted_run, "_start", lambda root, rid, **kw: {"ok": True, "run_id": rid})
    monkeypatch.setattr(run_token, "mint", lambda *a, **k: "t")
    out = minted_run._recompose(tmp_path, RETRY, False)

    assert out["ok"] is True, out
    assert looked_up == [None]
    assert hr._read(prior)["status"] == hr.STATUS_SUPERSEDED
    assert hr._read(retry) is None
