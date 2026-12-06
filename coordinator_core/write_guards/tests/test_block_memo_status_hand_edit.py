
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.write_guards import block_memo_status_hand_edit as guard


_OVERRIDE_ENV = "COORDINATOR_OVERRIDE_MEMO_STATUS_HAND_EDIT"

_INBOX_MEMO_OPEN = """---
title: "Indirection guard rejects prose in a memo title"
from: "example-cockpit-repo-em"
to: "agent-klabauter-em"
created: 2026-07-26
status: open
delivery_mode: receiver-repo
summary: "Guard matches command text against --title prose."
kind: "ask"
---

Two findings from completing cockpit's shell-script migration today.
"""

_OUTBOX_DRAFT_OPEN = """---
title: "Central-owned bugs in agent-klabauter backlog"
from: "agent-klabauter-em"
to: "claude-central-em"
created: 2026-07-25
status: open
kind: "ask"
---

Draft body, hand-authored before send.
"""


def _resolve_root_for(repo_root: Path):
    def _fake(cwd):
        return str(repo_root)

    return _fake


def _payload(repo_root: Path, rel_file_path: str, tool_name: str = "Edit", **tool_input_extra) -> dict:
    tool_input = {"file_path": rel_file_path}
    tool_input.update(tool_input_extra)
    return {
        "tool_name": tool_name,
        "tool_input": tool_input,
        "cwd": str(repo_root),
    }


@pytest.fixture(autouse=True)
def _clear_override_env(monkeypatch):
    monkeypatch.delenv(_OVERRIDE_ENV, raising=False)


@pytest.fixture(autouse=True)
def _default_no_live_claim(monkeypatch):
    monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: False)


def _write_memo(tmp_path: Path, rel_dir: str, name: str, body: str) -> Path:
    memo_dir = tmp_path / rel_dir
    memo_dir.mkdir(parents=True, exist_ok=True)
    memo_path = memo_dir / name
    memo_path.write_text(body, encoding="utf-8")
    return memo_path


class TestActualIncidentMutationDenied:
    def test_inbox_status_open_to_actioned_edit_is_denied_under_a_live_claim(
        self, tmp_path, monkeypatch
    ):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-cockpit-repo-em-guard-title-false-positive-and-validator-rehoming.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "resolve-memo" in reason

    def test_archive_status_open_to_actioned_edit_is_denied_under_a_live_claim(
        self, tmp_path, monkeypatch
    ):
        repo_root = tmp_path
        memo_name = "2026-07-20-some-sender-some-topic.md"
        _write_memo(tmp_path, "cross-repo/archive", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/archive/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestLiveClaimGate:
    def test_inbox_status_edit_with_no_live_claim_is_advisory_not_denied(
        self, tmp_path, monkeypatch
    ):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)

        assert result is not None
        out = result["hookSpecificOutput"]
        assert "permissionDecision" not in out
        assert "additionalContext" in out
        assert "resolve-memo" in out["additionalContext"]

    def test_inbox_status_edit_with_live_claim_is_denied(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_has_live_claim_reads_the_memo_claims_convention(self, tmp_path, monkeypatch):
        monkeypatch.undo()
        common_dir = tmp_path / ".git"
        common_dir.mkdir()
        monkeypatch.setattr(guard, "_resolve_git_common_dir", lambda cwd: str(common_dir))

        assert guard._has_live_claim(str(tmp_path), "some-memo.md") is False

        claim_dir = hub_for_common(common_dir) / "memo-claims" / "some-memo.md"
        claim_dir.mkdir(parents=True)
        monkeypatch.setattr(
            "coordinator_core.liveness.cs_claim_holder_live", lambda claim_path: True
        )
        assert guard._has_live_claim(str(tmp_path), "some-memo.md") is True

        monkeypatch.setattr(
            "coordinator_core.liveness.cs_claim_holder_live", lambda claim_path: False
        )
        assert guard._has_live_claim(str(tmp_path), "some-memo.md") is False

        def _raise(claim_path):
            raise RuntimeError("indeterminate liveness read")

        monkeypatch.setattr("coordinator_core.liveness.cs_claim_holder_live", _raise)
        # 2026-08-06 fix (bug-backlog
        # 2026-08-06-block-memo-status-hand-edit-s-liveness-r-dcd9cece63ff):
        # a cs_claim_holder_live exception is INDETERMINATE, not "no claim"
        # -- fails toward deny (True), not toward the advisory degrade.
        assert guard._has_live_claim(str(tmp_path), "some-memo.md") is True

    def test_has_live_claim_fails_toward_deny_on_unresolved_git_common_dir(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.undo()
        monkeypatch.setattr(guard, "_resolve_git_common_dir", lambda cwd: None)

        assert guard._has_live_claim(str(tmp_path), "some-memo.md") is True


_INBOX_MEMO_WITH_STATUS_LOOKING_BODY_LINE = """---
title: "Body prose that echoes a frontmatter field name"
from: "example-cockpit-repo-em"
to: "agent-klabauter-em"
created: 2026-07-26
status: open
delivery_mode: receiver-repo
summary: "Guard matches command text against --title prose."
kind: "ask"
---

status: quoted from the incident transcript, not a frontmatter field.
"""


class TestMatcherAnchoredToRealFrontmatter:
    def test_body_line_that_starts_with_status_colon_is_not_denied_or_advised(
        self, tmp_path, monkeypatch
    ):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(
            tmp_path,
            "cross-repo/inbox",
            memo_name,
            _INBOX_MEMO_WITH_STATUS_LOOKING_BODY_LINE,
        )
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: quoted from the incident transcript, not a frontmatter field.",
            new_string="status: quoted from the incident transcript (revised), not a frontmatter field.",
        )

        assert guard.check(payload) is None

    def test_frontmatter_block_helper_excludes_delimiters_and_body(self):
        text = "---\na: 1\nstatus: open\n---\nbody text\nstatus: not-real\n"
        block = guard._frontmatter_block(text)
        assert block == "a: 1\nstatus: open\n"
        assert "body text" not in block
        assert "not-real" not in block

    def test_frontmatter_block_helper_none_when_no_fence(self):
        assert guard._frontmatter_block("no frontmatter here\nstatus: open\n") is None
        assert guard._frontmatter_block(None) is None


class TestDenyOffersOp:
    def test_deny_reason_offers_resolve_verb_and_disposition_flags(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]

        assert "resolve-memo" in reason
        assert "--actioned-note" in reason

    def test_deny_reason_names_a_subcommand_archive_stamp_cli_actually_advertises(
        self, tmp_path, monkeypatch
    ):
        """Regression guard for the 2026-08-01 cross-repo memo finding: the deny
        text named `memo.transition` verb `resolve` with no runnable CLI binding
        (archive-stamp-cli trampolined claim/action/release but not resolve).
        Asserts the deny text's runnable command line -- `archive-stamp-cli
        resolve-memo ...` -- names a subcommand the CLI's own advertised
        _SUBCOMMANDS string actually lists, so remediation stays reachable if
        either side drifts."""
        import importlib.util
        import sys
        from importlib.machinery import SourceFileLoader

        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        result = guard.check(payload)
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]

        assert "archive-stamp-cli resolve-memo" in reason

        cli_path = (
            Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "archive-stamp-cli.py"
        )
        assert cli_path.is_file(), f"archive-stamp-cli not found at {cli_path}"
        loader = SourceFileLoader("archive_stamp_cli_under_test", str(cli_path))
        spec = importlib.util.spec_from_file_location(
            "archive_stamp_cli_under_test", cli_path, loader=loader
        )
        assert spec is not None and spec.loader is not None
        cli_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cli_mod
        try:
            spec.loader.exec_module(cli_mod)
            assert "resolve-memo" in cli_mod._SUBCOMMANDS
            assert "resolve-memo" in cli_mod._SUBCOMMAND_USAGE
        finally:
            sys.modules.pop(spec.name, None)


class TestPassThrough:
    def test_outbox_draft_status_edit_passes(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "central-owned-bugs-in-agent-klabauter-backlog.md"
        _write_memo(tmp_path, "state/memo-outbox", memo_name, _OUTBOX_DRAFT_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        payload = _payload(
            repo_root,
            f"state/memo-outbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        assert guard.check(payload) is None

    def test_body_only_edit_on_inbox_memo_passes(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="Two findings from completing cockpit's shell-script migration today.",
            new_string="Two findings from completing cockpit's shell-script migration today, revised.",
        )

        assert guard.check(payload) is None

    def test_new_memo_creation_passes(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        (repo_root / "cross-repo" / "inbox").mkdir(parents=True)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        payload = _payload(
            repo_root,
            "cross-repo/inbox/2026-07-26-brand-new-memo.md",
            tool_name="Write",
            content=_INBOX_MEMO_OPEN,
        )

        assert guard.check(payload) is None

    def test_multiedit_status_touch_is_denied_and_body_only_multiedit_passes(
        self, tmp_path, monkeypatch
    ):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        memo_path = _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        denied_payload = {
            "tool_name": "MultiEdit",
            "tool_input": {
                "edits": [
                    {
                        "file_path": f"cross-repo/inbox/{memo_name}",
                        "old_string": "status: open",
                        "new_string": "status: actioned",
                    }
                ]
            },
            "cwd": str(repo_root),
        }
        assert guard.check(denied_payload) is not None

        passthrough_payload = {
            "tool_name": "MultiEdit",
            "tool_input": {
                "edits": [
                    {
                        "file_path": f"cross-repo/inbox/{memo_name}",
                        "old_string": "kind: \"ask\"",
                        "new_string": "kind: \"fyi\"",
                    }
                ]
            },
            "cwd": str(repo_root),
        }
        assert guard.check(passthrough_payload) is None

    def test_write_with_unchanged_status_value_passes(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        new_content = _INBOX_MEMO_OPEN.replace(
            "Two findings from completing cockpit's shell-script migration today.",
            "Two findings from completing cockpit's shell-script migration today, revised.",
        )
        assert "status: open" in new_content

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Write",
            content=new_content,
        )

        assert guard.check(payload) is None

    def test_write_with_changed_status_value_is_denied(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))

        monkeypatch.setattr(guard, "_has_live_claim", lambda cwd, memo_filename: True)
        new_content = _INBOX_MEMO_OPEN.replace("status: open", "status: actioned")

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Write",
            content=new_content,
        )

        result = guard.check(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_case_varied_inbox_path_is_still_in_scope(self):
        """macOS (APFS default) and Windows are case-insensitive filesystems;
        Path.resolve(strict=False) does not case-normalise a non-existent
        path, so a candidate typed with different casing must still pass the
        path-shape and containment gates or the guard is silently bypassed
        by casing alone (the actual write still lands on the real memo).

        The root is resolved rather than written as the POSIX literal
        ``/repo``: on Windows a leading slash is drive-RELATIVE, so
        ``Path.resolve`` anchors the candidate onto the current drive
        (``C:\\repo\\...``) while a literal root stays ``/repo`` and the
        containment prefix can never match -- which made this test fail for
        a reason that has nothing to do with the casing it exists to check.
        Resolving both through the same anchoring keeps the subject intact
        and is a no-op on POSIX."""
        git_root = str(Path("/repo").resolve())

        gated = guard._normalize_and_gate("Cross-Repo/Inbox/2026-07-26-x.md", git_root)
        assert gated is not None

    def test_memo_record_regex_is_case_insensitive(self):
        assert guard._MEMO_RECORD_RE.search("Cross-Repo/Inbox/2026-07-26-x.md")
        assert guard._MEMO_RECORD_RE.search("cross-repo/ARCHIVE/2026-07-26-x.md")

    def test_override_env_set_passes_through(self, tmp_path, monkeypatch):
        repo_root = tmp_path
        memo_name = "2026-07-26-example-memo.md"
        _write_memo(tmp_path, "cross-repo/inbox", memo_name, _INBOX_MEMO_OPEN)
        monkeypatch.setattr(guard, "_resolve_git_root", _resolve_root_for(repo_root))
        monkeypatch.setenv(_OVERRIDE_ENV, "1")

        payload = _payload(
            repo_root,
            f"cross-repo/inbox/{memo_name}",
            tool_name="Edit",
            old_string="status: open",
            new_string="status: actioned",
        )

        assert guard.check(payload) is None
