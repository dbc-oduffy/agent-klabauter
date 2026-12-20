"""The exact test list rides the stage: pinned list narrows every scope, a restage keeps it, a different one refuses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import exact_tests, stage_selected_rows_op as op
from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest, record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import AskStageError, stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_wave_test_targets import PLAN_REL, _repo
from coordinator_core.ops.dispatch_emit.tests.test_stage_selected_rows_op import PLAN_REL as SEL_PLAN
from coordinator_core.ops.dispatch_emit.tests.test_stage_selected_rows_op import _params, _repo as _sel_repo

CHAIN = [("C1", "pkg/a.py", None), ("C2", "pkg/b.py", "C1"), ("C3", "pkg/c.py", "C2")]


def _pinned(tmp_path: Path, *tests: str) -> Path:
    root = _repo(tmp_path, CHAIN)
    exact_tests.write_pin(root, "r1", tests)
    return root


def test_a_pinned_stage_runs_only_the_list_and_reports_the_rest_in_not_run(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_a.py")
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.test_targets == ("pkg/tests/test_a.py",)
    assert m.no_test_target is None
    assert m.exact_tests == ("pkg/tests/test_a.py",)
    assert set(m.wave_test_targets) == {"0", "1"}
    assert all(v == ("pkg/tests/test_a.py",) for v in m.wave_test_targets.values())
    assert {"pkg/tests/test_b.py", "pkg/tests/test_c.py"} <= set(m.exact_tests_not_run)
    assert "pkg/tests/test_a.py" not in m.exact_tests_not_run


def test_a_wave_with_no_listed_test_has_no_key(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_c.py")
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.wave_test_targets == {}
    assert m.test_targets == ("pkg/tests/test_c.py",)


def test_a_listed_node_id_stays_a_node_id_in_every_scope(tmp_path: Path) -> None:
    root = _repo(tmp_path, CHAIN)
    (root / "pkg" / "tests" / "test_a.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
    exact_tests.write_pin(root, "r1", ("pkg/tests/test_a.py::test_one",))
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.test_targets == ("pkg/tests/test_a.py::test_one",)
    assert m.wave_test_targets["0"] == ("pkg/tests/test_a.py::test_one",)


def test_a_test_file_the_run_writes_but_the_list_omits_is_not_run_and_shows_in_not_run(tmp_path: Path) -> None:
    root = _repo(tmp_path, CHAIN)
    plan = root / PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8").replace(
            "  writes:\n    - pkg/c.py\n", "  writes:\n    - pkg/c.py\n    - pkg/tests/test_new.py\n"
        ),
        encoding="utf-8", newline="\n",
    )
    exact_tests.write_pin(root, "r1", ("pkg/tests/test_a.py",))
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.test_targets == ("pkg/tests/test_a.py",)
    assert "pkg/tests/test_new.py" in m.exact_tests_not_run


def test_an_ordinary_manifest_carries_neither_key(tmp_path: Path) -> None:
    root = _repo(tmp_path, CHAIN)
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    payload = json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))
    assert "exact_tests" not in payload and "exact_tests_not_run" not in payload
    assert m.exact_tests == () and m.exact_tests_not_run == ()


def test_the_manifest_keys_round_trip(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_a.py")
    stage(root, run_id="r1", plan_rel=PLAN_REL)
    payload = json.loads((record_dir(root, "r1") / "manifest.json").read_text(encoding="utf-8"))
    assert payload["exact_tests"] == ["pkg/tests/test_a.py"]
    back = StageManifest.from_json(payload)
    assert back.exact_tests == ("pkg/tests/test_a.py",)
    assert back.exact_tests_not_run == tuple(payload["exact_tests_not_run"])


def test_a_restage_keeps_the_same_list(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_a.py")
    first = stage(root, run_id="r1", plan_rel=PLAN_REL)
    again = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert again.exact_tests == first.exact_tests == ("pkg/tests/test_a.py",)
    assert again.test_targets == first.test_targets


def test_a_listed_entry_that_no_longer_resolves_refuses_typed(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_a.py")
    (root / "pkg" / "tests" / "test_a.py").unlink()
    with pytest.raises(AskStageError, match="test_a.py"):
        stage(root, run_id="r1", plan_rel=PLAN_REL)


def test_a_tampered_pin_refuses_and_never_reads_as_an_ordinary_run(tmp_path: Path) -> None:
    root = _pinned(tmp_path, "pkg/tests/test_a.py")
    (record_dir(root, "r1") / exact_tests.PIN_NAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(AskStageError):
        stage(root, run_id="r1", plan_rel=PLAN_REL)


def test_an_engine_refire_inherits_its_predecessors_pin(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    root = _repo(tmp_path, CHAIN)
    exact_tests.write_pin(root, "r0", ("pkg/tests/test_a.py",))
    got = ask_stage._exact_pin_for_stage(root, "r1", "r0", ())
    assert got == ("pkg/tests/test_a.py",)
    assert exact_tests.read_pin(root, "r1") == got
    assert ask_stage._exact_pin_for_stage(root, "r2", "", ()) == ()


def test_the_selected_rows_stage_pins_echoes_and_survives_a_restage_with_no_list(tmp_path: Path) -> None:
    _sel_repo(tmp_path)
    reply = op.stage_selected(tmp_path, {**_params(["C0", "C2"]), "exact_tests": ["tests/test_c2.py"]})
    assert reply.get("ok") is True, reply
    assert reply["exact_tests"] == ["tests/test_c2.py"] == reply["launcher"]["exact_tests"]
    record = record_dir(tmp_path, "r1")
    receipt = json.loads((record / "stage-receipt.json").read_text(encoding="ascii"))
    assert receipt["exact_tests"] == ["tests/test_c2.py"]
    assert exact_tests.read_pin(tmp_path, "r1") == ("tests/test_c2.py",)
    first = json.loads((record / "manifest.json").read_text(encoding="utf-8"))["exact_tests"]
    again = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert again.get("ok") is True, again
    assert again["exact_tests"] == ["tests/test_c2.py"]
    assert json.loads((record / "manifest.json").read_text(encoding="utf-8"))["exact_tests"] == first


def test_a_different_list_refuses_and_leaves_the_record_as_it_was(tmp_path: Path) -> None:
    _sel_repo(tmp_path)
    assert op.stage_selected(tmp_path, {**_params(["C0", "C2"]), "exact_tests": ["tests/test_c2.py"]}).get("ok") is True
    record = record_dir(tmp_path, "r1")
    before = {n: (record / n).read_bytes() for n in ("manifest.json", "run-stage.json", "stage-receipt.json")}
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_other.py").write_text("", encoding="utf-8")
    reply = op.stage_selected(tmp_path, {**_params(["C0", "C2"]), "exact_tests": ["tests/test_other.py"]})
    assert reply["ok"] is False and "different" in reply["refusal"]
    assert {n: (record / n).read_bytes() for n in before} == before
    assert exact_tests.read_pin(tmp_path, "r1") == ("tests/test_c2.py",)


def test_a_bad_list_refuses_naming_the_entry_and_pins_nothing(tmp_path: Path) -> None:
    _sel_repo(tmp_path)
    reply = op.stage_selected(tmp_path, {**_params(["C0", "C2"]), "exact_tests": ["tests/does_not_exist.py"]})
    assert reply["ok"] is False and "tests/does_not_exist.py" in reply["refusal"]
    assert exact_tests.read_pin(tmp_path, "r1") is None
    assert not (record_dir(tmp_path, "r1") / "manifest.json").exists()


def test_a_stage_refused_after_the_pin_rolls_the_pin_back(tmp_path: Path) -> None:
    _sel_repo(tmp_path)
    reply = op.stage_selected(tmp_path, {**_params(["C4"]), "exact_tests": ["tests/test_c2.py"]})
    assert reply["ok"] is False
    assert exact_tests.read_pin(tmp_path, "r1") is None


def test_an_ordinary_selected_rows_reply_has_no_exact_tests(tmp_path: Path) -> None:
    _sel_repo(tmp_path)
    reply = op.stage_selected(tmp_path, _params(["C0", "C2"]))
    assert reply.get("ok") is True, reply
    assert "exact_tests" not in reply and "exact_tests" not in reply["launcher"]
    assert SEL_PLAN
