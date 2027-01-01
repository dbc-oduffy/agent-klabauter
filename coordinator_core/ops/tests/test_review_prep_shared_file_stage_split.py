"""review.prep freezes only the run's own hunks of a file a live sibling run also edits, with no own record.

The run recorded nothing for the path (no journal line, no blob); the stage snapshot and the sibling's own
journal are the evidence. Hunks written since stage that a peer's record claims are the peer's; the rest are the
run's. A snapshot-less run keeps the ``no own delta frozen`` halt.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import land_run, own_edit_journal, run_token
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261218T144029-d8c441"
PEER = "warp-2026-12-17-metahuman-sm6-render-gates-097782-20261217T170652-881f0d"
SESSION = "sess-stage-split"
SHARED = "pkg/src/cli.py"
NO_DELTA = "review.prep: no own delta frozen"


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _seed(n: int) -> list:
    return [f"line_{i:03d} = 'seed'" for i in range(1, n + 1)]


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lines: list, snapshot: bool = True) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / SHARED).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / SHARED).write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    (tmp_path / "docs/plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs/plans/p.md").write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    run_dir = record_dir(tmp_path, RUN)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"review_declared_paths": [SHARED]}), encoding="utf-8")
    if snapshot:
        assert snap.write_snapshot(tmp_path, run_dir) is not None
    peer_dir = record_dir(tmp_path, PEER)
    peer_dir.mkdir(parents=True, exist_ok=True)
    (peer_dir / "manifest.json").write_text(
        json.dumps({"review_declared_paths": [SHARED], "rows": [{"writes": [SHARED]}]}), encoding="utf-8"
    )
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == PEER)
    monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda root, rid, plan, paths: {SHARED: PEER})
    return tmp_path


def _peer_edit(repo: Path, old: str, new: str) -> None:
    own_edit_journal.append(record_dir(repo, PEER), SHARED, own_edit_journal.KIND_EDIT, old, new, run_id=PEER)


def _write(repo: Path, lines: list) -> None:
    (repo / SHARED).write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def _prep(repo: Path) -> dict:
    return rp._handler(
        {"run_id": RUN, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True,
         "plan_path": "docs/plans/p.md", "session_id": SESSION},
        repo,
    )


def _frozen(reply: dict) -> str:
    return "".join(Path(s["diff_path"]).read_text(encoding="utf-8") for s in reply["slices"])


def _interleaved(base: list, own: dict, peer: dict) -> list:
    lines = list(base)
    for idx, text in {**own, **peer}.items():
        lines[idx] = text
    return lines


def test_coarsely_interleaved_edits_freeze_only_the_own_hunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _seed(400)
    repo = _setup(tmp_path, monkeypatch, base)
    own = {0: "line_001 = 'own-a'", 2: "line_003 = 'own-b'", 396: "line_397 = 'own-c'"}
    peer = {1: "line_002 = 'peer-a'", 398: "line_399 = 'peer-b'", 399: "line_400 = 'peer-c'"}
    for idx, text in peer.items():
        _peer_edit(repo, base[idx], text)
    _write(repo, _interleaved(base, own, peer))

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply)
    assert all(f"+{t}" in frozen for t in own.values())
    assert not any(t in frozen for t in peer.values())
    assert not any(t in Path(reply["whole_diff_path"]).read_text(encoding="utf-8") for t in peer.values())


def test_finely_interleaved_edits_freeze_only_the_own_hunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _seed(30)
    repo = _setup(tmp_path, monkeypatch, base)
    own = {i: f"line_{i + 1:03d} = 'own-{i}'" for i in (2, 6, 10, 14)}
    peer = {i: f"line_{i + 1:03d} = 'peer-{i}'" for i in (4, 8, 12, 16)}
    for idx, text in peer.items():
        _peer_edit(repo, base[idx], text)
    _write(repo, _interleaved(base, own, peer))

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply)
    assert all(f"+{t}" in frozen for t in own.values())
    assert not any(t in frozen for t in peer.values())


def test_a_hunk_dirty_before_stage_is_not_the_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _seed(400)
    repo = _setup(tmp_path, monkeypatch, base, snapshot=False)
    pre = list(base)
    pre[399] = "line_400 = 'pre-stage-peer'"
    _write(repo, pre)
    snap.write_snapshot(repo, record_dir(repo, RUN))
    own = {0: "line_001 = 'own-a'", 2: "line_003 = 'own-b'"}
    _write(repo, _interleaved(pre, own, {}))

    reply = _prep(repo)

    assert reply["error"] is None, reply
    frozen = _frozen(reply)
    assert "+line_001 = 'own-a'" in frozen and "+line_003 = 'own-b'" in frozen
    assert "pre-stage-peer" not in frozen


def test_without_a_stage_snapshot_the_halt_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _seed(400)
    repo = _setup(tmp_path, monkeypatch, base, snapshot=False)
    _write(repo, _interleaved(base, {0: "line_001 = 'own-a'"}, {399: "line_400 = 'peer-c'"}))

    reply = _prep(repo)

    assert str(reply["error"]).startswith(NO_DELTA), reply
    assert SHARED in reply["unfrozen_paths"], reply


def test_every_hunk_claimed_by_the_peer_credits_the_run_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _seed(400)
    repo = _setup(tmp_path, monkeypatch, base)
    peer = {0: "line_001 = 'peer-a'", 399: "line_400 = 'peer-c'"}
    for idx, text in peer.items():
        _peer_edit(repo, base[idx], text)
    _write(repo, _interleaved(base, {}, peer))

    reply = _prep(repo)

    assert not any(t in _frozen(reply) for t in peer.values()) if reply["slices"] else True, reply
    assert reply["error"] is not None or reply["slices"] == [], reply
