"""PM gradient live path: a main-EM muse payload nags on code edits 1-3, denies on the 4th
consecutive one, and never denies or counts prose. Entry point: nudge_em_code_dispatch.op."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as _mod
from coordinator_core.hooks.nudge_em_code_dispatch import op


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    git = tmp_path / "repo" / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.setattr(_mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(leaf, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, file_path: False)
    monkeypatch.setattr(_mod, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(leaf, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    import coordinator_core.machine_profile as mp

    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")


def _payload(path: str = "/repo/pkg/module.py", sid: str = "sess-gradient") -> dict:
    return {"tool_name": "Edit", "session_id": sid,
            "tool_input": {"file_path": path, "old_string": "def f(): pass",
                           "new_string": "def f(): return compute(a, b, c)"}}


def _kind(result) -> str:
    if result is None:
        return "none"
    if not result:
        return "silent"
    out = result["hookSpecificOutput"]
    return "deny" if out.get("permissionDecision") == "deny" else "nag"


def test_four_consecutive_code_edits_nag_once_stay_silent_then_deny() -> None:
    assert [_kind(op(_payload())) for _ in range(4)] == ["nag", "silent", "silent", "deny"]


def test_prose_and_data_edits_are_never_denied_or_counted() -> None:
    for path in ("/repo/notes.md", "/repo/data.json", "/repo/cfg.yaml"):
        assert op(_payload(path)) is None
    assert [_kind(op(_payload())) for _ in range(4)] == ["nag", "silent", "silent", "deny"]


_CALL = 'Workflow({name: "coordinator:engine-ask"'


def test_the_fourth_edit_deny_is_an_imperative_naming_the_engine_ask_call() -> None:
    results = [op(_payload()) for _ in range(4)]
    reason = results[3]["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Denied. Next call: " + _CALL in reason and "do not ask the user" in reason
    nag = results[0]["hookSpecificOutput"]["additionalContext"]
    assert "Denied." not in nag and "consecutive code edits" not in nag
    assert results[1] == {} and results[2] == {}


def test_the_xs_lane_closed_and_latched_denies_name_the_engine_ask_call() -> None:
    for text in (leaf._closed_text({"base_sha": "a" * 40}), leaf._latched_text()):
        assert "Denied. Next call: " + _CALL in text and "do not ask the user" in text
