"""claims.claim_artifact memo class: the fleet claim ref gates the box-local claim."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.testing import git_setup
from coordinator_core.session import claims, fleet_memo_claim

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


def _as_session(monkeypatch, sid, box):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.setattr(box_registry, "ensure_identity", lambda home=None: box)


def test_second_box_memo_claim_refused_naming_first(clones, monkeypatch, capsys):
    _as_session(monkeypatch, "sid-A", "box-a")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is True
    first = fleet_memo_claim.read_holder(MEMO, clones["b"])
    assert first is not None and first.holder_sid == "sid-A"
    capsys.readouterr()

    _as_session(monkeypatch, "sid-B", "box-b")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["b"])) is False
    err = capsys.readouterr().err
    assert "sid-A" in err and "box-a" in err and first.claim_sha in err
    assert "wait for release" in err and "take-over-claim memo" in err
    assert not (clones["b"] / ".git" / "coordinator-sessions" / "memo-claims" / MEMO).exists()


def test_same_session_memo_claim_is_reentrant(clones, monkeypatch):
    _as_session(monkeypatch, "sid-A", "box-a")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is True
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is True


def test_unreachable_remote_admits_and_says_so(clones, monkeypatch, capsys, tmp_path):
    _git(clones["a"], "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    _as_session(monkeypatch, "sid-A", "box-a")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is True
    assert "fleet claim check unavailable" in capsys.readouterr().err


def test_non_memo_class_never_touches_the_fleet_ref(clones, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("fleet acquire must not run for a plan claim")

    monkeypatch.setattr(fleet_memo_claim, "acquire", boom)
    _as_session(monkeypatch, "sid-A", "box-a")
    assert claims.claim_artifact("plan", "some-plan", cwd=str(clones["a"])) is True


def test_local_refusal_releases_the_fleet_claim_it_took(clones, monkeypatch):
    _as_session(monkeypatch, "sid-A", "box-a")
    monkeypatch.setattr(claims.liveness, "claim_holder_live", lambda *a, **k: True)
    claim_dir = claims.claim_dir_for("memo", MEMO, cwd=str(clones["a"]))
    claim_dir.mkdir(parents=True)
    (claim_dir / "session_id").write_text("sid-other", encoding="utf-8")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is False
    assert fleet_memo_claim.read_holder(MEMO, clones["b"]) is None


def test_local_refusal_keeps_a_fleet_claim_this_session_already_held(clones, monkeypatch):
    _as_session(monkeypatch, "sid-A", "box-a")
    assert fleet_memo_claim.acquire(MEMO, clones["a"], "sid-A").created is True
    monkeypatch.setattr(claims.liveness, "claim_holder_live", lambda *a, **k: True)
    claim_dir = claims.claim_dir_for("memo", MEMO, cwd=str(clones["a"]))
    claim_dir.mkdir(parents=True)
    (claim_dir / "session_id").write_text("sid-other", encoding="utf-8")
    assert claims.claim_artifact("memo", MEMO, cwd=str(clones["a"])) is False
    assert fleet_memo_claim.read_holder(MEMO, clones["b"]).holder_sid == "sid-A"
