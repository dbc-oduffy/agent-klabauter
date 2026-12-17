"""A memo-send-only XS run needs no product-code writes footprint; any other XS run with empty writes still does."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_footprint import footprint_owed, memo_send_only
from coordinator_core.ops.dispatch_emit.sizing_fire import ARM_XS
from coordinator_core.ops.dispatch_emit.sizing_xs_mint import mint_xs_spine
from coordinator_core.ops.dispatch_emit.spine_read import read_spine
from coordinator_core.session.machinery_paths import MEMO_OUTBOX_RELDIR

SIZING_REL = "state/sizings/2026-12-11-send-the-finding-abc123.yaml"
MEMO_SIZING = {
    "deliverable_id": "dlv-send-the-finding-abc123",
    "intent": "Send the finding to the Example-Game-Repo EM",
    "memo_to": "example-game-repo-em",
    "exit_criterion": {"statement": "the memo is sent to example-game-repo-em"},
}
CODE_SIZING = {k: v for k, v in MEMO_SIZING.items() if k != "memo_to"}


def test_memo_delivery_with_no_product_writes_passes_the_xs_footprint_check() -> None:
    assert memo_send_only(MEMO_SIZING) is True
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False, memo_send=memo_send_only(MEMO_SIZING)) is False


def test_a_non_memo_xs_run_with_empty_writes_still_owes_the_footprint() -> None:
    assert memo_send_only(CODE_SIZING) is False
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False, memo_send=memo_send_only(CODE_SIZING)) is True
    assert footprint_owed(arm=ARM_XS, writes=[], sized_in_run=False) is True


def test_a_memo_receiver_does_not_exempt_a_run_that_also_owes_product_rows() -> None:
    assert memo_send_only(MEMO_SIZING, ledger_paths=["coordinator_core/a.py"]) is False
    assert memo_send_only(MEMO_SIZING, writes=["coordinator_core/a.py"]) is False
    assert memo_send_only(MEMO_SIZING, writes=[f"{MEMO_OUTBOX_RELDIR}/the-finding.md"]) is True
    assert memo_send_only({**MEMO_SIZING, "memo_to": "  "}) is False


def test_the_compose_gate_reads_the_sizing_and_exempts_only_a_memo_send(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    sizing = {"doc": MEMO_SIZING}
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: sizing["doc"])
    assert ask_compose._memo_send_only(str(tmp_path), SIZING_REL, []) is True
    assert ask_compose._memo_send_only(str(tmp_path), SIZING_REL, ["coordinator_core/a.py"]) is False
    assert ask_compose._memo_send_only(str(tmp_path), None, []) is False
    sizing["doc"] = CODE_SIZING
    assert ask_compose._memo_send_only(str(tmp_path), SIZING_REL, []) is False

    def _unreadable(root, rel):
        raise OSError("gone")

    monkeypatch.setattr(ask_compose, "load_sizing", _unreadable)
    assert ask_compose._memo_send_only(str(tmp_path), SIZING_REL, []) is False


def test_the_xs_mint_sends_the_memo_without_a_writes_footprint(tmp_path: Path) -> None:
    text, path = mint_xs_spine(MEMO_SIZING, sizing_rel=SIZING_REL, writes=[], out_dir=tmp_path)
    path.write_text(text, encoding="utf-8", newline="\n")
    rows = read_spine(path)
    assert [r.id for r in rows] == ["M1"]
    assert list(rows[0].writes) == [f"{MEMO_OUTBOX_RELDIR}/2026-12-11-send-the-finding-abc123.md"]
    assert "kind: memo-send" in text and "memo_to: example-game-repo-em" in text


def test_the_xs_mint_still_refuses_empty_writes_for_a_non_memo_run(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one --writes path"):
        mint_xs_spine(CODE_SIZING, sizing_rel=SIZING_REL, writes=[], out_dir=tmp_path)
