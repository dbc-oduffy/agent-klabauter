"""A refused ask emit announces no dark run: a preminted id stays answerable, an inline refusal leaves nothing."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import abandoned_runs, ask_compose, minted_run, op, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import repo  # noqa: F401

REFUSAL = "composed script is 536321 bytes, over the 524288-byte cap"


def _refuse(*_a, **_kw):
    raise ask_compose.AskComposeRefused(REFUSAL)


def _run_ids(root):
    base = root / RECORD_DIR_ROOT
    return sorted(p.name for p in base.iterdir()) if base.is_dir() else []


def test_preminted_id_whose_compose_is_refused_stays_answerable(repo, monkeypatch):  # noqa: F811
    run_id = run_token.new_ask_run_id()
    run_token.mint(repo, run_id, f"scratch/warp/{run_id}.workflow.mjs", marker=True)
    monkeypatch.setattr(ask_compose, "compose_ask_script", _refuse)
    monkeypatch.setattr(minted_run, "SCRIPT_WAIT_SECS", 0.0)
    monkeypatch.setattr(
        abandoned_runs, "_handler",
        lambda params, repo_root=None: {"ok": True, "reaped": [run_id], "skipped": [], "committed_sha": None},
    )

    with pytest.raises(ask_compose.AskComposeRefused, match="536321"):
        op._dispatch_emit({"ask": "add a thing", "preminted_run_id": run_id}, repo_root=repo)

    assert (repo / RECORD_DIR_ROOT / run_id).is_dir()
    started = minted_run._handler({"run_id": run_id, "action": "start"}, repo)
    assert started["ok"] is False
    assert not started["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)
    abandoned = minted_run._handler({"run_id": run_id, "action": "abandon"}, repo)
    assert abandoned["ok"] is True, abandoned["refusal"]
    assert not run_token.is_live(repo, run_id)


def test_inline_refused_emit_leaves_no_run_dir_and_no_token(repo, monkeypatch):  # noqa: F811
    minted: list[str] = []
    real_mint = run_token.mint

    def spy(root, run_id, *a, **kw):
        minted.append(run_id)
        return real_mint(root, run_id, *a, **kw)

    monkeypatch.setattr(run_token, "mint", spy)
    monkeypatch.setattr(ask_compose, "compose_ask_script", _refuse)

    with pytest.raises(ask_compose.AskComposeRefused):
        op._dispatch_emit({"ask": "add a thing"}, repo_root=repo)

    assert len(minted) == 1
    assert _run_ids(repo) == []
    assert not run_token.is_live(repo, minted[0])
    gone = minted_run._handler({"run_id": minted[0], "action": "abandon"}, repo)
    assert gone["ok"] is False and gone["refusal"].startswith(minted_run.REFUSAL_NOT_FOUND)
