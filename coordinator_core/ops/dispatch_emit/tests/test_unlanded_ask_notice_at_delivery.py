"""Reconcile the queued notice with its own run immediately before each delivery."""
import json
import time
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import bridge, unreached
from coordinator_core.ask_spool import notice
from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, halt_split_tree, run_artifacts, unlanded_ask as ua
from coordinator_core.ops.workflow_fire import completion

RUN = "pipeline-research-20261225T072757-fe860c"
_WAKE = ua._wake


def _marker(rd, status="halted", cause="repo.tool-gate", stage="halted"):
    (rd / "halted.json").write_text(json.dumps({"status": status, "halted": cause}), encoding="utf-8")
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


@pytest.fixture
def queued(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    rd = ask_contract.record_dir(root, RUN)
    rd.mkdir(parents=True)
    _marker(rd)
    repo = ua._Repo(root)
    summary = repo.runs[RUN] = {"hk": "repo.tool-gate", "sz": None}
    monkeypatch.setattr(ua, "_submitter", lambda *_: "sub")
    ua._enqueue_notice(repo, "key", RUN, RUN, "no-sizing", "unlanded_ask_no_sizing", "submit again", summary)
    sent = []
    monkeypatch.setattr(unreached, "state", lambda *_: None)
    monkeypatch.setattr(ua, "_wake", lambda target, data: sent.append(target) or True)
    monkeypatch.setattr(notice, "append_halt_notice", lambda *_: sent.append("spool") or True)
    monkeypatch.setattr(halt_split_tree, "send_live_gem", lambda *_: sent.append("group") or True)
    return repo, rd, sent


@pytest.mark.parametrize("end", ["landed", "superseded", "closed", "cancelled", "complete"])
def test_a_settled_run_drops_every_leg(queued, end):
    repo, rd, sent = queued
    _marker(rd, status=end if end in ("landed", "superseded", "closed") else "halted",
            cause="cancelled" if end == "cancelled" else "repo.tool-gate",
            stage="complete" if end == "complete" else "halted")
    repo.notified["key"]["own"] = "owner"
    ua._notify(repo, time.time())
    assert not sent and not repo.notified


@pytest.mark.parametrize("case", ["tool-gate", "missing", "unreadable", "malformed", "unlinked-newer-run"])
def test_no_positive_end_evidence_still_reports_the_failure(queued, case):
    repo, rd, sent = queued
    if case == "missing":
        (rd / "halted.json").unlink()
    elif case == "unreadable":
        (rd / "halted.json").write_bytes(b"{")
    elif case == "malformed":
        _marker(rd, status=[])
    elif case == "unlinked-newer-run":
        other = rd.with_name(RUN.replace("072757", "080850"))
        other.mkdir()
        _marker(other, status="closed")
    ua._notify(repo, time.time())
    ua._notify(repo, time.time() + 1000)
    assert sent == ["spool", "sub"]


def test_closed_between_spool_and_wake(queued, monkeypatch):
    repo, rd, sent = queued

    def spool(*args):
        sent.append("spool")
        _marker(rd, status="closed")
        return True

    monkeypatch.setattr(notice, "append_halt_notice", spool)
    ua._notify(repo, time.time())
    assert sent == ["spool"] and not repo.notified


def test_completed_before_group_escalation(queued, monkeypatch):
    repo, rd, sent = queued

    def gone(*args):
        _marker(rd, stage="complete")
        return unreached.GONE

    monkeypatch.setattr(unreached, "state", gone)
    repo.notified["key"]["sub"] = -1.0
    ua._notify(repo, time.time())
    assert not sent and not repo.notified


def test_already_delivered_lines_have_no_new_disk_reads(queued, monkeypatch):
    repo, _, sent = queued
    ua._notify(repo, time.time())
    assert sent == ["spool", "sub"]
    monkeypatch.setattr(ua, "_recorded_stop", lambda *_: pytest.fail("read after delivery"))
    ua._notify(repo, time.time() + 60)
    assert sent == ["spool", "sub"]


@pytest.mark.parametrize("cause", ["superseded", "landed", "shipped"])
def test_a_settlement_announces_the_outcome_without_a_restart_call(queued, monkeypatch, cause):
    repo, rd, sent = queued
    _marker(rd, status="closed" if cause == "shipped" else cause)
    line = f"run {RUN} {cause}, no refire."
    ua._enqueue_notice(repo, "outcome", RUN, RUN, cause, "unlanded_ask_" + cause, line, repo.runs[RUN])
    assert repo.notified["outcome"]["call"] is None
    repo.notified["outcome"]["call"] = "re-submit the ask"  # A line queued by an earlier engine.
    monkeypatch.setattr(ua, "_wake", _WAKE)
    monkeypatch.setattr(completion, "recipient_ended", lambda *_: False)
    monkeypatch.setattr(unreached, "record", lambda *_: None)
    monkeypatch.setattr(bridge, "make_message", lambda sender, target, text: text)
    monkeypatch.setattr(bridge, "route", lambda msg: sent.append(msg) or SimpleNamespace(status="queued"))
    ua._notify(repo, time.time())
    ua._notify(repo, time.time() + 1000)
    assert sent == ["spool", line]


_CLOSE_CAUSES = ["landed-not-closed", ua.LANDED_ROWS_UNCLEAR_CAUSE, auto_resume_gate.LANDED_CAUSE]


def _open_result(repo, rd, cause, proof):
    if proof in ("complete", "landed-stage"):
        _marker(rd, stage="complete" if proof == "complete" else "landed")
    else:
        outcome = repo.root / run_artifacts.outcome_rel(RUN)
        outcome.parent.mkdir(parents=True)
        outcome.write_text(json.dumps({"state": proof, "run_id": RUN}), encoding="utf-8")
        assert run_artifacts.read_tracked_outcome(repo.root, RUN)["state"] == proof
    ua._enqueue_notice(repo, "close", RUN, RUN, cause, "unlanded_ask_" + cause.replace("-", "_"),
                       f"run {RUN} landed at HEAD. Check the open rows and close the run.", repo.runs[RUN])
    # Older engines also added restart advice to closure requests.
    entry = repo.notified["close"]
    entry["call"] = "re-submit the ask"
    if cause == auto_resume_gate.LANDED_CAUSE:
        entry["line"] = f"run {RUN} landed. Instead: resume it yourself, or close it."


@pytest.mark.parametrize("cause", _CLOSE_CAUSES)
@pytest.mark.parametrize("proof", ["landed", "shipped", "complete", "landed-stage"])
def test_delivery_preserves_the_open_halt_but_never_advises_restarting(queued, monkeypatch, cause, proof):
    repo, rd, sent = queued
    _open_result(repo, rd, cause, proof)
    monkeypatch.setattr(ua, "_wake", _WAKE)
    monkeypatch.setattr(completion, "recipient_ended", lambda *_: False)
    monkeypatch.setattr(unreached, "record", lambda *_: None)
    monkeypatch.setattr(bridge, "make_message", lambda sender, target, text: text)
    monkeypatch.setattr(bridge, "route", lambda msg: sent.append(msg) or SimpleNamespace(status="queued"))
    monkeypatch.setattr(notice, "append_halt_notice", lambda *args: sent.append(args[-1]) or True)
    ua._notify(repo, time.time())
    assert "key" not in repo.notified
    assert len(sent) == 2
    for line in sent:
        assert RUN in line and "close" in line
        assert "resume" not in line.lower() and "re-submit" not in line.lower()
    monkeypatch.setattr(ua, "_session_live", lambda *_: True)
    monkeypatch.setattr(notice, "halt_notice_unread", lambda *_: False)
    ua._rearm(repo, repo.notified["close"], time.time() + 1000)
    assert "Resume:" not in repo.notified["close"]["line"]
    _marker(rd, status="closed")
    ua._notify(repo, time.time() + 1001)
    assert len(sent) == 2 and not repo.notified


@pytest.mark.parametrize("cause", _CLOSE_CAUSES)
@pytest.mark.parametrize("status", ["closed", "superseded", "landed", "retracted", "cancelled"])
def test_marker_closes_even_a_notice_about_landed_work(queued, cause, status):
    repo, rd, sent = queued
    _open_result(repo, rd, cause, "landed")
    if status == "retracted":
        (rd / "halted.json").write_text(json.dumps({"status": "halted", "retracted_at": time.time()}))
    elif status == "cancelled":
        _marker(rd, cause="cancelled")
    else:
        _marker(rd, status=status)
    ua._notify(repo, time.time())
    assert not sent and not repo.notified
