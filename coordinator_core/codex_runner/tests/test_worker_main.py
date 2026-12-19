"""codex_runner.__main__ worker: request in, result out, roster record bracketed around codex."""
from __future__ import annotations

import json

import pytest

from coordinator_core.codex_runner import __main__ as worker
from coordinator_core.codex_runner import roster
from coordinator_core.codex_runner.contract import STATUS_OK, RunRequest, RunResult
from pathlib import Path


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    d = tmp_path / "codex-runs" / "review-abc"
    d.mkdir(parents=True)
    return d


def _write_request(d, **kw) -> None:
    req = {"mode": "review", "repo_root": str(d.parent), "artifact": "a.md", **kw}
    (d / "request.json").write_text(json.dumps(req), encoding="utf-8")


def test_success_writes_result_and_brackets_roster(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_request(run_dir, parent_session_id="sess-1")
    seen = {}

    def fake_run(req, d, on_spawn) -> RunResult:
        on_spawn(4242)
        seen["during"] = (roster.roster_dir() / "4242.json").is_file()
        return RunResult(run_id=d.name, status=STATUS_OK, verdict="Ready", codex_pid=4242)

    monkeypatch.setattr(worker, "_mode_run", lambda mode: fake_run)
    assert worker.main([str(run_dir)]) == 0

    assert seen["during"] is True
    assert not (roster.roster_dir() / "4242.json").exists()
    out = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert out["status"] == STATUS_OK and out["run_id"] == "review-abc" and out["codex_pid"] == 4242
    assert not list(run_dir.glob("*.tmp"))


def test_record_carries_request_fields(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_request(run_dir, parent_session_id="sess-1")
    captured = {}
    monkeypatch.setattr(roster, "write_record", lambda *a: captured.setdefault("args", a))
    monkeypatch.setattr(roster, "remove_record", lambda pid: None)

    def fake_run(req, d, on_spawn) -> RunResult:
        on_spawn(7)
        return RunResult(run_id=d.name, status=STATUS_OK)

    monkeypatch.setattr(worker, "_mode_run", lambda mode: fake_run)
    worker.run_worker(run_dir)
    assert captured["args"] == (7, "review-abc", "review", str(run_dir.parent), "sess-1")


def test_mode_dispatch_by_request(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    (run_dir / "request.json").write_text(
        json.dumps({"mode": "execute", "repo_root": str(run_dir.parent), "plan": "p.md", "chunk": "C1"}),
        encoding="utf-8",
    )
    modes = []

    def pick(mode):
        modes.append(mode)
        return lambda req, d, on_spawn: RunResult(run_id=d.name, status=STATUS_OK)

    monkeypatch.setattr(worker, "_mode_run", pick)
    worker.run_worker(run_dir)
    assert modes == ["execute"]


def test_mode_run_resolves_each_mode_to_its_function() -> None:
    from coordinator_core.codex_runner import agy, execute, grok, review

    assert worker._mode_run("review") is review.run
    assert worker._mode_run("execute") is execute.run
    assert worker._mode_run("agy-review") is agy.review_run
    assert worker._mode_run("grok-review") is grok.review_run


def test_agy_review_roster_record_carries_mode(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_request(run_dir, mode="agy-review", parent_session_id="sess-1")
    captured = {}
    monkeypatch.setattr(roster, "write_record", lambda *a: captured.setdefault("args", a))
    monkeypatch.setattr(roster, "remove_record", lambda pid: None)

    def fake_run(req, d, on_spawn) -> RunResult:
        on_spawn(8)
        return RunResult(run_id=d.name, status=STATUS_OK)

    monkeypatch.setattr(worker, "_mode_run", lambda mode: fake_run)
    worker.run_worker(run_dir)
    assert captured["args"][2] == "agy-review"


def test_raising_run_leaves_failed_result_and_removes_record(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_request(run_dir)

    def boom(req, d, on_spawn):
        on_spawn(99)
        raise RuntimeError("codex exploded")

    monkeypatch.setattr(worker, "_mode_run", lambda mode: boom)
    worker.run_worker(run_dir)

    out = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert out["status"] == "failed" and "codex exploded" in out["error"] and out["codex_pid"] == 99
    assert not (roster.roster_dir() / "99.json").exists()


def test_missing_request_leaves_failed_result(run_dir) -> None:
    worker.run_worker(run_dir)
    out = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert out["status"] == "failed"


def test_main_usage_error() -> None:
    assert worker.main([]) == 2


def test_request_roundtrip_matches_contract() -> None:
    req = RunRequest(mode="review", repo_root="/r", artifact="a")
    assert RunRequest.from_dict(req.to_dict()) == req


SID = "3b0e7c2a-6f1d-4a57-9c1e-0d4b7a9e5f21"


def _named(run_dir, **kw) -> Path:
    repo = run_dir.parent.parent / "repo"
    repo.mkdir(exist_ok=True)
    req = {"mode": "named-review", "repo_root": str(repo), "agent_type": "coordinator:code-reviewer",
           "provider": "codex", "model": "m", "brief": "b", "parent_session_id": SID, **kw}
    (run_dir / "request.json").write_text(json.dumps(req), encoding="utf-8")
    return repo


def _share(repo: Path) -> Path:
    return repo / ".coordinator-local" / "subagent-share" / SID


def _stub(monkeypatch, result: RunResult) -> None:
    monkeypatch.setattr(worker, "_mode_run", lambda mode: lambda req, d, on_spawn: result)


def test_a_finished_named_review_leaves_a_receipt_before_the_result(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _named(run_dir)
    _stub(monkeypatch, RunResult(run_id="r", status=STATUS_OK, verdict="Ready", findings=[{"severity": "minor"}]))
    seen = {}
    real_write = worker._write_result
    monkeypatch.setattr(
        worker, "_write_result",
        lambda d, r: (seen.setdefault("receipts", list(_share(repo).glob("*.md"))), real_write(d, r)),
    )
    worker.run_worker(run_dir)
    assert len(seen["receipts"]) == 1
    text = seen["receipts"][0].read_text(encoding="utf-8")
    assert "review_receipt:" in text and "review_completion:" in text and "Verdict: Ready" in text
    assert json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"] == STATUS_OK


@pytest.mark.parametrize(
    "result",
    [
        RunResult(run_id="r", status="failed", verdict="FAILED", error="x"),
        RunResult(run_id="r", status=STATUS_OK, verdict=None),
        RunResult(run_id="r", status="limit_exhausted", verdict="Ready"),
    ],
)
def test_a_named_review_that_did_not_finish_with_a_verdict_leaves_no_receipt(run_dir, monkeypatch, result) -> None:
    repo = _named(run_dir)
    _stub(monkeypatch, result)
    worker.run_worker(run_dir)
    assert not _share(repo).exists()


def test_a_named_review_with_no_parent_session_leaves_no_receipt(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _named(run_dir, parent_session_id=None)
    _stub(monkeypatch, RunResult(run_id="r", status=STATUS_OK, verdict="Ready"))
    worker.run_worker(run_dir)
    assert not (repo / ".coordinator-local").exists()


def test_a_named_review_by_an_unproven_reviewer_type_leaves_no_receipt(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _named(run_dir, agent_type="coordinator:executor")
    _stub(monkeypatch, RunResult(run_id="r", status=STATUS_OK, verdict="Ready"))
    worker.run_worker(run_dir)
    assert not (repo / ".coordinator-local").exists()


def test_review_mode_leaves_no_receipt_even_with_a_parent_and_a_verdict(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_request(run_dir, parent_session_id=SID)
    _stub(monkeypatch, RunResult(run_id="r", status=STATUS_OK, verdict="Ready"))
    worker.run_worker(run_dir)
    assert not (run_dir.parent / ".coordinator-local").exists()


def test_an_attestation_failure_never_changes_the_runs_result(run_dir, monkeypatch: pytest.MonkeyPatch) -> None:
    _named(run_dir)
    _stub(monkeypatch, RunResult(run_id="r", status=STATUS_OK, verdict="Ready"))
    from coordinator_core.subagent_sandbox import dispatch_attestation

    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(dispatch_attestation, "attest_dispatch", boom)
    result = worker.run_worker(run_dir)
    assert result.status == STATUS_OK and result.verdict == "Ready"
    assert json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["status"] == STATUS_OK
