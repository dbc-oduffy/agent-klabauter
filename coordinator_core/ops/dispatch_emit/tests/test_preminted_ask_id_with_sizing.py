"""A spool-drained `ask-<stamp>-<hex6>` id is accepted as `preminted_run_id` when a sizing is named; junk still refuses.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_preminted_ask_id_with_sizing.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

_SIZING = "state/sizings/2026-12-18-slice.yaml"
_ASK = "ask-20261218T205845-0260aa"


def test_an_ask_id_is_accepted_when_a_sizing_is_named() -> None:
    from coordinator_core.ops.dispatch_emit.op import _preminted_run_id

    assert _preminted_run_id(_ASK, _SIZING) == _ASK


@pytest.mark.parametrize(
    "junk",
    ["ask-bogus", "ask-20261218T205845-ZZZZZZ", "run-20261218T205845-0260aa", "warp-other-20261218T205845-0260aa", "", None, 7],
)
def test_a_malformed_id_is_still_refused_when_a_sizing_is_named(junk) -> None:
    from coordinator_core.ops.dispatch_emit.op import _preminted_run_id

    with pytest.raises(ValueError, match="preminted_run_id"):
        _preminted_run_id(junk, _SIZING)


def test_the_warp_shape_of_the_named_sizing_is_still_accepted() -> None:
    from coordinator_core.ops.dispatch_emit.op import _preminted_run_id, mint_warp_run_id

    warp = mint_warp_run_id(_SIZING)
    assert _preminted_run_id(warp, _SIZING) == warp


def test_a_sizing_bound_emit_keeps_the_ask_id_as_its_run_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    from coordinator_core.ops import sizing_intake_contract as contract
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    doc = contract.intake_record(name="slice", turn={"text": "plan it", "turn": 4}, today="2026-12-18")
    (tmp_path / _SIZING).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    reply = _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(tmp_path), "preminted_run_id": _ASK})
    assert "error" not in reply, reply
    assert reply["run_id"] == _ASK
