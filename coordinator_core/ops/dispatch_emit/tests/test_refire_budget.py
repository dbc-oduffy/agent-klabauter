"""refire_budget: one count per sizing, shared by every `spool_refire` caller."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record as spool
from coordinator_core.ops.dispatch_emit import pending_oracle, refire_budget

pytestmark = pytest.mark.complete

SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
CAP = pending_oracle.MAX_AUTO_REFIRES


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def test_charge_draws_to_the_cap_then_refuses(repo) -> None:
    assert [refire_budget.charge(repo, SIZING) for _ in range(CAP + 1)] == [True] * CAP + [False]
    assert refire_budget.spent(repo, SIZING) is True


def test_spent_is_false_before_the_cap_and_charges_nothing(repo) -> None:
    assert refire_budget.spent(repo, SIZING) is False
    refire_budget.charge(repo, SIZING)
    assert refire_budget.spent(repo, SIZING) is False
    stored = json.loads((repo / refire_budget.BUDGET_DIR / "2026-11-30-thing-aaaaaa.json").read_text())
    assert stored == {"count": 1}


def test_budget_is_keyed_on_the_sizing_stem(repo) -> None:
    for _ in range(CAP):
        refire_budget.charge(repo, SIZING)
    assert refire_budget.spent(repo, "elsewhere/2026-11-30-thing-aaaaaa.yaml") is True
    assert refire_budget.spent(repo, "state/sizings/other.yaml") is False


def test_prior_seeds_once_on_first_use(repo) -> None:
    assert refire_budget.charge(repo, SIZING, prior=CAP - 1) is True
    assert refire_budget.charge(repo, SIZING, prior=0) is False
    assert refire_budget.spent(repo, "state/sizings/halted-twice.yaml", prior=CAP) is True
    assert refire_budget.charge(repo, "state/sizings/halted-twice.yaml", prior=CAP) is False


def test_a_stale_lock_is_broken(repo) -> None:
    lock = repo / refire_budget.BUDGET_DIR / "2026-11-30-thing-aaaaaa.json.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    import os

    os.utime(lock, (1, 1))
    assert refire_budget.charge(repo, SIZING) is True
    assert not lock.exists()


def test_a_held_lock_never_blocks_a_refire_and_the_cap_still_refuses(repo, monkeypatch) -> None:
    monkeypatch.setattr(refire_budget, "_LOCK_WAIT_S", 0.02)
    lock = repo / refire_budget.BUDGET_DIR / "2026-11-30-thing-aaaaaa.json.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("")
    assert [refire_budget.charge(repo, SIZING) for _ in range(CAP + 1)] == [True] * CAP + [False]
    assert lock.exists()


def _spooled(repo: Path) -> list:
    return spool.list_pending(str(repo))


def test_spool_refire_charges_per_new_entry_across_callers(repo) -> None:
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is True
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is False
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1, source="stranded-wait") is True
    assert pending_oracle.spool_refire(repo, "ask-2", SIZING, 1, source="unlanded-ask") is True
    assert refire_budget.spent(repo, SIZING) is True
    assert pending_oracle.spool_refire(repo, "ask-3", SIZING, 1) is False
    assert len(_spooled(repo)) == CAP


def test_charge_false_spools_past_a_spent_budget_and_spends_nothing(repo) -> None:
    for _ in range(CAP):
        refire_budget.charge(repo, SIZING)
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, CAP + 1, charge=False) is True
    assert json.loads((repo / refire_budget.BUDGET_DIR / "2026-11-30-thing-aaaaaa.json").read_text()) == {"count": CAP}


def test_queued_refire_is_a_held_entry_the_idle_tick_kicks(repo) -> None:
    sizing_file = repo / SIZING
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1, source="unlanded-ask", queued=True) is True
    (sid,) = _spooled(repo)
    header, body = spool.read_entry(spool.entry_path(str(repo), sid))
    assert header["session_id"] == "pending-oracle"
    assert header["queued"] is True
    assert header["typed_blockers"] == [{"kind": "file_state", "ref": SIZING, "expect": "exists"}]
    assert json.loads(body)["tool_input"]["args"]["sizing"] == SIZING
    assert sid == spool.spool_id_for("pending-oracle", "unlanded-ask-ask-1-1", body)

    kicked: list = []
    assert drain.held_tick([repo], kicked.append) is True
    assert kicked == []
    sizing_file.parent.mkdir(parents=True)
    sizing_file.write_text("x", encoding="utf-8")
    drain.held_tick([repo], kicked.append)
    assert kicked == [repo]


def test_a_plain_refire_is_not_held(repo) -> None:
    pending_oracle.spool_refire(repo, "ask-1", SIZING, 1)
    (sid,) = _spooled(repo)
    header, _ = spool.read_entry(spool.entry_path(str(repo), sid))
    assert not header.get("queued")
    kicked: list = []
    drain.held_tick([repo], kicked.append)
    assert kicked == []


def _count(repo: Path) -> int:
    return json.loads((repo / refire_budget.BUDGET_DIR / "2026-11-30-thing-aaaaaa.json").read_text())["count"]


def test_a_repeat_call_for_one_attempt_leaves_the_count_at_one(repo) -> None:
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is True
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is False
    assert _count(repo) == 1


def test_a_spool_failure_refunds_the_draw(repo, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "spool_ask", boom)
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is False
    assert _count(repo) == 0
    assert refire_budget.spent(repo, SIZING) is False


def test_the_budget_is_drawn_before_the_entry_is_written(repo, monkeypatch) -> None:
    seen: list = []
    real = spool.spool_ask

    def probe(*args, **kwargs):
        seen.append(_count(repo))
        return real(*args, **kwargs)

    monkeypatch.setattr(spool, "spool_ask", probe)
    assert pending_oracle.spool_refire(repo, "ask-1", SIZING, 1) is True
    assert seen == [1]
