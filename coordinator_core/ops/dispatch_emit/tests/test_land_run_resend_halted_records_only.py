"""A land_run re-sent on a halted run never reports a records-only commit as a landing.

The halted run's halt commit holds the records only (its finished chunk's ``done.py`` is withheld). A
re-send answered from the spent receipt, or from HEAD being the halt commit, replies ``committed`` false
with ``committed_product`` false and the one call that lands it while the ledger is not met; once the
verdict is met it lands the declared code write. A landed commit that carries the write is unchanged.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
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

MET = {"items": [{"id": "R1", "status": "met"}]}
OPEN = {"items": [{"id": "R1", "status": "unmet"}]}


@pytest.fixture(autouse=True)
def _records_committable(repo):
    # The halt `land` route drops ignored records, so the records must be committable for it to commit.
    (repo / ".git" / "info" / "exclude").write_text(".coordinator-local/\n", encoding="utf-8")


def _halted_run(root) -> tuple:
    """Land the halt of a run whose finished chunk's ``done.py`` is withheld; spend its token onto the
    records-only halt commit. Returns ``(token, halt_sha)``."""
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
    return token, halt_sha


@pytest.fixture
def no_kept_blob(monkeypatch):
    """The live shape: the halted run left no kept or evicted blob differing from HEAD."""
    monkeypatch.setattr(land_run, "chain_blobs_off_head", lambda root, run_id: [])


def _resend(root, token, **extra) -> dict:
    params = {
        "script_path": "run.mjs", "run_id": RUN, "run_token": token, "incomplete_chunks": [],
        "inline_review": reviewed(), **extra,
    }
    return land_run._handler(params, repo_root=root / ".git")


def test_resend_with_an_unmet_ledger_is_not_a_landing_and_names_the_call(repo, no_kept_blob):
    token, halt_sha = _halted_run(repo)

    out = _resend(repo, token, ledger_verdict=OPEN)

    assert out["committed"] is False and out["sha"] is None, out
    assert out.get("committed_product") is False, out
    assert out["missing_code_writes"] == ["done.py"], out
    assert out["halt_commit"]["sha"] == halt_sha, out
    assert "ledger is not met" in out["error"] and "dispatch.land_run" in out["error"], out
    assert "already_landed" not in out
    assert _git(["rev-parse", "HEAD"], repo).strip() == halt_sha
    assert "done.py" not in _git(["show", "--name-only", "--format=", halt_sha], repo)


def test_resend_without_a_verdict_is_not_a_landing_either(repo, no_kept_blob):
    token, _halt_sha = _halted_run(repo)

    out = _resend(repo, token)

    assert out["committed"] is False and out["committed_product"] is False, out
    assert out["missing_code_writes"] == ["done.py"], out


def test_resend_with_a_met_ledger_lands_the_declared_code_write(repo, no_kept_blob):
    token, halt_sha = _halted_run(repo)

    out = _resend(repo, token, ledger_verdict=MET)

    assert out["committed"] is True and out["committed_product"] is True, out
    assert out["sha"] != halt_sha and out["halt_commit"]["sha"] == halt_sha, out
    assert out["landed_code_writes"] == ["done.py"], out
    assert "done.py" in _git(["show", "--name-only", "--format=", out["sha"]], repo)
    assert _git(["rev-parse", "HEAD"], repo).strip() == out["sha"]
    assert "already_landed" not in out


def test_resend_whose_landed_commit_carries_every_write_stays_already_landed(repo, no_kept_blob):
    token, halt_sha = _halted_run(repo)
    _git(["add", "done.py"], repo)
    _git(["commit", "-q", "-m", "hand land"], repo)

    out = _resend(repo, token, ledger_verdict=OPEN)

    assert out["committed"] is True and out["already_landed"] is True and out["sha"] == halt_sha, out
    assert "missing_code_writes" not in out and "committed_product" not in out, out


def _head_params(token, **extra) -> dict:
    return {
        "script_path": "run.mjs", "run_id": RUN, "run_token": token, HALTED_RECORD_PARAM: LEDGER,
        "incomplete_chunks": [], **extra,
    }


def test_halt_commit_on_head_is_not_a_landing_while_the_ledger_is_open(repo):
    _write_record(repo, RUN)
    (repo / "done.py").write_text("d = 1\n", encoding="utf-8")
    _marker_script(repo, [("C1", ["done.py"])], {"C1": "DONE: C1\n"})
    token = run_token.mint(repo, RUN, "run.mjs")
    first = land_run._handler(
        {**_head_params(token), **PASSING}, repo_root=repo / ".git",
    )
    head = _git(["rev-parse", "HEAD"], repo).strip()
    assert first["halt_commit"]["sha"] == head, first

    out = land_run._halt_commit_on_head(repo, _head_params(token, ledger_verdict=OPEN), head)

    assert out is not None and out["committed"] is False and out["committed_product"] is False, out
    assert out["missing_code_writes"] == ["done.py"], out
    assert out["halt_commit"]["sha"] == head, out

    landed = land_run._halt_commit_on_head(repo, _head_params(token, ledger_verdict=MET), head)

    assert landed is not None and landed["committed"] is True and landed["sha"] != head, landed
    assert "done.py" in _git(["show", "--name-only", "--format=", landed["sha"]], repo)
