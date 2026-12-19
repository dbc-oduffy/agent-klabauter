"""dispatch.emit abandon_run: a stalled own-session run is closed and its token released; caller-repo path anchoring."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, op, run_token
from pathlib import Path

RUN = "ask-20261029T000000-aaaaaa"
SIZING = "state/sizings/s.yaml"


def _stalled(tmp_path, session: str = "s1"):
    (tmp_path / ".git").mkdir()
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")
    run_token.mint(tmp_path, RUN, "scratch/w.mjs", session_id=session, sizing_rel=SIZING)
    return rdir


def _abandon(tmp_path, **extra):
    return op._abandon_run({"abandon_run": RUN, "_caller_cwd": str(tmp_path / "sub"), **extra}, None)


def test_own_session_stalled_run_is_closed_and_token_released(tmp_path: Path) -> None:
    rdir = _stalled(tmp_path)
    (tmp_path / "sub").mkdir()
    out = _abandon(tmp_path, session_id="s1")
    assert out["abandoned"] is True
    assert json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["status"] == halted_run.STATUS_CLOSED
    assert not run_token.is_live(tmp_path, RUN)


def test_stalled_run_holding_kept_chunks_stays_open(tmp_path: Path) -> None:
    rdir = _stalled(tmp_path)
    (tmp_path / "sub").mkdir()
    (rdir / "kept.json").write_text(json.dumps({"chunks": {"C1": {"files": {}}}}), encoding="utf-8")
    out = _abandon(tmp_path, session_id="s1")
    assert out["abandoned"] is False
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert run_token.is_live(tmp_path, RUN)


def test_stalled_run_holding_post_checkpoint_stays_open(tmp_path: Path) -> None:
    rdir = _stalled(tmp_path)
    (tmp_path / "sub").mkdir()
    (rdir / "kept.json").write_text(json.dumps({"post_checkpoint": {"a.py": "abc"}}), encoding="utf-8")
    assert _abandon(tmp_path, session_id="s1")["abandoned"] is False
    assert run_token.is_live(tmp_path, RUN)


def test_stalled_run_with_empty_kept_json_is_closed(tmp_path: Path) -> None:
    rdir = _stalled(tmp_path)
    (tmp_path / "sub").mkdir()
    (rdir / "kept.json").write_text(json.dumps({"chunks": {}}), encoding="utf-8")
    assert _abandon(tmp_path, session_id="s1")["abandoned"] is True
    assert not run_token.is_live(tmp_path, RUN)


def test_foreign_session_run_is_untouched(tmp_path: Path) -> None:
    rdir = _stalled(tmp_path, session="other")
    (tmp_path / "sub").mkdir()
    out = _abandon(tmp_path, session_id="s1")
    assert out["abandoned"] is False
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert run_token.is_live(tmp_path, RUN)


PARENT = "ask-20261029T000000-bbbbbb"


def _chained(tmp_path, *, child_stage: str = "minted", child_sizing=SIZING, parent_sizing=SIZING, parent_dir: bool = True):
    (tmp_path / ".git").mkdir()
    (tmp_path / "sub").mkdir()
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": child_stage}), encoding="utf-8")
    run_token.mint(tmp_path, RUN, "scratch/w.mjs", session_id="other", sizing_rel=child_sizing)
    if parent_dir:
        pdir = tmp_path / "state" / "warp" / PARENT
        pdir.mkdir(parents=True)
        (pdir / "run.json").write_text(json.dumps({"sizing_rel": parent_sizing}), encoding="utf-8")
    return rdir


def _closed(rdir):
    return (rdir / halted_run.HALTED_FILE).exists()


def test_minted_only_chained_child_is_closed(tmp_path: Path) -> None:
    rdir = _chained(tmp_path)
    out = _abandon(tmp_path, session_id="s1", chained_from=PARENT)
    assert out["abandoned"] is True
    closed = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert closed["closed"]["reason"] == "chained-child-never-started"
    assert not run_token.is_live(tmp_path, RUN)


def test_chained_child_without_chained_from_is_untouched(tmp_path: Path) -> None:
    rdir = _chained(tmp_path)
    assert _abandon(tmp_path, session_id="s1")["abandoned"] is False
    assert not _closed(rdir)


def test_chained_child_past_minted_is_untouched(tmp_path: Path) -> None:
    rdir = _chained(tmp_path, child_stage="staged")
    assert _abandon(tmp_path, session_id="s1", chained_from=PARENT)["abandoned"] is False
    assert not _closed(rdir)
    assert run_token.is_live(tmp_path, RUN)


def test_chained_from_missing_parent_is_untouched(tmp_path: Path) -> None:
    rdir = _chained(tmp_path, parent_dir=False)
    assert _abandon(tmp_path, session_id="s1", chained_from=PARENT)["abandoned"] is False
    assert not _closed(rdir)


def test_chained_from_parent_on_other_sizing_is_untouched(tmp_path: Path) -> None:
    rdir = _chained(tmp_path, parent_sizing="state/sizings/other.yaml")
    assert _abandon(tmp_path, session_id="s1", chained_from=PARENT)["abandoned"] is False
    assert not _closed(rdir)
    assert run_token.is_live(tmp_path, RUN)


def test_chained_from_is_an_accepted_param() -> None:
    assert op._unknown_param_refusal({"abandon_run": RUN, "chained_from": PARENT}) is None


def test_no_root_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        op._abandon_run({"abandon_run": RUN, "session_id": "s1"}, None)


def test_relative_plan_path_anchors_to_caller_cwd(tmp_path: Path) -> None:
    out = op._anchor_relative_paths({"plan_path": "docs/p.md", "_caller_cwd": str(tmp_path)})
    assert out["plan_path"] == str(tmp_path / "docs/p.md")


def test_relative_plan_path_anchors_to_repo_root_without_stamp(tmp_path: Path) -> None:
    out = op._anchor_relative_paths({"plan_path": "docs/p.md"}, tmp_path)
    assert out["plan_path"] == str(tmp_path / "docs/p.md")


def test_target_root_param_outranks_caller_cwd(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    params = {"plan_path": "docs/p.md", "sizing_path": "state/s.yaml", "target_root": str(tmp_path), "_caller_cwd": str(sub)}
    out = op._anchor_relative_paths(params)
    assert out["plan_path"] == str(tmp_path / "docs/p.md")
    assert out["sizing_path"] == str(tmp_path / "state/s.yaml")


def test_absolute_path_and_missing_cwd_unchanged(tmp_path: Path) -> None:
    absolute = str(tmp_path / "p.md")
    assert op._anchor_relative_paths({"plan_path": absolute, "_caller_cwd": "/x"})["plan_path"] == absolute
    assert op._anchor_relative_paths({"plan_path": "docs/p.md"})["plan_path"] == "docs/p.md"


def _minted_run(root: Path, run_id: str, *, parent: str = "") -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

    (root / ".git").mkdir(exist_ok=True)
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    data = {"sizing_rel": SIZING}
    if parent:
        data["resumed_from"] = parent
    (rdir / "run.json").write_text(json.dumps(data), encoding="utf-8")
    write_run_stage_at(rdir, "minted", now="2026-01-01T00:00:00Z", session_id="s1")
    return rdir


def _spooled(root: Path) -> list:
    from coordinator_core.ask_spool import record

    return record.list_pending(str(root))


def test_first_minted_abandonment_records_refire_and_spools_one_retry(tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as w

    rdir = _minted_run(tmp_path, RUN)
    w._halt_abandoned(tmp_path, RUN)
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == w.ABANDONED_AT_MINTED
    assert marker["next_action"]["kind"] == "refire"
    assert marker["next_action"]["resume"]["run_id"] == RUN
    assert len(_spooled(tmp_path)) == 1
    assert w.retry_pending(tmp_path, RUN)


def test_second_abandonment_in_the_lineage_spools_no_further_retry(tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as w

    _minted_run(tmp_path, RUN)
    w._halt_abandoned(tmp_path, RUN)
    w._halt_abandoned(tmp_path, RUN)
    assert len(_spooled(tmp_path)) == 1
    _minted_run(tmp_path, PARENT, parent=RUN)
    w._halt_abandoned(tmp_path, PARENT)
    assert len(_spooled(tmp_path)) == 1
    assert (tmp_path / "state" / "warp" / PARENT / halted_run.HALTED_FILE).exists()
    assert not w.retry_pending(tmp_path, PARENT)


def test_staged_abandonment_spools_nothing(tmp_path: Path) -> None:
    from coordinator_core.ops import warp_run_deliverable as w

    _minted_run(tmp_path, RUN)
    w._halt_abandoned(tmp_path, RUN, "staged")
    assert _spooled(tmp_path) == []


def test_abandoned_minted_close_keeps_a_marker_whose_retry_is_pending(tmp_path: Path) -> None:
    import time

    from coordinator_core.ops.dispatch_emit import abandoned_minted_close as amc
    from coordinator_core.ops import warp_run_deliverable as w

    rdir = _minted_run(tmp_path, RUN)
    w._halt_abandoned(tmp_path, RUN)
    later = time.time() + 2 * w.MINTED_STALE_SECONDS
    assert amc.close_abandoned(tmp_path, later) == []
    import os

    from coordinator_core.ask_spool import record

    for entry in _spooled(tmp_path):
        os.unlink(record.entry_path(str(tmp_path), entry))
    assert amc.close_abandoned(tmp_path, later) == []
    child = tmp_path / "state" / "warp" / "warp-resume-child"
    child.mkdir(parents=True)
    (child / "run.json").write_text(json.dumps({"resumed_from": RUN}), encoding="utf-8")
    assert amc.close_abandoned(tmp_path, later) == [RUN]
    assert json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["status"] == "closed"


def _hours_ago(hours: float) -> tuple:
    import time
    from datetime import datetime, timezone

    epoch = time.time() - hours * 3600
    return epoch, datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _restamp(rdir: Path, stamp: str) -> None:
    stage = {"stage": "minted", "session_id": "s1", "started_at": stamp, "last_activity_at": stamp}
    (rdir / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")


def _age(rdir: Path, old: float) -> None:
    import os

    for entry in [*rdir.iterdir(), rdir]:
        os.utime(entry, (old, old))


def _live_tail(monkeypatch, root: Path) -> bool:
    from coordinator_core.ops import warp_run_deliverable as w
    from coordinator_core.session import touch_record

    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd: True)
    return w._live_peer_tail(root, RUN, "s1", None)


def test_a_started_stale_minted_run_is_not_halted_abandoned_at_minted(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import warp_run_deliverable as w
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_plan_phase_at

    old, stamp = _hours_ago(2)
    rdir = _minted_run(tmp_path, RUN)
    _restamp(rdir, stamp)
    assert stamp_plan_phase_at(rdir, now=stamp)
    _age(rdir, old)
    assert w._stale_at_minted(tmp_path, RUN) is False
    assert _live_tail(monkeypatch, tmp_path) is True
    assert not (rdir / halted_run.HALTED_FILE).exists()
    assert _spooled(tmp_path) == []


def test_a_never_started_stale_minted_run_is_still_halted_abandoned_at_minted(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import warp_run_deliverable as w

    old, stamp = _hours_ago(2)
    rdir = _minted_run(tmp_path, RUN)
    _restamp(rdir, stamp)
    _age(rdir, old)
    assert w._stale_at_minted(tmp_path, RUN) is True
    assert _live_tail(monkeypatch, tmp_path) is False
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    assert marker["halted"] == w.ABANDONED_AT_MINTED
