"""`brief --plan <B>` scopes the consumed-handoff directives to plan B's handoffs and lists the rest out-of-scope."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from coordinator_core import workstream_complete as wsc

HANDOFF_A = "state/handoffs/2026-12-10-plan-a-native-build.md"
HANDOFF_B = "state/handoffs/2026-12-11-plan-b-geometry.md"
PLAN_B = "docs/plans/2026-12/2026-12-15-plan-b.md"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> Path:
    _write(tmp_path, PLAN_B, "---\ntitle: plan b\ndeliverable_id: dlv-b\n---\n\n# B\n")
    _write(
        tmp_path,
        HANDOFF_A,
        "---\ntitle: a\nstatus: in_flight\ngoverning_plan: docs/plans/2026-12/2026-12-01-plan-a.md\n---\n\nbody\n",
    )
    _write(
        tmp_path,
        HANDOFF_B,
        f"---\ntitle: b\nstatus: in_flight\ngoverning_plan: {PLAN_B}\n---\n\nbody\n",
    )
    return tmp_path


def _patch_gate(monkeypatch: pytest.MonkeyPatch, paths: tuple[str, ...]) -> None:
    gate = wsc.SessionShapeGate(
        sid="testsid123",
        disposition=wsc.PREDECESSOR_CONSUMED,
        consumed_handoff=paths[0],
        diagnostics=[],
        consumed_handoff_paths=paths,
        detection={},
    )
    monkeypatch.setattr(wsc, "compute_session_shape_gate", lambda root, history=None: gate)


def _brief(root: Path, **decisions: Any) -> dict[str, Any]:
    return dict(wsc.brief(decisions=decisions, repo_root=root))


def _mentions(directives: list[dict[str, Any]], needle: str) -> list[str]:
    return [d["id"] for d in directives if needle in d["id"] or any(needle in str(a) for a in d["args"])]


def test_foreign_consumed_handoff_gets_no_disposition_directive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _patch_gate(monkeypatch, (HANDOFF_A,))
    obj = _brief(root, governing_plan_path=PLAN_B)
    assert _mentions(obj["directives"], "plan-a-native-build") == []
    ids = {d["id"] for d in obj["directives"]}
    assert not {i for i in ids if i.startswith("d-ship-consumed-handoff")}
    assert "d-baton-chain-closure" not in ids
    shape = obj["gates"]["session_shape"]
    assert [e["path"] for e in shape["out_of_scope_consumed_handoffs"]] == [HANDOFF_A]
    assert shape["consumed_handoff"] == ""
    assert shape["disposition"] == wsc.SINGLE_SESSION
    for d in obj["directives"]:
        if d["id"] == "d-complete-entry":
            assert "--consumed-handoff" not in d["args"]


def test_in_scope_handoff_kept_beside_a_foreign_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _patch_gate(monkeypatch, (HANDOFF_A, HANDOFF_B))
    obj = _brief(root, governing_plan_path=PLAN_B)
    directives = obj["directives"]
    assert _mentions(directives, "plan-a-native-build") == []
    assert any(d["id"] == "d-ship-consumed-handoff:2026-12-11-plan-b-geometry.md" for d in directives)
    shape = obj["gates"]["session_shape"]
    assert shape["consumed_handoff"] == HANDOFF_B
    assert [e["path"] for e in shape["out_of_scope_consumed_handoffs"]] == [HANDOFF_A]
    for d in directives:
        if d["id"] == "d-complete-entry":
            assert d["args"][d["args"].index("--consumed-handoff") + 1] == HANDOFF_B


def test_without_plan_the_session_wide_set_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _patch_gate(monkeypatch, (HANDOFF_A,))
    obj = _brief(root)
    assert any(d["id"].startswith("d-ship-consumed-handoff:") and "plan-a" in d["id"] for d in obj["directives"])
    assert "out_of_scope_consumed_handoffs" not in obj["gates"]["session_shape"]
    assert obj["gates"]["session_shape"]["consumed_handoff"] == HANDOFF_A


def test_deliverable_id_match_counts_as_belonging(tmp_path: Path) -> None:
    from coordinator_core.workstream_complete import directives_memo_lifecycle as memo

    root = _repo(tmp_path)
    _write(root, HANDOFF_A, "---\ntitle: a\ndeliverable_id: dlv-b\n---\n\nbody\n")
    in_scope, out = memo.scope_consumed_handoffs_to_plan(
        root, (HANDOFF_A, HANDOFF_B), root / PLAN_B, wsc._resolve_handoff_path_str
    )
    assert in_scope == [HANDOFF_A, HANDOFF_B]
    assert out == []


def test_unlinked_handoff_is_out_of_scope(tmp_path: Path) -> None:
    from coordinator_core.workstream_complete import directives_memo_lifecycle as memo

    root = _repo(tmp_path)
    _write(root, HANDOFF_A, "---\ntitle: a\n---\n\nbody\n")
    in_scope, out = memo.scope_consumed_handoffs_to_plan(
        root, (HANDOFF_A, "state/handoffs/missing.md"), root / PLAN_B, wsc._resolve_handoff_path_str
    )
    assert in_scope == []
    assert [e["path"] for e in out] == [HANDOFF_A, "state/handoffs/missing.md"]
