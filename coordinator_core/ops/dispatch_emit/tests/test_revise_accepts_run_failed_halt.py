"""workflow.revise on a run whose halt marker names `run_failed`: accepted, recorded, names the refire."""

from __future__ import annotations

from pathlib import Path

import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.failed_fire_halt import HALT_RUN_FAILED
from coordinator_core.warp_fire import fire_command

RUN = "ask-20261203T000000-abc123"
REL = "state/sizings/2026-12-03-revise-failed.yaml"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    return tmp_path


def test_a_run_failed_halt_accepts_the_revision_and_names_the_refire(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    halted_run.write_halt_marker(dir_, halted=HALT_RUN_FAILED, sizing_rel=REL)
    out = rl._handler({"run_id": RUN, "verbatim": "also cover Windows"}, repo_root=root)
    assert "error" not in out
    assert out["run_live"] is False
    assert out["next"] == {"kind": "refire", "call": fire_command(REL)}
    assert halted_run.revised_halt(dir_)
    assert halted_run._read(dir_)["halted"] == HALT_RUN_FAILED


def test_a_run_failed_halt_records_the_revision_in_the_ledger(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    halted_run.write_halt_marker(record_dir(root, RUN), halted=HALT_RUN_FAILED, sizing_rel=REL)
    rl._handler({"run_id": RUN, "verbatim": "also cover Windows"}, repo_root=root)
    ledger_text = "".join(p.read_text(encoding="utf-8") for p in record_dir(root, RUN).glob("*") if p.is_file())
    assert "also cover Windows" in ledger_text


def test_no_run_failed_refusal_remains() -> None:
    assert not hasattr(rl, "_failed_run_refusal")
