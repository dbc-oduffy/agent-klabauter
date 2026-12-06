"""A queued Unimatrix send drains on PreLLMCall, the first hook of a goal-snooze continuation turn."""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_unimatrix_muse_hook_drain import hook, root, send  # noqa: E402,F401


def test_a_send_queued_during_a_snooze_drains_on_the_expiry_pre_llm_call(root):
    muse, sid, *_ = root
    assert not hook(root, "SessionStart")
    mid = send(root, "probe snooze-nonce")["msg_id"]
    custody = muse._legs() / "custody"
    assert (custody / f"{mid}.queued").is_file()
    assert hook(root, "PreLLMCall") == [{"hookSpecificOutput": {
        "hookEventName": "PreLLMCall", "additionalContext": "[unimatrix from codex.box] probe snooze-nonce"}}]
    assert (custody / f"{mid}.delivered").is_file() and not (custody / f"{mid}.queued").exists()
    assert not hook(root, "PreLLMCall")


def test_pre_llm_call_without_queued_mail_emits_nothing_and_other_events_stay_refused(root):
    muse, *_ = root
    assert not hook(root, "PreLLMCall")
    send(root, "kept")
    assert not hook(root, "Stop")
    assert not hook(root, "Notification")
    assert hook(root, "PreLLMCall")


def test_pre_llm_call_from_a_foreign_session_does_not_drain(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    send(root, "mine")
    out = []
    muse.handle_hook({"hook_event_name": "PreLLMCall", "session_id": str(uuid.uuid4())}, out.append)
    assert not out
    assert hook(root, "PreLLMCall")
