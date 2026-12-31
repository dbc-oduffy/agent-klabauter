"""requirements_ledger.late_rows / verify_staged / workflow.late_rows: which live ledger ids no staged work covers, and the in-harness read that rides the verify legs."""

from __future__ import annotations

import dataclasses
import json

import yaml

from coordinator_core.ops.dispatch_emit import ask_compose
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
    assert rl._late_rows_handler({"run_id": RUN}, repo_root=root) == {LATE_ROWS_FIELD: ids, rl.REWORK_ROWS_FIELD: []}
    assert "error" in rl._late_rows_handler({"run_id": "../x"}, repo_root=root)
    assert OP_LATE_ROWS == "workflow.late_rows"


def test_late_rows_op_declares_a_repo_scope() -> None:
    from coordinator_core.op_scopes import OP_KEY_SCOPE

    assert OP_KEY_SCOPE.get(OP_LATE_ROWS) == "common_dir"


def _two_rows(root, monkeypatch):
    first = _revise(root, monkeypatch, "first")
    second = _revise(root, monkeypatch, "second")
    return first, second


def test_judged_makes_an_unjudged_live_row_late_and_served_does_not_hide_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first, second = _two_rows(root, monkeypatch)
    every = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    assert rl.late_rows(root, RUN, served=every, judged=[first]) == [i for i in every if i != first]
    assert rl.late_rows(root, RUN, judged=every) == []
    assert rl.late_rows(root, RUN, judged=[]) == every


def test_a_withheld_row_is_never_late_whatever_judged_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first, second = _two_rows(root, monkeypatch)
    every = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    ledger = rl.read_ledger(root, record_dir(root, RUN))
    held = dataclasses.replace(ledger, withheld=[{"id": second}])
    monkeypatch.setattr(rl, "read_ledger", lambda *_a, **_k: held)
    assert second not in rl.late_rows(root, RUN, judged=[])
    assert second not in rl.late_rows(root, RUN, served=[], rework=[second])
    assert rl.rework_rows(root, RUN, [second]) == []
    assert first in every


def test_rework_ids_are_subtracted_from_served_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first, second = _two_rows(root, monkeypatch)
    every = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    assert rl.late_rows(root, RUN, served=every) == []
    assert rl.late_rows(root, RUN, served=every, rework=[second]) == [second]
    _stage_manifest(root, every)
    assert rl.late_rows(root, RUN) == []
    assert rl.late_rows(root, RUN, rework=[first, second]) == [first, second]
    assert rl.rework_rows(root, RUN, [second, "R99"]) == [second]
    assert rl.rework_rows(root, RUN, None) == []


def test_op_replies_rework_rows_and_the_after_verify_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    first, second = _two_rows(root, monkeypatch)
    every = [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]
    out = rl._late_rows_handler({"run_id": RUN, "served": every, "rework": [second]}, repo_root=root)
    assert out == {LATE_ROWS_FIELD: [second], rl.REWORK_ROWS_FIELD: [second]}
    out = rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": [first]}, repo_root=root)
    assert out[LATE_ROWS_FIELD] == [i for i in every if i != first]
    assert not rl.verify_staged(record_dir(root, RUN)) and not rl.reopen_closed(record_dir(root, RUN))


def test_after_verify_never_halts_the_run_and_needs_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _two_rows(root, monkeypatch)
    out = rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": []}, repo_root=root)
    assert out[LATE_ROWS_FIELD] and not (record_dir(root, RUN) / "halted.json").exists()
    assert "judged" in rl._late_rows_handler({"run_id": RUN, "after_verify": True}, repo_root=root)["error"]
    assert "after_verify" in rl._late_rows_handler({"run_id": RUN, "close": True}, repo_root=root)["error"]
    assert "error" in rl._late_rows_handler({"run_id": RUN, "judged": "R1"}, repo_root=root)
    assert "error" in rl._late_rows_handler({"run_id": RUN, "rework": [1]}, repo_root=root)


def test_close_stamps_the_reopen_closed_marker_before_the_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    assert rl.reopen_closed(dir_) is False and rl.reopen_closed_at_of(dir_) is None
    rl._late_rows_handler({"run_id": RUN, "after_verify": True, "judged": [], "close": True}, repo_root=root)
    assert rl.reopen_closed(dir_) is True
    assert (dir_ / rl.VERIFY_REOPEN_CLOSED_MARKER).name == "verify-reopen-closed"
    assert rl.reopen_closed_at_of(dir_).endswith("Z")
    assert rl.close_reopen(root, "ask-20261015T000000-nodir00") is False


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


def _pm_revise(root, monkeypatch, text) -> None:
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)
    rl.revise(root, RUN, verbatim=text, origin="pm", turn={"session": "s-1", "ts": "2026-10-15T10:00:00Z"})


def _id_of(root, text) -> str:
    return next(i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items if i.text == text)


def test_the_first_verify_read_records_the_basis_and_a_second_keeps_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    live = {i.id: rl._row_digest({rl.rr.ROW_TEXT: i.text}) for i in rl.read_ledger(root, dir_).items}
    rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=root)
    first = rl.verdict_basis_of(dir_)
    assert first is not None and first[1] == live
    _revise(root, monkeypatch, "a later ask")
    monkeypatch.setattr(rl, "_now", lambda: "2099-01-01T00:00:00Z")
    rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=root)
    assert rl.verdict_basis_of(dir_) == first


def test_an_old_marker_is_left_as_it_is_and_gives_no_basis(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    marker = record_dir(root, RUN) / rl.VERIFY_READ_MARKER
    marker.write_bytes(b"1\n")
    rl._late_rows_handler({"run_id": RUN, "verify_read": True}, repo_root=root)
    assert marker.read_bytes() == b"1\n"
    assert rl.verdict_basis_of(record_dir(root, RUN)) is None


def test_a_new_pm_row_records_its_arrival_and_a_reused_one_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    _pm_revise(root, monkeypatch, "build the op")
    assert rl.row_arrivals_of(dir_) == {}
    _pm_revise(root, monkeypatch, "and test it")
    assert list(rl.row_arrivals_of(dir_)) == [_id_of(root, "and test it")]


def test_a_revision_row_turned_into_a_pm_row_keeps_its_first_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    dir_ = record_dir(root, RUN)
    monkeypatch.setattr(rl, "_now", lambda: "2026-10-15T09:00:00Z")
    _revise(root, monkeypatch, "also the docs")
    rid = _id_of(root, "also the docs")
    monkeypatch.setattr(rl, "_now", lambda: "2026-10-15T11:00:00Z")
    _pm_revise(root, monkeypatch, "also the docs")
    item = next(i for i in rl.read_ledger(root, dir_).items if i.id == rid)
    assert item.origin == rl.ORIGIN_PM_VERBATIMS
    assert rl.row_arrivals_of(dir_) == {rid: "2026-10-15T09:00:00Z"}
    plan = f"---\nregister_claims:\n  sizing: {REL}\n  rows: [{rid}]\n---\n# p\n"
    verdict = {"items": [{"id": "criterion", "status": "met"}]}
    out = rl.judge(
        rl.Ledger((item,), True), verdict, plan_text=plan, arrivals=rl.row_arrivals_of(dir_),
    )
    assert [f["id"] for f in out["failures"]] == [rid]


def test_late_rows_op_is_classified_mutating() -> None:
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION

    assert OP_CLASSIFICATION[OP_LATE_ROWS] is OpClass.MUTATING


_TESTED = {**_floor._MANIFEST, "test_targets": ["tests/test_x.py"]}
_PASS = {"status": "pass", "tests_run": 1, "tests_failed": 0, "summary": "ok"}


def _fold_run(monkeypatch, *, manifest, verify, replies=None):
    resume_phases = {"verdicts": {"review": {"wave": [_floor._CARRIED]}}}
    composed_gate = {
        "arm": "m_plus", "halt": None, "baton": None, "run_id": "run-1", "resume_ledger": _floor._RESUME,
        "tshirt": "M", "route": "spec-dispatch", "stage_reply": _floor.stage_reply(manifest),
        "resume_phases": resume_phases,
    }
    monkeypatch.setattr(ask_compose, "compose_time_gate_reply", lambda *_a, **_k: composed_gate)
    out = _floor._resumed(
        _floor._script(monkeypatch, manifest=manifest, resume_phases=resume_phases), prep_reply=_floor._prep(1),
        verify=verify, replies_extra={"gate": composed_gate, "gate-stage": composed_gate, **(replies or {})},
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


def test_reopen_stamp_reads_closed_when_the_emitted_script_lacks_the_reopen_leg(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_build import COMPOSED_SCRIPT_FILE

    dir_ = tmp_path / "run"
    dir_.mkdir()
    assert rl.reopen_closed_at_of(dir_) is None
    (dir_ / COMPOSED_SCRIPT_FILE).write_text("// no leg", encoding="utf-8")
    assert rl.reopen_closed_at_of(dir_) == ""
    (dir_ / COMPOSED_SCRIPT_FILE).write_text(f"const {rl._REOPEN_LEG_MARKER} (x) => x", encoding="utf-8")
    assert rl.reopen_closed_at_of(dir_) is None


_PLAN_REL = "docs/plans/2026-10/2026-10-15-late.md"


def _engine_plan(root, regs) -> None:
    """Bind the run's sizing to a plan whose rows C1 (executor) and C5 (engine plane) carry `regs` = {row id: [ids]}."""
    (root / "docs" / "plans" / "2026-10").mkdir(parents=True)
    spine = "".join(f"- id: {rid}\n  title: t\n  register_rows: {json.dumps(ids)}\n" for rid, ids in regs.items())
    (root / _PLAN_REL).write_text(f"# plan\n\n## Tasks\n\n```yaml plan-tasks\n{spine}```\n", encoding="utf-8")
    sizing = yaml.safe_load((root / REL).read_text(encoding="utf-8"))
    sizing["plan"] = _PLAN_REL
    (root / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")


def _manifest(root, **fields) -> None:
    (record_dir(root, RUN) / "manifest.json").write_text(json.dumps(fields), encoding="utf-8")


def _ids(root) -> list[str]:
    return [i.id for i in rl.read_ledger(root, record_dir(root, RUN)).items]


def test_an_id_served_only_by_a_manifest_engine_row_is_not_late_on_the_served_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _two_rows(root, monkeypatch)
    every = _ids(root)
    served, engine, orphan = every[:3]
    assert len(every) >= 3
    every_rest = every[3:]
    _engine_plan(root, {"C1": [served], "C5": [engine]})
    _manifest(root, rows=[{"id": "C1"}], engine_rows=[{"id": "C5"}])
    assert rl.late_rows(root, RUN, served=[served]) == [orphan, *every_rest]
    assert rl.late_rows(root, RUN, served=every_rest + [served, orphan]) == []


def test_an_id_served_only_by_a_staged_manifest_row_absent_from_served_still_reads_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _two_rows(root, monkeypatch)
    a, b, *rest = _ids(root)
    c = rest[0]
    _engine_plan(root, {"C1": [a], "C5": [b]})
    _manifest(root, rows=[{"id": "C1"}, {"id": "C5"}], engine_rows=[])
    assert rl.late_rows(root, RUN, served=[a, *rest]) == [b]


def test_the_engine_row_union_does_not_reach_the_judged_path_and_unreadable_inputs_add_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _two_rows(root, monkeypatch)
    a, b, *rest = _ids(root)
    c = rest[0]
    _engine_plan(root, {"C1": [a], "C5": [b]})
    _manifest(root, rows=[], engine_rows=[{"id": "C5"}])
    assert rl.late_rows(root, RUN, judged=[a, *rest]) == [b]
    (record_dir(root, RUN) / "manifest.json").write_text("{not json", encoding="utf-8")
    assert rl.late_rows(root, RUN, served=[a, *rest]) == [b]
    (root / _PLAN_REL).unlink()
    _manifest(root, rows=[], engine_rows=[{"id": "C5"}])
    assert rl.late_rows(root, RUN, served=[a, *rest]) == [b]
