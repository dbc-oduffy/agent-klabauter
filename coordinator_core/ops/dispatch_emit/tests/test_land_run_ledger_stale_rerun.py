"""land_run._ledger_gate: a ledger refused only for stale tests reruns the scoped tests once and re-judges."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import land_deadline, land_run, ledger_stale_rerun
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON

RUN = "ask-20261203T000000-abc123"
REL = "state/sizings/2026-12-03-stale.yaml"
STALE = {"id": "R1", "reason": f"{STALE_TESTS_REASON}: newest write a.py edited 2026-12-03T00:00:00+00:00"}
OTHER = {"id": "R2", "reason": "met without evidence: name met_by or evidence"}
PASS = {"pass": True, "failures": [], "open": []}


@pytest.fixture
def run(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    ledger = rl.read_ledger(tmp_path, tmp_path / RECORD_DIR_ROOT / RUN)
    verdict = {"items": [{"id": i.id, "status": "met", "evidence": "verified"} for i in ledger.items]}
    return tmp_path, tmp_path / RECORD_DIR_ROOT / RUN, verdict


class Probe:
    """Scripted judge answers (first, then the re-judge) and a recorded rerun."""

    def __init__(self, monkeypatch, judged, rerun, warm=False):
        self.judge_calls, self.rerun_calls, self.deferred_calls, self.excepted = 0, [], [], 0
        answers = list(judged)

        def judge(*a, **k):
            self.judge_calls += 1
            return dict(answers.pop(0))

        def rerun_fn(root, run_dir, run_id, writes):
            self.rerun_calls.append((run_id, list(writes)))
            return rerun

        real = land_deadline.excepted

        def excepted():
            self.excepted += 1
            return real()

        monkeypatch.setattr(rl, "judge", judge)
        def deferred_fn(root, run_dir, run_id, writes):
            self.deferred_calls.append((run_id, list(writes)))
            return rerun

        monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", rerun_fn)
        monkeypatch.setattr(ledger_stale_rerun, "rerun_deferred", deferred_fn)
        monkeypatch.setattr(land_deadline, "excepted", excepted)
        monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: warm)


def _gate(run_):
    root, run_dir, verdict = run_
    return land_run._ledger_gate(root, run_dir, verdict, None, (), {}, None, {}, None, None)[0]


def _failing(stale_failures):
    return {"pass": False, "failures": list(stale_failures), "open": []}


def test_stale_green_rerun_lands_after_one_rejudge(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), PASS], {"green": True, "failing": [], "detail": "4 green"})
    assert _gate(run) is None
    assert probe.judge_calls == 2 and len(probe.rerun_calls) == 1 and probe.excepted >= 1
    assert probe.rerun_calls[0][0] == RUN


def test_stale_red_rerun_refuses_naming_failing_ids(run, monkeypatch) -> None:
    red = {"green": False, "failing": ["pkg/test_a.py::test_x"], "detail": "the rerun is not green"}
    probe = Probe(monkeypatch, [_failing([STALE])], red)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and "pkg/test_a.py::test_x" in out["error"], out
    assert STALE_TESTS_REASON in out["error"]
    assert probe.judge_calls == 1 and len(probe.rerun_calls) == 1


def test_mixed_failures_are_not_rerun(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE, OTHER])], {"green": True, "failing": [], "detail": ""})
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and "met without evidence" in out["error"]
    assert probe.rerun_calls == [] and probe.judge_calls == 1


def test_non_stale_failure_alone_is_not_rerun(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([OTHER])], {"green": True, "failing": [], "detail": ""})
    assert _gate(run)["refused"] == "ledger-unmet"
    assert probe.rerun_calls == []


def test_warm_path_reruns_through_the_deferred_child_and_lands(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), PASS], {"green": True, "failing": [], "detail": "4 green"}, warm=True)
    assert _gate(run) is None
    assert probe.judge_calls == 2 and len(probe.deferred_calls) == 1 and probe.rerun_calls == []
    assert probe.deferred_calls[0][0] == RUN


def test_warm_path_red_rerun_still_refuses(run, monkeypatch) -> None:
    red = {"green": False, "failing": ["pkg/test_a.py::test_x"], "detail": "the rerun is not green"}
    probe = Probe(monkeypatch, [_failing([STALE])], red, warm=True)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and "pkg/test_a.py::test_x" in out["error"]
    assert probe.judge_calls == 1 and probe.rerun_calls == []


def test_warm_path_rerun_still_running_answers_the_typed_pending_field(run, monkeypatch) -> None:
    pending = {"green": False, "failing": [], "detail": "running", "pending": True}
    probe = Probe(monkeypatch, [_failing([STALE])], pending, warm=True)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and STALE_TESTS_REASON in out["error"]
    assert "still running" in out["error"] and "dispatch.land_run" not in out["error"]
    field = out[ledger_stale_rerun.PENDING_REPLY_KEY]
    assert field["run_id"] == RUN and field["retry_after_s"] > 0 and isinstance(field["writes"], list)
    assert probe.judge_calls == 1


def test_a_red_or_cold_rerun_carries_no_pending_field(run, monkeypatch) -> None:
    red = {"green": False, "failing": ["pkg/test_a.py::test_x"], "detail": "the rerun is not green"}
    Probe(monkeypatch, [_failing([STALE])], red, warm=True)
    assert ledger_stale_rerun.PENDING_REPLY_KEY not in _gate(run)


def test_a_process_error_rerun_carries_stranded_green_and_a_red_one_does_not(run, monkeypatch) -> None:
    errored = {
        "green": False, "failing": [], "detail": "pytest process error", "process_error": True,
        "zero_run_cause": "pytest-process-error",
    }
    Probe(monkeypatch, [_failing([STALE])], errored)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet"
    assert out["stranded_green"]["run_id"] == RUN and out["stranded_green"]["cause"] == "pytest-process-error"
    assert isinstance(out["stranded_green"]["writes"], list)
    assert out["stranded_green"]["exit_code"] is None and out["stranded_green"]["failing"] == []
    detailed = {**errored, "exit_code": 4, "stderr_tail": "no module named zed", "failing": ["pytest"]}
    Probe(monkeypatch, [_failing([STALE])], detailed)
    out = _gate(run)
    assert "exit 4; stderr: no module named zed" in out["error"]
    assert out["stranded_green"]["exit_code"] == 4 and out["stranded_green"]["stderr_tail"] == "no module named zed"
    assert out["stranded_green"]["failing"] == ["pytest"]
    red = {"green": False, "failing": ["pkg/test_a.py::test_x"], "detail": "the rerun is not green"}
    Probe(monkeypatch, [_failing([STALE])], red)
    assert "stranded_green" not in _gate(run)


def test_a_still_stale_rejudge_does_not_rerun_twice(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), _failing([STALE])], {"green": True, "failing": [], "detail": ""})
    out = _gate(run)
    assert out["refused"] == "ledger-unmet"
    assert probe.judge_calls == 2 and len(probe.rerun_calls) == 1
