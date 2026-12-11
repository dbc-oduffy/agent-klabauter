"""`hand_write_deny` reads a minted run's real liveness: a halted or landed run is not live, so its own
record edit is admitted, while a run with no halt marker still denies and names the live run."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

import coordinator_core.machine_profile as mp
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as hook
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE
from coordinator_core.session import touch_record
from coordinator_core.session_hub_path import session_dir_for

SID = "sess-halted-not-live"
TODAY = "2026-12-08"
OWN = f"state/sizings/2026-12/{TODAY}-own-aaaaaa.yaml"
RUN = "ask-20261208T000000-abcdef"
RECORD = f"state/warp/{RUN}/own-edits.jsonl"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    monkeypatch.setattr(hook, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    monkeypatch.setattr(hook, "_session_sizing_state", lambda payload, sid: (True, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: False)
    (repo / OWN).parent.mkdir(parents=True)
    (repo / OWN).write_text("route: s\n")
    y, m, d = (int(p) for p in TODAY.split("-"))
    stamp = dt.datetime(y, m, d, 12, tzinfo=dt.timezone.utc).timestamp()
    sink = session_dir_for(git_common_dir(repo), SID) / touch_record.RECORD_FILENAME
    touch_record.append_event(
        sink, session_id=SID, agent_id=None, verb=touch_record.VERB_TOUCH, path=OWN, timestamp=stamp, name=None
    )
    run = repo / "state" / "warp" / RUN
    run.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    return repo


def _halt(root: Path, status: str = "halted") -> None:
    (root / "state" / "warp" / RUN / HALTED_FILE).write_text(json.dumps({"status": status, "sizing_rel": OWN}))


def _deny(root: Path, rel: str):
    return hook.hand_write_deny({"session_id": SID, "cwd": str(root)}, SID, str(root / rel))


def test_a_halted_run_record_edit_is_not_denied(root: Path) -> None:
    _halt(root)
    assert _deny(root, RECORD) is None


def test_a_halted_run_product_write_is_still_denied_without_calling_it_live(root: Path) -> None:
    _halt(root)
    text = str(_deny(root, "src/mod.py"))
    assert "halted" in text and "engine run is live" not in text


def _declare(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "live_run_for_sizing", lambda repo, rel, **kw: RUN if rel == OWN else None)
    run = root / "scratch" / "warp" / RUN
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(json.dumps({"rows": [{"writes": [RECORD, "src/mod.py"]}]}))


def test_a_run_with_no_halt_marker_still_denies_and_names_the_live_run(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare(root, monkeypatch)
    assert "Its engine run is live" in str(_deny(root, RECORD))
    assert "Its engine run is live" in str(_deny(root, "src/mod.py"))


def test_a_resumed_run_is_live_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(root, monkeypatch)
    _halt(root, "resumed")
    assert "Its engine run is live" in str(_deny(root, RECORD))


def _stage(root: Path) -> None:
    (root / "state" / "warp" / RUN / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "last_activity_at": "2026-12-08T00:00:00Z", "session_id": "gone"})
    )


def test_a_resumed_run_whose_workflow_stopped_executing_is_not_live(root: Path) -> None:
    _halt(root, "resumed")
    _stage(root)
    assert _deny(root, RECORD) is None
    assert "engine run is live" not in str(_deny(root, "src/mod.py"))


def _predecessor(root: Path, status: str) -> None:
    pred = root / "state" / "warp" / "ask-20261208T000000-000001"
    pred.mkdir(parents=True)
    (pred / "run.json").write_text(json.dumps({"sizing_rel": OWN}))
    (pred / HALTED_FILE).write_text(json.dumps({"status": status, "sizing_rel": OWN}))


def test_a_superseded_predecessor_and_a_stopped_resumed_run_are_all_terminal(root: Path) -> None:
    _predecessor(root, "superseded")
    _halt(root, "resumed")
    _stage(root)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True


def test_a_closed_run_is_terminal(root: Path) -> None:
    _halt(root, "closed")
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is True


def test_a_superseded_predecessor_does_not_free_a_live_resumed_run(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import live_runs

    _predecessor(root, "superseded")
    _halt(root, "resumed")
    _stage(root)
    monkeypatch.setattr(live_runs, "run_is_live", lambda repo_root, run_id, **kw: True)
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False


def test_a_run_with_no_marker_is_not_terminal(root: Path) -> None:
    assert hook.sizing_runs_all_terminal(str(root), [OWN]) is False


def test_a_resumed_run_still_executing_is_live(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import live_runs

    _declare(root, monkeypatch)
    _halt(root, "resumed")
    _stage(root)
    monkeypatch.setattr(live_runs, "run_is_live", lambda repo_root, run_id, **kw: True)
    assert "Its engine run is live" in str(_deny(root, RECORD))
