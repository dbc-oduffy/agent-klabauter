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


def _record(root, run_id, *, stage, run=None):
    rd = root / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "commit"}), encoding="utf-8")
    if stage:
        (rd / RUN_STAGE_FILE).write_text(json.dumps({"stage": "halted", "session_id": "s"}), encoding="utf-8")
    if run is not None:
        (rd / "run.json").write_text(json.dumps(run), encoding="utf-8")


def test_a_local_retry_of_an_imported_halt_did_not_run_here(tmp_path):
    retry, tip = "warp-2026-12-17-wrap-x-dddb5d-20261218T002000-8226e2", "warp-2026-12-17-wrap-x-dddb5d-20261218T004300-9ba607"
    _record(tmp_path, RUN, stage=False)
    _record(tmp_path, retry, stage=True, run={"resumed_from": RUN})
    _record(tmp_path, tip, stage=True, run={"resumed_from": retry})
    assert unlanded_ask._ran_here(tmp_path, retry) is False
    assert unlanded_ask._ran_here(tmp_path, tip) is False


def test_a_local_lineage_ran_here_and_an_absent_ancestor_record_is_no_evidence(tmp_path):
    retry = "warp-2026-12-17-wrap-x-dddb5d-20261218T002000-8226e2"
    _record(tmp_path, RUN, stage=True, run={"resumes_ask": "ask-20261201T000000-gone00"})
    _record(tmp_path, retry, stage=True, run={"resumed_from": RUN})
    assert unlanded_ask._ran_here(tmp_path, retry) is True


def test_a_recovery_chain_linked_only_by_supersedes_is_traced_to_its_imported_root(tmp_path):
    a, b, c = (f"warp-2026-12-17-face-eb7e4d-2-20261218T00{n}00-{t}" for n, t in (("2", "82d315"), ("3", "ed4329"), ("4", "b2b90b")))
    _record(tmp_path, RUN, stage=False)
    _record(tmp_path, a, stage=True, run={"supersedes": RUN})
    _record(tmp_path, b, stage=True, run={"supersedes": a})
    _record(tmp_path, c, stage=True, run={"supersedes": b})
    assert [unlanded_ask._ran_here(tmp_path, r) for r in (a, b, c)] == [False, False, False]
