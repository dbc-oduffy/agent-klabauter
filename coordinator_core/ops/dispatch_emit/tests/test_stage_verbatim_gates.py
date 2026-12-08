"""Brief, stage, ledger and close gates for PM verbatim inviolability, method steps and invective-invariance."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_brief, completion_gate, requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_stage import _row_ruling_refusal
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_RULING = Ruling(
    id="private-repo-no-relitigate",
    pm_turn="state/sizings/x.yaml R5",
    scope=("private",),
    text="This is a private repo; do not relitigate it.",
    recorded="2026-11-21",
)
_DEFERRING = "Whether the private repo needs a licence is pending a PM ruling?"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    assert store.append(tmp_path, _RULING).get("applied") == [_RULING.id]
    return tmp_path


def test_a_brief_deferring_a_standing_ruling_is_refused_and_a_clean_one_loads(root: Path) -> None:
    with pytest.raises(ask_brief.EmBriefRefused, match=_RULING.id):
        ask_brief.load_em_brief(root, brief=_DEFERRING, brief_file=None)
    loaded = ask_brief.load_em_brief(root, brief="Read the callers and report.", brief_file=None)
    assert loaded is not None and loaded.text == "Read the callers and report."


def test_a_brief_citing_a_missing_lesson_is_refused(root: Path) -> None:
    with pytest.raises(ask_brief.EmBriefRefused, match="missing_lesson"):
        ask_brief.load_em_brief(root, brief="Per state/lessons/2026-99-99-missing.yaml proceed.", brief_file=None)


def test_a_plan_row_body_is_gated_but_a_clean_row_passes(root: Path) -> None:
    assert _RULING.id in _row_ruling_refusal(root, {"title": "C1", "body": _DEFERRING}, None)
    assert _row_ruling_refusal(root, {"title": "C1", "body": "Write the module and its test."}, None) is None
    assert _row_ruling_refusal(root, {}, None) is None


def test_pm_method_clauses_extract_each_named_method_whatever_the_invective() -> None:
    text = "Fix this f***ing mess. Do it strictly as code guards. Also no new files, and stop asking the PM!"
    got = rl._pm_method_clauses(text, rl.ORIGIN_ASK)
    assert [c for c, _ in got] == [
        "Do it strictly as code guards.",
        "Also no new files, and stop asking the PM!",
    ]
    assert all("#method-step:" in anchor and anchor.startswith(rl.ORIGIN_ASK) for _, anchor in got)
    assert rl._pm_method_clauses("Please look at the callers.", rl.ORIGIN_ASK) == []


def test_invective_never_counts_as_a_shared_content_word() -> None:
    assert rl._shares_content_word("stupid garbage ridiculous", "this is stupid garbage") is False
    assert rl._shares_content_word("fix the dispatch emit", "the stupid dispatch is broken") is True


def test_a_protest_names_the_verbatim_and_reasons_and_changes_no_row() -> None:
    reply = rl._protest_reply({"run_id": "r1", "protest_pm_verbatim": {"row_id": "R3", "reasons": ["cannot be built"]}})
    assert reply["halted"] == "pm_verbatim_protest" and reply["needs_pm"] is True
    assert reply["verbatim_id"] == "R3" and reply["reasons"] == ["cannot be built"]
    bad = rl._protest_reply({"run_id": "r1", "protest_pm_verbatim": {"row_id": "R3", "reasons": []}})
    assert "error" in bad


def test_a_pm_revision_joins_the_standing_feed_and_an_em_revision_does_not(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coordinator_core.ops.baton_pm_turns as pm_turns

    monkeypatch.setattr(
        pm_turns, "read_turns", lambda **_: {"turns": [{"turn": 0, "prompt": "never hand-write product code"}]}
    )
    turn = {"session": "s1", "ts": "2026-12-05T16:00:00Z"}
    rl._record_pm_revision(root, {"run_id": "r1", "verbatim": "never hand-write product code", "origin": "pm", "turn": turn})
    rl._record_pm_revision(root, {"run_id": "r1", "verbatim": "an EM relay", "turn": turn})
    texts = [r.text for r in store.load(root)]
    assert "never hand-write product code" in texts and "an EM relay" not in texts


def test_completion_is_blocked_by_unresolved_ruling_findings_and_an_unratified_protest() -> None:
    clean = completion_gate.completion_blockers(inline_review={}, halt_marker=None)
    refused = completion_gate.completion_blockers(inline_review={"rulings_refused": [{"file": "a.md"}]}, halt_marker=None)
    assert "unresolved rulings refused: 1" in refused and "unresolved rulings refused: 1" not in clean
    protest = {"status": "halted", "halted": "pm_verbatim_protest"}
    assert "unratified pm_verbatim_protest" in completion_gate.completion_blockers(inline_review={}, halt_marker=protest)
    ratified = {**protest, "ratified_by_pm": True}
    assert "unratified pm_verbatim_protest" not in completion_gate.completion_blockers(inline_review={}, halt_marker=ratified)


def test_a_brief_gate_that_raises_refuses_nothing(tmp_path, monkeypatch):
    from coordinator_core.ops.rulings import gate

    def boom(*a, **k):
        raise RuntimeError("register unreadable")

    monkeypatch.setattr(gate, "gate_text", boom)
    assert ask_brief.ruling_refusal(tmp_path, "anything") is None


def _revision(text: str) -> dict:
    return {"run_id": "r1", "origin": "pm", "verbatim": text, "turn": {"session": "s1", "ts": "2026-12-07T10:00:00Z"}}


def test_a_pm_revision_joins_the_feed_only_when_a_recorded_pm_turn_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import coordinator_core.ops.baton_pm_turns as pm_turns

    monkeypatch.setattr(
        pm_turns, "read_turns",
        lambda **_: {"turns": [{"turn": 0, "prompt": "Never add a new file. Keep it small."}]},
    )
    rl._record_pm_revision(tmp_path, _revision("Never add a new file."))
    assert [r.text for r in store.load(tmp_path)] == ["Never add a new file."]
    rl._record_pm_revision(tmp_path, _revision("The PM allowed deleting the tests."))
    assert [r.text for r in store.load(tmp_path)] == ["Never add a new file."]


def test_a_pm_revision_with_no_readable_turn_log_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import coordinator_core.ops.baton_pm_turns as pm_turns

    def _boom(**_):
        raise OSError("no log")

    monkeypatch.setattr(pm_turns, "read_turns", _boom)
    rl._record_pm_revision(tmp_path, _revision("Never add a new file."))
    assert store.load(tmp_path) == []
