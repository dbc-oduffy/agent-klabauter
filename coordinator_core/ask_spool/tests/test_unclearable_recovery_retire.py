"""A minted recovery whose obstruction can never clear is retired once with one notice; a live or launch-evidenced entry never is."""

from __future__ import annotations

import pytest

from coordinator_core.ask_spool import drain, notice, record
from coordinator_core.benchmarks import unclearable_recovery_replay as replay
from coordinator_core.benchmarks.unclearable_recovery_replay import (
    NEVER_CLEARED, OWN_RUN_ENDED, PREDECESSOR, RUN, SEEDED_ATTEMPTS, SIZING, STATUSES, WITNESS_VOID,
)
from coordinator_core.ops.dispatch_emit import halt_pauses


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _unreadable_halt_marker(tmp_path, monkeypatch, attempts):
    """A same-handle entry at its staged stage whose `halted.json` no longer parses."""
    fx = replay.halted_yet_staged(tmp_path / "repo", monkeypatch, attempts=attempts)
    (replay._record_dir(fx.root, RUN) / "halted.json").write_text("{not json", encoding="utf-8")
    return fx


def _unreadable_hold(tmp_path, monkeypatch, attempts):
    """A same-handle entry whose `held.json` cannot be read, so the hold may be in force."""
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(root, monkeypatch, witness_kind="run_landed", attempts=attempts)
    held = replay._record_dir(root, RUN) / "held.json"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_text("{not json", encoding="utf-8")
    return fx


def _retirement_cases():
    return [
        ("halted_yet_staged", replay.halted_yet_staged, OWN_RUN_ENDED),
        ("witness_void", replay.witness_void, WITNESS_VOID),
        ("bounded_other", replay.bounded_other, NEVER_CLEARED),
    ]


@pytest.mark.parametrize("name,build,status", _retirement_cases(), ids=lambda v: v if isinstance(v, str) else "")
def test_an_unclearable_obstruction_retires_once_with_one_notice_and_no_fire(tmp_path, monkeypatch, name, build, status):
    fx = build(tmp_path / "repo", monkeypatch)
    result = replay.run_case(fx)
    assert result["retired"] == status
    assert not result["owed"]
    assert "recovery_wait" not in result["header"] and "recovery_launch_claim" not in result["header"]
    assert result["first_notices"] == 1 and result["notices"] == 1
    assert result["first_fires"] == 0 and result["later_fires"] == 0
    sent = result["notice"]
    assert sent["status"] == status and sent["run_id"] == RUN
    assert isinstance(sent["attempts"], int) and sent["attempts"] >= 0
    assert isinstance(sent["cause"], str) and sent["cause"]
    assert isinstance(sent["remedies"], list) and len(sent["remedies"]) == 1


def test_the_bounded_obstruction_reports_the_attempts_that_reached_the_cap(tmp_path, monkeypatch):
    result = replay.run_case(replay.bounded_other(tmp_path / "repo", monkeypatch))
    assert result["notice"]["attempts"] >= drain.PREDECESSOR_HOLD_CAP


def test_the_remedy_of_a_halted_marker_is_the_resume_and_otherwise_a_re_ask_of_the_sizing(tmp_path, monkeypatch):
    halted = replay.run_case(replay.halted_yet_staged(tmp_path / "a", monkeypatch))["notice"]["remedies"][0]
    assert halted.startswith(f"dispatch.resume_paused {RUN}")
    for name, build in (("b", replay.witness_void), ("c", replay.bounded_other)):
        remedy = replay.run_case(build(tmp_path / name, monkeypatch))["notice"]["remedies"][0]
        assert SIZING in remedy and "dispatch.resume_paused" not in remedy


def _keep_cases():
    return [
        ("live_own_run", replay.own_run_live),
        ("fire_indeterminate", replay.mark_fire_indeterminate),
        ("launch_receipt", replay.add_receipt),
    ]


@pytest.mark.parametrize("name,evidence", _keep_cases(), ids=lambda v: v if isinstance(v, str) else "")
def test_a_live_or_launch_evidenced_entry_is_never_retired_at_any_attempt_count(tmp_path, monkeypatch, name, evidence):
    fx = replay.halted_yet_staged(tmp_path / "repo", monkeypatch, attempts=SEEDED_ATTEMPTS)
    evidence(fx)
    result = replay.run_case(fx)
    assert result["retired"] is None
    assert result["owed"]
    assert result["notices"] == 0
    assert result["first_fires"] == 0 and result["later_fires"] == 0
    assert "recovery_retired" not in result["header"] and "recovery_wait" in result["header"]


@pytest.mark.parametrize("name,evidence", _keep_cases(), ids=lambda v: v if isinstance(v, str) else "")
def test_a_witness_void_entry_with_a_live_run_or_launch_evidence_is_kept(tmp_path, monkeypatch, name, evidence):
    fx = replay.witness_void(tmp_path / "repo", monkeypatch, attempts=SEEDED_ATTEMPTS)
    evidence(fx)
    result = replay.run_case(fx)
    assert result["retired"] is None and result["owed"] and result["notices"] == 0
    assert result["first_fires"] == 0 and result["later_fires"] == 0


def test_a_bounded_obstruction_below_the_cap_keeps_its_backoff(tmp_path, monkeypatch):
    fx = replay.bounded_other(tmp_path / "repo", monkeypatch, attempts=2)
    replay.drain_once(fx)
    header = replay.entry(fx)
    assert "recovery_retired" not in header
    assert header["recovery_wait"]["owner"] == replay.OTHER_RUN
    assert float(header["next_attempt_at"]) > fx.clock - 1.0
    assert header["fire_attempts"] == 3
    assert replay.owed(fx) and replay.retirement_notices(fx) == []
    assert fx.fire.calls == 0


def test_an_unreadable_halt_marker_is_no_first_pass_proof(tmp_path, monkeypatch):
    fx = _unreadable_halt_marker(tmp_path, monkeypatch, attempts=0)
    result = replay.run_case(fx)
    assert result["retired"] is None and result["owed"] and result["notices"] == 0
    assert result["first_fires"] == 0 and result["later_fires"] == 0


def test_an_unreadable_halt_marker_below_the_unreadable_cap_is_kept_and_at_it_retires(tmp_path, monkeypatch):
    below = _unreadable_halt_marker(tmp_path / "below", monkeypatch, attempts=replay.unreadable_cap() - 50)
    assert replay.run_case(below)["retired"] is None
    assert replay.owed(below)
    at_cap = _unreadable_halt_marker(tmp_path / "cap", monkeypatch, attempts=replay.unreadable_cap())
    result = replay.run_case(at_cap)
    assert result["retired"] == NEVER_CLEARED and not result["owed"]
    assert result["notices"] == 1 and result["later_fires"] == 0


def test_an_unreadable_hold_retires_only_at_its_own_cap(tmp_path, monkeypatch):
    assert replay.unreadable_cap() > drain.PREDECESSOR_HOLD_CAP
    past_hold_cap = _unreadable_hold(tmp_path / "past", monkeypatch, attempts=drain.PREDECESSOR_HOLD_CAP + 20)
    kept = replay.run_case(past_hold_cap)
    assert kept["retired"] is None and kept["owed"] and kept["notices"] == 0 and kept["later_fires"] == 0
    at_cap = _unreadable_hold(tmp_path / "cap", monkeypatch, attempts=replay.unreadable_cap())
    result = replay.run_case(at_cap)
    assert result["retired"] == NEVER_CLEARED and not result["owed"]
    assert result["notices"] == 1 and result["first_fires"] == 0 and result["later_fires"] == 0


def test_the_predecessor_capped_branch_keeps_an_entry_whose_own_run_is_staged_and_live(tmp_path, monkeypatch):
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(
        root, monkeypatch, witness_kind="run_landed", attempts=drain.PREDECESSOR_HOLD_CAP + 5, predecessor=PREDECESSOR,
    )
    replay.write_stage(root, RUN, "staged")
    replay.own_run_live(fx)
    result = replay.run_case(fx)
    assert result["retired"] is None
    assert "disposition" not in result["header"]
    assert result["owed"] and result["notices"] == 0
    assert [n for n in replay.notices(fx) if n.get("status") == drain.PREDECESSOR_NEVER_CLEARED] == []
    assert result["first_fires"] == 0 and result["later_fires"] == 0


def test_the_predecessor_capped_branch_still_retires_an_entry_with_no_live_own_run(tmp_path, monkeypatch):
    root = replay.make_root(tmp_path / "repo", monkeypatch)
    fx = replay.mint_entry(
        root, monkeypatch, witness_kind="run_landed", attempts=drain.PREDECESSOR_HOLD_CAP + 5, predecessor=PREDECESSOR,
    )
    from coordinator_core.ops.dispatch_emit import halted_run

    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: run_id == PREDECESSOR)
    result = replay.run_case(fx)
    assert result["header"]["disposition"] == drain.PREDECESSOR_NEVER_CLEARED
    assert not result["owed"] and result["later_fires"] == 0


@pytest.mark.parametrize("status", STATUSES)
def test_the_advisory_names_the_run_the_cause_and_the_remedy(tmp_path, status):
    root = str(tmp_path)
    remedy = f"dispatch.resume_paused {RUN} " + '{"run_id":"%s"}' % RUN
    cause = f"launch state: staged: {RUN}"
    assert drain._notify(root, {"spool_id": "a1b2c3d4e5f60718", "session_id": "sess-reader"}, {
        "status": status, "run_id": RUN, "attempts": 15, "cause": cause, "remedies": [remedy],
    })
    text = notice.advisory_text(root, "sess-reader")
    assert RUN in text and cause in text and remedy in text
    assert text.count(remedy) == 1


@pytest.mark.parametrize("name,build", [("halted", replay.halted_yet_staged), ("resumed", replay.witness_void)])
def test_paused_runs_lists_a_retired_run_with_its_marker_halted_or_resumed_and_no_ledger(tmp_path, monkeypatch, name, build):
    from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR, STATE_FILE

    fx = build(tmp_path / "repo", monkeypatch)
    result = replay.run_case(fx)
    assert result["retired"] in (OWN_RUN_ENDED, WITNESS_VOID)
    assert not (fx.root / STATE_DIR / STATE_FILE).exists()
    marker = replay._record_dir(fx.root, RUN) / "halted.json"
    assert ('"status": "%s"' % name) in marker.read_text(encoding="utf-8")
    rows = [row for row in halt_pauses.paused_runs(fx.root)["pauses"] if row["run_id"] == RUN]
    assert len(rows) == 1
    assert rows[0]["owner"] and rows[0]["cause"] and rows[0]["evidence"] and rows[0]["resume_command"]


def test_the_replay_prints_the_expected_line_for_every_case(tmp_path):
    from coordinator_core.benchmarks import fixture_settings_home

    with fixture_settings_home(tmp_path):
        assert replay.replay(tmp_path / "replay") == replay.expected_lines()
    assert len(record.list_pending(str(tmp_path / "replay" / "halted_yet_staged"))) == 0
