"""dispatch.record_halted_run_landed on a run a refire superseded: recordable only when every successor in the chain is dead."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OLD = "warp-2026-12-10-x-7e8b17-20261210T172451-3055ec"
NEW = "warp-2026-12-10-x-7e8b17-20261210T174241-7573a7"
NEWER = "warp-2026-12-10-x-7e8b17-20261210T180000-aaaaaa"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo), check=True, capture_output=True, text=True, env=dict(os.environ), **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _stub_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)


def _superseded(root: Path, successor: str, prior: str = "halted") -> None:
    rd = root / "state" / "warp" / OLD
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(json.dumps({
        "status": "superseded", "halted": "ledger-check", "sizing_rel": None,
        "run_artifacts": {"withheld": {"w.md": "evicted-parked"}},
        "superseded_evidence": {
            "kind": "superseded-by-refire", "at": "2026-12-10T17:42:40+00:00", "kept_credit": False,
            "prior_status": prior, "successor": successor,
        },
    }), encoding="utf-8")


def _shell(root: Path, name: str, stage: str = "minted") -> Path:
    rd = root / "state" / "warp" / name
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    return rd


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "w.md").write_text("w", encoding="utf-8")
    _git(tmp_path, "add", "--", "w.md")
    _git(tmp_path, "commit", "-q", "-m", "w")
    return tmp_path


def _land(repo: Path) -> dict:
    return op._handler({"run_id": OLD, "sha": _git(repo, "rev-parse", "HEAD")}, repo)


def test_a_run_superseded_only_by_a_dead_refire_is_recorded_landed(repo):
    _superseded(repo, NEW)
    new_dir = _shell(repo, NEW)
    out = _land(repo)
    assert out["ok"] is True and out["written"] is True
    assert out["retired_successors"] == [NEW]
    assert hr._read(repo / "state" / "warp" / OLD)["status"] == "landed"
    dead = hr._read(new_dir)
    assert dead["status"] == "superseded" and dead["superseded_by"] == OLD


def test_a_chain_of_dead_refires_is_followed(repo):
    _superseded(repo, NEW)
    mid = _shell(repo, NEW)
    (mid / "halted.json").write_text(json.dumps({
        "status": "superseded", "superseded_evidence": {
            "kind": "superseded-by-refire", "prior_status": "halted", "successor": NEWER, "at": "t", "kept_credit": False,
        },
    }), encoding="utf-8")
    _shell(repo, NEWER)
    out = _land(repo)
    assert out["ok"] is True and out["retired_successors"] == [NEWER]
    assert hr._read(mid)["superseded_evidence"]["kind"] == "superseded-by-refire"


@pytest.mark.parametrize("successor_marker", ["halted", "landed", "resumed"])
def test_a_successor_with_a_record_still_refuses(repo, successor_marker):
    _superseded(repo, NEW)
    (_shell(repo, NEW, "halted") / "halted.json").write_text(json.dumps({"status": successor_marker}), encoding="utf-8")
    out = _land(repo)
    assert out.get("ok") is not True and "superseded" in out["error"]
    assert hr._read(repo / "state" / "warp" / OLD)["status"] == "superseded"


def test_a_successor_with_a_sibling_status_refuses(repo):
    _superseded(repo, NEW)
    _shell(repo, NEW)
    status = repo / "scratch" / "warp" / NEW / "sibling-status.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"status": "running"}), encoding="utf-8")
    out = _land(repo)
    assert out.get("ok") is not True and "superseded" in out["error"]
    assert hr._read(repo / "state" / "warp" / OLD)["status"] == "superseded"


def test_a_successor_with_a_live_token_refuses(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_token

    _superseded(repo, NEW)
    _shell(repo, NEW)
    monkeypatch.setattr(run_token, "is_live", lambda root, run_id: run_id == NEW)
    out = _land(repo)
    assert out.get("ok") is not True and "superseded" in out["error"]


def test_a_supersede_that_is_not_a_refire_close_still_refuses(repo):
    _superseded(repo, NEW)
    _shell(repo, NEW)
    path = repo / "state" / "warp" / OLD / "halted.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["superseded_evidence"]["kind"] = "superseded-by-successor"
    path.write_text(json.dumps(doc), encoding="utf-8")
    out = _land(repo)
    assert out.get("ok") is not True and "superseded" in out["error"]


def _live_token(monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, "is_live", lambda root, run_id: run_id == NEW)


def _stamp(rd: Path, age_s: float) -> None:
    import time
    from datetime import datetime, timezone

    seen = datetime.fromtimestamp(time.time() - age_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (rd / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "plan_started_at": seen, "last_activity_at": seen}), encoding="utf-8",
    )


def test_an_idle_minted_successor_with_an_unclaimed_token_is_dead(repo, monkeypatch):
    _superseded(repo, NEW)
    _stamp(_shell(repo, NEW), 3 * 3600)
    _live_token(monkeypatch)
    out = _land(repo)
    assert out["ok"] is True and out["retired_successors"] == [NEW]


def test_a_recently_active_minted_successor_with_a_token_still_refuses(repo, monkeypatch):
    _superseded(repo, NEW)
    _stamp(_shell(repo, NEW), 60)
    _live_token(monkeypatch)
    out = _land(repo)
    assert out.get("ok") is not True and "superseded" in out["error"]
