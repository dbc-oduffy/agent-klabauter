"""close-residue-check decides from the native census and the session start; older unclaimed dirt is retained."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_SCRIPT = Path(__file__).resolve().parents[1] / "close-residue-check.py"
_spec = importlib.util.spec_from_file_location("close_residue_check_census", _SCRIPT)
crc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = crc
_spec.loader.exec_module(crc)

FLOOR = 1_000_000.0
OLD = FLOOR - 10_000
NEW = FLOOR + 10_000


def _census(verdict: str, items=(), contested=(), reason=None):
    return lambda *_a: {"verdict": verdict, "items": list(items), "contested": list(contested), "reason": reason}


def _touch(repo: Path, name: str, mtime: float) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _git(repo: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _offer_down(_repo, _sid):
    return {"unanswered": "session.safe_commit_offer timed out"}


def _run(repo: Path, dirty: list[str], **kw) -> dict:
    args = dict(
        sole_em=True,
        get_dirty=lambda _r: dirty,
        get_engine=_offer_down,
        get_census=_census("not-applicable"),
        get_floor=lambda _r, _s: FLOOR,
        get_peer_claimed=lambda _r, _s: set(),
    )
    args.update(kw)
    return crc.evaluate(repo, "me", **args)


def test_older_dirt_with_claims_released_is_retained_and_does_not_refuse(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    verdict = _run(tmp_path, ["old.md"])
    assert verdict["refuse"] is False
    assert verdict["retained"] == ["old.md"]
    assert verdict["residue"] == []
    assert verdict["groups"] == []
    assert verdict["census"] == "not-applicable"
    assert "timed out" in verdict["offer_unanswered"]


def test_a_path_written_since_session_start_refuses_and_only_it_is_named(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    _touch(tmp_path, "mine.md", NEW)
    verdict = _run(tmp_path, ["mine.md", "old.md"])
    assert verdict["refuse"] is True
    assert verdict["residue"] == ["mine.md"]
    assert verdict["retained"] == ["old.md"]


def test_a_path_at_exactly_the_floor_is_the_sessions(tmp_path: Path) -> None:
    _touch(tmp_path, "edge.md", FLOOR)
    assert _run(tmp_path, ["edge.md"])["residue"] == ["edge.md"]


def test_a_deletion_refuses_because_its_age_cannot_be_proven(tmp_path: Path) -> None:
    verdict = _run(tmp_path, ["gone.md"])
    assert verdict["refuse"] is True
    assert verdict["residue"] == ["gone.md"]


def test_census_open_refuses_with_claims_held_and_lists_only_owned_items(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    verdict = _run(tmp_path, ["owned.py", "old.md"], get_census=_census("open", items=["owned.py"]))
    assert verdict["refuse"] is True
    assert verdict["reason"] == "owned-uncommitted"
    assert verdict["residue"] == ["owned.py"]


def test_census_open_refuses_even_with_live_peers(tmp_path: Path) -> None:
    seen: list = []

    def census(repo, sid, peer_claimed):
        seen.append(set(peer_claimed))
        return {"verdict": "open", "items": ["owned.py"], "contested": [], "reason": None}

    verdict = _run(
        tmp_path, ["owned.py"], sole_em=False, get_census=census, get_peer_claimed=lambda _r, _s: {"theirs.py"}
    )
    assert verdict["refuse"] is True
    assert seen == [{"theirs.py"}]


def test_live_peers_and_a_census_that_is_not_open_pass_as_before(tmp_path: Path) -> None:
    _touch(tmp_path, "new.md", NEW)
    verdict = _run(tmp_path, ["new.md"], sole_em=False, get_census=_census("clean", contested=["new.md"]))
    assert verdict["refuse"] is False
    assert verdict["reason"] == "peers-live"
    assert verdict["contested"] == ["new.md"]


def test_an_unreadable_census_refuses_a_sole_em_and_names_why(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    verdict = _run(
        tmp_path,
        ["old.md"],
        get_census=_census("indeterminate", reason="session claim read degraded"),
        get_engine=lambda _r, _s: {"groups": [], "own_paths": [], "mtime_orphans": []},
    )
    assert verdict["refuse"] is True
    assert verdict["reason"] == "census-unreadable"
    assert "session claim read degraded" in verdict["note"]


def test_an_unreadable_session_start_refuses_unclaimed_dirt_and_names_why(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    verdict = _run(tmp_path, ["old.md"], get_floor=lambda _r, _s: None)
    assert verdict["refuse"] is True
    assert verdict["residue"] == ["old.md"]
    assert "session start unreadable" in verdict["note"]


def test_an_unanswered_offer_never_decides_the_verdict(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    answered = _run(
        tmp_path,
        ["old.md"],
        get_engine=lambda _r, _s: {"groups": [], "own_paths": [], "mtime_orphans": [], "gitignore_candidates": []},
    )
    unanswered = _run(tmp_path, ["old.md"])
    assert answered["refuse"] is unanswered["refuse"] is False
    assert "offer_unanswered" not in answered
    assert "offer_unanswered" in unanswered


def test_old_adoption_groups_are_never_put_forward_but_recent_ones_are(tmp_path: Path) -> None:
    _touch(tmp_path, "docs/old.md", OLD)
    _touch(tmp_path, "docs/new.md", NEW)
    offer = {
        "groups": [{"paths": ["docs/old.md", "docs/new.md"], "message": "adopt docs"}],
        "own_paths": [],
        "mtime_orphans": [],
        "gitignore_candidates": [],
    }
    verdict = _run(tmp_path, ["docs/new.md", "docs/old.md"], get_engine=lambda _r, _s: offer)
    assert verdict["groups"] == [{"paths": ["docs/new.md"], "message": "adopt docs"}]
    assert verdict["reason"] == "groups-pending-commit"
    assert verdict["retained"] == ["docs/old.md"]


def test_the_offers_own_claimed_paths_and_mtime_orphans_refuse_whatever_their_age(tmp_path: Path) -> None:
    _touch(tmp_path, "claimed.py", OLD)
    _touch(tmp_path, "orphan.py", OLD)
    offer = {
        "groups": [{"paths": ["claimed.py"], "message": "session's own claimed paths"}],
        "own_paths": ["claimed.py"],
        "mtime_orphans": ["orphan.py"],
        "gitignore_candidates": [],
    }
    verdict = _run(tmp_path, ["claimed.py", "orphan.py"], get_engine=lambda _r, _s: offer)
    assert verdict["refuse"] is True
    assert verdict["residue"] == ["orphan.py"]
    assert verdict["groups"][0]["paths"] == ["claimed.py"]


def test_no_session_id_and_no_offer_keeps_the_dirty_tree_refusal(tmp_path: Path) -> None:
    _touch(tmp_path, "old.md", OLD)
    verdict = crc.evaluate(
        tmp_path, "", sole_em=True, get_dirty=lambda _r: ["old.md"], get_engine=_offer_down
    )
    assert verdict["refuse"] is True
    assert verdict["reason"] == "dirty-tree"
    assert verdict["residue"] == ["old.md"]


def test_the_census_reads_the_real_engine_and_a_missing_session_id_is_unreadable(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    assert crc.engine_census(tmp_path, "")["verdict"] == "unreadable"
    assert crc.engine_census(tmp_path, "no-such-session-0001")["verdict"] == "not-applicable"


def test_the_cli_exits_0_on_older_dirt_then_1_naming_only_the_file_the_session_wrote(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".coordinator-local/\n", encoding="utf-8")
    (repo / "tracked.md").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "tracked.md")
    _git(repo, "commit", "-q", "-m", "base")
    sid = "census-cli-0001"
    sdir = repo / ".coordinator-local" / "coordinator-sessions" / sid
    sdir.mkdir(parents=True)
    started = time.time() - 600
    (sdir / "started_at").write_text(
        datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), encoding="utf-8"
    )
    old = started - 86_400
    (repo / "tracked.md").write_text("older edit\n", encoding="utf-8")
    os.utime(repo / "tracked.md", (old, old))
    _touch(repo, "older-untracked.txt", old)
    env = {**os.environ, "PATH": os.path.dirname(shutil.which("git"))}
    env.pop("CLAUDE_SESSION_ID", None)
    cmd = [sys.executable, str(_SCRIPT), "--repo", str(repo), "--session-id", sid, "--sole-em", "yes"]

    first = subprocess.run(cmd, capture_output=True, text=True, env=env, encoding="utf-8")
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["retained"] == ["older-untracked.txt", "tracked.md"]

    (repo / "written-now.txt").write_text("x\n", encoding="utf-8")
    second = subprocess.run(cmd, capture_output=True, text=True, env=env, encoding="utf-8")
    assert second.returncode == 1, second.stderr
    out = json.loads(second.stdout)
    assert out["residue"] == ["written-now.txt"]
    assert out["retained"] == ["older-untracked.txt", "tracked.md"]
