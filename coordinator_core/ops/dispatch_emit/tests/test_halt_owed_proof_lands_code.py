"""A `criterion_not_met` halt whose only unmet row is an installed-build `em_run` proof row lands the run's
reviewed product through `land_run_halt.land` and owes the proof row; a halt with any other blocker parks
the product as before. The composed halt-commit params carry the `run_outcome` that branch reads."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, land_run_halt, owed_leg_queue
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests.conftest import records_commit_sha

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-dddddd"
REC = f"{RECORD_DIR_ROOT}/{RUN}"
PLAN = "docs/plans/p.md"
DONE_PY = "pkg/done_chunk.py"
RECHECK = "coordinator-invoke dispatch.land_run '{}'"
GREEN = {"inline_review": {"verdict": "pass"}, "incomplete_chunks": []}
HALT = {"halted": "criterion_not_met", "plan": PLAN, "items": [{"id": "R1", "status": "not_met"}]}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _plan(extra_code_row: bool) -> str:
    rows = (
        "- id: C1\n  title: code\n  writes: [pkg/done_chunk.py]\n  register_rows: [R1]\n  disposition: open\n  body: |\n    b\n"
        "- id: C2\n  title: live proof\n  surface: bin/proof.py\n  writes: []\n  em_run: true\n  register_rows: [R1]\n"
        f"  disposition: open\n  acceptance: |\n    on the installed build, run:\n    {RECHECK}\n  body: |\n    run it\n"
    )
    if extra_code_row:
        rows += "- id: C3\n  title: more code\n  writes: [pkg/open.py]\n  register_rows: [R1]\n  disposition: open\n  body: |\n    b\n"
    return f"---\ntitle: p\n---\n\n## Tasks\n\n```yaml plan-tasks\n{rows}```\n"


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "README.md", "seed\n")
    _write(tmp_path, DONE_PY, "VALUE = 0\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def _stage_run(root: Path, *, extra_code_row: bool, run_outcome: dict) -> dict:
    _write(root, PLAN, _plan(extra_code_row))
    _write(root, "reports/C1.md", "DONE: C1\n")
    chunks = [ChunkCommit(id="C1", title="C1", paths=(DONE_PY,), report="reports/C1.md")]
    if extra_code_row:
        _write(root, "reports/C3.md", "PARTIAL: C3\n")
        chunks.append(ChunkCommit(id="C3", title="C3", paths=("pkg/open.py",), report="reports/C3.md"))
    _write(root, "run.mjs", render_marker(CommitRequest(chunks=tuple(chunks), session_id=None, repo_root=None, plan_path=None)) + "\n")
    _write(root, f"{REC}/ask.md", "ask\n")
    _write(root, f"{REC}/run.json", json.dumps({}))
    baseline = {DONE_PY: _git(root, "rev-parse", f"HEAD:{DONE_PY}").strip()}
    _write(root, f"{REC}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))
    _write(root, DONE_PY, "VALUE = 1\n")
    params = {
        "script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: dict(HALT), "run_outcome": run_outcome,
        "incomplete_chunks": ["C3"] if extra_code_row else [],
    }
    return params


def test_only_an_installed_build_proof_row_unmet_lands_the_product_and_owes_the_row(repo):
    params = _stage_run(repo, extra_code_row=False, run_outcome=GREEN)

    out = land_run_halt.land(repo, repo, params)

    assert out["committed"] is True, out
    assert DONE_PY in _git(repo, "show", "--name-only", "--format=", out["sha"]).split()
    assert out.get("withheld", {}).get(DONE_PY) is None
    assert out["owed_post_land_proofs"] == ["C2"]
    assert [r.get("recheck") for r in owed_leg_queue.open_owed_legs(repo) if r.get("kind") == "post_land_proof"] == [
        RECHECK
    ]
    marker = json.loads((repo / REC / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == "criterion_not_met"
    assert (repo / DONE_PY).read_text(encoding="utf-8") == "VALUE = 1\n"


def test_a_blocking_row_an_unfinished_code_row_serves_still_parks_the_product(repo):
    params = _stage_run(repo, extra_code_row=True, run_outcome=GREEN)

    out = land_run_halt.land(repo, repo, params)

    sha = records_commit_sha(out)
    assert DONE_PY not in _git(repo, "show", "--name-only", "--format=", sha).split()
    assert out["withheld"][DONE_PY] in {land_run_halt.HALT_RECORD_ONLY, "evicted-parked"}
    assert "owed_post_land_proofs" not in out
    assert not [r for r in owed_leg_queue.open_owed_legs(repo) if r.get("kind") == "post_land_proof"]


def test_a_red_review_parks_the_product_even_when_only_the_proof_row_is_unmet(repo):
    red = {"inline_review": {"verdict": "block"}, "incomplete_chunks": []}
    params = _stage_run(repo, extra_code_row=False, run_outcome=red)

    out = land_run_halt.land(repo, repo, params)

    sha = records_commit_sha(out)
    assert DONE_PY not in _git(repo, "show", "--name-only", "--format=", sha).split()
    assert "owed_post_land_proofs" not in out


def test_the_composed_halt_commit_params_carry_run_outcome_for_a_criterion_halt(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "params_writer_bound", lambda *_a, **_k: True)
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True, **REVIEW_KW,
    )
    fn = script[script.index("async function _commitHaltRecord()"):].split("\n", 1)[0]
    assert "_haltRunOutcome" in fn and "'criterion_not_met'" in fn
    decl = script.index("const _haltRunOutcome=")
    assert decl < script.index("_haltCommit=await _commitHaltRecord()")
