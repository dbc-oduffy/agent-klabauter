"""dispatch.land_run: a met item with no tests_ran_at lands when a green halt/review re-verify record is newer
than the last edit of its rows' writes, and is refused as stale when the writes were edited after it."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.ops.dispatch_emit import land_run, ledger_stale_rerun
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ledger_test_freshness import STALE_TESTS_REASON
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_commits_delivered_rows import (  # noqa: F401
    PLAN,
    RUN,
    _SID,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

EDIT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
RAN = EDIT + timedelta(minutes=10)
GREEN = {"status_after": "pass", "tests_run": 3, "failing": []}


@pytest.fixture
def stale_probe(monkeypatch):
    """The closing-leg rerun is stubbed red and counted, so no test process runs."""
    calls: list = []

    def rerun(root, run_dir, run_id, writes):
        calls.append(run_id)
        return {"green": False, "failing": [], "detail": "the rerun is not green"}

    monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", rerun)
    monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: False)
    return calls


def _edit(repo, when: datetime, text: str = "a\n") -> None:
    _write(repo, "a.py", text)
    os.utime(repo / "a.py", (when.timestamp(), when.timestamp()))


def _claim_a_py(repo) -> None:
    plan = (repo / PLAN).read_text(encoding="utf-8")
    plan = plan.replace(
        "- id: C1\n  title: t\n",
        '- id: C1\n  title: t\n  writes:\n    - a.py\n  register_rows: ["R1", "R2", "R3"]\n',
    )
    _write(repo, PLAN, plan)


def _record(repo, name: str, body: dict, mtime: datetime | None = None) -> None:
    path = record_dir(repo, RUN) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))


def _land(repo, review: dict | None = None) -> dict:
    verdict = {"items": [{"id": i, "status": "met", "evidence": "verified"} for i in ("R1", "R2", "R3")]}
    params = {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": review or reviewed(),
        "session_id": _SID, "ledger_verdict": verdict,
    }
    return land_run._handler(params, repo_root=repo / ".git")


def test_a_green_halt_reverify_recorded_after_the_last_edit_lands(repo, stale_probe):  # noqa: F811
    _claim_a_py(repo)
    _edit(repo, EDIT)
    _record(repo, "halt-reverify-tests.json", {**GREEN, "tests_ran_at": RAN.isoformat()})
    out = _land(repo)
    assert out["committed"] is True, out
    assert stale_probe == []


def test_an_edit_after_the_recorded_run_halts_with_the_stale_reason(repo, stale_probe):  # noqa: F811
    _claim_a_py(repo)
    _edit(repo, EDIT)
    _record(repo, "halt-reverify-tests.json", {**GREEN, "tests_ran_at": RAN.isoformat()})
    _edit(repo, RAN + timedelta(minutes=10), "a changed\n")
    before = _git(repo, "rev-parse", "HEAD")
    out = _land(repo)
    assert out["committed"] is False and out["refused"] == "ledger-unmet", out
    assert STALE_TESTS_REASON in out["error"]
    assert "met without a test run after the last edit of its writes" in out["error"]
    assert _git(repo, "rev-parse", "HEAD") == before


def test_a_red_halt_reverify_after_the_edit_does_not_land(repo, stale_probe):  # noqa: F811
    _claim_a_py(repo)
    _edit(repo, EDIT)
    _record(
        repo, "halt-reverify-tests.json",
        {**GREEN, "status_after": "fail", "failing": ["t.py::test_x"], "tests_ran_at": RAN.isoformat()},
    )
    out = _land(repo)
    assert out["committed"] is False and out["refused"] == "ledger-unmet", out
    assert STALE_TESTS_REASON in out["error"]


def test_a_green_review_reverify_without_sidecar_path_lands(repo, stale_probe):  # noqa: F811
    _claim_a_py(repo)
    _edit(repo, EDIT)
    _record(repo, "halt-reverify-tests.json", {"status_after": "pass"}, mtime=RAN)
    review = reviewed(reverify={"status_after": "pass", "tests_run": 3})
    assert "sidecar_path" not in review["reverify"]
    out = _land(repo, review)
    assert out["committed"] is True, out
    assert stale_probe == []
