"""review.reverify on a run whose whole footprint lies in a registered sibling repo: the touched tests run in the owner root."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops.dispatch_emit import foreign_footprint, review_edit_source, review_edits
from coordinator_core.session.machinery_paths import share_dir

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "sess-own"
PREFIX = "prep-ff"
BASE = "abc1234"
GUARD = "hooks/guard.py"
TEST = "tests/test_guard.py"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_body: str, files=(GUARD, TEST)):
    """A home repo with a snapshot naming repo-relative ``files`` that exist only in a sibling repo."""
    home = tmp_path / "home"
    owner = tmp_path / "owner"
    home.mkdir()
    bodies = {GUARD: b"VALUE = 1\n", TEST: test_body.encode()}
    for rel in files:
        target = owner / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bodies[rel])
    snap = Path(share_dir(str(home), SESSION)) / f"{PREFIX}.pre-review"
    snap.mkdir(parents=True)
    for rel in files:
        (snap / _sha(bodies[rel])).write_bytes(bodies[rel])
    (snap / "manifest.json").write_text(
        json.dumps({
            "base": BASE, "recorded_at": "2026-12-12T00:00:00Z", "paths": list(files),
            "files": {rel: _sha(bodies[rel]) for rel in files},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(review_edits, "review_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(review_edit_source, "session_agent_writes", lambda *_a, **_k: {})
    monkeypatch.setattr(rr, "declare_write", lambda _p: None)
    monkeypatch.setattr(foreign_footprint, "registered_repo_roots", lambda: {"owner": str(owner)})
    monkeypatch.setattr(rr, "_owner_python", lambda *_a: sys.executable)
    return home, owner


def _list(home: Path) -> dict:
    return rr.review_reverify(home, base=BASE, slice_prefix=PREFIX, session_id=SESSION)


def test_green_owner_run_routes_foreign_footprint(tmp_path, monkeypatch):
    home, owner = _build(tmp_path, monkeypatch, "def test_ok():\n    assert True\n")
    before = sorted(p.relative_to(owner).as_posix() for p in owner.rglob("*"))
    out = _list(home)
    run = out["owner_run"]
    assert out["zero_run_cause"] == "foreign-footprint"
    assert run["owner_repo"] == "owner" and Path(run["owner_root"]) == owner
    assert run["tests_run"] > 0 and run["status"] == "green" and run["failures"] == []
    assert run["argv"][-1] == TEST
    assert sorted(run["paths"]) == sorted([GUARD, TEST])
    assert sorted(p.relative_to(owner).as_posix() for p in owner.rglob("*")) == before


def test_failing_owner_test_is_red(tmp_path, monkeypatch):
    home, _ = _build(tmp_path, monkeypatch, "def test_bad():\n    assert False\n")
    out = _list(home)
    assert out["zero_run_cause"] == "foreign-footprint"
    assert out["owner_run"]["status"] == "red" and out["owner_run"]["tests_run"] > 0
    assert out["owner_run"]["failures"]


def test_footprint_without_a_test_file_is_never_green(tmp_path, monkeypatch):
    home, _ = _build(tmp_path, monkeypatch, "", files=(GUARD,))
    out = _list(home)
    assert out["owner_run"]["status"] == "red" and out["owner_run"]["tests_run"] == 0


def test_home_footprint_keeps_todays_shape(tmp_path, monkeypatch):
    home, _ = _build(tmp_path, monkeypatch, "def test_ok():\n    assert True\n")
    for rel in (GUARD, TEST):
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("X = 1\n", encoding="utf-8")
    out = _list(home)
    assert "zero_run_cause" not in out and "owner_run" not in out


def test_no_registered_sibling_keeps_todays_shape(tmp_path, monkeypatch):
    home, _ = _build(tmp_path, monkeypatch, "def test_ok():\n    assert True\n")
    monkeypatch.setattr(foreign_footprint, "registered_repo_roots", lambda: {})
    out = _list(home)
    assert "zero_run_cause" not in out and "owner_run" not in out
