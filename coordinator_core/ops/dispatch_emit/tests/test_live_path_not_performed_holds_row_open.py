"""A delivery note saying the live-path run was not performed holds its ledger item open."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    DELIVERY_NOTE_DIR,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _status(verdict):
    return {i["id"]: i["status"] for i in verdict["items"]}


def _verdict(*ids, status="met"):
    return {"items": [{"id": i, "status": status} for i in ids]}


def test_unit_named_statement_holds_that_item_not_met():
    verdict = _verdict("R1", "R2")
    got, reasons = tcl.live_path_not_performed_unmet(verdict, "- R1: live-path run not performed\n")
    assert _status(got) == {"R1": "not_met", "R2": "met"}
    assert got["items"][0]["wired"] is False
    assert "live-path run not performed" in got["items"][0]["remaining"][0]
    assert set(reasons) == {"R1"}
    assert verdict["items"][0]["status"] == "met"


def test_unit_unattributed_statement_holds_every_met_item():
    verdict = {"items": [
        {"id": "R1", "status": "met"}, {"id": "R2", "status": "post_commit"}, {"id": "R3", "status": "unmet"},
    ]}
    got, reasons = tcl.live_path_not_performed_unmet(verdict, "Live-path run was not performed.\n")
    assert _status(got) == {"R1": "not_met", "R2": "not_met", "R3": "unmet"}
    assert set(reasons) == {"R1", "R2"}


def test_unit_performed_record_leaves_met():
    verdict = _verdict("R1")
    got, reasons = tcl.live_path_not_performed_unmet(verdict, "live-path run performed: pytest passed\n")
    assert got is verdict and reasons == {}


def test_unit_later_performed_line_clears_the_hold():
    verdict = _verdict("R1", "R2")
    note = "R1: live-path run not performed\nR2: live-path run not performed\nR1: live-path run performed, passed\n"
    got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
    assert _status(got) == {"R1": "met", "R2": "not_met"}
    assert set(reasons) == {"R2"}


def test_unit_blockquoted_ask_is_not_a_statement():
    verdict = _verdict("R1")
    note = "> a delivery record that says the live-path run not performed holds its row open\n"
    got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
    assert got is verdict and reasons == {}


def test_unit_fenced_code_is_not_a_statement():
    verdict = _verdict("R1")
    note = "```\nlive-path run not performed\n```\n~~~\nR1 live-path run skipped\n~~~\n"
    got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
    assert got is verdict and reasons == {}


def test_unit_statement_after_a_closed_fence_still_holds():
    verdict = _verdict("R1")
    got, _ = tcl.live_path_not_performed_unmet(verdict, "```\nx\n```\nlive-path run skipped\n")
    assert _status(got) == {"R1": "not_met"}


def test_unit_no_statement_returns_same_object():
    verdict = _verdict("R1")
    assert tcl.live_path_not_performed_unmet(verdict, "all good\n") == (verdict, {})
    assert tcl.live_path_not_performed_unmet(verdict, "all good\n")[0] is verdict


def test_unit_never_raises_on_unreadable_inputs():
    for verdict, note in ((None, "live-path run not performed"), ({"items": "x"}, "x"), (_verdict("R1"), None),
                          ({"items": [None, 3]}, "live-path run not performed")):
        got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
        assert got is verdict and reasons == {}


def test_unit_existing_remaining_is_kept():
    verdict = {"items": [{"id": "R1", "status": "met", "remaining": ["x"]}]}
    got, _ = tcl.live_path_not_performed_unmet(verdict, "R1 live-path run not run\n")
    assert got["items"][0]["remaining"][0] == "x" and len(got["items"][0]["remaining"]) == 2


def test_unit_negated_skipped_is_not_a_hold():
    verdict = _verdict("R1")
    for note in ("R1: live-path run was performed, not skipped\n", "R1: live-path run performed, never skipped\n"):
        got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
        assert got is verdict and reasons == {}


def test_unit_phrasing_without_the_word_run_holds():
    got, reasons = tcl.live_path_not_performed_unmet(_verdict("R1"), "R1: live path not performed\n")
    assert _status(got) == {"R1": "not_met"} and set(reasons) == {"R1"}


def test_unit_gap_past_forty_characters_is_not_matched():
    note = "R1: live-path run " + "x" * 45 + " not performed\n"
    verdict = _verdict("R1")
    got, reasons = tcl.live_path_not_performed_unmet(verdict, note)
    assert got is verdict and reasons == {}


_SIZING = "state/sizings/2026-12/2026-12-11-x.yaml"
_PLAN = "docs/plans/p.md"
_RUN = "ask-20261211T000000-aaaaaa"
_NOTE = f"{DELIVERY_NOTE_DIR}/{_RUN}.md"
_PLAN_TEXT = f"""---
title: p
status: executing
plan_id: pln-x-123456
sizing_object: {_SIZING}
register_claims:
  sizing: {_SIZING}
  rows: ["R1"]
prime_exit_criterion:
  text: a.py exists
---

# Plan

## Tasks

```yaml plan-tasks
- id: C1
  title: t1
  change_kind: code-edit
  surface: a.py
  disposition: open
  deferred: false
```
"""
_REVIEWED = {
    "integration_stem": "pln-x-123456.review-wave-bookkeeping", "slices": 1, "fixes": 0,
    "plan_id": "pln-x-123456", "prep_sidecar": None, "wave_sidecar_paths": [],
    "wave_reviews": reviewed()["wave_reviews"],
    "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [], "slice_files": ["a.py"]},
    "delivery": {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0},
    "tests": {"status": "not_run", "run": 0, "failed": 0, "sidecar": None},
}
_VERDICT = {"items": [{
    "id": "R1", "status": "met", "wired": True, "evidence": "C1 report: wired and tested",
    "command": "git rev-parse --git-dir", "observed": ".git",
}]}


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def _sizing_text() -> str:
    head = (
        "schema: sizing-object\nintent: x\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: e\n"
    )
    row = {"id": "R1", "source_text": "ship the live path", "surface": "ui", "status": "open", "claimed_by": []}
    sources = [{"doc": "brief.md", "ref": "r@abc"}]
    return head + yaml.safe_dump({"requirement_register": {"sources": sources, "rows": [row]}}, sort_keys=False)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    for d in ("state/sizings/2026-12", "docs/plans", DELIVERY_NOTE_DIR):
        (root / d).mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / _SIZING).write_text(_sizing_text(), encoding="utf-8")
    (root / _PLAN).write_text(_PLAN_TEXT, encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "5e1f0000-0000-4000-8000-0000000000c4")
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    return root


def _fire(repo: Path, note: str, handler) -> dict:
    run_dir = repo / RUN_DIR_ROOT / _RUN
    run_dir.mkdir(parents=True)
    (repo / "a.py").write_text("a\n", encoding="utf-8")
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=("a.py",)),), plan_path=_PLAN)
    (run_dir / "commit-request.txt").write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{_RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{_RUN}/commit-request.txt",
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    (repo / "run.mjs").write_text(f"{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{_RUN}/manifest.json\n", encoding="utf-8")
    (repo / _NOTE).write_text(note, encoding="utf-8")
    rl.start(repo, _RUN, all_of_pm_ask=False)
    own_edit_journal.append(record_dir(repo, _RUN), "a.py", "write", "", "a\n")
    rl.bind(repo, _RUN, _SIZING)
    judged = {"status": "met", "observation": "obs", "sidecar": "j.md", "register_rows": [
        {"id": "R1", "claim": "this-plan", "status": "met", "wired": True, "surface": "ui",
         "observed_ref": "x.py::f", "command": "git rev-parse --git-dir", "observed": ".git"},
    ]}
    return handler(
        {"inline_review": {**_REVIEWED, "criterion": judged}, "script_path": "run.mjs", "run_id": _RUN, "incomplete_chunks": [],
         "session_id": "11111111-2222-3333-4444-555555555555",
         "ledger_verdict": json.loads(json.dumps(_VERDICT))},
        repo_root=repo / ".git",
    )


_HANDLERS = pytest.mark.parametrize("handler", [terminal_commit._handler, land_run._handler], ids=["terminal_commit", "land_run"])


@_HANDLERS
def test_e2e_note_saying_live_path_run_not_performed_holds_r1_and_closes_partial(repo, handler):
    out = _fire(repo, "# Delivery\n\n- R1: live-path run not performed\n", handler)

    assert out.get("committed") is True, out
    assert set(out["ledger_unmet"]) == {"R1"}, out
    assert out["close"]["outcome"] == "partial", out["close"]
    assert "R1" in " ".join(out["close"]["open_parts"]), out["close"]


@_HANDLERS
def test_e2e_note_recording_the_live_path_run_performed_closes_done(repo, handler):
    out = _fire(repo, "# Delivery\n\n- R1: live-path run performed: pytest -q passed\n", handler)

    assert out.get("committed") is True, out
    assert "ledger_unmet" not in out, out
    assert out["close"]["outcome"] == "done", out["close"]
