"""workflow.revise records a note against a halted run of any halt kind; a malformed request still refuses."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.failed_fire_halt import HALT_RUN_FAILED, HALT_STAGE_PENDING_UNRESOLVED

RUN = "ask-20261208T000000-abc123"
REL = "state/sizings/2026-12-08-revise-note-halted.yaml"
NOTE = "recovery note: the release fire died on a stale lock, rerun after clearing it"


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


def _requirements_text(root: Path) -> str:
    return (record_dir(root, RUN) / "requirements.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", [HALT_RUN_FAILED, HALT_STAGE_PENDING_UNRESOLVED])
def test_a_note_on_a_halted_run_is_recorded(tmp_path: Path, kind: str) -> None:
    root = _repo(tmp_path)
    halted_run.write_halt_marker(record_dir(root, RUN), halted=kind, sizing_rel=REL)
    out = rl._handler({"run_id": RUN, "note": NOTE}, repo_root=root)
    assert "error" not in out
    text = _requirements_text(root)
    assert "## Revise notes" in text
    assert NOTE in text


def test_a_malformed_note_on_a_halted_run_still_refuses(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    halted_run.write_halt_marker(record_dir(root, RUN), halted=HALT_RUN_FAILED, sizing_rel=REL)
    out = rl._handler({"run_id": RUN, "note": 42}, repo_root=root)
    assert "error" in out
    assert "42" not in _requirements_text(root)
