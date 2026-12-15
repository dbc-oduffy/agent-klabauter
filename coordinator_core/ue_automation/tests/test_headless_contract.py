"""Pins for the example-game-repo headless runner contract."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ue_automation.headless_contract import (
    HEADLESS_ENTRY_KEY,
    UeHeadlessEntryUnset,
    build_headless_argv,
    has_nullrhi,
    is_automation_launch,
    parse_report,
    parse_ue_target,
    render_reason,
    resolve_entry_point,
)


def _report(**over):
    body = {
        "schema_version": 1,
        "uproject": "P.uproject",
        "filter": "Game.Foo",
        "rhi": "null",
        "render_reason": None,
        "log_path": "Saved/Logs/run.log",
        "tests": [{"name": "Game.Foo", "result": "pass", "duration_s": 0.2}],
        "guard": {"refused": False, "reason": None},
    }
    body.update(over)
    return body


def test_build_headless_argv_nullrhi_omits_render_reason():
    argv = build_headless_argv("entry", "P.uproject", "Game.Foo", "out/report.json")
    assert argv[0] == "entry"
    assert "P.uproject" in argv and "Game.Foo" in argv and "out/report.json" in argv
    assert "-nullrhi" in argv and "-unattended" in argv
    assert "--render-reason" not in argv


def test_build_headless_argv_render_reason_omits_nullrhi():
    argv = build_headless_argv(
        "entry", "P.uproject", "Game.Foo", "out/report.json", render_reason="screenshot"
    )
    assert "--render-reason" in argv and "screenshot" in argv
    assert "-nullrhi" not in argv
    assert "-unattended" in argv


def test_build_headless_argv_blank_reason_is_nullrhi():
    argv = build_headless_argv("entry", "P.uproject", "Game.Foo", "r.json", render_reason="  ")
    assert "-nullrhi" in argv and "--render-reason" not in argv


def test_is_automation_launch_accepts_both_exec_spellings():
    run_tests = ["UnrealEditor-Cmd", "P.uproject", '-ExecCmds=Automation RunTests Foo;Quit']
    run_test = ["UnrealEditor-Cmd.exe", "P.uproject", "-ExecCmds", "Automation RunTest Foo;Quit"]
    assert is_automation_launch(run_tests) is True
    assert is_automation_launch(run_test) is True


def test_is_automation_launch_run_automation_and_refuses_a_plain_editor():
    assert is_automation_launch(["UnrealEditor", "P.uproject", "-run=automation"]) is True
    assert is_automation_launch(["UnrealEditor-Cmd", "P.uproject"]) is False
    assert is_automation_launch(["echo", "Automation RunTests Foo"]) is False


def test_is_automation_launch_configured_entry_without_execcmds():
    entry = "example-game-repo-headless"
    argv = build_headless_argv(entry, "P.uproject", "Game.Foo", "r.json")
    assert is_automation_launch(argv, entry=entry) is True
    assert is_automation_launch(argv) is False


def test_has_nullrhi_and_render_reason_both_sides():
    tokens = ["UnrealEditor-Cmd", "P.uproject", "-nullrhi", "--render-reason", "screenshot"]
    assert has_nullrhi(tokens) is True
    assert has_nullrhi(["UnrealEditor-Cmd", "P.uproject"]) is False
    assert render_reason(tokens) == "screenshot"
    assert render_reason(["UnrealEditor-Cmd", "--render-reason", "  "]) is None
    assert render_reason(["UnrealEditor-Cmd", "--render-reason=screenshot"]) is None
    assert render_reason(["UnrealEditor-Cmd", "-nullrhi"]) is None


def test_parse_ue_target_and_rejects_a_bare_filter():
    parsed = parse_ue_target("ue:P.uproject::Game.Foo")
    assert parsed.uproject == "P.uproject" and parsed.filter == "Game.Foo"
    with pytest.raises(ValueError):
        parse_ue_target("Game.Foo")
    with pytest.raises(ValueError):
        parse_ue_target("ue:P.uproject::")


def test_parse_report_fail_on_exit_1_and_infra_on_exit_2(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(
        json.dumps(_report(tests=[{"name": "Game.Foo", "result": "fail", "duration_s": 1}])),
        encoding="utf-8",
    )
    failed = parse_report(path, 1)
    assert failed["status"] == "fail"
    assert failed["tests_run"] == 1 and failed["tests_failed"] == 1
    assert failed["failing"] == ["Game.Foo"] and failed["rhi"] == "null"
    infra = parse_report(path, 2)
    assert infra["status"] == "test_infra_failure"
    assert infra["status"] != "fail"


def test_parse_report_pass_and_missing_and_bad_schema(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(_report()), encoding="utf-8")
    assert parse_report(path, 0)["status"] == "pass"
    assert parse_report(tmp_path / "absent.json", 0)["status"] == "test_infra_failure"
    path.write_text(json.dumps(_report(schema_version=2)), encoding="utf-8")
    assert parse_report(path, 0)["status"] == "test_infra_failure"
    path.write_text("{", encoding="utf-8")
    assert parse_report(path, 1)["status"] == "test_infra_failure"


def test_parse_report_keeps_guard_refusal_as_infra(tmp_path):
    path = tmp_path / "report.json"
    path.write_text(
        json.dumps(_report(guard={"refused": True, "reason": "second UnrealEditor.exe"}, tests=[])),
        encoding="utf-8",
    )
    parsed = parse_report(path, 2)
    assert parsed["status"] == "test_infra_failure"
    assert parsed["guard"] == {"refused": True, "reason": "second UnrealEditor.exe"}


def test_resolve_entry_point_names_the_key_when_unset():
    with pytest.raises(UeHeadlessEntryUnset, match=HEADLESS_ENTRY_KEY):
        resolve_entry_point({})
    with pytest.raises(UeHeadlessEntryUnset, match=HEADLESS_ENTRY_KEY):
        resolve_entry_point({"ue_automation": {"headless_entry": "  "}})
    assert resolve_entry_point({"ue_automation": {"headless_entry": " bin/run "}}) == "bin/run"
    assert resolve_entry_point({HEADLESS_ENTRY_KEY: "bin/run"}) == "bin/run"
