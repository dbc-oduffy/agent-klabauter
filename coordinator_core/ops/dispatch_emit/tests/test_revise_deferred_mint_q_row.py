"""workflow.revise on a minted-only (deferred, not yet emitted) run queues a Q row; an unknown id still refuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

TOKEN_RUN = "ask-20261204T000000-aaa111"
SPILL_RUN = "ask-20261204T000000-bbb222"
UNKNOWN = "ask-20261204T000000-ccc333"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def test_run_token_minted_run_queues_q1_and_dedupes(repo) -> None:
    run_token.mint(repo, TOKEN_RUN, "scratch/warp/defer-x.workflow.mjs")
    reply = rl._handler({"run_id": TOKEN_RUN, "verbatim": "early steer"}, repo_root=repo)
    assert reply["ok"] is True and reply["held"] is True and reply["item"] == "Q1"
    again = rl._handler({"run_id": TOKEN_RUN, "verbatim": "early steer"}, repo_root=repo)
    assert again["ok"] is True and again["item"] == "Q1"
    other = rl._handler({"run_id": TOKEN_RUN, "verbatim": "second steer"}, repo_root=repo)
    assert other["item"] == "Q2"


def test_defer_params_spill_minted_run_queues_q1(repo) -> None:
    spill = repo / "scratch" / "warp" / "defer-params-x.json"
    spill.parent.mkdir(parents=True)
    spill.write_text(json.dumps({"preminted_run_id": SPILL_RUN}), encoding="utf-8")
    reply = rl._handler({"run_id": SPILL_RUN, "verbatim": "spill steer"}, repo_root=repo)
    assert reply["ok"] is True and reply["item"] == "Q1"


def test_unknown_run_id_still_refuses_and_creates_no_directory(repo) -> None:
    run_token.mint(repo, TOKEN_RUN, "scratch/warp/defer-x.workflow.mjs")
    reply = rl._handler({"run_id": UNKNOWN, "verbatim": "lost?"}, repo_root=repo)
    assert "no engine-minted parent record" in reply["error"] and "held" not in reply
    assert not (repo / RECORD_DIR_ROOT / UNKNOWN).exists()
