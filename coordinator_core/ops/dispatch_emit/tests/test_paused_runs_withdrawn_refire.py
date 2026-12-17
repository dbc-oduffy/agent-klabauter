"""A queued refire the drain withdrew is reported as withdrawn, with its recorded reason, not as a silent queued retry."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR, STATE_FILE

STEM = "state/sizings/2026-12-11-orphan.yaml"
RUN = "warp-2026-12-11-orphan-20261211T000000-aaaaaa"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / STEM).parent.mkdir(parents=True)
    (tmp_path / STEM).write_text("schema: sizing-object\n", encoding="utf-8")
    halted_run.write_halt_marker(record_dir(tmp_path, RUN), halted="criterion_not_met", sizing_rel=STEM, run_base_sha="a" * 40)
    return tmp_path


def _ledger(repo: Path, *, queued_ago: float) -> None:
    state = {
        "notified": {"k": {"run": RUN, "cause": "refired"}},
        "sizings": {STEM: {"published": [RUN], "last_refire_at": time.time() - queued_ago, "attempts": 1}},
    }
    path = repo / STATE_DIR / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _withdrawn(repo: Path) -> None:
    payload = json.dumps({"tool_input": {"args": {"resume_run_id": RUN, "sizing": STEM}}}).encode()
    spool_id, _ = spool.spool_ask(
        str(repo), payload, session_id="s", reason="unlanded-ask:x",
        header_extra={"recovery_event": {"delivery_id": "d"}, "last_error": "nothing-executable"},
    )
    assert spool.withdraw(str(repo), spool_id, "predecessor never cleared: " + RUN, by="em")["withdrawn"]


def test_a_withdrawn_refire_is_listed_with_its_terminal_reason_before_the_deadline(repo: Path) -> None:
    _ledger(repo, queued_ago=300)
    _withdrawn(repo)
    (row,) = [r for r in halt_pauses.paused_runs(repo)["pauses"] if r["run_id"] == RUN]
    assert row["cause"].startswith("refire-withdrawn:")
    assert "predecessor never cleared" in row["cause"] and "nothing-executable" in row["cause"]
    assert "failed-refire" not in row["cause"]


def test_a_live_replacement_entry_hides_the_withdrawal(repo: Path) -> None:
    _ledger(repo, queued_ago=300)
    _withdrawn(repo)
    spool.spool_ask(
        str(repo), json.dumps({"tool_input": {"args": {"resume_run_id": RUN, "sizing": STEM}}}).encode(),
        session_id="s", reason="unlanded-ask:x", header_extra={"recovery_event": {"delivery_id": "d2"}},
    )
    assert RUN not in {r["run_id"] for r in halt_pauses.paused_runs(repo)["pauses"]}


def test_the_notice_states_the_withdrawal_not_a_queued_retry(repo: Path) -> None:
    _ledger(repo, queued_ago=unlanded_ask.SUCCESSOR_DEADLINE_S + 60)
    _withdrawn(repo)
    ledger = unlanded_ask._Repo(repo)
    now = time.time()
    unlanded_ask._report_silent_refire(ledger, STEM, RUN, ledger.sizings[STEM], {}, now)
    (entry,) = ledger.notified.values() if len(ledger.notified) == 1 else [
        e for e in ledger.notified.values() if e["cause"] == unlanded_ask.WITHDRAWN_REFIRE_CAUSE
    ]
    assert entry["cause"] == unlanded_ask.WITHDRAWN_REFIRE_CAUSE
    assert "nothing-executable" in entry["line"] and "no successor fire id exists" not in entry["line"]
    assert not [e for e in ledger.notified.values() if e["cause"] == unlanded_ask.SILENT_REFIRE_CAUSE]


def test_a_withdrawal_queued_days_ago_sends_no_notice_and_stays_listed(repo: Path) -> None:
    """2026-12-17: 173 withdrawals of 8 to 11 December reached the Group EM one by one."""
    _ledger(repo, queued_ago=unlanded_ask.WITHDRAWN_NOTICE_MAX_AGE_S + 60)
    _withdrawn(repo)
    ledger = unlanded_ask._Repo(repo)
    before = dict(ledger.notified)
    unlanded_ask._report_silent_refire(ledger, STEM, RUN, ledger.sizings[STEM], {}, time.time())
    assert ledger.notified == before
    assert RUN in {r["run_id"] for r in halt_pauses.paused_runs(repo)["pauses"]}


def test_a_sent_withdrawal_notice_is_never_repeated(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    _ledger(repo, queued_ago=300)
    ledger = unlanded_ask._Repo(repo)
    ledger.notified["w"] = {"run": RUN, "cause": unlanded_ask.WITHDRAWN_REFIRE_CAUSE}
    monkeypatch.setattr(unlanded_ask, "_due", lambda entry, at: entry.get("cause") == unlanded_ask.WITHDRAWN_REFIRE_CAUSE)
    monkeypatch.setattr(unlanded_ask, "_last_reminder_check", lambda entry: pytest.fail("a withdrawal notice came due again"))
    unlanded_ask._remind(ledger, repo, now, {}, [])


def _minted_recovery(repo: Path, **extra) -> None:
    spool.spool_ask(
        str(repo), json.dumps({"tool_input": {"args": {"resume_run_id": RUN, "sizing": STEM}}}).encode(),
        session_id="s", reason="unlanded-ask:x",
        header_extra={"recovery_event": {"delivery_id": "d3"}, "run_id": "ask-child", "minted_at": time.time(), **extra},
    )


def test_a_retry_the_engine_retired_before_launch_is_listed_as_ended(repo: Path) -> None:
    _ledger(repo, queued_ago=300)
    _minted_recovery(repo, recovery_retired="superseded")
    (row,) = [r for r in halt_pauses.paused_runs(repo)["pauses"] if r["run_id"] == RUN]
    assert "ended before it started (superseded)" in row["cause"] and "ask-child" in row["cause"]


@pytest.mark.parametrize("extra", [{}, {"recovery_retired": "superseded", "fired": "f1"}])
def test_a_live_or_started_retry_is_not_reported_as_ended(repo: Path, extra: dict) -> None:
    _ledger(repo, queued_ago=300)
    _minted_recovery(repo, **extra)
    assert halt_pauses.withdrawn_refire(repo, RUN, time.time() - 300) is None
