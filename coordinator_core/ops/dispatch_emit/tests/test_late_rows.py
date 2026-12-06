"""requirements_ledger.late_rows / verify_staged / workflow.late_rows: which live ledger ids no staged work covers, and the in-harness read that rides the verify legs."""

from __future__ import annotations

import json

import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import LATE_ROWS_FIELD, OP_LATE_ROWS, record_dir
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_ledger_resume_review_floor as _floor
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_ledger_resume_review_floor import _unlanded_c2  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from pathlib import Path
import pytest

RUN = "ask-20261015T000000-abc123"
REL = "state/sizings/2026-10-15-late.yaml"


def _repo(tmp_path):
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


def _revise(root, monkeypatch, text):
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    return rl._handler({"run_id": RUN, "verbatim": text}, repo_root=root)["item"]


def _stage_manifest(root, ids) -> None:
    (record_dir(root, RUN) / "manifest.json").write_text(json.dumps({"ledger_item_ids": list(ids)}), encoding="utf-8")


def test_no_manifest_returns_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _revise(root, monkeypatch, "first")
    assert rl.late_rows(root, RUN) == []


def test_row_revised_after_staging_is_late_in_arrival_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first = _revise(root, monkeypatch, "first")
    _stage_manifest(root, [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items])
    assert rl.late_rows(root, RUN) == []
    second = _revise(root, monkeypatch, "second")
    third = _revise(root, monkeypatch, "third")
    late = rl.late_rows(root, RUN)
    assert late == [second, third]


def test_op_replies_late_rows_and_refuses_unsafe_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first = _revise(root, monkeypatch, "first")
    _stage_manifest(root, [])
    ids = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    assert first in ids
    assert rl._late_rows_handler({"run_id": RUN}, repo_root=root) == {LATE_ROWS_FIELD: ids}
    assert "error" in rl._late_rows_handler({"run_id": "../x"}, repo_root=root)
    assert OP_LATE_ROWS == "workflow.late_rows"


def test_late_rows_op_declares_a_repo_scope() -> None:
    from coordinator_core.op_scopes import OP_KEY_SCOPE

    assert OP_KEY_SCOPE.get(OP_LATE_ROWS) == "common_dir"


def test_verify_staged_follows_the_verify_leg_read_not_the_prompt_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    (dir_ / "prompts").mkdir(parents=True, exist_ok=True)
    (dir_ / "prompts" / "verify.md").write_text("x", encoding="utf-8")
    assert rl.verify_staged(dir_) is False
    rl._late_rows_handler({"run_id": RUN}, repo_root=root)
    assert rl.verify_staged(dir_) is False
    rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=root)
    assert rl.verify_staged(dir_) is True


def test_late_rows_op_is_classified_mutating() -> None:
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION

    assert OP_CLASSIFICATION[OP_LATE_ROWS] is OpClass.MUTATING


_TESTED = {**_floor._MANIFEST, "test_targets": ["tests/test_x.py"]}
_PASS = {"status": "pass", "tests_run": 1, "tests_failed": 0, "summary": "ok"}


def _fold_run(monkeypatch, *, manifest, verify, replies=None):
    out = _floor._resumed(
        _floor._script(monkeypatch), prep_reply=_floor._prep(1), manifest=manifest, verify=verify,
        resume_phases={"verdicts": {"review": {"wave": [_floor._CARRIED]}}}, replies_extra=replies,
    )
    return out, [c["label"] for c in out["calls"]]


def _prompt(out, label):
    return next(c["prompt"] for c in out["calls"] if c["label"] == label)


@pytest.mark.spawns_process
def test_no_tests_owed_the_verify_agent_carries_the_late_read(monkeypatch):
    out, labels = _fold_run(monkeypatch, manifest=_floor._MANIFEST, verify=_floor._MET)
    assert "late-rows-read" not in labels and "verify-tests" not in labels
    assert OP_LATE_ROWS in _prompt(out, "verify")
    assert (out["result"]["halted_by"] or {}).get("halted") != "ledger-check"


@pytest.mark.spawns_process
def test_tests_owed_the_tests_leg_carries_the_late_read_and_the_verify_agent_does_not(monkeypatch):
    out, labels = _fold_run(
        monkeypatch, manifest=_TESTED, verify={"items": _floor._MET["items"]},
        replies={"verify-tests": {**_PASS, LATE_ROWS_FIELD: []}},
    )
    assert "late-rows-read" not in labels and "verify-tests" in labels
    assert OP_LATE_ROWS in _prompt(out, "verify-tests")
    assert OP_LATE_ROWS not in _prompt(out, "verify")
    assert (out["result"]["halted_by"] or {}).get("halted") != "ledger-check"


@pytest.mark.spawns_process
def test_a_verify_reply_with_no_valid_late_rows_halts_ledger_check(monkeypatch):
    for bad in ({"items": _floor._MET["items"]}, {**_floor._MET, LATE_ROWS_FIELD: [""]}, {**_floor._MET, LATE_ROWS_FIELD: "R9"}):
        out, _labels = _fold_run(monkeypatch, manifest=_floor._MANIFEST, verify=bad)
        assert out["result"]["halted_by"]["halted"] == "ledger-check", bad


@pytest.mark.spawns_process
def test_a_fresh_late_id_reruns_the_verify_agent_once_and_never_spawns_a_read_leg(monkeypatch):
    out, labels = _fold_run(monkeypatch, manifest=_floor._MANIFEST, verify={**_floor._MET, LATE_ROWS_FIELD: ["R9"]})
    assert labels.count("verify") == 2 and "late-rows-read" not in labels
