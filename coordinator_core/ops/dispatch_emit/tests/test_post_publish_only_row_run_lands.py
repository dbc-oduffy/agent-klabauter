"""A run whose only open row is a post-publish verification lands at default arguments with the register
row still open, no `criterion_not_met` halt, and the owed row named in the reply and the run receipt;
any other open register row still halts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, OwedRow, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SIZING = "state/sizings/2026-10-09-x.yaml"
_PLAN = "docs/plans/p.md"
_SID = "11111111-2222-3333-4444-555555555555"
_SOURCES = [{"doc": "brief.md", "ref": "r@abc"}]
_PROOF = "publish, then run the live check on the installed build"


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _plan_text(second_claimer_open: bool) -> str:
    extra = (
        "- id: C4\n  title: other open row\n  change_kind: code-edit\n  surface: b.py\n  writes: [b.py]\n"
        "  register_rows: [r2]\n  disposition: open\n  deferred: false\n"
        if second_claimer_open else ""
    )
    return (
        f"---\ntitle: p\nstatus: executing\nplan_id: pln-x-123456\nsizing_object: {_SIZING}\n"
        "prime_exit_criterion:\n  text: a.py exists\n---\n\n# Plan\n\n## Tasks\n\n```yaml plan-tasks\n"
        "- id: C3\n  title: t3\n  change_kind: code-edit\n  surface: a.py\n  writes: [a.py]\n"
        "  register_rows: [r1, r2]\n  disposition: open\n  deferred: false\n"
        "- id: C9\n  title: live proof\n  surface: bin/proof.py\n  writes: []\n  em_run: true\n"
        f"  register_rows: [r2]\n  disposition: open\n  acceptance: {_PROOF}\n  body: |\n    run it\n"
        + extra + "```\n"
    )


def _row(rid):
    return {"id": rid, "source_text": f"t {rid}", "surface": "ui", "status": "open",
            "claimed_by": [_PLAN], "wired": False}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    head = (
        "schema: sizing-object\nintent: x\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: e\n"
    )
    rows = [_row("r1"), _row("r2")]
    (root / _SIZING).write_text(
        head + yaml.safe_dump({"requirement_register": {"sources": _SOURCES, "rows": rows}}, sort_keys=False),
        encoding="utf-8",
    )
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    return root


def _judged(rid, status="met", wired=True):
    return {"id": rid, "claim": "this-plan", "status": status, "wired": wired, "surface": "ui",
            "observed_ref": "x.py::f", "command": "python x.py", "observed": "ok"}


def _fire(repo: Path, plan_text: str, judged: list) -> dict:
    (repo / _PLAN).write_text(plan_text, encoding="utf-8")
    (repo / "a.py").write_text("a\n", encoding="utf-8")
    request = CommitRequest(chunks=(ChunkCommit(id="C3", title="t3", paths=("a.py",)),), plan_path=_PLAN)
    (repo / "run.mjs").write_text(render_marker(request) + "\n", encoding="utf-8")
    review = {
        "integration_stem": "pln-x-123456.review-wave-bookkeeping", "slices": 1, "fixes": 0,
        "plan_id": "pln-x-123456", "prep_sidecar": None, "wave_sidecar_paths": [],
        "wave_reviews": reviewed()["wave_reviews"],
        "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [], "slice_files": ["a.py"]},
        "delivery": {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0},
        "tests": {"status": "not_run", "run": 0, "failed": 0, "sidecar": None},
        "criterion": {"status": "met", "observation": "a.py exists at HEAD", "sidecar": "j.md",
                      "register_rows": judged},
    }
    return terminal_commit._handler(
        {"inline_review": review, "script_path": "run.mjs", "incomplete_chunks": [], "session_id": _SID},
        repo_root=repo / ".git",
    )


def test_a_run_whose_only_open_row_is_a_post_publish_proof_lands_with_it_owed(repo):
    out = _fire(repo, _plan_text(False), [_judged("r1"), _judged("r2", status="partial", wired=False)])

    assert out["committed"] is True and out["sha"], out
    assert "halted" not in out and "open_rows" not in out, out
    assert [(o["id"], o["row"]) for o in out["owed_after_publish"]] == [("r2", "C9")]
    assert "sizing_shipped" not in out
    register = yaml.safe_load((repo / _SIZING).read_text(encoding="utf-8"))["requirement_register"]["rows"]
    assert {r["id"]: r["status"] for r in register}["r2"] != "met"
    assert "a.py" in _git(["show", "--no-renames", "--name-only", "--format=", out["sha"]], repo).split()


def test_a_register_row_another_open_spine_row_claims_still_halts(repo):
    out = _fire(repo, _plan_text(True), [_judged("r1"), _judged("r2", status="partial", wired=False)])

    assert out["committed"] is True, out
    assert out["halted"] == "criterion_not_met" and [r["id"] for r in out["open_rows"]] == ["r2"], out


def test_an_open_register_row_no_post_publish_row_claims_still_halts(repo):
    plan = _plan_text(False).replace("register_rows: [r2]\n  disposition: open\n  acceptance", "register_rows: [r1]\n  disposition: open\n  acceptance")
    out = _fire(repo, plan, [_judged("r1"), _judged("r2", status="partial", wired=False)])

    assert out["halted"] == "criterion_not_met" and [r["id"] for r in out["open_rows"]] == ["r2"], out
    assert "owed_after_publish" not in out


def test_the_ledger_path_reply_names_the_owed_post_publish_row(tmp_path, monkeypatch):
    sizing = "state/sizings/20260101-a.yaml"
    plan = "docs/plans/p2.md"
    root = tmp_path / "repo2"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        _git(args, root)
    for rel, text in (
        (".gitignore", "scratch/\n.coordinator-local/\n"), ("README.md", "seed\n"),
        (sizing, "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
                 "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
                 "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n"),
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    files = {
        plan: (
            f"---\ntitle: p\ndeliverable_id: dlv-alpha-aaaaaa\nsizing_object: {sizing}\nprime_exit_criterion:\n"
            "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
            "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n"
            "- id: C2\n  title: post-publish check\n  performer: em\n  disposition: open\n  body: |\n    live check\n```\n"
        ),
        f"{RUN_DIR_ROOT}/run1/commit-request.txt": render_marker(CommitRequest(
            chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id="dlv-alpha-aaaaaa", plan_path=plan,
        )) + "\n",
        f"{RUN_DIR_ROOT}/run1/manifest.json": json.dumps(StageManifest(
            run_dir=f"{RUN_DIR_ROOT}/run1", rows=(), review_declared_paths=(),
            marker_path=f"{RUN_DIR_ROOT}/run1/commit-request.txt",
            owed=(OwedRow(id="C2", reason="em-performed", detail=_PROOF),),
        ).to_json()),
        "run.mjs": f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/run1/manifest.json\n",
        "a.py": "a\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    rl.start(root, "run1", all_of_pm_ask=False)
    rl.bind(root, "run1", sizing)
    rl.revise(root, "run1", verbatim="and the box-slot measurement")
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    verdict = {"items": [
        {"id": "R1", "status": "met", "wired": True, "evidence": "a.py landed"},
        {"id": "R2", "status": "not_met", "withheld_by": "C2"},
    ]}
    out = terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": ["C2"], "inline_review": reviewed(),
         "session_id": _SID, "ledger_verdict": verdict},
        repo_root=root / ".git",
    )

    assert out["committed"] is True and "halted" not in out, out
    assert out["owed_after_publish"] == [{"id": "R2", "row": "C2", "command": _PROOF}]


def _blocked_fixture(reason, status="not_met", owed=None):
    item = {"id": "R2", "status": status}
    if owed is not None:
        item["owed_by"] = owed
    result = {"pass": False, "failures": [{"id": "R2", "reason": reason}], "open": [{"id": "R2", "reason": reason}]}
    return result, {"items": [item]}


@pytest.mark.parametrize("prefix", ["withheld_by", "awaiting_operator", "owed-after-publish"])
def test_a_blocked_chunk_open_row_is_dropped_from_failures_only_when_the_chunk_is_blocked(prefix):
    from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _land_em_blocked_rows

    result, verdict = _blocked_fixture(f"{prefix} C2")
    landed = _land_em_blocked_rows(result, verdict, ["C2"], None)
    assert landed["pass"] is True and landed["failures"] == []
    refused = _land_em_blocked_rows(result, verdict, ["C7"], None)
    assert refused["pass"] is False and [f["id"] for f in refused["failures"]] == ["R2"]


def test_an_owed_by_row_of_blocked_chunks_lists_open_as_owed_external_and_a_foreign_chunk_stays_a_failure():
    from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _land_em_blocked_rows

    verdict = {"items": [{"id": "R2", "status": "not_met", "owed_by": ["C2", "C3"]}]}
    result = {"pass": False, "failures": [{"id": "R2", "reason": "not met: x"}], "open": []}
    landed = _land_em_blocked_rows(result, verdict, ["C2", "C3"], None)
    assert landed["pass"] is True and landed["open"] == [{"id": "R2", "reason": "owed-external C2, C3"}]
    refused = _land_em_blocked_rows(result, verdict, ["C2"], None)
    assert refused["pass"] is False and refused["open"] == []
