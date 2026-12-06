"""A recovery entry behind a never-clearing or terminal predecessor stops after its bound, drives through `drain.run`.

Each case builds a tmp repo with a verified recovery entry (`pending_oracle.spool_refire`), makes `recovery_obstruction`
report the predecessor as held, and drains at advancing `now`; fixtures live in the replay script this file shares.
"""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.benchmarks import predecessor_never_cleared_replay as replay

pytestmark = pytest.mark.cadence


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _assert_retired_once(result: dict, predecessor: str = replay.PREDECESSOR) -> None:
    header, notice = result["header"], result["notice"]
    assert result["suffix"] == record.WITHDRAWN_SUFFIX
    assert result["disposition"] == replay.DISPOSITION
    assert header["predecessor"] == predecessor
    assert header["withdrawn_by"] == "drain" and "predecessor never cleared" in header["withdraw_reason"]
    assert result["notices"] == 1 and notice["predecessor"] == predecessor
    remedies = " ".join(notice["remedies"])
    assert "ask_spool.withdraw" in remedies and "workflow.cancel" in remedies
    assert result["later_emits"] == 0
    assert len(replay.disposition_notices(result["fx"])) == 1


def test_the_hold_cap_is_a_named_positive_constant():
    assert isinstance(drain.PREDECESSOR_HOLD_CAP, int) and drain.PREDECESSOR_HOLD_CAP > 0


def test_a_predecessor_that_never_clears_retires_the_entry_at_the_cap_and_emits_nothing_after(tmp_path, monkeypatch):
    result = replay.never_clearing(tmp_path / "repo", monkeypatch)

    _assert_retired_once(result)
    assert result["holds"] == replay.hold_cap()
    assert result["drains"] <= replay.hold_cap() + 1
    assert result["fx"].engine.calls == 0 and result["fx"].fire.calls == 0


def test_an_entry_already_past_the_cap_retires_on_its_first_due_pass(tmp_path, monkeypatch):
    result = replay.already_past_cap(tmp_path / "repo", monkeypatch, held_count=137)

    _assert_retired_once(result)
    assert result["drains"] == 1 and result["holds"] == 137


def test_an_abandoned_predecessor_retires_the_entry_on_the_first_hold(tmp_path, monkeypatch):
    result = replay.terminal_abandoned(tmp_path / "repo", monkeypatch)

    _assert_retired_once(result)
    assert result["drains"] == 1 and result["holds"] == 1
    assert result["fx"].engine.calls == 0


@pytest.mark.parametrize("kind", ["cancelled", "criterion_not_met"])
def test_fresh_marker_retires_before_emit(tmp_path, monkeypatch, kind):
    import json
    import os

    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    fx = replay.build(tmp_path / "repo", monkeypatch)
    marker = record_dir(fx.root, replay.PREDECESSOR) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"halted": kind, "status": "halted"}), encoding="utf-8")
    spooled_at = float(replay.entry(fx)[1]["spooled_at"])
    os.utime(marker, (spooled_at + 1, spooled_at + 1))
    replay.drain_once(fx)
    suffix, header = replay.entry(fx)
    assert suffix == record.WITHDRAWN_SUFFIX and header["disposition"] == replay.DISPOSITION
    assert len(replay.disposition_notices(fx)) == 1
    assert replay.later_emits(fx) == 0


def test_a_minted_debt_behind_a_terminal_predecessor_is_retired_in_place_and_never_fires_again(tmp_path, monkeypatch):
    result = replay.minted_debt(tmp_path / "repo", monkeypatch)
    header, notice = result["header"], result["notice"]

    assert result["suffix"] == record.MINTED_SUFFIX and not result["withdrawn"]
    assert header["recovery_retired"] == "abandoned"
    assert result["disposition"] == replay.DISPOSITION and header["predecessor"] == replay.PREDECESSOR
    assert not result["owed_fire_left"]
    assert result["later_fires"] == 0 and result["fires_after_retire"] == 0
    assert result["notices"] == 1
    remedies = " ".join(notice["remedies"])
    assert "workflow.cancel" in remedies and "ask_spool.withdraw" not in remedies


def test_a_predecessor_that_clears_one_hold_short_of_the_cap_is_admitted(tmp_path, monkeypatch):
    result = replay.cleared_after_cap_minus_one(tmp_path / "repo", monkeypatch)

    assert result["held_suffix"] == record.PENDING_SUFFIX
    assert result["held_header"]["held_count"] == replay.hold_cap() - 1
    assert result["minted"] == 1 and result["engine_calls"] == 1
    assert result["suffix"] == record.MINTED_SUFFIX
    assert result["disposition_notices"] == 0


@pytest.mark.parametrize("proof", ["indeterminate", "receipt"])
def test_launch_evidence_prevents_retirement(tmp_path, monkeypatch, proof):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    fx = replay.build(tmp_path / "repo", monkeypatch, fire_fails=True)
    replay.drain_once(fx)
    path = record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    run_id = header["run_id"]
    if proof == "indeterminate":
        drain._rewrite(path, {**header, "fire_indeterminate": True}, payload)
        monkeypatch.setattr(drain, "_reconciled_fire", lambda *args, **kwargs: None)
    else:
        drain._write_json_file(record_dir(fx.root, run_id) / "recovery-launch.jsonl", {
            "fire_id": "recorded-fire", "recovery_event": header["recovery_event"],
        })
    replay.obstruct(fx, owner=True, stop="abandoned")
    replay.drain_once(fx)

    _, current = replay.entry(fx)
    assert "recovery_retired" not in current
    assert fx.fire.calls == 1
    assert not replay.disposition_notices(fx)
    if proof == "receipt":
        assert current["fired"] == "recorded-fire"
    else:
        assert current["fire_indeterminate"]
