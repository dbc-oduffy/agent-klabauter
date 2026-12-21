"""PM gradient live path: a main-EM muse payload nags on the first code edit and again on every tenth
consecutive one, never denies, and nags on prose (.md/.txt) only every tenth edit. Entry point:
nudge_em_code_dispatch.op."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from coordinator_core.hooks import _em_post_fire
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as _mod
from coordinator_core.hooks.nudge_em_code_dispatch import op
from coordinator_core.session import xs_lane_budget as xlb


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


def _payload(path: str = "/repo/pkg/module.py", sid: str = "sess-gradient", tool: str = "Edit") -> dict:
    return {"tool_name": tool, "session_id": sid,
            "tool_input": {"file_path": path, "old_string": "def f(): pass",
                           "new_string": "def f(): return compute(a, b, c)"}}


def _kind(result) -> str:
    if result is None:
        return "none"
    if not result:
        return "silent"
    out = result["hookSpecificOutput"]
    return "deny" if out.get("permissionDecision") == "deny" else "nag"


def _code_edits(count: int, payload: dict | None = None) -> list[dict]:
    payload = payload or _payload()
    first = op(payload)
    leaf.mark_code_nag_delivered(payload, first)
    return [first, *(op(payload) for _ in range(count - 1))]


def test_ten_consecutive_code_edits_nag_once_stay_silent_then_nag_again_and_never_deny() -> None:
    kinds = [_kind(result) for result in _code_edits(20)]
    assert kinds == ["nag"] + ["silent"] * 8 + ["nag"] + ["silent"] * 9 + ["nag"]
    assert "deny" not in kinds


def test_legacy_streak_and_discarded_warning_cannot_arm_a_block() -> None:
    payload = _payload()
    for _ in range(9):
        xlb.increment_code_streak(Path.cwd(), payload["session_id"])
    for _ in range(5):
        assert _kind(op(payload)) == "nag"
        leaf.mark_code_nag_delivered(payload, {"additionalContext": "Engine-first reminder: wait for its result."})
    assert [_kind(result) for result in _code_edits(10)] == ["nag"] + ["silent"] * 8 + ["nag"]


def test_the_threshold_nag_is_context_only_names_the_engine_ask_call_and_restarts_the_count() -> None:
    results = _code_edits(10)
    out = results[9]["hookSpecificOutput"]
    assert "permissionDecision" not in out and "permissionDecisionReason" not in out
    assert 'Workflow({name: "coordinator:engine-ask"' in out["additionalContext"]
    assert "Denied" not in out["additionalContext"] and "paused" not in out["additionalContext"]
    rec = xlb.read_lane(Path.cwd(), _payload()["session_id"])
    assert xlb.code_streak(rec) == 0 and rec["code_nag_delivered"] is True


def test_second_session_is_isolated() -> None:
    _code_edits(10)
    assert _kind(op(_payload(sid="other-session"))) == "nag"


def test_new_engine_evidence_clears_the_streak(monkeypatch) -> None:
    from coordinator_core.tui_status.session_status import SessionStatusStore

    _code_edits(10)
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda *args: ("owner", "run", "new-fire"))
    assert _kind(op(_payload())) != "deny"
    rec = xlb.read_lane(Path.cwd(), _payload()["session_id"])
    assert rec["code_streak_reset_id"] == "new-fire"
    assert xlb.code_streak(rec) == 0 and rec["prose_streak"] == 0


def test_prose_edits_are_never_denied_and_nag_exactly_every_tenth() -> None:
    for tool in ("Edit", "Write"):
        xlb_sid = f"prose-{tool}"
        kinds = [_kind(op(_payload("/repo/review/reply.txt", xlb_sid, tool))) for _ in range(25)]
        assert [i + 1 for i, k in enumerate(kinds) if k == "nag"] == [10, 20]
        assert set(kinds) == {"none", "nag"}


def test_a_prose_nag_is_context_only_and_not_the_code_warning() -> None:
    results = [op(_payload("/repo/notes.md", "prose-text")) for _ in range(10)]
    out = results[9]["hookSpecificOutput"]
    assert "permissionDecision" not in out
    assert "Prose edits: 10" in out["additionalContext"]
    leaf.mark_code_nag_delivered(_payload("/repo/notes.md", "prose-text"), results[9])
    assert "code_nag_delivered" not in xlb.read_lane(Path.cwd(), "prose-text")


def test_prose_and_data_edits_never_count_toward_the_code_streak() -> None:
    for path in ("/repo/notes.md", "/repo/data.json", "/repo/cfg.yaml"):
        assert op(_payload(path)) is None
    for _ in range(12):
        op(_payload("/repo/notes.md"))
    kinds = [_kind(result) for result in _code_edits(10)]
    assert kinds == ["nag"] + ["silent"] * 8 + ["nag"]


def test_data_files_are_never_nagged_however_many_are_edited() -> None:
    assert [op(_payload("/repo/data.json")) for _ in range(25)] == [None] * 25


def test_a_subagent_prose_edit_is_never_counted() -> None:
    payload = {**_payload("/repo/notes.md", "worker"), "agent_id": "sub"}
    assert [op(payload) for _ in range(12)] == [None] * 12
    assert xlb.read_lane(Path.cwd(), "worker") is None


_CALL = 'Workflow({name: "coordinator:engine-ask"'


def test_the_first_edit_nag_is_an_imperative_naming_the_engine_ask_call() -> None:
    nag = _code_edits(2)[0]["hookSpecificOutput"]["additionalContext"]
    assert _CALL in nag and "Denied." not in nag and "consecutive code edits" not in nag


def test_the_xs_lane_closed_and_latched_denies_name_the_engine_ask_call() -> None:
    for text in (leaf._closed_text({"base_sha": "a" * 40}), leaf._latched_text()):
        assert "Next call: " + _CALL in text and "Denied" not in text and "do not ask the user" in text
