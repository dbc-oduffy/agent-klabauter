"""memo.send delivers onto the receiver's upstream tip for its live work branch.

Receivers are real tmp_path git repos on `main` with a bare origin; the delivery also commits the
memo on the receiver's HEAD branch so its working tree holds the file, and the push is driven
through `push_cadence.on_idle_tick` from the sender's push-pending record, never inline. The live
branch is named for no box in play.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.fleet.memo_send import _memo_send
from coordinator_core.ops.fleet.tests.test_memo_send import (
    _git as _run_git,
    _make_claude_home,
    _make_receiver_git_repo,
    _make_sender_git_repo,
    _pending_records,
    _write_draft,
)
from coordinator_core.ops.fleet.tests.test_memo_send_cc_delivery import _write_draft_with_cc
from coordinator_core.warm import push_cadence

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _git(cwd, *args) -> str:
    out = _run_git(cwd, *args).stdout
    return (out.decode() if isinstance(out, bytes) else out).strip()


@pytest.fixture(autouse=True)
def _cadence(monkeypatch: pytest.MonkeyPatch):
    push_cadence.reset_cadence_for_test()
    monkeypatch.setattr(push_cadence, "machine_profile", lambda: "author")
    yield
    push_cadence.reset_cadence_for_test()


LIVE = "work/machine-a/2026-10-20"
HELPER_BRANCH = "work/test/2026-11-16"


def _day_branch(root: Path) -> str:
    return LIVE


def _cut_remote_only(root: Path) -> None:
    """The receiver's live branch exists on origin and as a tracking ref, with no local branch."""
    _git(root, "checkout", "-q", "-b", LIVE)
    _git(root, "push", "-q", "origin", LIVE)
    _git(root, "checkout", "-q", "main")
    _git(root, "branch", "-q", "-D", LIVE)
    _drop_helper_work_branch(root)


def _drop_helper_work_branch(root: Path) -> None:
    """The receiver helper's own work branch, local and tracking, so only `LIVE` is a work ref."""
    _git(root, "branch", "-q", "-D", HELPER_BRANCH)
    _git(root, "branch", "-q", "-dr", f"origin/{HELPER_BRANCH}")


def _origin_of(root: Path) -> Path:
    return root.parent / f"{root.name}-origin.git"


def _tick(sender: Path) -> bool:
    return push_cadence.on_idle_tick(
        served_repos=lambda: [sender], clock=lambda: 0.0, interval_secs=0.0
    ) or push_cadence.on_idle_tick(
        served_repos=lambda: [sender], clock=lambda: 1.0, interval_secs=0.0
    )


def _setup(tmp_path, monkeypatch) -> tuple[Path, Path, Path]:
    sender = _make_sender_git_repo(tmp_path)
    receiver = _make_receiver_git_repo(tmp_path)
    monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, {"project_rag": receiver})))
    return sender, receiver, _origin_of(receiver)


def _checkout_state(root: Path) -> tuple:
    return (
        _git(root, "rev-parse", "HEAD"),
        _git(root, "symbolic-ref", "HEAD"),
        (root / ".git" / "index").read_bytes(),
    )


def _assert_materialized(root: Path, state_before: tuple, suffix: str) -> None:
    """The memo is in the receiver's working tree as one commit on its unmoved HEAD branch, tree clean."""
    assert _git(root, "symbolic-ref", "HEAD") == state_before[1]
    assert _git(root, "rev-parse", "HEAD^") == state_before[0]
    assert len(list((root / "cross-repo" / "inbox").glob(f"*{suffix}.md"))) == 1
    assert _git(root, "status", "--porcelain") == ""


def test_main_with_remote_only_live_branch_neither_mints_nor_switches_and_pushes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, bare = _setup(tmp_path, monkeypatch)
    _cut_remote_only(receiver)
    main_before = _git(receiver, "rev-parse", "refs/heads/main")
    state_before = _checkout_state(receiver)
    _write_draft(sender, "t-a")

    result = _memo_send({"dry_run": False, "topic": "t-a"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    day = _day_branch(receiver)
    sha = result["acted"][0]["delivery_commit_sha"]
    _assert_materialized(receiver, state_before, "t-a")
    assert _git(receiver, "branch", "--list", "work/*") == ""
    assert _git(receiver, "rev-parse", "refs/heads/main^") == main_before
    assert _git(receiver, "rev-parse", f"{sha}^") == main_before
    assert [r["commit_sha"] for r in _pending_records(sender)] == [sha]

    assert _tick(sender)
    assert _git(bare, "rev-parse", f"refs/heads/{day}") == sha
    assert _git(bare, "rev-parse", "refs/heads/main") == main_before
    assert _pending_records(sender) == []


def test_day_branch_at_head_is_delivered_onto_without_moving_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, bare = _setup(tmp_path, monkeypatch)
    day = _day_branch(receiver)
    _git(receiver, "checkout", "-q", "-b", day)
    _git(receiver, "push", "-q", "-u", "origin", day)
    day_before = _git(receiver, "rev-parse", day)
    state_before = _checkout_state(receiver)
    _write_draft(sender, "t-b")

    result = _memo_send({"dry_run": False, "topic": "t-b"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    sha = result["acted"][0]["delivery_commit_sha"]
    _assert_materialized(receiver, state_before, "t-b")
    assert _git(receiver, "rev-parse", f"{day}^") == day_before
    assert _git(receiver, "rev-parse", f"{sha}^") == day_before

    assert _tick(sender)
    assert _pending_records(sender) == []
    assert _git(bare, "rev-parse", f"refs/heads/{day}") == _git(receiver, "rev-parse", day)


def test_day_branch_elsewhere_delivers_without_touching_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, bare = _setup(tmp_path, monkeypatch)
    day = _day_branch(receiver)
    _git(receiver, "checkout", "-q", "-b", day)
    (receiver / "other.txt").write_text("x")
    _git(receiver, "add", "other.txt")
    _git(receiver, "commit", "-q", "-m", "day work")
    _git(receiver, "checkout", "-q", "main")
    main_before = _git(receiver, "rev-parse", "main")
    day_before = _git(receiver, "rev-parse", day)
    state_before = _checkout_state(receiver)
    _write_draft(sender, "t-c")

    result = _memo_send({"dry_run": False, "topic": "t-c"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    sha = result["acted"][0]["delivery_commit_sha"]
    _assert_materialized(receiver, state_before, "t-c")
    assert _git(receiver, "rev-parse", "main^") == main_before
    assert _git(receiver, "rev-parse", day) == sha
    assert _git(receiver, "rev-parse", f"{sha}^") == day_before
    assert "t-c.md" in _git(receiver, "ls-tree", "--name-only", f"{sha}:cross-repo/inbox")

    assert _tick(sender)
    assert _git(bare, "rev-parse", f"refs/heads/{day}") == sha
    assert _git(bare, "rev-parse", "refs/heads/main") == main_before


def test_collision_is_refused_against_the_base_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, _bare = _setup(tmp_path, monkeypatch)
    day = _day_branch(receiver)
    _write_draft(sender, "t-d")
    preview = _memo_send({"dry_run": True, "topic": "t-d"}, repo_root=sender)
    name = Path(str(preview["candidates"][0]["target_path"])).name
    _git(receiver, "checkout", "-q", "-b", day)
    (receiver / "cross-repo" / "inbox" / name).write_text("old\n")
    _git(receiver, "add", "-A")
    _git(receiver, "commit", "-q", "-m", "prior delivery")
    _git(receiver, "checkout", "-q", "main")
    day_before = _git(receiver, "rev-parse", day)

    result = _memo_send({"dry_run": False, "topic": "t-d"}, repo_root=sender)

    assert result["exit_code"] != 0
    assert "collision" in str(result)
    assert _git(receiver, "rev-parse", day) == day_before
    assert _pending_records(sender) == []


def test_dry_run_reports_the_upstream_tip_without_minting_or_switching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, _bare = _setup(tmp_path, monkeypatch)
    _cut_remote_only(receiver)
    _write_draft(sender, "t-e")

    result = _memo_send({"dry_run": True, "topic": "t-e"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    row = result["candidates"][0]
    assert row["landing_mode"] == "upstream-tip"
    assert row["landing_ref"] == f"refs/heads/{_day_branch(receiver)}"
    assert row["landing_base"] == _git(receiver, "rev-parse", f"refs/remotes/origin/{LIVE}")
    assert _git(receiver, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(receiver, "branch", "--list", "work/*") == ""
    assert _pending_records(sender) == []


def test_a_receiver_with_no_branch_at_all_is_refused_and_owes_no_push(tmp_path, monkeypatch):
    sender, receiver, _bare = _setup(tmp_path, monkeypatch)
    _git(receiver, "checkout", "-q", "--detach")
    for branch in (HELPER_BRANCH, "main"):
        _git(receiver, "branch", "-q", "-D", branch)
    _git(receiver, "branch", "-q", "-dr", f"origin/{HELPER_BRANCH}")
    _git(receiver, "branch", "-q", "-dr", "origin/main")
    assert _git(receiver, "for-each-ref", "refs/heads", "refs/remotes") == ""
    state_before = (_git(receiver, "rev-parse", "HEAD"), (receiver / ".git" / "index").read_bytes())
    _write_draft(sender, "t-nw")

    result = _memo_send({"dry_run": False, "topic": "t-nw"}, repo_root=sender)

    assert result["exit_code"] != 0
    assert result["acted"] == []
    assert "no deliverable branch" in str(result)
    assert (_git(receiver, "rev-parse", "HEAD"), (receiver / ".git" / "index").read_bytes()) == state_before
    assert _pending_records(sender) == []


def test_a_receiver_without_a_push_remote_lands_locally_and_owes_no_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender, receiver, _bare = _setup(tmp_path, monkeypatch)
    _git(receiver, "branch", LIVE)
    _git(receiver, "remote", "remove", "origin")
    head_before = _git(receiver, "rev-parse", "HEAD")
    _write_draft(sender, "t-nr")

    result = _memo_send({"dry_run": False, "topic": "t-nr"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    assert result["failed"] == []
    assert _pending_records(sender) == []
    assert _git(receiver, "rev-parse", "HEAD^") == head_before
    assert len(list((receiver / "cross-repo" / "inbox").glob("*t-nr.md"))) == 1
    assert "t-nr.md" in _git(receiver, "ls-tree", "--name-only", "HEAD:cross-repo/inbox")


def test_cc_arm_delivers_onto_the_cc_receivers_tip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sender = _make_sender_git_repo(tmp_path)
    to_repo = _make_receiver_git_repo(tmp_path, name="to-repo")
    cc_repo = _make_receiver_git_repo(tmp_path, name="cc-repo")
    cc_bare = _origin_of(cc_repo)
    monkeypatch.setenv(
        "CLAUDE_HOME",
        str(_make_claude_home(tmp_path, {"project_rag": to_repo, "example_cockpit_repo": cc_repo})),
    )
    _cut_remote_only(to_repo)
    _cut_remote_only(cc_repo)
    main_before = _git(cc_repo, "rev-parse", "main")
    state_before = _checkout_state(cc_repo)
    _write_draft_with_cc(sender, "t-f", to="example-retrieval-repo-em", cc="example-cockpit-repo-em")

    result = _memo_send({"dry_run": False, "topic": "t-f"}, repo_root=sender)

    assert result["exit_code"] == 0, result
    day = _day_branch(cc_repo)
    cc_sha = result["acted"][0]["cc_delivered"][0]["delivery_commit_sha"]
    _assert_materialized(cc_repo, state_before, "t-f")
    assert _git(cc_repo, "rev-parse", "main^") == main_before
    assert cc_sha in {r["commit_sha"] for r in _pending_records(sender)}

    assert _tick(sender)
    assert _git(cc_bare, "rev-parse", f"refs/heads/{day}") == cc_sha
    assert _pending_records(sender) == []
