"""An em_run post-publish proof row (code surface, no code writes) reaches the owed map from a real spine
read, and a verdict whose `remaining` names it without `owed_by` lands open as `owed-after-publish`; a gap
that is not an owed row still refuses `ledger-unmet`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, OwedRow
from coordinator_core.ops.dispatch_emit.spine_read import EM_OWNED_REASONS
from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import _ledger_gate
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

DLV = "dlv-alpha-aaaaaa"
RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"
PLAN = "docs/plans/p.md"
REMAINING = "C9 live proof on the installed build after publish (EM-performed after publish and restart)"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


PLAN_TEXT = (
    f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
    "  statement: done\n  falsifier:\n    how: pytest t.py::test_x -q\n    expected_when_true: passes\n---\n\n"
    "## Tasks\n\n```yaml plan-tasks\n"
    "- id: C3\n  title: delivered code\n  writes: [a.py]\n  register_rows: [R1]\n  disposition: open\n  body: |\n    b\n"
    "- id: C9\n  title: live proof\n  surface: bin/proof.py\n  writes: []\n  em_run: true\n  register_rows: [R1]\n"
    "  disposition: open\n  acceptance: run it after publish on the installed build\n  body: |\n    run it\n"
    "```\n"
)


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
    _write(
        root, SIZING,
        "schema: sizing-object\nintent: Test intent, verbatim.\nestimate:\n  tshirt: S\n  provisional: true\n"
        "route: spec-dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: routed\n"
        "premise:\n  provenance: read\n  evidence: fixture\nem_analysis:\n  ask_source: relayed\n"
        "requirement_register:\n  sources:\n  - doc: state/sizings/20260101-a.yaml\n    ref: relayed ask\n  rows:\n"
        "  - id: R1\n    source_text: ship a.py and prove it live\n    anchor: relayed\n    surface: internal\n"
        "    status: open\n    claimed_by: []\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(root, "a.py", "a\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    return root


def _owed(root: Path) -> dict:
    parse = ask_stage._parse_plan(root, root / PLAN, PLAN_TEXT)
    return rl.owed_rows(
        OwedRow(id=e["id"], reason=e["reason"], detail=e.get("detail") or "")
        for e in parse.exclusions
        if e.get("reason") in EM_OWNED_REASONS
    )


def _gate(root: Path, verdict: dict):
    return _ledger_gate(root, rl.run_dir(root, RUN), verdict, None, [], _owed(root), PLAN_TEXT)


def test_the_post_publish_proof_row_reaches_the_owed_map_as_after_publish(repo):
    owed = _owed(repo)
    assert list(owed) == ["C9"] and isinstance(owed["C9"], rl.AfterPublishCommand)


@pytest.mark.parametrize(
    "link",
    [{"owed_by": ["C9"]}, {"withheld_by": "C9"}, {}],
    ids=["owed_by", "withheld_by", "remaining_only"],
)
def test_a_row_whose_only_gap_is_the_post_publish_proof_lands_open(repo, link):
    verdict = {"items": [{"id": "R1", "status": "not_met", "remaining": [REMAINING], **link}]}
    refusal, _ledger, open_rows = _gate(repo, verdict)
    assert refusal is None, refusal
    assert [r["id"] for r in open_rows] == ["R1"] and open_rows[0]["reason"] == "owed-after-publish C9"


def test_a_gap_beyond_the_owed_row_still_refuses(repo):
    verdict = {"items": [{"id": "R1", "status": "not_met", "remaining": [REMAINING, "add the missing handler"]}]}
    refusal, _ledger, open_rows = _gate(repo, verdict)
    assert refusal is not None and refusal["refused"] == "ledger-unmet" and open_rows == []


def test_a_remaining_line_naming_no_owed_row_still_refuses(repo):
    verdict = {"items": [{"id": "R1", "status": "not_met", "remaining": ["C3 handler is missing, EM must check"]}]}
    refusal, _ledger, _open = _gate(repo, verdict)
    assert refusal is not None and refusal["refused"] == "ledger-unmet"


def test_a_row_served_by_code_and_the_proof_row_is_not_owed_by_the_proof_gate(repo):
    from coordinator_core.ops.dispatch_emit import land_run

    verdict = {"items": [{"id": "R1", "status": "not_met", "remaining": ["add the missing handler"]}]}
    refusal, _ledger, _open = land_run._ledger_gate(
        repo, rl.run_dir(repo, RUN), verdict, None, (), {}, PLAN_TEXT, {}, None, PLAN,
    )
    assert refusal is not None and refusal["refused"] == "ledger-unmet"


def test_a_remaining_line_naming_an_owed_row_without_an_em_mark_still_refuses(repo):
    verdict = {"items": [{"id": "R1", "status": "not_met", "remaining": ["C9 handler is missing"]}]}
    refusal, _ledger, _open = _gate(repo, verdict)
    assert refusal is not None and refusal["refused"] == "ledger-unmet"
