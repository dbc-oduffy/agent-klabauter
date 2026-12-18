"""Co-tenant holder liveness comes from live evidence (held token, live fire or Workflow, heartbeat), not a stale stamp or halt marker."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, co_tenant_owner, live_run_index, run_token, stage_wait
from coordinator_core.session_hub_path import hub_for_common

pytestmark = pytest.mark.complete

PEER = "project_rag_ue_addon_scripts/lib/prewriter_ledger.py"
WAITER = "ask-20261208T200833-873a8f"
HOLDER = "warp-2026-12-08-sc08-band-extraction-prewriter-ledger-f53f21-20261208T183035-a23f9c"
SIZING = "state/sizings/2026-12/x-873a8f.yaml"
STALE = "2026-12-08T19:39:14Z"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    run_token.mint(root, WAITER, "w.mjs", marker=True, session_id="waiter-sess", sizing_rel=SIZING)
    return root


def _exc():
    return SimpleNamespace(importer="a.py", peer=PEER, symbol="prewriter_ledger", module="lib.prewriter_ledger", missing="module")


def _hold(repo: Path, run_id: str = HOLDER) -> None:
    run_token.mint(repo, run_id, "h.mjs", marker=True, session_id=f"sess-{run_id}", sizing_rel="state/sizings/2026-12/y-f53f21.yaml")
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "manifest.json").write_text(json.dumps({"rows": [{"id": "C1", "writes": [PEER]}]}), encoding="utf-8")


def _old_halt_marker(repo: Path, run_id: str = HOLDER) -> None:
    """A refusal marker written before the holder's token was minted again, and a stale run-stage stamp."""
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    marker = rd / "halted.json"
    marker.write_text(json.dumps({"status": "halted", "run_artifacts": {"withheld": {PEER: "kept"}}}), encoding="utf-8")
    older = time.time() - 3600
    os.utime(marker, (older, older))
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted", "last_activity_at": STALE}), encoding="utf-8")


def _live_fire(repo: Path, run_id: str = HOLDER) -> None:
    registry = hub_for_common(repo / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    record = {"run_id": run_id, "state": "running", "pid": os.getpid(), "pid_birth": _pid_birth(os.getpid())}
    (registry / "fire-live.json").write_text(json.dumps(record), encoding="utf-8")


def test_a_holder_with_a_held_token_and_a_live_workflow_is_live_despite_a_stale_stamp_and_an_old_halt_marker(repo) -> None:
    _hold(repo)
    _old_halt_marker(repo)
    _live_fire(repo)
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.LIVE
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": HOLDER, "state": "live"}


def test_the_dependent_parks_behind_that_holder_and_never_reads_no_live_run_holds(repo) -> None:
    _hold(repo)
    _old_halt_marker(repo)
    _live_fire(repo)
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["parked"] == co_tenant_owner.PARKED and out["owner"] == HOLDER
    assert "cause" not in out
    assert stage_wait.read(repo, WAITER)["blockers"] == [HOLDER]


def test_a_holder_whose_token_is_released_with_no_live_workflow_is_not_live(repo) -> None:
    _hold(repo)
    _old_halt_marker(repo)
    run_token.discard(repo, HOLDER)
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.NOT_LIVE
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["cause"] == "co_tenant_dependency" and out["owner"] is None and "parked" not in out
    assert stage_wait.read(repo, WAITER) is None


def test_a_held_token_older_than_the_halt_marker_with_no_live_workflow_and_no_heartbeat_is_not_live(repo) -> None:
    _hold(repo)
    rd = repo / "state" / "warp" / HOLDER
    (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted", "last_activity_at": STALE}), encoding="utf-8")
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.NOT_LIVE


def test_disagreeing_evidence_is_indeterminate_and_parks(repo) -> None:
    """Token held but minted before the halt marker, no workflow proof, yet the run-stage reads staged and was stamped
    inside the heartbeat window: the sources disagree."""
    _hold(repo)
    rd = repo / "state" / "warp" / HOLDER
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_artifacts": {"withheld": {PEER: "kept"}}}), encoding="utf-8")
    fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "staged", "last_activity_at": fresh}), encoding="utf-8")
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.INDETERMINATE
    assert co_tenant_owner.owner_of(repo, PEER, exclude_run_id=WAITER) == {"run_id": HOLDER, "state": co_tenant_owner.INDETERMINATE}
    out = co_tenant_owner.resolve(repo, WAITER, _exc())
    assert out["parked"] == co_tenant_owner.PARKED and out["owner"] == HOLDER


def test_a_staged_stage_stamped_long_ago_is_no_heartbeat(repo) -> None:
    """Mac c7b973 behind a9c691: token minted before the halt, nothing executing, stage still `staged` from hours ago."""
    _hold(repo)
    rd = repo / "state" / "warp" / HOLDER
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "run_artifacts": {"withheld": {PEER: "kept"}}}), encoding="utf-8")
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"stage": "staged", "last_activity_at": STALE}), encoding="utf-8")
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.NOT_LIVE


def test_a_live_workflow_with_no_held_token_is_indeterminate_not_absent(repo) -> None:
    _hold(repo)
    run_token.discard(repo, HOLDER)
    _live_fire(repo)
    assert co_tenant_owner.holder_liveness(repo, HOLDER) == co_tenant_owner.INDETERMINATE


def test_a_holder_listed_in_the_index_with_a_live_workflow_is_not_launcherless(repo) -> None:
    _hold(repo)
    live_run_index.stage(repo, HOLDER, [PEER], time.time())
    _old_halt_marker(repo)
    assert co_tenant_owner._launcherless_halted(repo, HOLDER) is True
    _live_fire(repo)
    assert co_tenant_owner._launcherless_halted(repo, HOLDER) is False


def test_a_dispatch_refreshes_last_activity_at_even_at_the_same_phase(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / ask_contract.RUN_STAGE_FILE).write_text(
        json.dumps({"stage": "staged", "phase": "review", "last_activity_at": STALE}), encoding="utf-8"
    )
    assert ask_contract.stamp_run_phase_at(rd, "review") is False
    assert ask_contract.stamp_agent_dispatch_at(rd, "review") is True
    assert json.loads((rd / ask_contract.RUN_STAGE_FILE).read_text(encoding="utf-8"))["last_activity_at"] != STALE


def test_a_dispatch_never_revives_a_halted_stage(tmp_path: Path) -> None:
    rd = tmp_path / "run"
    rd.mkdir()
    path = rd / ask_contract.RUN_STAGE_FILE
    path.write_text(json.dumps({"stage": "halted", "last_activity_at": STALE}), encoding="utf-8")
    before = path.read_bytes()
    assert ask_contract.stamp_agent_dispatch_at(rd, "review") is False
    assert path.read_bytes() == before
