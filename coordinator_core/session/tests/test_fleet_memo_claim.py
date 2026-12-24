"""Tests for the fleet-wide memo claim ref, against a real bare remote and two clones."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.group_em import box_registry
from coordinator_core.testing import git_setup
from coordinator_core.session import host_session_registry, fleet_memo_claim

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


def _stamp_home(home, box_id):
    d = home / "state" / "group-em"
    d.mkdir(parents=True)
    (d / "box.json").write_text('{"schema_version": 1, "box_id": "%s"}' % box_id, encoding="utf-8")
    return home


@pytest.fixture
def fleet(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(remote), str(seed))
    (seed / "f.txt").write_text("x", encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "push", "origin", "HEAD:main")
    clones = {}
    for name in ("a", "b"):
        _git(tmp_path, "clone", str(remote), str(tmp_path / name))
        clones[name] = (tmp_path / name, _stamp_home(tmp_path / f"home-{name}", f"box-{name}"))
    return remote, clones


def test_second_box_claim_refused(fleet):
    _, clones = fleet
    (a, home_a), (b, home_b) = clones["a"], clones["b"]
    first = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert first.admitted and first.fleet_check == "performed" and first.claim_sha
    second = fleet_memo_claim.acquire(MEMO, b, "sid-B", box_home=home_b)
    assert not second.admitted
    assert (second.holder_sid, second.holder_box, second.claim_sha) == ("sid-A", "box-a", first.claim_sha)
    text = fleet_memo_claim.refusal_text(second, MEMO)
    assert "sid-A" in text and "box-a" in text and first.claim_sha in text
    assert "wait for release" in text and "take-over-claim memo" in text


def test_same_session_reentrant(fleet):
    _, clones = fleet
    a, home_a = clones["a"]
    first = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    again = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert again.admitted and again.claim_sha == first.claim_sha
    assert first.created is True and again.created is False


def test_folded_basenames_do_not_share_a_ref():
    assert fleet_memo_claim.ref_name("a b.md") != fleet_memo_claim.ref_name("a_b.md")
    assert fleet_memo_claim.ref_name("plain.md") == fleet_memo_claim.REF_PREFIX + "plain.md"


def test_peek_holder_reports_state_without_writing(fleet):
    _, clones = fleet
    (a, home_a), (b, _) = clones["a"], clones["b"]
    assert fleet_memo_claim.peek_holder(MEMO, b) == ("performed", "", None)
    fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    state, reason, holder = fleet_memo_claim.peek_holder(MEMO, b)
    assert (state, reason, holder.holder_sid) == ("performed", "", "sid-A")


def test_release_then_other_box_admitted(fleet):
    _, clones = fleet
    (a, home_a), (b, home_b) = clones["a"], clones["b"]
    fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert fleet_memo_claim.release(MEMO, b, "sid-B") is False
    assert fleet_memo_claim.read_holder(MEMO, b).holder_sid == "sid-A"
    assert fleet_memo_claim.release(MEMO, a, "sid-A") is True
    assert fleet_memo_claim.read_holder(MEMO, b) is None
    assert fleet_memo_claim.acquire(MEMO, b, "sid-B", box_home=home_b).admitted


def test_takeover_granted_on_host_gone(fleet, monkeypatch):
    _, clones = fleet
    (a, home_a), (b, _) = clones["a"], clones["b"]
    fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: sid == "sid-A")
    got = fleet_memo_claim.take_over(MEMO, a, "sid-C", "owner crashed", box_home=home_a)
    assert got.admitted and got.holder_sid == "sid-C" and got.justification == "owner crashed"
    holder = fleet_memo_claim.read_holder(MEMO, b)
    assert holder.holder_sid == "sid-C" and holder.claim_sha == got.claim_sha


def test_takeover_refused_without_witness(fleet, monkeypatch):
    _, clones = fleet
    a, home_a = clones["a"]
    first = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: False)
    got = fleet_memo_claim.take_over(MEMO, a, "sid-C", "looks stale", box_home=home_a)
    assert not got.admitted and got.holder_sid == "sid-A" and "host-gone" in got.reason
    assert fleet_memo_claim.read_holder(MEMO, a).claim_sha == first.claim_sha


def test_takeover_refused_for_far_box_holder(fleet, monkeypatch):
    _, clones = fleet
    (a, home_a), (b, home_b) = clones["a"], clones["b"]
    fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: True)
    got = fleet_memo_claim.take_over(MEMO, b, "sid-B", "owner gone", box_home=home_b)
    assert not got.admitted and "box-a" in got.reason
    assert fleet_memo_claim.read_holder(MEMO, b).holder_sid == "sid-A"


def test_takeover_requires_justification(fleet, monkeypatch):
    _, clones = fleet
    a, home_a = clones["a"]
    fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: True)
    got = fleet_memo_claim.take_over(MEMO, a, "sid-C", "  ", box_home=home_a)
    assert not got.admitted and "justification" in got.reason


def test_unreachable_remote_admits_loudly(fleet, tmp_path):
    remote, clones = fleet
    a, home_a = clones["a"]
    _git(a, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    got = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert got.admitted and got.fleet_check.startswith("unavailable (")


def test_no_remote_admits_loudly(tmp_path):
    repo = tmp_path / "solo"
    _git(tmp_path, "init", "-b", "main", str(repo))
    home = _stamp_home(tmp_path / "home", "box-solo")
    got = fleet_memo_claim.acquire(MEMO, repo, "sid-A", box_home=home)
    assert got.admitted and "no remote configured" in got.fleet_check


def test_unstamped_boxes_do_not_share_an_id(tmp_path):
    first = box_registry.ensure_identity(tmp_path / "h1")
    second = box_registry.ensure_identity(tmp_path / "h2")
    assert first != second and first != box_registry.LOCAL_BOX_ID


def test_receive_rejection_is_policy_refusal(fleet):
    remote, clones = fleet
    a, home_a = clones["a"]
    _git(remote, "config", "receive.hideRefs", "refs/coordinator/memo-claims")
    got = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert not got.admitted and got.created is False
    assert got.fleet_check == "performed" and "unavailable" not in got.fleet_check
    assert "ref policy" in got.reason and "origin" in got.reason
    assert "ref policy" in fleet_memo_claim.refusal_text(got, MEMO)
    assert fleet_memo_claim.read_holder(MEMO, a) is None


def test_takeover_receive_rejection_is_policy_refusal(fleet, monkeypatch):
    remote, clones = fleet
    a, home_a = clones["a"]
    first = fleet_memo_claim.acquire(MEMO, a, "sid-A", box_home=home_a)
    assert first.admitted
    _git(remote, "config", "receive.hideRefs", "refs/coordinator/memo-claims")
    _git(remote, "config", "receive.denyDeletes", "true")
    monkeypatch.setattr(host_session_registry, "host_gone", lambda sid, directory=None: True)
    got = fleet_memo_claim.take_over(MEMO, a, "sid-C", "owner crashed", box_home=home_a)
    assert not got.admitted and got.fleet_check == "performed"
    assert "ref policy" in got.reason


def test_non_rejection_push_failure_is_not_a_policy_refusal():
    push = fleet_memo_claim.GitResult(returncode=1, stdout="", stderr="fatal: unable to access remote")
    assert fleet_memo_claim._policy_refusal(push, "origin") is None
