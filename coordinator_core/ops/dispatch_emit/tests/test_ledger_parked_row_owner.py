"""A requirement whose only gap is a row held through ``workflow.revise park_rows`` lands open as ``withheld_by``.

`_ledger_gate`, called as `terminal_commit` calls it, reads the run chain's ``parked_rows.jsonl``: a ``not_met``
row withheld by a parked row passes and is listed open (never met), while an unparked owner or any other gap
still refuses ``ledger-unmet``. The parked entry stays in the file, so the held row stays resumable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import run_park_rows
from coordinator_core.ops.dispatch_emit.terminal_commit_ledger import (
    _BLOCKED_OPEN_PREFIXES,
    _ledger_gate,
    _requirement_trailers,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process

RUN = "run1"
SIZING = "state/sizings/20260101-a.yaml"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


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
        "premise:\n  provenance: read\n  evidence: fixture\npm_verbatims:\n- turn: 1\n  text: ship a.py\n",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    return root


def _park(root: Path, row: str) -> None:
    run_park_rows.record(rl.run_dir(root, RUN), [{"row": row, "reason": "needs a qualified build"}], "2026-12-16")


def _gate(root: Path, verdict: dict):
    return _ledger_gate(root, rl.run_dir(root, RUN), verdict, None, [], {}, None)


def _r1(**link) -> dict:
    return {"id": "R1", "status": "not_met", "remaining": ["C1: held delivery"], **link}


def test_a_row_withheld_by_a_parked_row_lands_open_and_stays_parked(repo):
    _park(repo, "C1")
    refusal, _ledger, open_rows = _gate(repo, {"items": [_r1(withheld_by="C1")]})
    assert refusal is None, refusal
    assert [(r["id"], r["reason"]) for r in open_rows] == [("R1", "withheld_by C1")]
    assert open_rows[0]["reason"].startswith(_BLOCKED_OPEN_PREFIXES)
    assert _requirement_trailers(open_rows) == ["Requirement-Open: R1 withheld_by C1"]
    assert run_park_rows.read_chain(repo, RUN) == {"C1": "needs a qualified build"}


def test_the_same_gap_with_no_parked_row_still_refuses(repo):
    refusal, _ledger, open_rows = _gate(repo, {"items": [_r1(withheld_by="C1")]})
    assert refusal is not None and refusal["refused"] == "ledger-unmet"
    assert open_rows == []


def test_a_row_withheld_by_an_unparked_row_still_refuses(repo):
    _park(repo, "C1")
    refusal, _ledger, _open = _gate(repo, {"items": [_r1(withheld_by="C9")]})
    assert refusal is not None and refusal["refused"] == "ledger-unmet"


def test_a_parked_owner_never_covers_a_second_row_with_its_own_gap(repo):
    _park(repo, "C1")
    rl.revise(repo, RUN, verbatim="and the second requirement")
    verdict = {"items": [
        _r1(withheld_by="C1"),
        {"id": "R2", "status": "not_met", "remaining": ["add the missing handler"]},
    ]}
    refusal, _ledger, open_rows = _gate(repo, verdict)
    assert refusal is not None and refusal["refused"] == "ledger-unmet"
    assert "R2" in [f["id"] for f in refusal["ledger_failures"]]
    assert open_rows == []
