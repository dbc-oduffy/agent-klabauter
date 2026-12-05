"""An ask dir holding never-launched retry state is never retired by age; it is refired on clearance or held with a notice."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at

NOW = 1_800_000_000.0
OWNER = "owner-sess"
GEM = "gem-sess"
OLD = drain.MINTED_SWEEP_LOOKBACK_SECONDS + 100
CURSOR = ".coordinator-local/ask-spool/never-launched-backlog.cursor"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": GEM, "live": True})


class Fire:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        if self.fail:
            raise RuntimeError("spawn refused")
        return {"fire_id": f"fire-{len(self.calls)}", "state": "running"}


def _ask(root):
    run_id = "ask-20261120T100001-000001"
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rd, "minted", session_id=OWNER)
    script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script", encoding="utf-8")
    return run_id


def _age(root, run_id, now, age):
    os.utime(root / RECORD_DIR_ROOT / run_id, (now - age, now - age))


def _drain(root, run_id, fire, now, age=OLD):
    _age(root, run_id, now, age)
    return drain.run(str(root), now=now, fire=fire)


def _marker(root, run_id):
    path = root / RECORD_DIR_ROOT / run_id / "halted.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _notices(root, session):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _pend(root, run_id):
    """One failed fire inside the window leaves the retry state on the ask dir."""
    failing = Fire(fail=True)
    _drain(root, run_id, failing, NOW, age=1000)
    assert len(failing.calls) == 1
    assert (root / RECORD_DIR_ROOT / run_id / drain._NEVER_LAUNCHED_FILE).is_file()


def _write_cursor(root, done):
    path = root / CURSOR
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cursor": "", "done": done}), encoding="utf-8")


def test_a_pending_retry_past_24h_with_a_done_cursor_is_refired_once_its_cause_clears(tmp_path):
    run_id = _ask(tmp_path)
    _pend(tmp_path, run_id)
    _write_cursor(tmp_path, True)
    fire = Fire()
    result = _drain(tmp_path, run_id, fire, NOW + 2 * drain.MINTED_SWEEP_LOOKBACK_SECONDS)
    assert fire.calls == [run_id] and result["refired"] == 1 and result.get("closed", 0) == 0
    assert _marker(tmp_path, run_id) is None


def test_a_pending_retry_past_24h_with_a_fresh_cursor_is_not_closed_as_history_and_is_refired(tmp_path):
    run_id = _ask(tmp_path)
    _pend(tmp_path, run_id)
    (tmp_path / CURSOR).unlink(missing_ok=True)
    fire = Fire()
    result = _drain(tmp_path, run_id, fire, NOW + 2 * drain.MINTED_SWEEP_LOOKBACK_SECONDS)
    assert fire.calls == [run_id] and result["refired"] == 1 and result.get("closed", 0) == 0
    assert _marker(tmp_path, run_id) is None


@pytest.mark.parametrize("cursor_done", [None, False, True], ids=["fresh", "open", "done"])
def test_an_uncleared_pending_retry_stays_held_with_one_notice_per_period_and_is_never_closed_by_age(tmp_path, cursor_done):
    run_id = _ask(tmp_path)
    _pend(tmp_path, run_id)
    if cursor_done is None:
        (tmp_path / CURSOR).unlink(missing_ok=True)
    else:
        _write_cursor(tmp_path, cursor_done)
    fire = Fire(fail=True)
    start = NOW + 2 * drain.MINTED_SWEEP_LOOKBACK_SECONDS
    drains = 0
    for hour in range(0, 13):
        result = _drain(tmp_path, run_id, fire, start + hour * 3600)
        drains += 1
        assert result.get("closed", 0) == 0 and _marker(tmp_path, run_id) is None
    assert len(fire.calls) == drains
    held = [n for n in _notices(tmp_path, OWNER) if n["action"] == "held"]
    expected = 2 + int(12 * 3600 // drain.HELD_NOTICE_PERIOD_S)
    assert len(held) == expected


def test_a_dir_with_no_retry_state_past_24h_is_still_closed_as_history(tmp_path):
    run_id = _ask(tmp_path)
    fire = Fire()
    result = _drain(tmp_path, run_id, fire, NOW)
    assert fire.calls == [] and result["closed"] == 1
    assert _marker(tmp_path, run_id)["halted"] == drain.MINTED_NEVER_LAUNCHED
