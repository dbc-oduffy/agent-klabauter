"""handoff.transition supersede admits an unclaimed baton a terminal run's run-baton.json names; any other unclaimed baton stays refused."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.handoff_transition as ht
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_BATON_FILE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261218T144400-aaaaaa"
BATON_REL = "state/handoffs/20261218-halt-spawned.md"
SUCCESSOR = "state/handoffs/20261218-successor.md"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=15,
        stdin=subprocess.DEVNULL, **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init")
    _git(r, "config", "commit.gpgsign", "false")
    (r / "README.md").write_text("init\n", encoding="utf-8")
    _git(r, "add", "README.md")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init")
    return r


def _baton(repo: Path, rel: str = BATON_REL) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\ntitle: "Halt spawned"\ncreated: 2026-12-18\nbranch: work/test/2026-12-18\nstatus: open\n'
        'category: uncategorized\nsummary: "A halt-spawned baton nobody claimed."\n'
        'predecessor: "none"\ndeployment_state: ready_to_fire\n---\n\n# Baton\n',
        encoding="utf-8",
    )
    return path


def _run_record(repo: Path, halted_status: str | None, baton: str = BATON_REL) -> None:
    rd = repo / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    (rd / RUN_BATON_FILE).write_text(json.dumps({"baton": baton}), encoding="utf-8")
    if halted_status:
        (rd / "halted.json").write_text(json.dumps({"status": halted_status, "run_id": RUN}), encoding="utf-8")


def _supersede(repo: Path, rel: str = BATON_REL) -> dict:
    params = {"verb": "supersede", "handoff_path": rel, "continued_into": SUCCESSOR}
    return asyncio.run(ht._handler(params, repo_root=repo / ".git"))


def _state(path: Path) -> str | None:
    from coordinator_core.frontmatter.primitives import read_fm_field, split_frontmatter

    return read_fm_field(split_frontmatter(path.read_text(encoding="utf-8")).fm_text, "deployment_state")


@pytest.mark.parametrize("status", ["landed", "closed", "superseded"])
def test_an_unclaimed_baton_named_by_a_terminal_run_supersedes(repo, status):
    _baton(repo)
    _baton(repo, SUCCESSOR)
    _run_record(repo, status)
    reply = _supersede(repo)
    assert reply["exit_code"] == 0, reply
    archived = repo / "archive" / "handoffs"
    moved = [p for p in archived.rglob("*halt-spawned*")] if archived.exists() else []
    live = repo / BATON_REL
    assert (_state(live) if live.exists() else _state(moved[0])) == "continued"


def test_an_unclaimed_baton_named_by_a_landed_run_stage_supersedes(repo):
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    _baton(repo)
    _baton(repo, SUCCESSOR)
    _run_record(repo, None)
    write_run_stage_at(repo / RECORD_DIR_ROOT / RUN, "landed")
    assert _supersede(repo)["exit_code"] == 0


def test_an_unclaimed_baton_named_by_no_run_still_refuses(repo):
    _baton(repo)
    reply = _supersede(repo)
    assert reply["exit_code"] == 1 and "was never claimed or shipped" in reply["error"]


def test_an_unclaimed_baton_named_only_by_a_live_run_still_refuses(repo):
    _baton(repo)
    _run_record(repo, "halted")
    reply = _supersede(repo)
    assert reply["exit_code"] == 1 and "was never claimed or shipped" in reply["error"]


def test_a_terminal_run_naming_another_baton_does_not_admit_this_one(repo):
    _baton(repo)
    _run_record(repo, "landed", baton="state/handoffs/other.md")
    assert _supersede(repo)["exit_code"] == 1
