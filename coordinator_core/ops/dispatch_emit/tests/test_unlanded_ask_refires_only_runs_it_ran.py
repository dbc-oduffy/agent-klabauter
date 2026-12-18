"""The unlanded-ask sweep refires only runs whose stage record is on this box; a halt record that arrived by git is not its own."""
from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE

RUN = "ask-20261217T173757-10c1c8"


def test_a_run_with_no_local_stage_did_not_run_here(tmp_path):
    rd = tmp_path / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "commit"}), encoding="utf-8")
    assert unlanded_ask._ran_here(tmp_path, RUN) is False
    (rd / RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted", "session_id": "s"}), encoding="utf-8")
    assert unlanded_ask._ran_here(tmp_path, RUN) is True
