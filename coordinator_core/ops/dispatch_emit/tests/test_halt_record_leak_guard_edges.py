"""`_commit_v2_retrying_ref_cas` edges: a moved HEAD is not rolled back, and an unreadable tree diff passes the reply through."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

SHA = "a" * 40
PARENT = "b" * 40
OTHER = "c" * 40


def _fake_git(answers: dict, calls: list):
    def run(worktree_root, *args):
        calls.append(args)
        return answers.get(args[0])

    return run


def _commit_reply(monkeypatch):
    monkeypatch.setattr(hrc, "_commit_v2_unchecked", lambda *a: {"committed": True, "sha": SHA})


def test_a_leak_with_head_moved_by_a_peer_is_refused_and_not_rolled_back(monkeypatch):
    _commit_reply(monkeypatch)
    calls: list = []
    answers = {"diff-tree": "state/warp/r/run.json\0leaked.py\0", "rev-list": f"{SHA} {PARENT}\n", "rev-parse": OTHER + "\n"}
    monkeypatch.setattr(hrc, "_run_git", _fake_git(answers, calls))

    out = hrc._commit_v2_retrying_ref_cas(Path("."), Path("."), {})

    assert out["refused"] == hrc.LEAKED_PRODUCT_REFUSAL and out["committed"] is False
    assert out["rolled_back"] is False and out["leaked_paths"] == ["leaked.py"]
    assert not any(c[0] == "update-ref" for c in calls)


def test_a_leak_with_head_at_the_commit_is_rolled_back_to_its_parent(monkeypatch):
    _commit_reply(monkeypatch)
    calls: list = []
    answers = {"diff-tree": "leaked.py\0", "rev-list": f"{SHA} {PARENT}\n", "rev-parse": SHA + "\n", "update-ref": ""}
    monkeypatch.setattr(hrc, "_run_git", _fake_git(answers, calls))

    out = hrc._commit_v2_retrying_ref_cas(Path("."), Path("."), {})

    assert out["rolled_back"] is True
    assert ("update-ref", "-m", "halt-record commit carried product paths", "HEAD", PARENT, SHA) in calls


def test_an_unreadable_tree_diff_returns_the_commit_reply_unchecked(monkeypatch):
    _commit_reply(monkeypatch)
    monkeypatch.setattr(hrc, "_run_git", _fake_git({}, []))

    out = hrc._commit_v2_retrying_ref_cas(Path("."), Path("."), {})

    assert out == {"committed": True, "sha": SHA}
