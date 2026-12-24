"""review.prep slices a resumed run's own uncommitted declared writes against HEAD; a peer's pre-stage dirt stays out."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-resume"
FIRST = "ask-20261205T120000-aaaaaa"
RESUMED = "ask-20261205T123000-bbbbbb"
PLAN = "docs/plans/p.md"
OWN = "pkg/own.py"
PEER = "pkg/peer.py"
LINES = 100
OWN_LINE = "x_10 = 'OWN-PRIOR'"
PEER_LINE = "x_20 = 'PEER-DIRT'"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout


def _body(**edits: str) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    for key, text in edits.items():
        rows[int(key.split("_")[1]) - 1] = text
    return "\n".join(rows) + "\n"


def _manifest(rdir: Path, declared: list) -> None:
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"review_declared_paths": declared, "rows": [{"writes": declared}]}), encoding="utf-8"
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    files = {OWN: _body(), PEER: _body(), PLAN: "---\nplan_id: pln-test-1\n---\n\n# p\n"}
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / OWN).write_text(_body(x_10=OWN_LINE), encoding="utf-8", newline="\n")
    (tmp_path / PEER).write_text(_body(x_20=PEER_LINE), encoding="utf-8", newline="\n")
    _manifest(record_dir(tmp_path, FIRST), [OWN])
    resumed = record_dir(tmp_path, RESUMED)
    _manifest(resumed, [OWN, PEER])
    (resumed / "run.json").write_text(json.dumps({"resumed_from": FIRST}), encoding="utf-8", newline="\n")
    snap.write_snapshot(tmp_path, resumed)
    stub_own_write_claims(monkeypatch, SESSION)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "held_records", lambda root: [{"run_id": RESUMED, "session_id": SESSION, "minted_at": 0.0}])
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: False)
    monkeypatch.setattr(wrd, "_live_peer_run", lambda *a, **kw: False)
    return tmp_path


def _prep(repo: Path) -> dict:
    return rp._handler(
        {"run_id": RESUMED, "base": _git(repo, "rev-parse", "HEAD").strip(), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )


def test_resumed_run_unedited_lineage_dirt_is_sliced_against_head(repo: Path) -> None:
    reply = _prep(repo)

    assert reply["error"] is None, reply
    assert OWN in reply["reviewed_sha256"], reply
    text = Path(reply["whole_diff_path"]).read_text(encoding="utf-8")
    assert f"+{OWN_LINE}" in text


def test_pre_stage_views_skips_lineage_named_path_but_keeps_peer_dirt(repo: Path) -> None:
    views = rp._pre_stage_views(repo, RESUMED, [OWN, PEER])

    assert OWN not in views
    assert views[PEER] == _git(repo, "show", "HEAD:" + PEER).encode()


def test_run_without_lineage_still_treats_declared_prestage_dirt_as_no_delta(repo: Path) -> None:
    (record_dir(repo, RESUMED) / "run.json").write_text(json.dumps({}), encoding="utf-8", newline="\n")

    views = rp._pre_stage_views(repo, RESUMED, [OWN, PEER])

    assert set(views) == {OWN, PEER}
    assert views[OWN] == _git(repo, "show", "HEAD:" + OWN).encode()
