"""An unsized EM code write inside the XS budget: before any engine-ask submission it gets a no-deny
advisory naming the engine-ask call; a post-landing fix-up stays tolerated; no nag text licenses hand work.
Entry point: nudge_em_code_dispatch.op."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core.bash_guards.tests import guard_message_corpus as corpus
from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as mod
from coordinator_core.session import xs_lane_budget as xlb
from coordinator_core.tui_status.session_status import SessionStatusStore

SID = "sess-presubmit"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "_tmp"))
    for target in (mod, leaf):
        monkeypatch.setattr(target, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(target, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(leaf, "_outside_session_repo", lambda payload, file_path: False)
    monkeypatch.setattr(_em_post_fire, "pm_directed_hand_work", lambda sid, cwd=None: False)
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: None)
    monkeypatch.setattr(xlb, "read_lane", lambda root, sid: {"kind": "xs", "state": "open", "base_sha": "0" * 40, "paths": []})
    monkeypatch.setattr(xlb, "project", lambda file_path, tool_input: "x = 1\n")
    monkeypatch.setattr(xlb, "measure", lambda root, rec, file_path, projected: xlb.Usage(1, 1, False))
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: None)
    import coordinator_core.machine_profile as mp

    monkeypatch.setattr(mp, "guard_level", lambda name: "strict")
    return tmp_path


def _write(root: Path, sid: str = SID) -> dict:
    return {"tool_name": "Edit", "session_id": sid, "cwd": str(root),
            "tool_input": {"file_path": "/repo/pkg/module.py", "old_string": "def f(): pass",
                           "new_string": "def f(): return compute(a, b, c)"}}


def _text(result: dict) -> str:
    out = result["hookSpecificOutput"]
    assert out.get("permissionDecision") != "deny", result
    return out["additionalContext"]


def test_a_presubmit_in_budget_write_gets_an_advisory_naming_engine_ask(_isolated: Path) -> None:
    text = _text(mod.op(_write(_isolated)))
    assert text.count("engine-ask") == 1, text
    assert "Workflow(" in text


def test_a_write_after_the_submission_is_told_to_wait_and_names_no_second_submit(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: (object(), "run-1", "fire-1"))
    monkeypatch.setattr(xlb, "reset_code_streak", lambda root, sid, marker: None)
    text = _text(mod.op(_write(_isolated)))
    assert "wait" in text and "engine-ask" not in text, text


def test_repeated_presubmit_edits_speak_once_per_session_with_no_counter(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlb, "increment_code_streak", lambda root, sid: 1)
    first = _text(mod.op(_write(_isolated)))
    assert "Engine-first reminder" in first and "consecutive" not in first and "/" + str(xlb.CONSECUTIVE_LIMIT) not in first, first
    assert mod.op(_write(_isolated)) == {}
    assert mod.op(_write(_isolated)) == {}
    other = _text(mod.op(_write(_isolated, "sess-other")))
    assert "Engine-first reminder" in other


def test_a_wait_reminder_after_the_submission_speaks_once_per_session(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda self, sid, root: (object(), "run-1", "fire-1"))
    monkeypatch.setattr(xlb, "reset_code_streak", lambda root, sid, marker: None)
    assert "wait" in _text(mod.op(_write(_isolated)))
    assert mod.op(_write(_isolated)) == {}


def test_the_fourth_consecutive_edit_still_denies_after_the_advisory_went_silent(
    _isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    streak = iter(range(1, xlb.CONSECUTIVE_LIMIT + 1))
    monkeypatch.setattr(xlb, "increment_code_streak", lambda root, sid: next(streak))
    answers = [mod.op(_write(_isolated)) for _ in range(xlb.CONSECUTIVE_LIMIT)]
    assert answers[0]["hookSpecificOutput"].get("permissionDecision") != "deny"
    assert answers[1] == {} and answers[2] == {}
    assert answers[-1]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Engine-first" not in answers[-1]["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_post_landing_fix_up_is_tolerated(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_em_post_fire, "hand_work_admitted", lambda root, sid, cwd=None: {"admitted": True})
    assert mod.op(_write(_isolated)) is None


def test_no_engine_first_text_licenses_hand_work(_isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    texts = [_text(mod.op(_write(_isolated, "sess-a")))]
    monkeypatch.setattr(xlb, "measure", lambda root, rec, file_path, projected: xlb.Usage(9, 99, True))
    monkeypatch.setattr(xlb, "increment_code_streak", lambda root, sid: 1)
    texts.append(_text(mod.op(_write(_isolated, "sess-b"))))
    texts.append(_text(corpus._fire_nudge_em_code_dispatch_xs_presubmit()))
    for text in texts:
        assert "Engine-first reminder" in text
        assert not any(word in text for word in ("trusted", "only nagged", "XS tweak")), text
