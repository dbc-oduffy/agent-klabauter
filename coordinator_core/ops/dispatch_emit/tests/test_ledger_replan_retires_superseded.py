"""A ledger replan that names superseded rows voids them, re-reviews the prime criterion and never stages them."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, resume_snapshot
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import PLAN_REL, RUN, _plan, _row

SUPERSEDED = ["C0", "C1", "C2", "C3"]
ADDED = ["C4", "C5", "C6", "C7", "C8"]
PRIME_REVIEW = {"before": "forbids the landing", "after": "requires the landing", "changed": True}
_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _replayed_85ab89(tmp_path: Path) -> None:
    """Spine C0-C3 open (superseded by the replan), C4-C8 added; the snapshot holds C0-C3 as the resume rows."""
    _plan(tmp_path, "".join(_row(rid) for rid in SUPERSEDED + ADDED))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], SUPERSEDED, reasons={})


def _stage(tmp_path: Path, **extra: object) -> dict:
    params = {
        "run_id": RUN,
        "plan_path": PLAN_REL,
        "ledger_resume": True,
        "only_rows": SUPERSEDED + ADDED,
        "retired_rows": SUPERSEDED,
        "prime_review": PRIME_REVIEW,
        **extra,
    }
    return read_stage_reply(tmp_path, _handler(params, repo_root=tmp_path))


def _plan_text(tmp_path: Path) -> str:
    return (tmp_path / PLAN_REL).read_text(encoding="utf-8")


def _row_block(text: str, rid: str) -> str:
    start = text.index(f"- id: {rid}\n")
    nxt = text.find("\n- id: ", start + 1)
    return text[start:] if nxt == -1 else text[start:nxt]


def test_the_replay_stages_only_the_added_rows(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    reply = _stage(tmp_path)
    assert "error" not in reply
    assert sorted(r["id"] for r in reply["rows"]) == ADDED


def test_the_replay_voids_each_superseded_row_with_detail_naming_the_run(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    _stage(tmp_path)
    text = _plan_text(tmp_path)
    for rid in SUPERSEDED:
        block = _row_block(text, rid)
        assert "disposition: voided" in block, block
        assert RUN in block, block
    for rid in ADDED:
        assert "disposition: voided" not in _row_block(text, rid)


def test_the_manifest_records_the_prime_review(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    reply = _stage(tmp_path)
    assert reply["prime_review"] == PRIME_REVIEW


def test_a_repeat_call_stages_no_duplicate(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    first = _stage(tmp_path)
    after_first = _plan_text(tmp_path)
    second = _stage(tmp_path)
    assert "error" not in second
    assert _plan_text(tmp_path) == after_first
    staged_again = [r["id"] for r in second.get("rows", [])]
    assert not set(staged_again) & set(SUPERSEDED)
    assert sorted(staged_again) in ([], sorted(r["id"] for r in first["rows"]))
    assert len(staged_again) == len(set(staged_again))


def test_a_landed_id_in_retired_rows_refuses_and_writes_nothing(tmp_path: Path) -> None:
    _plan(tmp_path, "".join(_row(rid) for rid in SUPERSEDED + ADDED))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["C0"], SUPERSEDED[1:], reasons={"C0": "landed"})
    before = _plan_text(tmp_path)
    reply = _stage(tmp_path, only_rows=ADDED)
    assert "error" in reply
    assert "C0" in str(reply["error"])
    assert _plan_text(tmp_path) == before


def test_a_coded_id_in_retired_rows_refuses(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C0", "  disposition: coded\n") + "".join(_row(rid) for rid in ["C1"] + ADDED))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], reasons={})
    reply = _stage(tmp_path, only_rows=ADDED, retired_rows=["C0", "C1"])
    assert "error" in reply
    assert "C0" in str(reply["error"])


def test_retired_rows_without_ledger_resume_void_nothing(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    before = _plan_text(tmp_path)
    _stage(tmp_path, ledger_resume=False)
    assert "disposition: voided" not in _plan_text(tmp_path)
    assert _plan_text(tmp_path) == before


def test_a_retired_id_absent_from_the_spine_voids_nothing_and_does_not_refuse(tmp_path: Path) -> None:
    _replayed_85ab89(tmp_path)
    reply = _stage(tmp_path, retired_rows=["C99"], only_rows=ADDED)
    assert "error" not in reply
    assert "disposition: voided" not in _plan_text(tmp_path)


def test_an_otherwise_closed_id_in_retired_rows_refuses(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C0", "  disposition: deferred\n") + "".join(_row(rid) for rid in ["C1"] + ADDED))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C1"], reasons={})
    before = _plan_text(tmp_path)
    reply = _stage(tmp_path, only_rows=ADDED, retired_rows=["C0", "C1"])
    assert "error" in reply
    assert "C0" in str(reply["error"])
    assert _plan_text(tmp_path) == before


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **REVIEW_KW,
    )


def test_the_non_pivot_ledger_replan_prompt_asks_for_retired_rows_and_a_prime_review() -> None:
    clause = ask_compose._LEDGER_REPLAN_ADD_ONLY_CLAUSE
    assert "retired_rows" in clause
    assert "prime_review" in clause
    assert "prime_exit_criterion" in clause
    assert ask_compose._LEDGER_REPLAN_PIVOT_CLAUSE not in clause


def test_the_replan_reply_schema_carries_retired_rows_and_prime_review() -> None:
    props = ask_compose._REPLAN_STAGED_SCHEMA["properties"]
    assert props["retired_rows"]["type"] == "array"
    assert props["prime_review"] == {"type": "object"}
    assert "prime_review" not in ask_compose._REPLAN_STAGED_SCHEMA["required"]


def test_a_retire_only_reply_still_reaches_ask_stage_for_a_non_pivot_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "const _ledgerRetired = Array.isArray(_replanned?.retired_rows)" in script
    assert "const _ledgerRetired = _pivotResume" not in script
    assert "if (_ledgerAdded.length || _ledgerRetired.length ||" in script
    assert "stage also when you added no row but retired one" in script
    assert "leave every id you return in retired_rows out of only_rows" in script
    assert "add retired_rows and prime_review to <params>" in script
