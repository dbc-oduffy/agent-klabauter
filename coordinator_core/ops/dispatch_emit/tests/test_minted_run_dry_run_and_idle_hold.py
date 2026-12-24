"""An unstarted minted run holds a queue only while its owner can still start it, the held ask's reply names it, and `dispatch.minted_run` start `dry_run` writes nothing."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.hooks import submit_engine_ask
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner, minted_run, run_token

RUN = "ask-20261102T120000-abcdef"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    managed = tmp_path.parent / (tmp_path.name + "-managed")
    managed.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text("// script\n", encoding="utf-8")
    return tmp_path


def _tree(root: Path) -> dict:
    homes = [root, root.parent / (root.name + "-managed")]
    token_home = run_token._record_home(root)
    if token_home is not None:
        homes.append(Path(token_home))
    seen: dict = {}
    for base in homes:
        for path in sorted(base.rglob("*")):
            if path.is_file() and path.name != "coordinator-warp-run-pointers.json":  # an index any read rebuilds
                st = path.stat()
                seen[path.as_posix()] = (st.st_size, st.st_mtime_ns)
    return seen


def test_a_dry_run_start_writes_nothing_and_a_real_start_does(repo: Path) -> None:
    before = _tree(repo)
    out = minted_run._handler({"run_id": RUN, "action": "start", "dry_run": True}, repo)
    assert out["ok"] is True and out["script_path"] == SCRIPT
    assert _tree(repo) == before
    assert not list((repo / "scratch" / "warp").glob("defer-*"))
    minted_run._handler({"run_id": RUN, "action": "start"}, repo)
    assert _tree(repo) != before


def test_a_dry_run_start_of_a_superseded_refire_close_does_not_void_it(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run

    rdir = repo / "state" / "warp" / RUN
    marker = {
        "status": halted_run.STATUS_SUPERSEDED, "halted": RUN, "sizing_rel": "state/sizings/a.yaml",
        halted_run.SUPERSEDED_EVIDENCE_FIELD: {"kind": halted_run.SUPERSEDED_BY_REFIRE, "prior_status": "halted"},
    }
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    before = _tree(repo)
    minted_run._handler({"run_id": RUN, "action": "start", "dry_run": True}, repo)
    assert _tree(repo) == before


def _owned_mint(repo: Path, monkeypatch: pytest.MonkeyPatch, *, owner_gone: bool, age_s: float = 7200.0) -> None:
    run_token.mint(repo, RUN, SCRIPT, session_id="owner-sess")
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, minted: owner_gone)
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda *_a: False)
    real = run_token.minted_at
    monkeypatch.setattr(run_token, "minted_at", lambda root, rid: time.time() - age_s if rid == RUN else real(root, rid))


def test_an_unstarted_mint_past_the_heartbeat_window_with_its_owner_gone_is_never_fired(repo, monkeypatch) -> None:
    _owned_mint(repo, monkeypatch, owner_gone=True)
    assert blocker_check._never_fired(repo, RUN) is True
    assert blocker_check._run_end(repo, RUN).state == blocker_check.CLEARED


def test_an_unstarted_mint_past_the_heartbeat_window_with_a_live_owner_keeps_holding(repo, monkeypatch) -> None:
    _owned_mint(repo, monkeypatch, owner_gone=False)
    assert blocker_check._never_fired(repo, RUN) is False
    assert blocker_check._run_end(repo, RUN).state == blocker_check.LIVE


def test_the_overlap_hook_drops_an_unstarted_mint_whose_owner_is_gone(repo, monkeypatch) -> None:
    _owned_mint(repo, monkeypatch, owner_gone=True)
    assert submit_engine_ask._unstarted_mint_owner_gone(repo, RUN) is True
    _owned_mint(repo, monkeypatch, owner_gone=False)
    assert submit_engine_ask._unstarted_mint_owner_gone(repo, RUN) is False


def test_the_queued_reply_names_the_unstarted_holder_its_age_and_the_start_and_abandon_calls(repo, monkeypatch) -> None:
    _owned_mint(repo, monkeypatch, owner_gone=False, age_s=7200.0)
    text = submit_engine_ask._queued_text("spool-1", [{"kind": "run_end", "ref": RUN}], repo)
    assert f"{RUN} is minted and unstarted for 120 min" in text
    assert f'dispatch.minted_run {{"run_id":"{RUN}","action":"start"}}' in text
    assert f'dispatch.minted_run {{"run_id":"{RUN}","action":"abandon"}}' in text
    assert minted_run.OP_NAME == "dispatch.minted_run"


def test_the_queued_reply_names_nothing_for_a_staged_or_halted_holder(repo, monkeypatch) -> None:
    _owned_mint(repo, monkeypatch, owner_gone=False)
    rdir = repo / "state" / "warp" / RUN
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "staged", "staged_at": "2026-12-17T00:00:00Z"}), encoding="utf-8")
    assert submit_engine_ask._holder_note(repo, RUN) == ""
    assert "minted and unstarted" not in submit_engine_ask._queued_text("s", [{"kind": "run_end", "ref": RUN}], repo)


def test_a_stale_minted_run_whose_owner_session_is_gone_is_reaped(repo, monkeypatch) -> None:
    from coordinator_core.session import touch_record

    halted: list = []
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd: False)
    monkeypatch.setattr(warp_run_deliverable, "_stale_at_minted", lambda root, rid, now=None: True)
    monkeypatch.setattr(warp_run_deliverable, "_halt_abandoned", lambda root, rid, *a: halted.append(rid))
    assert warp_run_deliverable._live_peer_tail(repo, RUN, "owner-sess", str(repo)) is False
    assert halted == [RUN]


def test_a_minted_run_whose_owner_session_is_live_is_not_reaped_inside_its_window(repo, monkeypatch) -> None:
    from coordinator_core.session import touch_record

    halted: list = []
    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd: True)
    monkeypatch.setattr(warp_run_deliverable, "_stale_at_minted", lambda root, rid, now=None: False)
    monkeypatch.setattr(warp_run_deliverable, "_halt_abandoned", lambda root, rid, *a: halted.append(rid))
    monkeypatch.setattr(warp_live, "runner_unproven", lambda root, rid: False)
    warp_run_deliverable._live_peer_tail(repo, RUN, "owner-sess", str(repo))
    assert halted == []
    assert os.path.isdir(repo)


@pytest.mark.parametrize("name", ["own-edits.jsonl", "write_prints.json", "agent_runs.json"])
def test_a_staged_run_that_still_writes_holds_its_waiters_though_its_stamp_is_old(repo, monkeypatch, name) -> None:
    """DoE db8906: started inside a launcher (no launch record), stamp 12 minutes old, journal seconds old; its waiter woke."""
    _owned_mint(repo, monkeypatch, owner_gone=False)
    rdir = repo / "state" / "warp" / RUN
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "last_activity_at": "2020-01-01T00:00:00Z", "session_id": "owner-sess"}), encoding="utf-8")
    assert blocker_check._run_end(repo, RUN).state == blocker_check.CLEARED
    journal = rdir / name
    journal.write_text("{}\n", encoding="utf-8")
    assert blocker_check._run_end(repo, RUN).state == blocker_check.LIVE
    old = time.time() - 2 * co_tenant_owner._HEARTBEAT_WINDOW_S
    os.utime(journal, (old, old))
    assert co_tenant_owner._recent_heartbeat(repo, RUN) is False
    assert blocker_check._run_end(repo, RUN).state == blocker_check.LIVE, "a worked run whose owner is alive still holds"
    # The token names this process as its launcher; report that launcher gone.
    monkeypatch.setattr("coordinator_core.session.core.pid_alive", lambda pid: False)
    assert blocker_check._run_end(repo, RUN).state == blocker_check.CLEARED
