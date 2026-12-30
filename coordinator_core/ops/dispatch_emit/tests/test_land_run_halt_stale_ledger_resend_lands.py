"""A land_run re-sent on a halted run whose ledger is unmet only for stale tests re-runs the scoped tests and
lands the declared code writes on green; red, unmeasured or any other unmet reason names the refire."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import land_run, land_run_halt, ledger_stale_rerun, ledger_test_freshness, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _git,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

STALE = {"items": [{
    "id": "R1", "status": "unmet", "reason": f"{ledger_test_freshness.STALE_TESTS_REASON}: tests_ran_at absent",
}]}
OTHER = {"items": [{"id": "R1", "status": "unmet", "reason": "the item has no evidence"}]}
MIXED = {"items": [*STALE["items"], {"id": "R2", "status": "unmet", "reason": "the item has no evidence"}]}


@pytest.fixture(autouse=True)
def _records_committable(repo):
    # The halt `land` route drops ignored records, so the records must be committable for it to commit.
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")


def _halted_run(root) -> str:
    """Land the halt of a run whose finished chunk's ``done.py`` is withheld; spend its token onto the
    records-only halt commit. Returns the token."""
    # The halt commit drops gitignored records, so this repo tracks `state/warp/` as a real one does.
    (root / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")
    _write_record(root, RUN)
    (root / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(root, [("C1", ["done.py"])], {"C1": "DONE: C1\n"})
    token = run_token.mint(root, RUN, "run.mjs")
    first = land_run._handler(
        {"script_path": "run.mjs", "run_id": RUN, "run_token": token, HALTED_RECORD_PARAM: LEDGER, **PASSING},
        repo_root=root / ".git",
    )
    assert first["committed"] is False and first["halt_commit"]["committed"] is True, first
    halt_sha = first["halt_commit"]["sha"]
    assert run_token.redeem(root, RUN, token, "run.mjs")
    run_token.consume(root, RUN, landed={"sha": halt_sha, "rows": [], "paths": first["halt_commit"]["paths"]})
    return token


@pytest.fixture
def stale_run(repo, monkeypatch):
    """A halted run whose test record is stale; `calls` collects each rerun's writes."""
    monkeypatch.setattr(land_run, "chain_blobs_off_head", lambda root, run_id: [])
    monkeypatch.setattr(ledger_test_freshness, "stale_tests_refusal", lambda *a, **k: "stale")
    return _halted_run(repo)


def _rerun(monkeypatch, result: dict) -> list:
    calls: list = []

    def fake(root, run_dir, run_id, writes):
        calls.append(list(writes))
        return result

    monkeypatch.setattr(ledger_stale_rerun, "rerun_stale_tests", fake)
    return calls


def _resend(root, token, verdict) -> dict:
    return land_run._handler({
        "script_path": "run.mjs", "run_id": RUN, "run_token": token, "incomplete_chunks": [],
        "inline_review": reviewed(), "ledger_verdict": verdict,
    }, repo_root=root / ".git")


def test_stale_only_unmet_with_a_green_rerun_lands_the_declared_code_writes(repo, stale_run, monkeypatch):
    calls = _rerun(monkeypatch, {"green": True, "failing": [], "detail": "ok"})

    out = _resend(repo, stale_run, STALE)

    assert calls == [["done.py"]]
    assert out["committed"] is True and out["committed_product"] is True, out
    assert out["landed_code_writes"] == ["done.py"], out
    assert "done.py" in _git(["show", "--name-only", "--format=", out["sha"]], repo)


def test_stale_only_unmet_with_a_red_rerun_names_the_refire_not_the_resend(repo, stale_run, monkeypatch):
    head = _git(["rev-parse", "HEAD"], repo).strip()
    calls = _rerun(monkeypatch, {"green": False, "failing": ["t.py::test_x"], "detail": "1 failed"})

    out = _resend(repo, stale_run, STALE)

    assert calls == [["done.py"]]
    assert out["committed"] is False and out["committed_product"] is False, out
    assert "coordinator:engine-ask" in out["error"], out
    assert land_run_halt.RESEND_LANDS_CALL not in out["error"], out
    assert "t.py::test_x" in out["error"], out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def _wider_red(root) -> None:
    leg = root / RECORD_DIR_ROOT / RUN / "test-leg.json"
    leg.parent.mkdir(parents=True, exist_ok=True)
    leg.write_text(json.dumps({"status_after": "fail", "tests_run": 9, "failing": ["t.py::test_wide"]}), encoding="utf-8")


def test_a_green_rerun_under_a_red_wider_record_does_not_land(repo, stale_run, monkeypatch):
    head = _git(["rev-parse", "HEAD"], repo).strip()
    _wider_red(repo)
    calls = _rerun(monkeypatch, {"green": True, "failing": [], "detail": "ok"})

    out = _resend(repo, stale_run, STALE)

    assert calls == [["done.py"]]
    assert out["committed"] is False and out["committed_product"] is False, out
    assert "wider test record is red" in out["error"] and "t.py::test_wide" in out["error"], out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


@pytest.mark.parametrize("red", (True, False))
def test_the_halt_note_refuses_a_green_rerun_only_under_a_red_wider_record(tmp_path, monkeypatch, red):
    monkeypatch.setattr(ledger_test_freshness, "stale_tests_refusal", lambda *a, **k: "stale")
    if red:
        _wider_red(tmp_path)
    calls = _rerun(monkeypatch, {"green": True, "failing": [], "detail": "ok"})

    note = land_run_halt._stale_tests_note(tmp_path, RUN, ["done.py"])

    assert calls == [["done.py"]]
    assert ("t.py::test_wide" in note) if red else (note is None)


def test_a_non_stale_unmet_row_runs_no_rerun_and_names_the_refire(repo, stale_run, monkeypatch):
    calls = _rerun(monkeypatch, {"green": True, "failing": [], "detail": "ok"})

    for verdict in (OTHER, MIXED):
        out = _resend(repo, stale_run, verdict)

        assert out["committed"] is False and out["committed_product"] is False, out
        assert "coordinator:engine-ask" in out["error"], out
        assert land_run_halt.RESEND_LANDS_CALL not in out["error"], out
    assert calls == []


def test_a_fresh_test_record_lands_without_a_rerun(repo, stale_run, monkeypatch):
    monkeypatch.setattr(ledger_test_freshness, "stale_tests_refusal", lambda *a, **k: None)
    calls = _rerun(monkeypatch, {"green": False, "failing": [], "detail": "must not run"})

    out = _resend(repo, stale_run, STALE)

    assert calls == []
    assert out["committed"] is True and out["committed_product"] is True, out
