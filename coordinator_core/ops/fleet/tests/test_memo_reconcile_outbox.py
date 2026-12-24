"""
Tests for coordinator_core.ops.fleet.memo_reconcile_outbox — the
memo.reconcile_outbox MUTATING UDS op.

Test surface (state/bug-backlog/2026-08-25-the-memo-outbox-does-not-clean-
itself-up-after-a-send.yaml):
  - setup-error envelope on bad params (missing/wrong-typed dry_run, unknown key)
  - missing repo_root -> setup-error envelope
  - a non-draft entry with no sent/ receipt stays (11c9e1a8de); a draft entry does not
  - a frontmatter-less body fragment is REPORTED, never moved
  - an existing sent/<name> is never clobbered
  - dry_run previews every disposition and touches nothing
  - the op is idempotent: a second run over a swept outbox is a clean no-op

No `git init` is needed: the op resolves a worktree from repo_root and then
only reads/moves files, so a directory carrying a bare `.git/` entry (what
`main_worktree_root` keys on) is a faithful stand-in and keeps this module off
the spawns_process tier.
"""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest

from coordinator_core.ops.fleet.memo_reconcile_outbox import (
    _memo_reconcile_outbox,
    _validate_params,
)
from coordinator_core.testing import git_setup

#: Fixtures deliberately stage drafts at the RETIRED root -- the op's
#: canonical write root moved to `.coordinator-local/memo-outbox/`
#: (2026-09-03), and every test in this module doubles as a read-compat
#: proof: a draft staged at the old root before the move must still be
#: found and reconciled, landing in the NEW `sent/` dir (`_NEW_SENT`).
_OUTBOX = ("state", "memo-outbox")
_NEW_OUTBOX = (".coordinator-local", "memo-outbox")
_NEW_SENT = (".coordinator-local", "memo-outbox", "sent")


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """A worktree root as `main_worktree_root` recognises one: a directory
    with a `.git` entry beneath it. No `git init` — nothing here runs git."""
    (tmp_path / ".git").mkdir()
    return tmp_path


def _outbox_dir(root: Path) -> Path:
    d = root.joinpath(*_OUTBOX)
    d.mkdir(parents=True, exist_ok=True)
    return d


# Every fixture above stages
# only at the retired root, so `_reconcile`'s own new-root behavior was
# unproven at exactly the root the engine now writes to. This stages at the
# canonical `.coordinator-local/memo-outbox/` root instead.
def _new_outbox_dir(root: Path) -> Path:
    d = root.joinpath(*_NEW_OUTBOX)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_memo(root: Path, name: str, status: str | None) -> Path:
    """Write an outbox entry. `status=None` writes a frontmatter-less fragment."""
    path = _outbox_dir(root) / name
    if status is None:
        path.write_text("just a body fragment, no frontmatter\n", encoding="utf-8")
    else:
        path.write_text(
            f'---\ntitle: "t"\nto: "example-retrieval-repo-em"\nstatus: {status}\n---\n\nbody\n',
            encoding="utf-8",
        )
    return path


def _write_new_root_memo(root: Path, name: str, status: str | None) -> Path:
    """Same as `_write_memo`, staged at the NEW canonical root."""
    path = _new_outbox_dir(root) / name
    if status is None:
        path.write_text("just a body fragment, no frontmatter\n", encoding="utf-8")
    else:
        path.write_text(
            f'---\ntitle: "t"\nto: "example-retrieval-repo-em"\nstatus: {status}\n---\n\nbody\n',
            encoding="utf-8",
        )
    return path


def _dispositions(result: dict) -> dict:
    return {c["filename"]: c["disposition"] for c in result["candidates"]}


class TestValidateParams:
    def test_missing_dry_run_is_setup_error(self) -> None:
        assert _validate_params({})["exit_code"] == 1

    def test_wrong_typed_dry_run_is_setup_error(self) -> None:
        assert _validate_params({"dry_run": "yes"})["exit_code"] == 1

    def test_unknown_param_is_setup_error(self) -> None:
        """This op reconciles the whole outbox; a per-entry selector would be
        silently dropped rather than honoured, so it fails loud instead."""
        assert _validate_params({"dry_run": True, "topic": "x"})["exit_code"] == 1

    def test_both_arms_of_dry_run_validate(self) -> None:
        assert _validate_params({"dry_run": True}) is True
        assert _validate_params({"dry_run": False}) is False


class TestRepoRoot:
    def test_missing_repo_root_is_setup_error(self) -> None:
        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=None)
        assert result["exit_code"] == 1

    def test_absent_outbox_is_a_clean_empty_result(self, worktree) -> None:
        """Never drafted anything: an empty outbox is not an error."""
        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)
        assert result["exit_code"] == 0
        assert result["candidates"] == []


class TestSweep:
    def test_frontmatter_less_fragment_is_reported_never_moved(self, worktree) -> None:
        frag = _write_memo(worktree, "orphan.body.md", None)

        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)

        assert result["acted"] == []
        assert frag.is_file(), "a body fragment was never a memo; sent/ is not its home"
        # Act mode has no `candidates` key — an orphan surfaces via `skipped`,
        # so it can never vanish silently from the result.
        assert [s["disposition"] for s in result["skipped"]] == ["report"]

    def test_statusless_frontmatter_is_left_in_place(self, worktree) -> None:
        path = _outbox_dir(worktree) / "no-status.md"
        path.write_text('---\ntitle: "t"\n---\n\nbody\n', encoding="utf-8")

        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)

        assert result["acted"] == []
        assert path.is_file()

    def test_existing_sent_copy_is_never_clobbered(self, worktree) -> None:
        _write_memo(worktree, "dupe.md", "sent")
        sent = worktree.joinpath(*_NEW_SENT)
        sent.mkdir(parents=True)
        (sent / "dupe.md").write_text("the authoritative archived copy\n", encoding="utf-8")

        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)

        assert result["acted"] == []
        assert [s["filename"] for s in result["skipped"]] == ["dupe.md"]
        assert (sent / "dupe.md").read_text(encoding="utf-8") == (
            "the authoritative archived copy\n"
        )
        assert worktree.joinpath(*_OUTBOX, "dupe.md").is_file()


class TestDeliveryWithoutASenderReceipt:
    """The other direction down the same channel: not an entry still sitting
    in the outbox after delivery, but a delivery this repo has no committed
    record of. Example-retrieval-repo-em, 2026-09-11."""

    def test_a_draft_with_an_archive_is_a_stale_duplicate_not_work(self, worktree) -> None:
        """memo_send's unlink degrades to a warning, so a send can archive a
        memo and leave its own original behind reading `status: draft`. Every
        reader of the outbox depth then counts a delivered memo as work, and
        nothing ever moves it: a draft's home IS the outbox."""
        _write_memo(worktree, "dupe.md", "draft")
        sent = worktree.joinpath(*_NEW_SENT)
        sent.mkdir(parents=True)
        (sent / "dupe.md").write_text("the authoritative archived copy\n", encoding="utf-8")

        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)

        assert result["acted"] == []
        assert [s["filename"] for s in result["skipped"]] == ["dupe.md"]
        assert "already exists" in result["skipped"][0]["note"]
        assert (sent / "dupe.md").read_text(encoding="utf-8") == (
            "the authoritative archived copy\n"
        ), "reported, never moved onto the stamped copy"
        assert worktree.joinpath(*_OUTBOX, "dupe.md").is_file()

    def test_a_draft_without_an_archive_is_still_just_a_draft(self, worktree) -> None:
        """The negative half of the pair — the archive lookup must not turn
        every draft into a finding."""
        _write_memo(worktree, "live.md", "draft")

        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)

        assert _dispositions(result) == {"live.md": "keep"}

    def test_an_unreadable_head_reports_no_uncommitted_receipt(self, worktree) -> None:
        """`worktree` carries a bare `.git` dir with no HEAD, so the spine is
        unreadable. "Not in HEAD" and "no HEAD to ask" are different answers,
        and an archived memo here is NOT evidence of a missing receipt — every
        other test in this module would otherwise report one."""
        sent = worktree.joinpath(*_NEW_SENT)
        sent.mkdir(parents=True)
        (sent / "archived.md").write_text("a delivered memo\n", encoding="utf-8")

        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)

        assert result["candidates"] == []


class TestDryRun:
    def test_dry_run_previews_dispositions_and_moves_nothing(self, worktree) -> None:
        _write_memo(worktree, "delivered.md", "sent")
        _write_memo(worktree, "live.md", "draft")
        _write_memo(worktree, "orphan.body.md", None)

        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)

        assert result["exit_code"] == 0
        assert _dispositions(result) == {
            "delivered.md": "keep",
            "live.md": "keep",
            "orphan.body.md": "report",
        }
        outbox = worktree.joinpath(*_OUTBOX)
        assert sorted(p.name for p in outbox.glob("*.md")) == [
            "delivered.md",
            "live.md",
            "orphan.body.md",
        ]
        assert not (outbox / "sent").exists()


class TestIdempotence:
    def test_second_run_over_a_swept_outbox_is_a_clean_noop(self, worktree) -> None:
        _write_memo(worktree, "delivered.md", "sent")
        _write_memo(worktree, "live.md", "draft")

        first = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        second = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)

        assert first["acted"] == []
        assert second["acted"] == []
        assert second["skipped"] == []
        assert second["exit_code"] == 0


_SENT_REC = (".coordinator-local", "memo-outbox", "sent-records")
_MEMO_PATH = "state/cross-repo/inbox/m.md"
_BRANCH = "work/day"


def _git(cwd: Path, *args: str) -> str:
    import subprocess

    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _receiver(root: Path, *, remote_has_path: bool) -> str:
    """A receiver repo whose delivery commit is pinned; the remote tip holds the path or not."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", _BRANCH)
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "a.txt").write_text("a", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "state/cross-repo/inbox").mkdir(parents=True)
    (root / _MEMO_PATH).write_text("memo\n", encoding="utf-8")
    _git(root, "add", _MEMO_PATH)
    _git(root, "commit", "-q", "-m", "deliver")
    sha = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", f"refs/coordinator/inbox-pin/{sha}", sha)
    _git(root, "update-ref", f"refs/remotes/origin/{_BRANCH}", sha if remote_has_path else base)
    return sha


def _pending(worktree: Path, sha: str, receiver_root: Path) -> None:
    from coordinator_core.ops.fleet import _memo_push_pending as pp

    pp.write_pending(worktree, {
        "receiver_root": str(receiver_root), "remote": "origin", "branch": _BRANCH,
        "path": _MEMO_PATH, "blob_sha": "c" * 40,
        "message": "cross-repo memo delivery: reply-x\n\nSession-Id: 32e4e31c-aaaa\n",
        "commit_sha": sha, "parent_sha": "d" * 40,
    })


@pytest.mark.spawns_process
class TestPushPendingLeg:
    def _setup(self, worktree: Path, *, remote_has_path: bool) -> tuple[str, Path]:
        recv = worktree.parent / f"recv-{worktree.name}"
        sha = _receiver(recv, remote_has_path=remote_has_path)
        _pending(worktree, sha, recv)
        return sha, recv

    def _records(self, worktree: Path) -> list[Path]:
        return list(worktree.joinpath(*_SENT_REC).rglob("*.json"))

    def test_delivered_dry_run_reports_and_removes_nothing(self, worktree) -> None:
        sha, _ = self._setup(worktree, remote_has_path=True)
        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)
        assert [(e["state"], e["action"]) for e in result["push_pending"]] == [
            ("delivered_remote_verified", "would_remove")
        ]
        assert (worktree / ".coordinator-local/memo-outbox/push-pending" / f"{sha}.json").exists()
        assert self._records(worktree) == []

    def test_delivered_records_delivery_and_removes_row(self, worktree) -> None:
        sha, recv = self._setup(worktree, remote_has_path=True)
        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert [e["action"] for e in result["push_pending"]] == ["removed"]
        pending = worktree / ".coordinator-local/memo-outbox/push-pending" / f"{sha}.json"
        assert not pending.exists()
        [record] = self._records(worktree)
        import json

        row = json.loads(record.read_text(encoding="utf-8"))
        assert row["delivery_commit_sha"] == sha and row["delivered_to"] == _MEMO_PATH
        assert row["topic"] == "reply-x"
        assert not (worktree / ".coordinator-local/memo-outbox/sent-ledger.jsonl").exists()
        assert _git(recv, "for-each-ref", "refs/coordinator/inbox-pin") == ""
        assert str(record) in result["_scope_touch_paths"]

    def test_existing_sent_record_is_reused(self, worktree) -> None:
        from coordinator_core.ops.fleet import memo_sent_records

        sha, _ = self._setup(worktree, remote_has_path=True)
        memo_sent_records.write_record(worktree, {
            "sent_at": datetime.datetime.now(
                datetime.timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "topic": "reply-x", "delivered_to": _MEMO_PATH, "delivery_commit_sha": sha,
            "sent_by": "32e4e31c",
        })
        _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert len(self._records(worktree)) == 1
        assert not (worktree / ".coordinator-local/memo-outbox/push-pending" / f"{sha}.json").exists()

    def test_local_pin_without_remote_path_is_kept_and_typed(self, worktree) -> None:
        sha, recv = self._setup(worktree, remote_has_path=False)
        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        [entry] = result["push_pending"]
        assert entry["state"] == "local_pinned_remote_unconfirmed"
        assert entry["action"] == "kept" and entry["reason"]
        from coordinator_core.ops.fleet import _memo_push_pending as pp

        [row] = pp.list_pending(worktree)
        assert row["state"] == "local_pinned_remote_unconfirmed"
        assert self._records(worktree) == []
        assert _git(recv, "rev-parse", f"refs/coordinator/inbox-pin/{sha}") == sha

    def test_retired_root_is_resolved_to_the_current_home(self, worktree, monkeypatch) -> None:
        base = worktree.parent / f"home-{worktree.name}"
        current = base / ".agent-coordinator-settings" / "group-em"
        sha = _receiver(current, remote_has_path=False)
        legacy = base / ".coordinator-claude-settings" / "group-em"
        _pending(worktree, sha, legacy)
        monkeypatch.setenv("CLAUDE_HOME", str(base))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        result = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)
        [entry] = result["push_pending"]
        assert entry["receiver_root"] == str(current)
        assert entry["retired_receiver_root"] == str(legacy)
        assert entry["state"] == "local_pinned_remote_unconfirmed"

    def test_unpinned_row_stays_undelivered_with_its_reason(self, worktree) -> None:
        sha, recv = self._setup(worktree, remote_has_path=True)
        _git(recv, "update-ref", "-d", f"refs/coordinator/inbox-pin/{sha}")
        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        [entry] = result["push_pending"]
        assert entry["state"] == "undelivered" and "pin" in entry["reason"]
        assert (worktree / ".coordinator-local/memo-outbox/push-pending" / f"{sha}.json").exists()
        assert self._records(worktree) == []

    def test_retired_root_with_local_pin_is_retired_with_receipt_not_retried(
        self, worktree, monkeypatch
    ) -> None:
        import json

        from coordinator_core.ops.fleet import _memo_push_pending as pp

        base = worktree.parent / f"home-{worktree.name}"
        current = base / ".agent-coordinator-settings" / "group-em"
        sha = _receiver(current, remote_has_path=False)
        legacy = base / ".coordinator-claude-settings" / "group-em"
        _pending(worktree, sha, legacy)
        monkeypatch.setenv("CLAUDE_HOME", str(base))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        dry = _memo_reconcile_outbox({"dry_run": True}, repo_root=worktree)
        assert [e["action"] for e in dry["push_pending"]] == ["would_retire"]
        assert len(pp.list_pending(worktree)) == 1
        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        [entry] = result["push_pending"]
        assert entry["action"] == "retired"
        assert pp.list_pending(worktree) == []
        receipt = json.loads(Path(entry["receipt"]).read_text(encoding="utf-8"))
        assert receipt["retired_receiver_root"] == str(legacy)
        assert receipt["local_pin"]["commit_sha"] == sha
        assert receipt["remote_open_item"]["status"] == "open"
        assert receipt["remote_open_item"]["branch"] == _BRANCH
        assert entry["receipt"] in result["_scope_touch_paths"]
        assert _git(current, "rev-parse", f"refs/coordinator/inbox-pin/{sha}") == sha

    def test_unchanged_kept_row_is_not_rewritten_or_claimed(self, worktree) -> None:
        self._setup(worktree, remote_has_path=False)
        first = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert first["_scope_touch_paths"]
        second = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert "_scope_touch_paths" not in second

    def test_malformed_pending_record_is_an_error_entry_not_an_abort(
        self, worktree, monkeypatch
    ) -> None:
        from coordinator_core.ops.fleet import _memo_push_pending as pp

        sha, _ = self._setup(worktree, remote_has_path=True)
        _pending(worktree, "e" * 40, worktree.parent / "elsewhere")
        real = pp.classify_pending

        def _classify(record, **kw):
            if record["commit_sha"] == "e" * 40:
                raise KeyError("remote")
            return real(record, **kw)

        monkeypatch.setattr(pp, "classify_pending", _classify)
        result = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        actions = sorted(e["action"] for e in result["push_pending"])
        assert actions == ["error", "removed"]
        [err] = [e for e in result["push_pending"] if e["action"] == "error"]
        assert err["reason"]
        assert result["exit_code"] == 0

    def test_retire_never_pushes_and_reconcile_is_idempotent(self, worktree, monkeypatch) -> None:
        from coordinator_core.warm import push_cadence

        def _boom(*a, **k):
            raise AssertionError("push_refspec must not be called")

        monkeypatch.setattr(push_cadence, "push_refspec", _boom)
        base = worktree.parent / f"home-{worktree.name}"
        current = base / ".agent-coordinator-settings" / "group-em"
        sha = _receiver(current, remote_has_path=False)
        _pending(worktree, sha, base / ".coordinator-claude-settings" / "group-em")
        monkeypatch.setenv("CLAUDE_HOME", str(base))
        monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
        first = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert [e["action"] for e in first["push_pending"]] == ["retired"]
        second = _memo_reconcile_outbox({"dry_run": False}, repo_root=worktree)
        assert second["push_pending"] == []
