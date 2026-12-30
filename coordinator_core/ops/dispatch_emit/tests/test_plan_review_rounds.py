"""Round counting and the keep-the-plan reason, over real record directories."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import plan_review_rounds as prr
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.ops.dispatch_emit.ask_compose import _PULL_REVIEW_UNSAVEABLE_JS

SIZING = "state/sizings/2026-12/2026-12-22-x-caps.yaml"
PLAN = "docs/plans/2026-12/2026-12-22-hnd-caps-abc.md"
BATON = "hnd-caps-abc"
STAFF = "coordinator-staff-eng"
ASK = "ask-20261222T120000-aaaaaa"
WARP = "warp-2026-12-22-x-caps-20261222T110000-bbbbbb"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    _write(tmp_path / SIZING, f'plan: "{PLAN}"\n')
    _write(tmp_path / PLAN, "# plan\n")
    return tmp_path


def _bind(root, run, sizing=SIZING):
    _write(root / "state/warp" / run / "run.json", json.dumps({"sizing_rel": sizing}))


def _pointer(root, run, verdict="APPROVED", *, trail="blitz", reviewer=STAFF, text=None, baton=BATON, mtime=None,
             failure=None):
    path = root / "scratch/warp" / run / trail / "wave-0-x" / f"{baton}.review-{reviewer}-pointer.md"
    _write(path, text if text is not None else json.dumps({"verdict": verdict, "premiseFailure": failure}))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    _bind(root, run)
    return path


def _halted(root, run, **blitz):
    _write(root / "state/warp" / run / "halted.json", json.dumps({"sizing_rel": SIZING, "blitz": blitz}))


def _pull(verdict, reviewer=STAFF, **extra):
    return {"planPath": PLAN, "reviews": [{"reviewer": reviewer, "verdict": verdict, **extra}]}


def _kept(root, run, verdict, sha=None):
    gate = {"plan": PLAN, "plan_sha256": sha, "reviews": _pull(verdict)["reviews"]}
    _write(root / "state/warp" / run / "kept.json", json.dumps({"plan_gate": gate}))
    _bind(root, run)


def test_caps_and_trail_names():
    assert [prr.round_cap(s) for s in ("l", "XL", "xxl", "M", "s", "xs", None)] == [1, 2, 2, None, None, None, None]
    assert [prr.trail_name(n) for n in (1, 2, 3)] == ["blitz", "blitz-r2", "blitz-r3"]


def test_no_runs(root):
    assert prr.budget(root, SIZING, []) == {"used": 0, "plan": PLAN, "replan_reason": None, "findings": []}


def test_one_wave_and_two_waves_and_two_runs(root):
    first = _pointer(root, ASK, mtime=1000)
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["findings"]) == (1, [first.relative_to(root).as_posix()])
    second = _pointer(root, ASK, trail="blitz-r2", mtime=2000)
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["findings"]) == (2, [second.relative_to(root).as_posix()])
    _pointer(root, WARP, mtime=500)
    assert prr.budget(root, SIZING, [ASK, WARP, ASK])["used"] == 3


@pytest.mark.parametrize("reviewer", ["premise-check", None])
def test_a_wave_with_no_reviewer_review_is_not_a_round(root, reviewer):
    if reviewer:
        _pointer(root, ASK, reviewer=reviewer)
    else:
        _halted(root, ASK, pulled=[{"planPath": PLAN, "reviews": [{"verdict": "PIVOT"}]}])
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (0, None)


def test_no_plan_file_means_no_round(root):
    _pointer(root, ASK, "PIVOT")
    (root / PLAN).unlink()
    assert prr.budget(root, SIZING, [ASK]) == {"used": 0, "plan": None, "replan_reason": None, "findings": []}


def test_scratch_gone_counts_records(root):
    _kept(root, ASK, "WARN")
    assert prr.budget(root, SIZING, [ASK])["used"] == 1
    _halted(root, WARP, pulled=[_pull("BLOCKED")], regate={"pulled": [_pull("ABORT")]})
    got = prr.budget(root, SIZING, [WARP])
    assert (got["used"], got["replan_reason"], got["findings"]) == (2, "abort", [])


def test_scratch_gone_reason_is_spent_by_a_changed_plan(root):
    sha = hashlib.sha256((root / PLAN).read_bytes()).hexdigest()
    _kept(root, ASK, "PIVOT", sha)
    assert prr.budget(root, SIZING, [ASK])["replan_reason"] == "pivot"
    _write(root / PLAN, "# revised\n")
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (1, None)


def test_pivot_pointer_with_no_halt_record(root):
    _pointer(root, ASK, "PIVOT")
    assert prr.budget(root, SIZING, [ASK])["replan_reason"] == "pivot"


def test_run_of_another_sizing_is_ignored(root):
    _pointer(root, ASK, "PIVOT")
    _bind(root, ASK, "state/sizings/2026-12/2026-12-22-other.yaml")
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (0, None)


@pytest.mark.parametrize(
    "verdict,failure,reason",
    [("PIVOT", None, "pivot"), ("abort", None, "abort"), ("REJECTED", "p1 is false", "premise_failure"),
     ("REJECTED", None, None), ("APPROVED", None, None), ("WARN", None, None), ("BLOCKED", None, None)],
)
def test_reason_from_the_review(root, verdict, failure, reason):
    _pointer(root, ASK, verdict, failure=failure)
    assert prr.budget(root, SIZING, [ASK])["replan_reason"] == reason


def test_unplanned_rows_is_a_reason_even_after_findings_were_applied(root, monkeypatch):
    path = _pointer(root, ASK, "PIVOT")
    _write(path.parent / f"{BATON}.findings-applied.json", "{}")
    monkeypatch.setattr(requirements_ledger, "_unclaimed_rows", lambda *a, **k: (PLAN, ["R9"]))
    assert prr.budget(root, SIZING, [ASK])["replan_reason"] == "unplanned_rows"


def test_applied_findings_spend_the_reason(root):
    path = _pointer(root, ASK, "PIVOT")
    _write(path.parent / f"{BATON}.findings-applied.json", "{}")
    _halted(root, ASK, pulled=[_pull("PIVOT")])
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (1, None)


def test_an_earlier_pulled_pivot_does_not_outlive_a_later_approval(root):
    _pointer(root, ASK, "PIVOT", mtime=1000)
    _pointer(root, ASK, "APPROVED", trail="blitz-r2", mtime=2000)
    _halted(root, ASK, pulled=[_pull("PIVOT")])
    assert prr.budget(root, SIZING, [ASK])["replan_reason"] is None


@pytest.mark.parametrize("text,reason", [
    ("---\nagent_type: coordinator:staff-eng\n---\nsidecar: a.md\nverdict: PIVOT\n", "pivot"),
    ("verdict: REJECTED\npremiseFailure: the seam is absent\n", "premise_failure"),
    ("verdict: REJECTED\npremiseFailure: null\n", None),
])
def test_non_json_pointer_is_counted_and_read(root, text, reason):
    _pointer(root, ASK, text=text)
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (1, reason)


def test_pointer_without_a_verdict_falls_back_to_the_records(root):
    _pointer(root, ASK, text="---\nagent_type: coordinator:staff-eng\n---\n")
    _halted(root, ASK, pulled=[_pull("PIVOT")])
    got = prr.budget(root, SIZING, [ASK])
    assert (got["used"], got["replan_reason"]) == (1, "pivot")


def test_ask_run_reviewed_after_a_warp_run_is_last(root):
    _pointer(root, WARP, "PIVOT", mtime=1000)
    later = _pointer(root, ASK, "APPROVED", mtime=2000)
    got = prr.budget(root, SIZING, [WARP, ASK])
    assert got["replan_reason"] is None
    assert got["findings"] == [later.relative_to(root).as_posix()]


def test_malformed_records_never_raise(root):
    _write(root / "state/warp" / ASK / "halted.json", "{not json")
    _write(root / "state/warp" / ASK / "kept.json", '{"plan_gate": {"reviews": "PIVOT"}}')
    assert prr.budget(root, SIZING, [ASK, "../bad"])["used"] == 0
    assert prr.budget(root, "state/sizings/missing.yaml", [ASK])["used"] == 0


def test_baton_budgets(root):
    _pointer(root, ASK, mtime=1000)
    last = _pointer(root, ASK, trail="blitz-r2", mtime=2000)
    other = _pointer(root, ASK, baton="hnd-other", mtime=1000)
    _pointer(root, ASK, baton="hnd-premise-only", reviewer="premise-check")
    assert prr.baton_budgets(root, [ASK]) == {
        BATON: {"used": 2, "findings": [last.relative_to(root).as_posix()]},
        "hnd-other": {"used": 1, "findings": [other.relative_to(root).as_posix()]},
    }


_PARITY = [
    {"reviews": [{"reviewer": "staff-eng", "verdict": "PIVOT"}]},
    {"reviews": [{"reviewer": "staff-eng", "verdict": "abort"}]},
    {"reviews": [{"verdict": "PIVOT"}]},
    {"reviews": [{"reviewer": "premise-check", "verdict": "PIVOT"}]},
    {"reviews": None, "reviewVerdicts": [{"reviewer": "x", "verdict": "ABORT"}]},
    {"reviews": [], "reviewVerdicts": [{"reviewer": "x", "verdict": "ABORT"}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": "p"}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": ""}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": []}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": ["p"]}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": False}]},
    {"reviews": [{"reviewer": "x", "verdict": "REJECTED", "premiseFailure": None}]},
    {"reviews": [{"reviewer": "x", "verdict": "OK"}, {"reviewer": "y", "verdict": "BLOCKED"}]},
    {"reviews": [None, "PIVOT"]},
    {"reviews": "PIVOT"},
    {},
]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH: the JS predicate cannot be evaluated")
def test_unsaveable_predicate_matches_the_composed_js():
    js = (
        f"const cases = {json.dumps(_PARITY)};"
        f"console.log(JSON.stringify(cases.map((_pulledEntry) => Boolean({_PULL_REVIEW_UNSAVEABLE_JS}))));"
    )
    out = subprocess.run(
        ["node", "-"], input=js, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    assert [prr.pull_review_unsaveable(c) for c in _PARITY] == json.loads(out)
