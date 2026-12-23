"""ledger.post_serve_verdict discharges or reopens an owed post_landing row, and refuses every other row."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import owed_leg_queue
from coordinator_core.ops.dispatch_emit import post_serve_verdict as psv
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

REL = "state/sizings/2026-12-11-post-serve.yaml"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DOC = {
    "schema": "sizing-object", "intent": "do it", "estimate": {"tshirt": "S", "provisional": True},
    "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
    "premise": {"provenance": "not-applicable", "evidence": "fixture"},
    "pm_verbatims": [{"turn": 1, "text": "canary after serve"}],
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, check=True, capture_output=True, text=True, creationflags=NO_WINDOW,
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _landed(repo: Path) -> str:
    return _git(repo, "rev-parse", "landed^{commit}")


def _row(row_id: str, **extra) -> dict:
    row = {
        rr.ROW_ID: row_id, rr.ROW_TEXT: "live canary", rr.ROW_ANCHOR: "pm_verbatims turn 1",
        rr.ROW_SURFACE: "internal", rr.ROW_STATUS: rr.STATUS_OPEN, rr.ROW_CLAIMED_BY: [],
    }
    row.update(extra)
    return row


def _owed() -> dict:
    return {rr.OWED_SHA: "", rr.OWED_RUN_ID: "run-1", rr.OWED_AT: "2026-12-11T00:00:00Z"}


def _repo(tmp_path: Path, rows: list[dict]) -> Path:
    if not (tmp_path / ".git").exists():
        _git(tmp_path, "init", "-q", "-b", "main")
        _commit(tmp_path, "landed")
        _git(tmp_path, "tag", "landed")
    for row in rows:
        if rr.ROW_OWED in row:
            row[rr.ROW_OWED][rr.OWED_SHA] = _landed(tmp_path)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / REL).write_text(yaml.safe_dump(_DOC, sort_keys=False), encoding="utf-8")
    rl._mutate_register(tmp_path, REL, lambda old: [*old, *rows])
    return tmp_path


def _rows(repo: Path) -> dict[str, dict]:
    return {r[rr.ROW_ID]: r for r in rr.read_register((repo / REL).read_text(encoding="utf-8")).rows}


def _params(repo: Path, **over) -> dict:
    p = {"sizing": REL, "row_id": "R1", "verdict": "discharged", "sha": _landed(repo), "evidence": "canary green on served plugin"}
    p.update(over)
    return p


def _owed_leg(repo: Path, row_id: str = "R1") -> None:
    owed_leg_queue.write_owed_legs(repo, "run-1", "", [{
        "id": f"{row_id}-post-land-proof", "reason": "post-land-proof", "kind": owed_leg_queue.POST_LAND_PROOF_KIND,
        "recheck": f"coordinator-invoke ledger.post_serve_verdict sizing={REL} row_id={row_id}", "detail": "d",
    }])


def _open_ids(repo: Path) -> list[str]:
    return [r["id"] for r in owed_leg_queue.open_owed_legs(repo)]


def test_discharged_marks_row_met_and_closes_owed_leg(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    _owed_leg(repo)
    assert _open_ids(repo) == ["R1-post-land-proof"]
    out = psv._handler(_params(repo), repo_root=repo)
    assert out == {"status": "discharged", "row_id": "R1", "sha": _landed(repo)}
    row = _rows(repo)["R1"]
    assert row[rr.ROW_STATUS] == rr.STATUS_MET
    assert row[rr.ROW_MET_BY] == [f"post-serve:{_landed(repo)}"]
    assert rr.ROW_OWED not in row
    assert row[rr.ROW_POST_SERVE][rr.POST_SERVE_VERDICT] == "discharged"
    assert row[rr.ROW_POST_SERVE][rr.POST_SERVE_EVIDENCE] == "canary green on served plugin"
    assert _open_ids(repo) == []


def test_reopened_marks_row_open_and_closes_owed_leg(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    _owed_leg(repo)
    out = psv._handler(_params(repo, verdict="reopened", evidence="canary red"), repo_root=repo)
    assert out == {"status": "reopened", "row_id": "R1", "sha": _landed(repo)}
    row = _rows(repo)["R1"]
    assert row[rr.ROW_STATUS] == rr.STATUS_OPEN
    assert rr.ROW_OWED not in row and rr.ROW_MET_BY not in row
    assert row[rr.ROW_POST_SERVE][rr.POST_SERVE_VERDICT] == "reopened"
    assert _open_ids(repo) == []


def test_owed_leg_of_another_row_stays_open(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    _owed_leg(repo, "R1")
    _owed_leg(repo, "R2")
    psv._handler(_params(repo), repo_root=repo)
    assert _open_ids(repo) == ["R2-post-land-proof"]


@pytest.mark.parametrize(
    "rows,row_id",
    [
        ([_row("R1")], "R1"),
        ([_row("R1", proof_class=rr.PROOF_POST_LANDING)], "R1"),
        ([_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())], "R9"),
    ],
)
def test_refuses_row_that_is_not_owed_post_landing_and_writes_nothing(tmp_path: Path, rows, row_id) -> None:
    repo = _repo(tmp_path, rows)
    before = (repo / REL).read_bytes()
    out = psv._handler(_params(repo, row_id=row_id), repo_root=repo)
    assert "error" in out and "status" not in out
    assert (repo / REL).read_bytes() == before


def test_second_verdict_refuses_once_owed_is_dropped(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    assert psv._handler(_params(repo), repo_root=repo)["status"] == "discharged"
    assert "error" in psv._handler(_params(repo, verdict="reopened"), repo_root=repo)
    assert _rows(repo)["R1"][rr.ROW_STATUS] == rr.STATUS_MET


@pytest.mark.parametrize("over", [{"verdict": "maybe"}, {"evidence": "  "}, {"sha": ""}])
def test_refuses_bad_params(tmp_path: Path, over) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    before = (repo / REL).read_bytes()
    assert "error" in psv._handler(_params(repo, **over), repo_root=repo)
    assert (repo / REL).read_bytes() == before


def test_op_is_registered_in_the_quad() -> None:
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_CLASSIFICATION["ledger.post_serve_verdict"] == OpClass.MUTATING
    assert "ledger.post_serve_verdict" in _OP_KEY_SCOPE
    assert OP_MODULE_MAP["ledger.post_serve_verdict"] == psv.__name__


def test_a_later_commit_holding_the_landed_one_is_accepted(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    later = _commit(repo, "release")
    assert psv._handler(_params(repo, sha=later[:12]), repo_root=repo) == {"status": "discharged", "row_id": "R1", "sha": later}


@pytest.mark.parametrize("sha", ["deadbeef", "HEAD", "f" * 40, "unrelated"])
@pytest.mark.parametrize("verdict", ["discharged", "reopened"])
def test_a_sha_without_the_landed_commit_is_refused_and_writes_nothing(tmp_path: Path, sha: str, verdict: str) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    _owed_leg(repo)
    if sha == "unrelated":
        _git(repo, "checkout", "-q", "--orphan", "other")
        sha = _commit(repo, "unrelated")
    before = (repo / REL).read_bytes()
    out = psv._handler(_params(repo, sha=sha, verdict=verdict), repo_root=repo)
    assert "status" not in out and "contains the landed" in out["error"]
    assert (repo / REL).read_bytes() == before
    assert _open_ids(repo) == ["R1-post-land-proof"]


def test_a_reopened_row_landed_again_owes_a_new_leg(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_row("R1", proof_class=rr.PROOF_POST_LANDING, owed=_owed())])
    leg = {
        "id": "R1-post-land-proof", "reason": "post-land-proof", "kind": owed_leg_queue.POST_LAND_PROOF_KIND,
        "recheck": f"ledger.post_serve_verdict {REL}", "detail": "d", "landed_sha": _landed(repo),
    }
    owed_leg_queue.write_owed_legs(repo, "run-1", "", [leg])
    psv._handler(_params(repo, verdict="reopened", evidence="canary red"), repo_root=repo)
    owed_leg_queue.write_owed_legs(repo, "run-1", "", [leg])
    assert _open_ids(repo) == []
    owed_leg_queue.write_owed_legs(repo, "run-1", "", [{**leg, "landed_sha": "b" * 40}])
    assert _open_ids(repo) == ["R1-post-land-proof"]
