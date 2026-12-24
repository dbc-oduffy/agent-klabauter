"""An engine self-resume of a stage waiter sends one message to the waiter's owner and stamps `em_notice`; a PM-resolved resume sends none."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_split_tree, run_token, stage_wait, unlanded_ask

RUN = "ask-20261205T010000-abcdef"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda *_a, **_k: False)
    monkeypatch.setattr(run_token, "_refire_stage_waiter", lambda *_a, **_k: run_token.REFIRE_SPOOLED)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    return repo


def _park(root: Path, **extra: object) -> dict:
    stage_wait.park(root, RUN, ["b1"], [], session_id="sess-owner", now=100.0)
    waiter = stage_wait.read(root, RUN)
    waiter.update(extra)
    return waiter


def test_an_engine_refire_wakes_the_waiter_session_once_and_stamps_em_notice(root, monkeypatch) -> None:
    sent: list = []
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: sent.append((target, entry)) or True)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda _r: ["sess-em"])
    assert run_token._resume_stage_waiter(root, _park(root)) is True
    assert [t for t, _ in sent] == ["sess-owner"]
    line = sent[0][1]["line"]
    assert line.startswith(f"run {RUN} woken by the engine after ")
    assert "not started" in line and "resumed" not in line
    record = stage_wait.read(root, RUN)
    assert "resumed_by" not in record and "resumed_at" not in record and record["woken_at"]
    assert record["em_notice"]["target"] == "sess-owner" and record["em_notice"]["sent_at"] is not None


def test_an_ended_waiter_session_falls_back_to_the_live_repo_em(root, monkeypatch) -> None:
    sent: list = []

    def wake(target, entry):
        sent.append(target)
        return target != "sess-owner"

    monkeypatch.setattr(unlanded_ask, "_wake", wake)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda _r: ["sess-em"])
    run_token._resume_stage_waiter(root, _park(root))
    assert sent == ["sess-owner", "sess-em"]
    assert stage_wait.read(root, RUN)["em_notice"]["target"] == "sess-em"


def test_nobody_reachable_records_an_empty_notice(root, monkeypatch) -> None:
    monkeypatch.setattr(unlanded_ask, "_wake", lambda *_a: False)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda _r: [])
    run_token._resume_stage_waiter(root, _park(root))
    assert stage_wait.read(root, RUN)["em_notice"] == {"target": None, "sent_at": None}


def test_a_pm_resolved_resume_sends_no_notice(root, monkeypatch) -> None:
    sent: list = []
    monkeypatch.setattr(unlanded_ask, "_wake", lambda target, entry: sent.append(target) or True)
    monkeypatch.setattr(unlanded_ask, "_live_repo_ems", lambda _r: ["sess-em"])
    run_token._resume_stage_waiter(root, _park(root, pm_resolved=True))
    assert sent == []
    record = stage_wait.read(root, RUN)
    assert "resumed_by" not in record and "em_notice" not in record and record["woken_at"]
