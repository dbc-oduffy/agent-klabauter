"""pickup_brief.gates_claim memo arm: the fleet claim ref is read and reported."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core import pickup_brief as pb
from coordinator_core.testing import git_setup
from coordinator_core.group_em import box_registry
from coordinator_core.session import fleet_memo_claim

MEMO = "2026-12-04-some-memo.md"


def _git(cwd, *args):
    git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        env={
            **__import__("os").environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def clones(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote), str(seed))
    (seed / "f.txt").write_text("x", encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")
    out = {}
    for name in ("a", "b"):
        _git(tmp_path, "clone", str(remote), str(tmp_path / name))
        out[name] = tmp_path / name
    return out


def _claim_on_a(clones, monkeypatch):
    monkeypatch.setattr(box_registry, "ensure_identity", lambda home=None: "box-a")
    return fleet_memo_claim.acquire(MEMO, clones["a"], "sid-A")


def test_fleet_holder_reported_on_another_box(clones, monkeypatch):
    claim = _claim_on_a(clones, monkeypatch)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sid-B")
    gate = pb.gates_claim(clones["b"] / "memo.md", clones["b"], "memo", MEMO)
    assert gate["fetch_state"] == "performed"
    assert gate["holder"] == "sid-A"
    assert gate["holder_box"] == "box-a"
    assert gate["claim_sha"] == claim.claim_sha


def test_own_fleet_claim_is_not_a_foreign_holder(clones, monkeypatch):
    _claim_on_a(clones, monkeypatch)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sid-A")
    gate = pb.gates_claim(clones["a"] / "memo.md", clones["a"], "memo", MEMO)
    assert gate["holder"] is None and gate["fetch_state"] == "performed"


def test_unclaimed_memo_reports_performed_no_holder(clones):
    gate = pb.gates_claim(clones["a"] / "memo.md", clones["a"], "memo", MEMO)
    assert gate["fetch_state"] == "performed" and gate["holder"] is None


def test_unreachable_remote_reports_unavailable(clones, tmp_path):
    _git(clones["a"], "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    gate = pb.gates_claim(clones["a"] / "memo.md", clones["a"], "memo", MEMO)
    assert gate["fetch_state"] == "unavailable" and gate["holder"] is None


def test_handoff_class_stays_local_only(clones, monkeypatch):
    _claim_on_a(clones, monkeypatch)
    gate = pb.gates_claim(clones["b"] / "h.md", clones["b"], "handoff", MEMO)
    assert gate == {"fetch_state": "not_performed", "holder": None}


def test_peek_raising_reports_unavailable_with_the_exception(clones, monkeypatch):
    def _boom(basename, repo_root):
        raise RuntimeError("peek exploded")

    monkeypatch.setattr(fleet_memo_claim, "peek_holder", _boom)
    gate = pb.gates_claim(clones["a"] / "memo.md", clones["a"], "memo", MEMO)
    assert gate["fetch_state"] == "unavailable"
    assert gate["fetch_reason"] == "RuntimeError: peek exploded"
    assert gate["holder"] is None
