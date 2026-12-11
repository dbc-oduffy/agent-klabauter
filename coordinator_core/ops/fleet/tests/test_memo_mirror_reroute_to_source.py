"""A memo addressed to a klabauter publish mirror lands in its source repo's inbox and carries
a `rerouted_from` receipt on the envelope, the sent record and the sent copy."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.fleet._memo_anchor import anchor_names
from coordinator_core.ops.fleet.memo_draft import REJECTION_CLASS_SELF_ADDRESSED, _memo_draft
from coordinator_core.ops.fleet.memo_send import _memo_send
from coordinator_core.ops.fleet.tests.test_memo_send import (
    _make_claude_home,
    _make_receiver_git_repo,
    _make_sender_git_repo,
    _write_draft,
)

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_SOURCE_ID = "agent-klabauter-em"


def _anchored_names(repo: Path) -> list[str]:
    return [name for name, _c, _b in anchor_names(resolve_git_common_dir(repo)) if name.endswith(".md")]


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    sender = _make_sender_git_repo(tmp_path)
    mirror = _make_receiver_git_repo(tmp_path, name="agent-klabauter")
    source = _make_receiver_git_repo(tmp_path, name="source-repo")
    home = _make_claude_home(tmp_path, {"agent_klabauter": mirror, "agent_klabauter": source})
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    return sender, mirror, source


class TestKlabauterMirrorSendReroutes:
    def test_send_lands_in_source_inbox_with_receipt_in_all_three_places(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, mirror, source = _world(tmp_path, monkeypatch)
        _write_draft(sender, "reroute-topic", to="agent-klabauter-em")

        result = _memo_send({"dry_run": False, "topic": "reroute-topic"}, repo_root=sender)

        assert result["exit_code"] == 0, result
        assert result["failed"] == []
        assert len(_anchored_names(source)) == 1
        assert _anchored_names(mirror) == []
        assert not any((mirror / "cross-repo" / "inbox").glob("*reroute-topic*"))

        acted = result["acted"][0]
        assert acted["rerouted_from"] == "agent-klabauter-em"
        record = json.loads((sender / acted["sent_record"]).read_text(encoding="utf-8"))
        assert record["rerouted_from"] == "agent-klabauter-em"
        sent_copy = (sender / acted["sent_receipt"]).read_text(encoding="utf-8")
        assert "rerouted_from: agent-klabauter-em" in sent_copy
        assert sent_copy.index("delivered_to:") < sent_copy.index("rerouted_from:")

    def test_ordinary_receiver_carries_no_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, _mirror, source = _world(tmp_path, monkeypatch)
        _write_draft(sender, "plain-topic", to="agent-klabauter-em")

        result = _memo_send({"dry_run": False, "topic": "plain-topic"}, repo_root=sender)

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert "rerouted_from" not in acted
        record = json.loads((sender / acted["sent_record"]).read_text(encoding="utf-8"))
        assert "rerouted_from" not in record
        assert "rerouted_from" not in (sender / acted["sent_receipt"]).read_text(encoding="utf-8")

    def test_cc_leg_carries_the_receipt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, mirror, source = _world(tmp_path, monkeypatch)
        to_repo = _make_receiver_git_repo(tmp_path, name="to-repo")
        local = (
            tmp_path / "claude-home" / ".agent-coordinator-settings" / "machine-local"
            / "registry.local.toml"
        )
        local.write_text(
            local.read_text(encoding="utf-8")
            + '"repos.project_rag" = "' + str(to_repo).replace("\\", "\\\\") + '"\n',
            encoding="utf-8",
        )
        draft = _write_draft(sender, "cc-reroute", to="example-retrieval-repo-em")
        text = draft.read_text(encoding="utf-8").replace(
            'to: "example-retrieval-repo-em"\n', 'to: "example-retrieval-repo-em"\ncc: "agent-klabauter-em"\n',
        )
        draft.write_text(text, encoding="utf-8", newline="\n")

        result = _memo_send({"dry_run": False, "topic": "cc-reroute"}, repo_root=sender)

        assert result["exit_code"] == 0, result
        acted = result["acted"][0]
        assert "rerouted_from" not in acted
        assert [leg["rerouted_from"] for leg in acted["cc_delivered"]] == ["agent-klabauter-em"]
        assert len(_anchored_names(source)) == 1
        assert _anchored_names(mirror) == []


class TestKlabauterMirrorDraftFromSourceIsSelfAddressed:
    def test_draft_from_the_source_to_its_mirror_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sender, _mirror, _source = _world(tmp_path, monkeypatch)
        result = _memo_draft(
            {
                "dry_run": False, "topic": "self-reroute", "to": "agent-klabauter-em",
                "title": "t", "kind": "fyi", "from_id": _SOURCE_ID, "classify_receiver": True,
            },
            repo_root=sender / ".git",
        )
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)
        assert result["rejection_class"] == REJECTION_CLASS_SELF_ADDRESSED
