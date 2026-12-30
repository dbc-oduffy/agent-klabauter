"""A run whose only unmet register rows are served by em_run installed-build proof rows passes
`land_run._ledger_gate` with those rows open, and `record_post_land_proofs` writes each as a typed
`post_land_proof` owed record with the row's acceptance command as `recheck`; a not_met row a code row serves
still refuses `ledger-unmet`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import owed_leg_queue
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
RECHECK = "coordinator-invoke dispatch.verify_installed '{}'"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _plan(proof_registers: str, code_registers: str = "[R1]") -> str:
    return (
        "---\ntitle: p\ndeliverable_id: dlv-alpha-aaaaaa\nsizing_object: " + SIZING + "\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C3\n  title: delivered code\n  writes: [a.py]\n  register_rows: {code_registers}\n  disposition: open\n  body: |\n    b\n"
        f"- id: C9\n  title: live proof\n  surface: bin/proof.py\n  writes: []\n  em_run: true\n  register_rows: {proof_registers}\n"
        "  disposition: open\n  acceptance: |\n    after reinstall on the installed build, run:\n"
        f"    {RECHECK}\n  body: |\n    run it\n```\n"
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    sizing = root / SIZING
    sizing.parent.mkdir(parents=True)
    sizing.write_text(
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\nem_analysis:\n  ask_source: relayed\n"
        "requirement_register:\n  sources:\n  - doc: state/sizings/20260101-a.yaml\n    ref: relayed ask\n  rows:\n"
        "  - id: R1\n    source_text: ship a.py\n    anchor: relayed\n    surface: internal\n    status: open\n    claimed_by: []\n"
        "  - id: R2\n    source_text: prove it live\n    anchor: relayed\n    surface: internal\n    status: open\n    claimed_by: []\n",
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    return root


def _gate(root: Path, verdict: dict, plan_text: str):
    return land_run._ledger_gate(
        root, rl.run_dir(root, RUN), verdict, None, (), {}, plan_text, {}, None, PLAN,
    )


def _verdict(r1: str, r2: str) -> dict:
    return {"items": [
        {"id": "R1", "status": r1, "evidence": "a.py written",
         **({"remaining": ["a.py half written"]} if r1 == "not_met" else {})},
        {"id": "R2", "status": r2, "remaining": ["live proof after reinstall"]},
    ]}


def test_a_run_whose_only_unmet_row_is_a_proof_row_passes_with_it_open(repo):
    refusal, _ledger, open_rows = _gate(repo, _verdict("met", "not_met"), _plan("[R2]"))
    assert refusal is None, refusal
    assert [r["id"] for r in open_rows] == ["R2"] and "C9" in open_rows[0]["reason"]


def test_a_not_met_row_a_code_row_serves_still_refuses(repo):
    refusal, _ledger, open_rows = _gate(repo, _verdict("not_met", "not_met"), _plan("[R2]"))
    assert refusal is not None and refusal["refused"] == "ledger-unmet" and open_rows == []


def test_a_row_served_by_both_a_proof_row_and_a_code_row_still_refuses(repo):
    refusal, _ledger, _open = _gate(repo, _verdict("met", "not_met"), _plan("[R2]", "[R1, R2]"))
    assert refusal is not None and refusal["refused"] == "ledger-unmet"


def test_a_plan_without_a_proof_row_still_refuses(repo):
    text = _plan("[R2]").replace("em_run: true", "em_run: false")
    refusal, _ledger, _open = _gate(repo, _verdict("met", "not_met"), text)
    assert refusal is not None and refusal["refused"] == "ledger-unmet"


def test_record_post_land_proofs_writes_a_typed_row_with_the_recheck(repo):
    proofs = [{"id": "C9", "recheck": RECHECK}]
    paths = land_run.record_post_land_proofs(repo, RUN, PLAN, proofs)
    assert [p.name for p in paths] == [f"{RUN}--C9-post-land-proof.yaml"]
    data = yaml.safe_load(paths[0].read_text(encoding="utf-8"))
    assert data["kind"] == "post_land_proof" and data["recheck"] == RECHECK and data["reason"] == "post-land-proof"
    assert "reinstall" in data["detail"]
    opened = owed_leg_queue.open_owed_legs(repo)
    assert any(r.get("kind") == "post_land_proof" and r.get("recheck") == RECHECK for r in opened)


def test_the_gate_passing_a_proof_only_run_writes_the_owed_record(repo):
    _gate(repo, _verdict("met", "not_met"), _plan("[R2]"))
    written = list((repo / "state" / "owed-legs").glob(f"{RUN}--C9-post-land-proof.yaml"))
    assert len(written) == 1
    assert yaml.safe_load(written[0].read_text(encoding="utf-8"))["recheck"] == RECHECK
