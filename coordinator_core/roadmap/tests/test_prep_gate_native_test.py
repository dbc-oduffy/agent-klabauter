"""NATIVE_TEST: a plan writing C++ with no runnable test and no owed native row is a prep defect."""

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import native_test_criterion as ntc
from coordinator_core.roadmap import authoring_constraints as ac
from coordinator_core.roadmap import prep_gate as pg

REPO = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures" / "native_test"


def _gate(tmp_path: Path, text: str) -> dict:
    (tmp_path / "coordinator_core" / "roadmap").mkdir(parents=True, exist_ok=True)
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    path = plans / "2026-12-20-native-fixture.md"
    path.write_text(text, encoding="utf-8")
    return pg.gate_plan(tmp_path, path)


def _bare() -> str:
    return (FIXTURES / "bare.md").read_text(encoding="utf-8")


def _owed() -> str:
    return (FIXTURES / "owed.md").read_text(encoding="utf-8")


def _only_native_fails(report: dict) -> None:
    assert report["verdict"] == pg.NOT_PREPPED
    failing = [k for k, v in report["classes"].items() if v["status"] != "PASS"]
    assert failing == ["NATIVE_TEST"]
    assert report["classes"]["NATIVE_TEST"]["kind"] == "native-test-criterion-absent"


def _with_test_surface(text: str, command: str) -> str:
    return text + f"\n## Test surface\n\n{command}\n"


def test_bare_cpp_plan_is_refused_on_native_test_alone(tmp_path):
    report = _gate(tmp_path, _bare())
    _only_native_fails(report)
    detail = report["classes"]["NATIVE_TEST"]["detail"]
    assert "Widget.cpp" in detail
    assert "kind: ue-automation" in detail


def test_owed_row_with_a_test_name_is_prepped(tmp_path):
    report = _gate(tmp_path, _owed())
    assert report["verdict"] == pg.PREPPED
    assert report["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_the_satisfy_row_shape_is_accepted(tmp_path):
    satisfy = ac.get_constraint("native-test-criterion-absent").satisfy
    assert "kind: ue-automation" in satisfy and "performer: em" in satisfy
    assert _gate(tmp_path, _owed())["verdict"] == pg.PREPPED


def test_row_with_empty_tests_is_refused(tmp_path):
    report = _gate(tmp_path, _owed().replace("[Project.Widget.Spawns]", "[]"))
    _only_native_fails(report)
    assert "fill `test_criterion.tests`" in report["classes"]["NATIVE_TEST"]["detail"]


def test_row_without_performer_em_is_refused(tmp_path):
    text = _owed().replace("  performer: em\n", "").replace("change_kind: verification", "change_kind: code-edit")
    report = _gate(tmp_path, text)
    assert report["classes"]["NATIVE_TEST"]["status"] == "DEFECT"


def test_only_a_cpp_test_file_in_scope_is_refused(tmp_path):
    text = _with_test_surface(_bare(), "`python -m pytest coordinator_core/roadmap/Widget.cpp`")
    assert _gate(tmp_path, text)["classes"]["NATIVE_TEST"]["status"] == "DEFECT"


def test_ue_target_in_test_surface_passes(tmp_path):
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    text = _with_test_surface(_bare(), "Run `ue:Game.uproject::Project.Widget`.")
    assert _gate(tmp_path, text)["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_pytest_target_in_test_surface_passes(tmp_path):
    tests = tmp_path / "coordinator_core" / "roadmap" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_widget.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    text = _with_test_surface(_bare(), "`python -m pytest coordinator_core/roadmap/tests/test_widget.py`")
    assert _gate(tmp_path, text)["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_cpp_plus_python_without_target_asks_for_pytest_not_the_row(tmp_path):
    text = _bare().replace(
        "writes: [coordinator_core/roadmap/Widget.cpp]",
        "writes: [coordinator_core/roadmap/Widget.cpp, coordinator_core/roadmap/widget.py]",
    )
    cls = _gate(tmp_path, text)["classes"]["NATIVE_TEST"]
    assert cls["status"] == "DEFECT"
    assert "pytest target" in cls["detail"]
    assert "ue-automation" not in cls["detail"]


def test_closed_cpp_row_passes(tmp_path):
    text = _bare().replace("disposition: open", "disposition: wont_do")
    assert _gate(tmp_path, text)["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_directory_shaped_write_is_spine_not_engine_error(tmp_path):
    text = _bare().replace(
        "writes: [coordinator_core/roadmap/Widget.cpp]",
        "writes: [coordinator_core/roadmap/Widget.cpp, src/]",
    )
    report = _gate(tmp_path, text)
    assert report["verdict"] == pg.NOT_PREPPED
    assert report["classes"]["SPINE"]["status"] == "DEFECT"
    assert report["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_python_only_plan_never_reaches_the_stage(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_stage

    def boom(*a, **k):
        raise AssertionError("reached ask_stage")

    monkeypatch.setattr(ask_stage, "_declared_pytest_targets", boom)
    text = _bare().replace("Widget.cpp", "widget.py")
    assert _gate(tmp_path, text)["classes"]["NATIVE_TEST"]["status"] == "PASS"


def test_local_suffix_tuple_equals_the_stage_tuple():
    from coordinator_core.ops.dispatch_emit import ask_stage

    assert ntc._CPP_SUFFIXES == ask_stage._CPP_SUFFIXES


@pytest.mark.parametrize("name,verdict", [("bare.md", pg.NOT_PREPPED), ("owed.md", pg.PREPPED)])
def test_committed_fixtures_gate_as_named(name, verdict):
    report = pg.gate_plan(REPO, FIXTURES / name)
    assert report["verdict"] == verdict
    if verdict == pg.NOT_PREPPED:
        _only_native_fails(report)
