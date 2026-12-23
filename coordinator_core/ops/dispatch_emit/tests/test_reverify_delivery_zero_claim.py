"""reverify-delivery record on a null verdict: zero-claim settled results persist, others refuse."""

import json

import pytest

from coordinator_core.ops.dispatch_emit import reverify_delivery as rd
from coordinator_core.ops.dispatch_emit.verdict_supersession import latest_delivery_supersession
from pathlib import Path

MET = {"status": "met", "observation": "ok"}
PASS = {"status": "pass", "run": 3, "failed": 0, "sidecar": None}


def _record(tmp_path, **kw) -> str:
    args = dict(
        repo_root=tmp_path, supersedes="runs/r.md", plan_id="pln-x", head_sha="abc1234",
        verdict=None, unbacked=[], criterion=MET, tests=PASS,
    )
    args.update(kw)
    return rd.record_delivery_verdict(**args)


def test_zero_claim_null_verdict_persists_a_record_mint_reads(tmp_path: Path) -> None:
    rel = _record(tmp_path)
    assert (tmp_path / rel).is_file()
    block = latest_delivery_supersession(tmp_path, "runs/r.md")
    assert block is not None and block["verdict"] is None and block["unbacked"] == []


def test_null_verdict_with_claims_refuses(tmp_path: Path) -> None:
    with pytest.raises(rd.ReverifyRefused, match="unbacked claims"):
        _record(tmp_path, unbacked=[{"claim": "c", "anchor": "a"}])


@pytest.mark.parametrize(
    "kw",
    [
        {"criterion": {"status": "not_met"}},
        {"criterion": None},
        {"tests": {"status": "fail"}},
        {"tests": None},
    ],
)
def test_null_verdict_unsettled_refuses_naming_remedy(tmp_path: Path, kw) -> None:
    with pytest.raises(rd.ReverifyRefused, match="review-stamp rejudge"):
        _record(tmp_path, **kw)


def test_a_verifier_leg_that_returned_nothing_never_records_as_an_exemption(tmp_path: Path) -> None:
    with pytest.raises(rd.ReverifyRefused, match="returned no verdict"):
        _record(tmp_path, verifier_leg=True)


def test_record_cli_reads_the_verifier_leg_from_the_result_ident(tmp_path: Path, capsys) -> None:
    result = {
        "reverify_delivery": {"head_sha": "abc1234", "plan_id": "pln-x", "verifier_leg": True},
        "verdict": None, "claims_unbacked": [], "criterion": MET, "tests": PASS,
    }
    argv = [
        "record", "--run-record", str(tmp_path / "runs" / "r.md"),
        "--result-json", json.dumps(result), "--repo-root", str(tmp_path),
    ]
    assert rd.main(argv) == 1
    assert "returned no verdict" in capsys.readouterr().err


@pytest.mark.parametrize("verifier_leg, exempt", [(False, True), (None, None)])
def test_only_a_stated_absent_verifier_leg_marks_the_record_exempt(tmp_path: Path, verifier_leg, exempt) -> None:
    _record(tmp_path, verifier_leg=verifier_leg)
    assert latest_delivery_supersession(tmp_path, "runs/r.md").get("exempt") is exempt


def test_carried_tests_never_rewrite_their_sidecar(tmp_path: Path) -> None:
    sidecar = tmp_path / "t.md"
    sidecar.write_text("---\nstatus: complete\n---\n", encoding="utf-8")
    carried = {**PASS, "sidecar": "t.md", rd.CARRIED_KEY: rd.CARRIED_FROM_RUN_RECORD}
    assert rd.settle_tests_sidecar(tmp_path, carried, plan_path="p.md") is False
    assert sidecar.read_text(encoding="utf-8") == "---\nstatus: complete\n---\n"


def test_bad_verdict_still_refuses(tmp_path: Path) -> None:
    with pytest.raises(rd.ReverifyRefused, match="neither PASS nor FAIL"):
        _record(tmp_path, verdict="MAYBE")
