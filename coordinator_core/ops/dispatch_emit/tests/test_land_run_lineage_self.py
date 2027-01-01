"""Through the `dispatch.land_run` halt leg, a run's path claimed by a compacted predecessor session of the same EM
lands as product, and a path claimed by an unrelated session is still withheld peer-held."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_v2
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run_halt
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.session import claims as session_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-dddddd"
REC = f"{RECORD_DIR_ROOT}/{RUN}"
PRED = "801757db-f159-4a3e-a524-df7c23bcacf5"
OWN = "d0b591a0-cf5a-4ec5-a326-e3503f3165a6"
STRANGER = "99999999-aaaa-bbbb-cccc-dddddddddddd"
LINEAGE_PY = "pkg/lineage_claimed.py"
STRANGER_PY = "pkg/stranger_claimed.py"
HALT = {"halted": "review_blocked", "blocker": "failing_test", "failing": ["pkg/tests/test_x.py::test_x"]}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


class _Lookup(dict):
    recorded_kind: dict = {}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.example")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _write(tmp_path, "README.md", "seed\n")
    _write(tmp_path, LINEAGE_PY, "A = 0\n")
    _write(tmp_path, STRANGER_PY, "B = 0\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    _write(tmp_path, "state/handoffs/baton-x.md", f"---\nauthoring_session: {PRED}\npredecessor: none\n---\nbody\n")
    baseline = {p: _git(tmp_path, "rev-parse", f"HEAD:{p}").strip() for p in (LINEAGE_PY, STRANGER_PY)}
    _write(tmp_path, f"{REC}/ask.md", "ask\n")
    _write(tmp_path, f"{REC}/run.json", json.dumps({}))
    _write(tmp_path, f"{REC}/manifest.json", json.dumps({
        "rows": [], "write_baseline": baseline, "review_declared_paths": [LINEAGE_PY, STRANGER_PY],
    }))
    _write(tmp_path, "reports/C1.md", "DONE: C1\n")
    _write(tmp_path, "reports/C2.md", "DONE: C2\n")
    chunks = (
        ChunkCommit(id="C1", title="C1", paths=(LINEAGE_PY,), report="reports/C1.md"),
        ChunkCommit(id="C2", title="C2", paths=(STRANGER_PY,), report="reports/C2.md"),
    )
    _write(tmp_path, "run.mjs", render_marker(CommitRequest(chunks=chunks, session_id=None, repo_root=None, plan_path=None)) + "\n")
    _write(tmp_path, LINEAGE_PY, "A = 1\n")
    _write(tmp_path, STRANGER_PY, "B = 1\n")

    result = _Lookup({LINEAGE_PY: [PRED], STRANGER_PY: [STRANGER]})
    monkeypatch.setattr(commit_v2.session_claim_index, "lookup", lambda paths, cwd=None: result)
    monkeypatch.setattr(commit_v2.session_liveness, "session_live", lambda sid, cwd: True)
    monkeypatch.setattr(commit_v2.session_liveness, "session_abandoned", lambda sid, cwd: False)
    monkeypatch.setattr(
        session_claims, "list_claims_by_session_checked",
        lambda sid, cwd=None, classes=None: (([("handoff-claims", "baton-x.md")] if sid == OWN else []), []),
    )
    return tmp_path


def _land(root: Path) -> dict:
    params = {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: HALT, "session_id": OWN,
              "incomplete_chunks": []}
    return land_run_halt.land(root, root, params)


def test_a_predecessor_session_claim_lands_and_an_unrelated_claim_is_withheld(repo):
    out = _land(repo)

    assert out["committed"] is True, out
    landed = set(_git(repo, "show", "--name-only", "--format=", out["sha"]).split())
    assert LINEAGE_PY in landed, out
    assert STRANGER_PY not in landed, out
    assert out["withheld"][STRANGER_PY] == land_run_halt.PEER_HELD
    assert LINEAGE_PY not in out["withheld"], out
