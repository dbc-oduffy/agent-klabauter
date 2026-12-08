"""memo.send leaves the delivered memo as a committed file in the receiver's working tree on every arm.

A ref-only delivery (receiver behind its tracking tip, or the landing branch is not HEAD's) used to
leave the inbox path absent from the receiver checkout. Receivers are real tmp_path git repos with a
bare origin; `_memo_send` runs at its default params.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path

import pytest

from coordinator_core.ops.fleet import _receiver_materialize, memo_send as memo_send_module
from coordinator_core.ops.fleet._memo_compose import _memo_filename
from coordinator_core.ops.fleet.memo_send import _memo_send
from coordinator_core.ops.fleet.tests.test_memo_send import (
    _advance_tracking_past_local,
    _git as _run_git,
    _make_claude_home,
    _make_receiver_git_repo,
    _make_sender_git_repo,
    _write_draft,
)
from coordinator_core.ops.fleet.tests.test_memo_send_cc_delivery import _write_draft_with_cc

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_DAY = "work/test/2026-11-16"
_INBOX = "cross-repo/inbox"


def _git(cwd, *args) -> str:
    out = _run_git(cwd, *args).stdout
    return (out.decode() if isinstance(out, bytes) else out).strip()


def _rel(topic: str) -> str:
    return f"{_INBOX}/{_memo_filename(_dt.date.today().isoformat(), 'agent-klabauter-engine', topic)}"


@pytest.fixture
def world(tmp_path, monkeypatch):
    sender = _make_sender_git_repo(tmp_path)
    receiver = _make_receiver_git_repo(tmp_path)
    monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver})))
    return {"sender": sender, "receiver": receiver, "tmp": tmp_path}


def _assert_file_committed_in_worktree(receiver: Path, rel: str) -> None:
    assert (receiver / rel).is_file()
    assert _git(receiver, "ls-files", "--", rel) == rel
    assert _git(receiver, "ls-tree", "--name-only", "HEAD", "--", rel) == rel
    assert _git(receiver, "status", "--porcelain") == ""
    assert not (receiver / "state").exists(), "no commit-ledger file may land in the receiver's state/"


def test_receiver_behind_tracking_gets_the_memo_file_in_its_worktree(world):
    sender, receiver, tmp = world["sender"], world["receiver"], world["tmp"]
    _advance_tracking_past_local(tmp, receiver, _DAY)
    _write_draft(sender, "behind-topic")

    result = _memo_send({"dry_run": False, "topic": "behind-topic"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    rel = _rel("behind-topic")
    _assert_file_committed_in_worktree(receiver, rel)
    anchored = _git(receiver, "for-each-ref", "--format=%(refname)", "refs/coordinator/inbox-pin/")
    assert anchored, "the pinned delivery stays recorded for the push"
    assert memo_send_module._sent_path(sender, "behind-topic").is_file()


def test_receiver_head_on_a_different_branch_gets_the_memo_file_in_its_worktree(world):
    sender, receiver = world["sender"], world["receiver"]
    _git(receiver, "checkout", "-q", "main")
    assert _git(receiver, "symbolic-ref", "HEAD") == "refs/heads/main"
    _write_draft(sender, "elsewhere-topic")

    result = _memo_send({"dry_run": False, "topic": "elsewhere-topic"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    rel = _rel("elsewhere-topic")
    assert _git(receiver, "symbolic-ref", "HEAD") == "refs/heads/main"
    _assert_file_committed_in_worktree(receiver, rel)
    delivered_sha = result["acted"][0]["delivery_commit_sha"]
    assert rel in _git(receiver, "ls-tree", "-r", "--name-only", delivered_sha).splitlines()


def test_cc_receiver_behind_tracking_gets_its_own_worktree_file(tmp_path, monkeypatch):
    sender = _make_sender_git_repo(tmp_path)
    to_repo = _make_receiver_git_repo(tmp_path, name="to-repo")
    cc_repo = _make_receiver_git_repo(tmp_path, name="cc-repo")
    monkeypatch.setenv(
        "CLAUDE_HOME",
        str(_make_claude_home(tmp_path, {"project_rag": to_repo, "example_cockpit_repo": cc_repo})),
    )
    _advance_tracking_past_local(tmp_path, cc_repo, _DAY)
    _write_draft_with_cc(sender, "cc-behind", to="example-retrieval-repo-em", cc="example-cockpit-repo-em")

    result = _memo_send({"dry_run": False, "topic": "cc-behind"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    assert result["failed"] == []
    rel = _rel("cc-behind")
    _assert_file_committed_in_worktree(cc_repo, rel)
    assert (to_repo / rel).is_file()
    assert (cc_repo / rel).read_text(encoding="utf-8") == (to_repo / rel).read_text(encoding="utf-8")


def test_an_already_landed_head_delivery_is_not_committed_twice(world):
    sender, receiver = world["sender"], world["receiver"]
    _write_draft(sender, "head-topic")
    head_before = _git(receiver, "rev-parse", "HEAD")

    result = _memo_send({"dry_run": False, "topic": "head-topic"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    sha = result["acted"][0]["delivery_commit_sha"]
    assert _git(receiver, "rev-parse", "HEAD") == sha
    assert _git(receiver, "rev-parse", f"{sha}^") == head_before
    _assert_file_committed_in_worktree(receiver, _rel("head-topic"))


def test_a_failed_materialization_refuses_the_send_with_no_receipt_and_no_partial_file(
    world, monkeypatch
):
    sender, receiver, tmp = world["sender"], world["receiver"], world["tmp"]
    _advance_tracking_past_local(tmp, receiver, _DAY)
    _write_draft(sender, "fail-topic")
    real = _receiver_materialize.git_native.commit_authored_new_file

    class _Declined:
        ok = False
        stdout = ""
        stderr = "simulated commit refusal"

    monkeypatch.setattr(
        _receiver_materialize.git_native, "commit_authored_new_file",
        lambda *a, **k: _Declined(),
    )

    result = _memo_send({"dry_run": False, "topic": "fail-topic"}, repo_root=sender)

    assert result["exit_code"] != 0, result
    assert result["acted"] == []
    reason = result["failed"][0]["reason"]
    assert _receiver_materialize.STATUS_COMMIT_DECLINED in reason
    assert not (receiver / _rel("fail-topic")).exists(), "the file this call wrote is rolled back"
    assert not memo_send_module._sent_path(sender, "fail-topic").exists()
    assert (sender / "state" / "memo-outbox" / "fail-topic.md").is_file(), "the draft stays for the retry"

    monkeypatch.setattr(_receiver_materialize.git_native, "commit_authored_new_file", real)
    retry = _memo_send({"dry_run": False, "topic": "fail-topic"}, repo_root=sender)

    assert retry["exit_code"] == 0, retry
    _assert_file_committed_in_worktree(receiver, _rel("fail-topic"))


def test_materialize_memo_record_ledger_flag_is_forwarded(world, monkeypatch):
    receiver = world["receiver"]
    seen = {}
    real = _receiver_materialize.git_native.commit_authored_new_file

    def _spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(_receiver_materialize.git_native, "commit_authored_new_file", _spy)

    out = _receiver_materialize.materialize_memo(
        receiver, "ledger-off.md", "body\n", commit_message="memo: ledger-off\n", record_ledger=False,
    )

    assert out.status == _receiver_materialize.STATUS_MATERIALIZED
    assert seen["record_ledger"] is False
    assert not (receiver / "state").exists()


def test_the_ensure_helper_is_a_no_op_when_the_file_is_already_on_disk(world, monkeypatch):
    receiver = world["receiver"]
    target = receiver / _INBOX / "present.md"
    target.write_text("body\n", encoding="utf-8")
    monkeypatch.setattr(
        _receiver_materialize, "materialize_memo",
        lambda *a, **k: pytest.fail("materialize_memo must not run when the file exists"),
    )

    assert memo_send_module._ensure_receiver_file_materialized(
        receiver_repo_path=receiver, target_file=target, filename="present.md",
        content="body\n", commit_message="m\n",
    ) == (True, None, None)
