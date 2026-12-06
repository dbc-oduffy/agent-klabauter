
from __future__ import annotations

import pytest

from coordinator_core.write_guards import block_priority_ledger_edit as guard


_OVERRIDE_ENV = "COORDINATOR_OVERRIDE_PRIORITY_LEDGER_EDIT"


@pytest.fixture(autouse=True)
def _clear_override_env(monkeypatch):
    monkeypatch.delenv(_OVERRIDE_ENV, raising=False)


class TestDeniesLedgerEdit:
    def test_write_to_ledger_entry_denied(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "state/priority-ledger/hnd-abc123.yaml",
                "content": "priority: urgent\n",
            },
        }

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "priority-set" in reason
        assert "priority.set" in reason

    def test_deny_reason_leads_with_route_and_names_no_override(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "state/priority-ledger/hnd-abc123.yaml",
                "content": "priority: urgent\n",
            },
        }

        result = guard.check(payload)
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]

        assert reason.index("priority-set") < reason.index("hand-editing")
        assert "Use instead" in reason
        assert "override" not in reason.lower()

    def test_edit_to_ledger_entry_denied(self):
        payload = {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": "state/priority-ledger/hnd-abc123.yaml",
                "old_string": "priority: high",
                "new_string": "priority: urgent",
            },
        }

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_multiedit_to_ledger_entry_denied(self):
        payload = {
            "tool_name": "MultiEdit",
            "tool_input": {
                "file_path": "state/priority-ledger/hnd-abc123.yaml",
                "edits": [
                    {"old_string": "priority: high", "new_string": "priority: urgent"}
                ],
            },
        }

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_absolute_path_under_resolved_root_denied(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "/Users/someone/X/agent-klabauter/state/priority-ledger/hnd-abc123.yaml",
                "content": "priority: urgent\n",
            },
        }

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_backslash_path_denied(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": r"C:\Users\someone\X\agent-klabauter\state\priority-ledger\hnd-abc123.yaml",
                "content": "priority: urgent\n",
            },
        }

        result = guard.check(payload)

        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


class TestPassThrough:
    def test_intent_inbox_sibling_dir_passes_through(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "state/priority-ledger-intent-inbox/cockpit-001.yaml",
                "content": "target_id: hnd-abc123\n",
            },
        }

        assert guard.check(payload) is None

    def test_ledger_directory_itself_passes_through(self):
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "state/priority-ledger/",
                "content": "",
            },
        }

        assert guard.check(payload) is None

    def test_unrelated_file_passes_through(self):
        payload = {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": "state/priority-ledger.md",
                "old_string": "a",
                "new_string": "b",
            },
        }

        assert guard.check(payload) is None

    def test_non_matching_tool_passes_through(self):
        payload = {
            "tool_name": "Read",
            "tool_input": {"file_path": "state/priority-ledger/hnd-abc123.yaml"},
        }

        assert guard.check(payload) is None

    def test_override_env_set_passes_through(self, monkeypatch):
        monkeypatch.setenv(_OVERRIDE_ENV, "1")
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "state/priority-ledger/hnd-abc123.yaml",
                "content": "priority: urgent\n",
            },
        }

        assert guard.check(payload) is None

    def test_missing_file_path_passes_through(self):
        payload = {"tool_name": "Write", "tool_input": {}}

        assert guard.check(payload) is None

    def test_malformed_payload_fails_open(self):
        payload = {"tool_name": "Write", "tool_input": "not-a-dict"}

        assert guard.check(payload) is None
