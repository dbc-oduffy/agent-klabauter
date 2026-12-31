"""Live path: `dispatch.land_run` lands a run whose only register row is `post_landing` with the row owed on
the landed sha, and `ledger.post_serve_verdict` reopens it, or refuses to discharge it from an unpublished
engine. Both ops run as `coordinator/bin/coordinator-invoke.py` subprocesses against a tmp git repo."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
SESSION = "11111111-2222-3333-4444-555555555555"
ENGINE_ROOT = Path(__file__).resolve().parents[4]
INVOKE = ENGINE_ROOT / "coordinator" / "bin" / "coordinator-invoke.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _invoke(repo: Path, op: str, params: dict) -> dict:
    """The JSON-RPC `result` of `coordinator-invoke <op>` against `repo`; the op's own refusal stays in-band."""
    env = {
        **os.environ,
        "COORDINATOR_ENGINE_ROOT": str(ENGINE_ROOT),
        "OMP_NUM_THREADS": "6", "MKL_NUM_THREADS": "6", "OPENBLAS_NUM_THREADS": "6",
        "NUMEXPR_NUM_THREADS": "6", "VECLIB_MAXIMUM_THREADS": "6",
    }
    proc = subprocess.run(
        [sys.executable, str(INVOKE), op, "--params-file", "-", "--repo", str(repo), "--allow-unstamped-dispatch"],
        input=json.dumps(params), capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(repo),
        timeout=300, **no_console_creationflags(),
    )
    start = proc.stdout.find("{")
    assert start >= 0, f"{op}: no JSON on stdout: {proc.stdout!r} stderr: {proc.stderr[-2000:]!r}"
    envelope = json.JSONDecoder().raw_decode(proc.stdout[start:])[0]
    assert "result" in envelope, f"{op}: {envelope} stderr: {proc.stderr[-2000:]!r}"
    return envelope["result"]


def _row(repo: Path) -> dict:
    doc = yaml.safe_load((repo / SIZING).read_text(encoding="utf-8"))
    rows = doc["requirement_register"]["rows"]
    assert [r["id"] for r in rows] == ["R1"], rows
    return rows[0]


def _rollup_met(repo: Path) -> int:
    doc = yaml.safe_load((repo / SIZING).read_text(encoding="utf-8"))
    return int(doc["requirement_register"]["rollup"]["met"])


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _write(root, ".gitignore", "scratch/\n.coordinator-local/\n")
    _write(root, "README.md", "seed\n")
    _write(root, "archive/.gitkeep", "")
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(
        root, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n  body: |\n    b\n```\n",
    )
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt",
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, "run.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    journaled_write(root, RUN, "a.py", "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    rl.revise(root, RUN, post_landing=["R1"])
    return root


def _land(repo: Path, **verdict) -> dict:
    return _invoke(repo, "dispatch.land_run", {
        "script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "session_id": SESSION,
        "ledger_verdict": {"items": [{"id": "R1", **(verdict or {"status": "post_commit", "post_commit_acts": ["commit"]})}]},
    })


def _open_proof_items(repo: Path) -> list[dict]:
    from coordinator_core.ops.dispatch_emit import owed_leg_queue

    directory = repo / owed_leg_queue.OWED_LEGS_DIR
    records = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.yaml"))] if directory.is_dir() else []
    return [r for r in records if r.get("id") == "R1-post-land-proof" and r.get("status") != "discharged"]


def test_a_post_landing_row_lands_owed_on_the_landed_sha_never_met(repo):
    out = _land(repo)

    assert out["committed"] is True, out
    sha = out["sha"]
    assert {"row": "R1", "sha": sha}.items() <= out["owed_post_landing"][0].items(), out["owed_post_landing"]
    row = _row(repo)
    assert row["status"] == "partial"
    assert row["owed"]["sha"] == sha
    assert _rollup_met(repo) == 0
    assert "met_by" not in row or "post-serve" not in " ".join(row["met_by"])
    assert len(_open_proof_items(repo)) == 1


def test_a_post_landing_row_judged_not_met_does_not_land(repo):
    with pytest.raises(AssertionError, match="ledger-unmet"):
        _land(repo, status="not_met", remaining=["a.py crashes"])

    assert "owed" not in _row(repo)
    assert _open_proof_items(repo) == []


def test_a_row_served_by_a_plan_proof_row_is_owed_once_under_the_proof_row(repo):
    plan = (repo / PLAN).read_text(encoding="utf-8")
    proof = (
        "- id: C2\n  title: canary\n  disposition: open\n  em_run: true\n  register_rows: [R1]\n"
        "  acceptance: python canary.py against the build the daemon is serving\n  body: |\n    b\n"
    )
    _write(repo, PLAN, plan.replace("    b\n```\n", "    b\n" + proof + "```\n"))

    out = _land(repo)

    assert out["committed"] is True, out
    assert [i["row"] for i in out["owed_post_landing"]] == ["C2"], out["owed_post_landing"]
    assert _row(repo)["owed"]["sha"] == out["sha"]


def test_a_discharged_verdict_from_an_unpublished_engine_is_refused_and_writes_nothing(repo):
    sha = _land(repo)["sha"]
    before = (repo / SIZING).read_bytes()
    out = _invoke(repo, "ledger.post_serve_verdict", {
        "sizing": SIZING, "row_id": "R1", "verdict": "discharged", "sha": sha, "evidence": "canary green on the served build",
    })

    assert "status" not in out, out
    assert "served build contains" in out["error"] and sha in out["error"], out
    assert (repo / SIZING).read_bytes() == before
    assert len(_open_proof_items(repo)) == 1


def test_a_reopened_post_serve_verdict_reopens_the_row_and_clears_owed(repo):
    sha = _land(repo)["sha"]
    out = _invoke(repo, "ledger.post_serve_verdict", {
        "sizing": SIZING, "row_id": "R1", "verdict": "reopened", "sha": sha, "evidence": "canary red on the served build",
    })

    assert out["status"] == "reopened", out
    row = _row(repo)
    assert row["status"] == "open"
    assert "owed" not in row
    assert row["post_serve"]["verdict"] == "reopened"
    assert _open_proof_items(repo) == []


def test_a_verdict_on_a_row_that_was_never_landed_owed_refuses_and_writes_nothing(repo):
    before = (repo / SIZING).read_text(encoding="utf-8")
    out = _invoke(repo, "ledger.post_serve_verdict", {
        "sizing": SIZING, "row_id": "R1", "verdict": "discharged", "sha": "0" * 40, "evidence": "no landing yet",
    })

    assert "error" in out, out
    assert (repo / SIZING).read_text(encoding="utf-8") == before
