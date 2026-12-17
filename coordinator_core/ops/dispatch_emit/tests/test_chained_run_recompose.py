"""A run another run chained to records no emit params of its own; recompose rebuilds them from its `run.json`."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_chain_emit_recorded_family import (  # noqa: F401 -- fixture
    _PARENT, _SIZING, _parent, _run_json, repo,
)


def _chained(repo: Path) -> str:
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    _parent(repo, em_family="claude")
    out = _dispatch_emit({"ask": True, "sizing_path": _SIZING, "target_root": str(repo), "chain_parent": _PARENT,
                          "launcher_child": True})
    assert "error" not in out, out
    return out["run_id"]


def test_a_chained_run_recomposes_under_its_own_id_and_keeps_its_files(repo) -> None:
    run_id = _chained(repo)
    note = record_dir(repo, run_id) / "notes.jsonl"
    note.write_text('{"note": "kept"}\n', encoding="utf-8")
    script = repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"
    script.write_text("// stale\n", encoding="utf-8")
    runs = {p.name for p in record_dir(repo, run_id).parent.iterdir()}

    out = minted_run._handler({"run_id": run_id, "action": "recompose"}, repo)

    assert out["ok"] is True and out["run_id"] == run_id, out.get("refusal")
    assert script.read_text(encoding="utf-8") != "// stale\n"
    assert note.read_text(encoding="utf-8") == '{"note": "kept"}\n'
    assert _run_json(repo, run_id)["chain_parent"] == _PARENT
    assert {p.name for p in record_dir(repo, run_id).parent.iterdir()} == runs


def test_a_run_naming_no_parent_still_has_no_recorded_params(repo) -> None:
    _parent(repo)
    assert minted_run._recorded_emit_params(repo, _PARENT) is None
