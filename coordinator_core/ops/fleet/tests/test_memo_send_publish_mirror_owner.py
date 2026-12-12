"""memo.send to a publish-mirror receiver delivers to the owner's inbox and parks nothing; the
refusal that remains for an ownerless mirror is not circular."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.ops.fleet._memo_resolver import PUBLISH_MIRROR_MARKER
from coordinator_core.ops.fleet.memo_draft import _memo_draft
from coordinator_core.ops.fleet.memo_send import _memo_send
from coordinator_core.ops.fleet.tests.test_memo_send import (
    _make_claude_home,
    _make_receiver_git_repo,
    _make_sender_git_repo,
    _write_draft,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _outbox_drafts(sender: Path) -> list[Path]:
    return sorted((sender / "state" / "memo-outbox").glob("*.md"))


def _inbox_files(repo: Path) -> list[Path]:
    return sorted(p for p in (repo / "cross-repo" / "inbox").glob("*.md"))


def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, keys: tuple[str, ...], mirror_name: str,
) -> tuple[Path, Path, Path]:
    sender = _make_sender_git_repo(tmp_path)
    mirror = _make_receiver_git_repo(tmp_path, name=mirror_name)
    owner = _make_receiver_git_repo(tmp_path, name="owner-repo")
    repos = {key: mirror for key in keys}
    repos["agent_klabauter"] = owner
    monkeypatch.setenv("CLAUDE_HOME", str(_make_claude_home(tmp_path, repos)))
    return sender, mirror, owner


class TestSendToPublishMirrorDeliversToOwner:
    @pytest.mark.parametrize(
        ("to", "key"),
        [("agent-klabauter-em", "agent_klabauter"), ("claude-klabauter-em", "claude_klabauter")],
    )
    def test_klabauter_ids_deliver_to_owner_and_do_not_park(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, to: str, key: str,
    ) -> None:
        sender, mirror, owner = _world(
            tmp_path, monkeypatch, keys=(key,), mirror_name="agent-klabauter",
        )
        _write_draft(sender, "to-mirror", to=to)
        assert len(_outbox_drafts(sender)) == 1

        result = _memo_send({"dry_run": False, "topic": "to-mirror"}, repo_root=sender)

        assert result["exit_code"] == 0, result
        assert result["failed"] == []
        assert len(_anchored(owner)) == 1
        assert _inbox_files(mirror) == [] and _anchored(mirror) == []
        assert _outbox_drafts(sender) == []

    def test_marker_declared_mirror_under_any_basename_delivers_to_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, mirror, owner = _world(
            tmp_path, monkeypatch, keys=("agent_klabauter",), mirror_name="renamed-mirror",
        )
        (mirror / PUBLISH_MIRROR_MARKER).write_text("m\n", encoding="utf-8")
        _write_draft(sender, "marker-mirror", to="agent-klabauter-em")

        result = _memo_send({"dry_run": False, "topic": "marker-mirror"}, repo_root=sender)

        assert result["exit_code"] == 0, result
        assert _anchored(mirror) == []
        assert len(_anchored(owner)) == 1
        assert _outbox_drafts(sender) == []


class TestOwnerlessMirrorStillRefusesAndParks:
    def test_coordinator_claude_mirror_is_refused_without_naming_itself(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, mirror, _owner = _world(
            tmp_path, monkeypatch, keys=("coordinator_claude",), mirror_name="coordinator-claude",
        )
        _write_draft(sender, "to-ownerless", to="coordinator-claude-em")

        result = _memo_send({"dry_run": False, "topic": "to-ownerless"}, repo_root=sender)

        assert result["exit_code"] != 0
        assert _anchored(mirror) == []
        assert len(_outbox_drafts(sender)) == 1
        text = str(result)
        assert "publish mirror" in text
        assert "Send coordinator/doctrine topics to coordinator-claude-em" not in text


class TestDraftAgreesWithSend:
    def test_draft_to_a_mirror_with_an_owner_is_not_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, _mirror, _owner = _world(
            tmp_path, monkeypatch, keys=("agent_klabauter",), mirror_name="agent-klabauter",
        )
        result = _memo_draft(
            {
                "dry_run": True, "topic": "draft-mirror", "to": "agent-klabauter-em",
                "title": "t", "kind": "fyi", "from_id": "some-sender-em",
                "classify_receiver": True,
            },
            repo_root=sender / ".git",
        )
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)
        assert result.get("rejection_class") != "publish_target_rejected", result


def _anchored(repo: Path) -> list[str]:
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.fleet._memo_anchor import anchor_names

    return [n for n, _c, _b in anchor_names(resolve_git_common_dir(repo)) if n.endswith(".md")]
