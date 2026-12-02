"""Two PM-word register rows owed only by one after-publish em-performed row land the code open: the gate
passes, each row lists `owed-after-publish <id>`, and each becomes a Requirement-Open trailer."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import completion_receipt as cr
from coordinator_core.ops.dispatch_emit import land_run, terminal_commit
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import terminal_commit_ledger as tcl
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, OwedRow, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
DETAIL = "publish, then run the live firing"
_REVIEWED = reviewed()
_SID = "11111111-2222-3333-4444-555555555555"
_OWED = (OwedRow(id="C5", reason="em-performed", detail=DETAIL),)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _ledger():
    return rl.Ledger(
        (rl.Item("R1", "a", "pm", "t", "ask"), rl.Item("T27", "b", "pm", "t", "ask"), rl.Item("R2", "c", "pm", "t", "ask")),
        False,
    )


def _verdict(**owed):
    return {"items": [
        {"id": "R1", "status": "met", "wired": True},
        {"id": "T27", "status": "not_met", **owed},
        {"id": "R2", "status": "not_met", **owed},
    ]}


_SHAPES = [
    pytest.param({"owed_by": ["C5"]}, id="owed_by"),
    pytest.param({"withheld_by": "C5"}, id="withheld_by"),
    pytest.param({"remaining": ["C5: EM-performed live firing; the only undelivered part"]}, id="remaining"),
]


@pytest.mark.parametrize("owed", _SHAPES)
def test_gate_passes_two_rows_owed_by_one_after_publish_row(owed):
    verdict = _verdict(**owed)
    operator = rl.owed_rows(_OWED)
    result = tcl._land_em_blocked_rows(rl.judge(_ledger(), verdict, operator=operator), verdict, [], operator)
    assert result["pass"] is True and result["failures"] == []
    assert [o["reason"] for o in result["open"]] == ["owed-after-publish C5"] * 2
    assert [o["id"] for o in result["open"]] == ["T27", "R2"]
    assert tcl._requirement_trailers(result["open"]) == [
        "Requirement-Open: T27 owed-after-publish C5", "Requirement-Open: R2 owed-after-publish C5",
    ]


def test_a_row_owed_by_a_chunk_that_is_not_owed_still_fails():
    verdict = {"items": [
        {"id": "R1", "status": "met", "wired": True},
        {"id": "T27", "status": "not_met", "owed_by": ["C5"]},
        {"id": "R2", "status": "not_met", "owed_by": ["C9"]},
    ]}
    operator = rl.owed_rows(_OWED)
    result = tcl._land_em_blocked_rows(rl.judge(_ledger(), verdict, operator=operator), verdict, [], operator)
    assert result["pass"] is False
    assert [f["id"] for f in result["failures"]] == ["R2"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n"
        "- turn: 2\n  text: and prove it live\n- turn: 3\n  text: and measure the box slot\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n"
        "- id: C5\n  title: live firing\n  performer: em\n  disposition: open\n  body: |\n    live check\n```\n",
    )
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", owed=_OWED,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    _write(root, "a.py", "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    monkeypatch.setattr(cr, "_actual_loe", lambda r, s: "S")
    monkeypatch.setattr(
        "coordinator_core.session.claims.list_claims_by_session_checked", lambda sid, cwd=None, classes=None: ([], [])
    )
    return root


@pytest.mark.parametrize("handler", [land_run._handler, terminal_commit._handler], ids=["land_run", "terminal_commit"])
@pytest.mark.parametrize("owed", _SHAPES)
def test_terminal_commit_lands_two_rows_owed_by_one_after_publish_row(repo, handler, owed):
    ids = [i.id for i in rl.read_ledger(repo, repo / RUN_DIR_ROOT / RUN).items]
    assert len(ids) == 3, ids
    verdict = {"items": [
        {"id": ids[0], "status": "met", "wired": True, "evidence": "a.py"},
        *({"id": i, "status": "not_met", **owed} for i in ids[1:]),
    ]}
    params = {
        "script_path": "run.mjs", "incomplete_chunks": ["C5"], "inline_review": _REVIEWED,
        "session_id": _SID, "ledger_verdict": verdict,
    }
    out = handler(params, repo_root=repo / ".git")
    assert out["committed"] is True, out
    assert out.get("refused") != "ledger-unmet"
    trailers = _git(repo, "log", "-1", "--format=%(trailers:key=Requirement-Open,valueonly)", out["sha"]).split("\n")
    assert [t for t in trailers if t.strip()] == [f"{i} owed-after-publish C5" for i in ids[1:]]
