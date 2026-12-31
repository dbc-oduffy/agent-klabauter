"""Two runs share one file; run A's `dispatch.terminal_commit` lands only A's hunks while peer B is halted, re-armed to `resumed`, or closed.

Peer B edited one region of P and was halted (its hunk kept as a blob). Run A edits another region and
fires `terminal_commit` at default params. A's committed P blob must equal HEAD plus A's hunk only; B's
hunk stays in the worktree and lands in B's own later commit without reverting A's.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    ManifestRow,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.halted_run import STATUS_HALTED, STATUS_RESUMED
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.session import core as session_core
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SELF = "5e1f0000-0000-4000-8000-0000000000e2"
P = "pkg/shared.py"
LINES = 120
PEER_LINE = 5
OWN_LINE = 115
RUN_PEER = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 600))}-aaaaaa"
RUN_OWN = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-bbbbbb"
PEER_MARK = f"x_{PEER_LINE} = 'PEER-EDIT'"
OWN_MARK = f"x_{OWN_LINE} = 'OWN-EDIT'"


def _git(args, cwd: Path, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, check=True, input=data,
        **no_console_creationflags(),
    ).stdout.decode("utf-8").strip()


def _body(peer: bool = False, own: bool = False) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    if peer:
        rows[PEER_LINE - 1] = PEER_MARK
    if own:
        rows[OWN_LINE - 1] = OWN_MARK
    return "\n".join(rows) + "\n"


def _declare(root: Path, run_id: str, baseline: dict) -> Path:
    rdir = root / "state" / "warp" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{run_id}",
        rows=(ManifestRow(
            id="C1", agent_type="coordinator:executor", model="sonnet", brief_path="b.md",
            writes=(P,), wave=0,
        ),),
        review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt",
        write_baseline=baseline,
    )
    (rdir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    return rdir


def _peer_record(root: Path, seed: str, baseline: dict, status: str) -> None:
    rdir = _declare(root, RUN_PEER, baseline)
    (rdir / "run.json").write_text(json.dumps({"run_id": RUN_PEER}), encoding="utf-8")
    (rdir / "halted.json").write_text(
        json.dumps({
            "status": status, "run_base_sha": seed,
            "run_artifacts": {"withheld": {P: "halt-record-only"}},
        }),
        encoding="utf-8",
    )
    blob = _git(["hash-object", "-w", "--stdin"], root, data=_body(peer=True).encode("utf-8"))
    (rdir / "kept.json").write_text(
        json.dumps({"chunks": {"C1": {"paths": {P: blob}}}, "plan_gate": None}), encoding="utf-8"
    )


def _build(tmp_path: Path, monkeypatch, *, status: str, closed: bool = False) -> tuple:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "pkg").mkdir()
    (root / P).write_text(_body(), encoding="utf-8")
    (root / "pkg" / "other.py").write_text("q = 1\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    seed = _git(["rev-parse", "HEAD"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init(SELF, cwd=str(root))
    _peer_record(root, seed, wb.capture(root, [P]), status)
    journaled_write(root, RUN_PEER, P, _body(peer=True))
    baseline = wb.capture(root, [P])
    _declare(root, RUN_OWN, baseline)
    run_token.mint(root, RUN_OWN, "run.mjs", session_id=SELF)
    journaled_write(root, RUN_OWN, P, _body(peer=True, own=True))
    if closed:
        _git(
            ["commit", "-q", "--allow-empty", "-m", f"close peer checkpoint\n\nCheckpoint-Run-Closed: {seed}"],
            root,
        )
    return root, _git(["rev-parse", "HEAD"], root)


def _fire_own(root: Path) -> dict:
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t1", paths=(P,)),))
    marker = root / RUN_DIR_ROOT / RUN_OWN / "commit-request.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(render_marker(request) + "\n", encoding="utf-8")
    (root / "run.mjs").write_text(
        f"{ASK_MANIFEST_MARKER}state/warp/{RUN_OWN}/manifest.json\n", encoding="utf-8"
    )
    params = {
        "inline_review": reviewed(), "script_path": "run.mjs", "incomplete_chunks": [],
        "run_id": RUN_OWN, "session_id": SELF,
    }
    return terminal_commit._handler(params, repo_root=root / ".git")


@pytest.mark.parametrize(
    "status, closed",
    [
        pytest.param(STATUS_HALTED, False, id="peer-halted"),
        pytest.param(STATUS_RESUMED, False, id="peer-resumed-not-relaunched"),
        pytest.param(STATUS_RESUMED, True, id="peer-resumed-checkpoint-closed"),
    ],
)
def test_a_peer_sharing_a_file_never_bleeds_its_hunk_into_the_run_commit(tmp_path, monkeypatch, status, closed):
    root, before = _build(tmp_path, monkeypatch, status=status, closed=closed)

    out = _fire_own(root)

    head_p = _git(["show", f"HEAD:{P}"], root)
    assert PEER_MARK not in head_p, f"peer's hunk landed in HEAD:{P}: {out}"
    assert out.get("committed"), out
    assert head_p == _body(own=True).rstrip("\n"), "committed blob is not HEAD plus the run's hunk only"
    assert (root / P).read_text(encoding="utf-8") == _body(peer=True, own=True), "peer's hunk left the worktree"
    assert _git(["rev-parse", "HEAD"], root) != before


def test_the_peer_commit_then_carries_only_its_own_hunk(tmp_path, monkeypatch):
    root, _before = _build(tmp_path, monkeypatch, status=STATUS_RESUMED)
    assert _fire_own(root).get("committed")

    _git(["add", "--", P], root)
    _git(["commit", "-q", "-m", "peer lands its hunk"], root)

    assert _git(["show", f"HEAD:{P}"], root) == _body(peer=True, own=True).rstrip("\n")
    assert _git(["show", f"HEAD~1:{P}"], root) == _body(own=True).rstrip("\n")
