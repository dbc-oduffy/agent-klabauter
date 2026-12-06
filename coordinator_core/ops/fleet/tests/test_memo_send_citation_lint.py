"""memo.send repo-qualifies a cross-repo send's body when it cites a
docs/state/coordinator/archive/cross-repo path without a repo qualifier —
C3 (docs/plans/2026-09-11-memo-send-path-fail-loud.md), fixed at send time
rather than held/refused (memo friction item 5,
cross-repo/inbox/2026-09-28-example-retrieval-repo-em-memo-send-friction.md): an
unqualified path in a memo sent from repo X means repo X, so it is
qualified and delivered on the FIRST call, never a second identical retry.

Unit tests (no spawn marker) exercise `_repo_qualifier_names` /
`_unqualified_path_citations` / `_qualify_unqualified_citations` directly.
Op-level tests (`cadence` + `spawns_process`) seed a sender/receiver pair
the same way `test_memo_send_duplicate_reply_warning.py` does and call
`_memo_send`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.fleet.memo_send import (
    _memo_send,
    _qualify_unqualified_citations,
    _repo_qualifier_names,
    _send_ack_path,
    _unqualified_path_citations,
)
from coordinator_core.ops.fleet.tests.test_memo_send import (
    _make_claude_home,
    _make_receiver_git_repo,
    _make_sender_git_repo,
    _write_draft,
)
from coordinator_core.ops.fleet.tests.test_memo_send_duplicate_reply_warning import (
    _seed_prior_reply_row,
)

_QUALIFIERS = frozenset({"coordinator-content-repo", "project-rag", "agent-klabauter", "receiver-repo"})


# ---------------------------------------------------------------------------
# _repo_qualifier_names
# ---------------------------------------------------------------------------

class TestRepoQualifierNames:
    def test_registry_key_lowercased_and_underscore_to_hyphen(self) -> None:
        names = _repo_qualifier_names({"project_rag": "/some/path/receiver-repo"})
        assert "project-rag" in names

    def test_basename_of_registry_path_included(self) -> None:
        names = _repo_qualifier_names({"project_rag": "/some/path/receiver-repo"})
        assert "receiver-repo" in names

    def test_empty_registry_yields_empty_set(self) -> None:
        assert _repo_qualifier_names({}) == frozenset()

    def test_none_registry_yields_empty_set(self) -> None:
        assert _repo_qualifier_names(None) == frozenset()


# ---------------------------------------------------------------------------
# _unqualified_path_citations
# ---------------------------------------------------------------------------

class TestUnqualifiedPathCitations:
    def test_repo_colon_path_form_not_flagged(self) -> None:
        body = "See coordinator-content-repo coordinator/docs/wiki/x.md for detail."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == []

    def test_repo_colon_path_with_line_number_not_flagged(self) -> None:
        body = "example-retrieval-repo:mcp/x.py:12 has the bug."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == []

    def test_repo_name_backticked_path_not_flagged(self) -> None:
        body = "agent-klabauter `coordinator/bin/x` is the file."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == []

    def test_url_form_not_flagged(self) -> None:
        body = "https://github.com/o/r/blob/main/docs/x.md is the link."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == []

    def test_bare_docs_path_flagged(self) -> None:
        body = "See docs/x.md for detail."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == ["docs/x.md"]

    def test_bare_state_path_flagged(self) -> None:
        body = "state/lessons/y.md has the note."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == ["state/lessons/y.md"]

    def test_unknown_preceding_name_does_not_qualify(self) -> None:
        body = "see docs/x.md for detail."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == ["docs/x.md"]

    def test_repeated_path_reported_once(self) -> None:
        body = "docs/x.md is discussed. Also read docs/x.md again."
        hits = _unqualified_path_citations(body, _QUALIFIERS)
        assert hits == ["docs/x.md"]

    def test_does_not_read_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Negative-spec smoke: a body naming a path that does not exist on
        # disk still runs to completion (no file read attempted).
        monkeypatch.chdir(tmp_path)
        hits = _unqualified_path_citations("docs/does-not-exist-anywhere.md", _QUALIFIERS)
        assert hits == ["docs/does-not-exist-anywhere.md"]


# ---------------------------------------------------------------------------
# _qualify_unqualified_citations
# ---------------------------------------------------------------------------

class TestQualifyUnqualifiedCitations:
    def test_bare_path_gets_sender_qualified(self) -> None:
        body = "See docs/x.md for detail."
        out = _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag")
        assert out == "See example-retrieval-repo:docs/x.md for detail."

    def test_already_qualified_path_untouched(self) -> None:
        body = "See agent-klabauter coordinator/bin/x for detail."
        out = _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag")
        assert out == body

    def test_multiple_bare_paths_all_qualified(self) -> None:
        body = "docs/x.md and state/y.md both matter."
        out = _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag")
        assert out == "example-retrieval-repo:docs/x.md and example-retrieval-repo:state/y.md both matter."

    @pytest.mark.parametrize("fence", ["```", "~~~", "  ```", "    ~~~~"])
    def test_fenced_block_byte_identical_prose_still_qualified(self, fence) -> None:
        block = (
            f"{fence}\npython scripts/x.py --out state/xl_exit/w.json\n{fence.lstrip()}\n"
        )
        body = "Run docs/a.md first:\n" + block + "Then read state/b.md.\n"
        out = _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag")
        assert block in out
        assert out == (
            "Run example-retrieval-repo:docs/a.md first:\n" + block
            + "Then read example-retrieval-repo:state/b.md.\n"
        )
        assert _unqualified_path_citations(body, _QUALIFIERS) == ["docs/a.md", "state/b.md"]

    def test_unclosed_fence_protects_to_end(self) -> None:
        body = "```\ncat docs/x.md\n"
        assert _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag") == body

    def test_no_candidates_returns_body_unchanged(self) -> None:
        body = "Nothing path-shaped here."
        out = _qualify_unqualified_citations(body, _QUALIFIERS, "project-rag")
        assert out == body


# ---------------------------------------------------------------------------
# Op-level
# ---------------------------------------------------------------------------

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


@pytest.fixture()
def sender_and_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    sender_repo = _make_sender_git_repo(tmp_path)
    receiver_repo = _make_receiver_git_repo(tmp_path)
    claude_home = _make_claude_home(tmp_path, {"project_rag": receiver_repo})
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    return sender_repo, receiver_repo


def _touch(root: Path, rel: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n", encoding="utf-8")


def _send_and_read(sender_repo, receiver_repo, topic, body):
    _write_draft(sender_repo, topic, body=body)
    result = _memo_send({"dry_run": False, "topic": topic}, repo_root=sender_repo)
    assert result["exit_code"] == 0, result
    inbox = [
        p for p in (receiver_repo / "cross-repo" / "inbox").glob("*.md")
        if p.name != ".gitkeep"
    ]
    assert len(inbox) == 1
    return result["acted"][0], inbox[0].read_text(encoding="utf-8")


class TestCitationOwnerDecisionTable:
    def test_sender_only_qualified_as_sender(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(sender_repo, "docs/s.md")
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-sender", "See docs/s.md here.\n",
        )
        assert "agent-klabauter-engine:docs/s.md" in delivered
        assert "citations_unresolved" not in acted

    def test_receiver_only_no_sender_ancestor_qualified_as_receiver(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(receiver_repo, "docs/r.md")
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-receiver", "See docs/r.md here.\n",
        )
        assert f"{receiver_repo.name.lower()}:docs/r.md" in delivered
        assert "agent-klabauter-engine:docs/r.md" not in delivered
        assert "citations_unresolved" not in acted

    def test_receiver_only_with_sender_ancestor_qualified_as_receiver(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        (sender_repo / "state" / "queue-grind" / "bug").mkdir(parents=True)
        _touch(receiver_repo, "state/queue-grind/bug/runs/r.json")
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-absent",
            "Missing: state/queue-grind/bug/runs/r.json never written.\n",
        )
        assert f"{receiver_repo.name.lower()}:state/queue-grind/bug/runs/r.json" in delivered
        assert "agent-klabauter-engine:state" not in delivered
        assert "citations_unresolved" not in acted

    def test_explicit_peer_qualifier_untouched(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(receiver_repo, "docs/q.md")
        _, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-explicit", "See example-retrieval-repo:docs/q.md here.\n",
        )
        assert "See example-retrieval-repo:docs/q.md here." in delivered
        assert "agent-klabauter-engine:" not in delivered

    def test_both_left_bare_and_reported(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(sender_repo, "docs/b.md")
        _touch(receiver_repo, "docs/b.md")
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-both", "See docs/b.md here.\n",
        )
        assert "See docs/b.md here." in delivered
        assert acted["citations_ambiguous"] == ["docs/b.md"]
        assert "citations_unresolved" not in acted

    def test_neither_left_bare_and_reported(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-neither", "See docs/n.md here.\n",
        )
        assert "See docs/n.md here." in delivered
        assert acted["citations_unresolved"] == ["docs/n.md"]

    def test_one_tree_path_in_neither_list(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(sender_repo, "docs/one.md")
        acted, delivered = _send_and_read(
            sender_repo, receiver_repo, "owner-one", "See docs/one.md here.\n",
        )
        assert "agent-klabauter-engine:docs/one.md" in delivered
        assert "citations_unresolved" not in acted
        assert "citations_ambiguous" not in acted

    def test_neither_tree_with_sender_ancestor_left_bare_and_warned(
        self, sender_and_receiver, caplog: pytest.LogCaptureFixture,
    ) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        (sender_repo / "state" / "queue-grind" / "bug").mkdir(parents=True)
        with caplog.at_level("WARNING"):
            acted, delivered = _send_and_read(
                sender_repo, receiver_repo, "owner-neither-anc",
                "See state/queue-grind/bug/runs/z.json here.\n",
            )
        assert "See state/queue-grind/bug/runs/z.json here." in delivered
        assert "agent-klabauter-engine:state" not in delivered
        assert acted["citations_unresolved"] == ["state/queue-grind/bug/runs/z.json"]
        assert "held by neither repo" in caplog.text

    def test_notice_names_per_path_owner(self) -> None:
        from coordinator_core.ops.fleet.memo_send import _citation_lint_notice
        notice = _citation_lint_notice(
            ["docs/a.md", "docs/b.md"], "snd", {"docs/a.md": "snd", "docs/b.md": "rcv"},
        )
        assert "docs/a.md -> snd:docs/a.md" in notice
        assert "docs/b.md -> rcv:docs/b.md" in notice
        assert "as the sender's" not in notice

    def test_send_names_sender_receipt_path(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        acted, _ = _send_and_read(
            sender_repo, receiver_repo, "owner-receipt", "No paths.\n",
        )
        assert acted["sent_receipt"] == ".coordinator-local/memo-outbox/sent/owner-receipt.md"
        assert (sender_repo / acted["sent_receipt"]).is_file()


class TestCitationLintQualifiesInsteadOfHolding:
    def test_bare_path_qualified_and_delivered_on_first_call(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _touch(sender_repo, "docs/x.md")
        _write_draft(
            sender_repo, "bare-path-topic",
            body="See docs/x.md for detail.\n",
        )

        first = _memo_send({"dry_run": False, "topic": "bare-path-topic"}, repo_root=sender_repo)
        assert first["exit_code"] == 0, first
        inbox = [
            p for p in (receiver_repo / "cross-repo" / "inbox").glob("*.md")
            if p.name != ".gitkeep"
        ]
        assert len(inbox) == 1
        delivered = inbox[0].read_text(encoding="utf-8")
        assert "agent-klabauter-engine:docs/x.md" in delivered

    def test_qualified_path_delivers_first_call(self, sender_and_receiver) -> None:
        sender_repo, receiver_repo = sender_and_receiver
        _write_draft(
            sender_repo, "qualified-path-topic",
            body="See example-retrieval-repo:docs/x.md for detail.\n",
        )

        result = _memo_send({"dry_run": False, "topic": "qualified-path-topic"}, repo_root=sender_repo)
        assert result["exit_code"] == 0, result

    def test_self_send_bare_path_delivers_first_call(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sender_repo = _make_sender_git_repo(tmp_path)
        (sender_repo / "cross-repo" / "inbox").mkdir(parents=True)
        (sender_repo / "cross-repo" / "inbox" / ".gitkeep").write_text("", encoding="utf-8")
        claude_home = _make_claude_home(tmp_path, {"project_rag": sender_repo})
        monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
        _write_draft(
            sender_repo, "self-send-topic",
            body="See docs/x.md for detail.\n",
        )

        result = _memo_send({"dry_run": False, "topic": "self-send-topic"}, repo_root=sender_repo)
        assert result["exit_code"] == 0, result

    def test_c2_holds_while_c3_qualifies_silently_in_the_background(self, sender_and_receiver, caplog: pytest.LogCaptureFixture) -> None:
        # C2 (duplicate reply) still holds and refuses; C3 (citation lint) no
        # longer holds — it qualifies the body and logs a notice, so the
        # SAME first call that C2 refuses already carries the fixed body
        # once C2's own predicate clears on retry.
        sender_repo, receiver_repo = sender_and_receiver
        _touch(sender_repo, "docs/x.md")
        _seed_prior_reply_row(
            sender_repo,
            in_reply_to="orig.md",
            sent_by="session-a",
        )
        _write_draft(
            sender_repo, "both-warnings-topic",
            body="See docs/x.md for detail.\n",
        )
        # Splice an in_reply_to onto the staged draft so C2's predicate fires.
        draft_path = sender_repo / "state" / "memo-outbox" / "both-warnings-topic.md"
        text = draft_path.read_text(encoding="utf-8")
        text = text.replace(
            'sent_by: "d218a65c-2c5b-472e-879c-ae9ed1747030"\n',
            'sent_by: "d218a65c-2c5b-472e-879c-ae9ed1747030"\n'
            'in_reply_to: "orig.md"\n',
        )
        draft_path.write_text(text, encoding="utf-8", newline="\n")

        first = _memo_send({"dry_run": False, "topic": "both-warnings-topic"}, repo_root=sender_repo)
        assert first["exit_code"] == 1
        assert _send_ack_path(sender_repo, "duplicate-reply:both-warnings-topic").is_file()
        assert _send_ack_path(sender_repo, "citation-lint:both-warnings-topic").is_file()
        refusal = caplog.text
        assert "already answered" in refusal
        assert "were not repo-qualified" in refusal

        second = _memo_send({"dry_run": False, "topic": "both-warnings-topic"}, repo_root=sender_repo)
        assert second["exit_code"] == 0, second
        inbox = [
            p for p in (receiver_repo / "cross-repo" / "inbox").glob("*.md")
            if p.name != ".gitkeep"
        ]
        assert len(inbox) == 1
        delivered = inbox[0].read_text(encoding="utf-8")
        assert "agent-klabauter-engine:docs/x.md" in delivered
