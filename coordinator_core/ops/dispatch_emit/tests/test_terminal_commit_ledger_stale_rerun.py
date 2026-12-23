"""terminal_commit_ledger._ledger_gate: a ledger refused only for stale tests reruns the scoped tests once and re-judges."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import land_run, ledger_stale_rerun, terminal_commit_ledger
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON

RUN = "ask-20261203T000000-abc123"
REL = "state/sizings/2026-12-03-stale.yaml"
STALE = {"id": "R1", "reason": f"{STALE_TESTS_REASON}: newest write a.py edited 2026-12-03T00:00:00+00:00"}
OTHER = {"id": "R2", "reason": "met without evidence: name met_by or evidence"}
PASS = {"pass": True, "failures": [], "open": []}
GREEN = {"green": True, "failing": [], "detail": "4 green"}


@pytest.fixture
def run(tmp_path: Path) -> tuple:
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

    def __init__(self, monkeypatch, judged, rerun, warm=False) -> None:
        self.judge_calls, self.rerun_calls, self.deferred_calls = 0, [], []
        answers = list(judged)

        def judge(*a, **k) -> dict:
            self.judge_calls += 1
            return dict(answers.pop(0))

        def rerun_fn(root, run_dir, run_id, writes) -> dict:
            self.rerun_calls.append((run_id, list(writes)))
            return rerun

        def deferred_fn(root, run_dir, run_id, writes) -> dict:
            self.deferred_calls.append((run_id, list(writes)))
            return rerun

        monkeypatch.setattr(rl, "judge", judge)
        monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", rerun_fn)
        monkeypatch.setattr(ledger_stale_rerun, "rerun_deferred", deferred_fn)
        monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: warm)
        monkeypatch.setattr(terminal_commit_ledger, "_pre_existing_dirt_refusal", lambda *a, **k: None)
        monkeypatch.setattr(terminal_commit_ledger, "_measured_rev_drift_refusal", lambda *a, **k: None)


def _gate(run_) -> dict | None:
    root, run_dir, verdict = run_
    return terminal_commit_ledger._ledger_gate(root, run_dir, verdict, None, operator={})[0]


def _failing(stale_failures) -> dict:
    return {"pass": False, "failures": list(stale_failures), "open": []}


def test_stale_green_rerun_commits_after_one_rejudge(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), PASS], GREEN)
    assert _gate(run) is None
    assert probe.judge_calls == 2 and len(probe.rerun_calls) == 1
    assert probe.rerun_calls[0][0] == RUN


@pytest.mark.parametrize("text, writes", [
    ('{"rows": [{"register_rows": ["R1"], "writes": ["a.py"]}, {"register_rows": ["R2"], "writes": ["b.py"]}]}', ["a.py"]),
    ("not json", []),
])
def test_rerun_scope_comes_from_the_manifest_rows_claiming_the_item(run, monkeypatch, text, writes) -> None:
    root, run_dir, verdict = run
    manifest = root / "manifest.json"
    manifest.write_text(text, encoding="utf-8")
    probe = Probe(monkeypatch, [_failing([STALE]), PASS], GREEN)
    monkeypatch.setattr(terminal_commit_ledger, "_routed_from_manifest", lambda *a, **k: {})
    assert terminal_commit_ledger._ledger_gate(root, run_dir, verdict, manifest, operator={})[0] is None
    assert probe.rerun_calls == [(RUN, writes)]


def test_stale_red_rerun_refuses_naming_failing_ids(run, monkeypatch) -> None:
    red = {"green": False, "failing": ["pkg/test_a.py::test_x"], "detail": "the rerun is not green"}
    probe = Probe(monkeypatch, [_failing([STALE])], red)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and "pkg/test_a.py::test_x" in out["error"], out
    assert STALE_TESTS_REASON in out["error"]
    assert probe.judge_calls == 1 and len(probe.rerun_calls) == 1


def test_mixed_failures_are_not_rerun(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE, OTHER])], GREEN)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet" and "met without evidence" in out["error"]
    assert probe.rerun_calls == [] and probe.judge_calls == 1


def test_non_stale_failure_alone_is_not_rerun(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([OTHER])], GREEN)
    assert _gate(run)["refused"] == "ledger-unmet"
    assert probe.rerun_calls == []


def test_warm_path_reruns_through_the_deferred_child_and_commits(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), PASS], GREEN, warm=True)
    assert _gate(run) is None
    assert probe.judge_calls == 2 and len(probe.deferred_calls) == 1 and probe.rerun_calls == []


def test_warm_path_rerun_still_running_refuses_pending_naming_the_resend(run, monkeypatch) -> None:
    pending = {"green": False, "failing": [], "detail": "running", "pending": True}
    probe = Probe(monkeypatch, [_failing([STALE])], pending, warm=True)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet"
    assert set(out["stale_rerun_pending"]) == {"run_id", "writes", "retry_after_s"}
    assert out["stale_rerun_pending"]["run_id"] == RUN
    assert "still running" in out["error"]
    assert probe.judge_calls == 1


def test_a_red_rerun_is_not_marked_pending(run, monkeypatch) -> None:
    Probe(monkeypatch, [_failing([STALE])], {"green": False, "failing": [], "detail": "red"})
    assert "stale_rerun_pending" not in _gate(run)


def test_a_still_stale_rejudge_does_not_rerun_twice(run, monkeypatch) -> None:
    probe = Probe(monkeypatch, [_failing([STALE]), _failing([STALE])], GREEN)
    out = _gate(run)
    assert out["refused"] == "ledger-unmet"
    assert probe.judge_calls == 2 and len(probe.rerun_calls) == 1
