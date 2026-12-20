"""The headless UE leg: runner against a stub entry point, and the compute-only probe op."""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap

import pytest

from coordinator_core import machine_resolver
from coordinator_core.group_em import admission_post, slot_wait
from coordinator_core.ops import ue_headless_test_leg
from coordinator_core.ue_automation import headless_contract, headless_leg

STUB = textwrap.dedent('''
    import json, os, sys
    argv = sys.argv[1:]
    uproject = argv[0]
    flt = argv[argv.index("--filter") + 1]
    report = argv[argv.index("--report") + 1]
    mode = os.environ.get("STUB_MODE", "pass")
    open(os.environ["STUB_ARGV_OUT"], "w").write(json.dumps(sys.argv[1:]))
    guard = {"refused": False, "reason": None}
    tests = [{"name": "Game.Foo.A", "result": "pass", "duration_s": 0.1}]
    code = 0
    if mode == "fail":
        tests.append({"name": "Game.Foo.B", "result": "fail", "duration_s": 0.2})
        code = 1
    if mode == "noreport":
        sys.exit(2)
    if mode == "guard":
        guard = {"refused": True, "reason": "gpu editor refused"}
        code = 2
    body = {"schema_version": 1, "uproject": uproject, "filter": flt, "rhi": "null",
            "render_reason": None, "log_path": "ue.log", "tests": tests, "guard": guard}
    open(report, "w").write(json.dumps(body))
    sys.exit(code)
''')


@pytest.fixture
def stub(tmp_path, monkeypatch):
    script = tmp_path / "stub_entry.py"
    script.write_text(STUB, encoding="utf-8")
    if os.name == "nt":
        entry = tmp_path / "stub_entry.cmd"
        entry.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        entry = tmp_path / "stub_entry"
        entry.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
        entry.chmod(entry.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("STUB_ARGV_OUT", str(tmp_path / "argv.json"))
    monkeypatch.setattr(machine_resolver, "registry_get",
                        lambda key, **_: str(entry) if key == headless_contract.HEADLESS_ENTRY_KEY else None)
    lines = []
    monkeypatch.setattr(slot_wait, "request_and_wait",
                        lambda sid, run, peak, **kw: lines.append(("REQUEST", kw)) or {"admitted": True, "reason": "granted", "slot_id": "s1"})
    monkeypatch.setattr(admission_post, "post",
                        lambda phase, sid, **kw: lines.append((phase, kw)) or {"posted": True})
    return entry, lines


def _run(tmp_path, **kw):
    return headless_leg.run_headless_leg(tmp_path / "run", "P.uproject", "Game.Foo", 60,
                                         session_id="sess", run="r1", cwd=tmp_path, **kw)


def test_pass_runs_nullrhi_posts_headless_start_and_end_and_writes_record(tmp_path, stub):
    _entry, lines = stub
    record = _run(tmp_path)
    assert record["status"] == "pass" and record["rhi"] == "null" and record["tests_run"] == 1
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert "-nullrhi" in argv and "--render-reason" not in argv
    assert [phase for phase, _ in lines] == ["REQUEST", "START", "END"]
    assert all(kw.get("headless") is True for _phase, kw in lines)
    assert json.loads((tmp_path / "run" / "test-leg-ue.json").read_text())["status"] == "pass"


def test_exit_one_is_fail_with_the_failing_test_named(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "fail")
    record = _run(tmp_path)
    assert record["status"] == "fail" and record["failing"] == ["Game.Foo.B"] and record["tests_failed"] == 1


def test_exit_two_without_report_is_infra_failure_never_fail(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "noreport")
    record = _run(tmp_path)
    assert record["status"] == "test_infra_failure" and record["status"] != "fail"
    assert [p for p, _ in stub[1]][-1] == "END"


def test_guard_refused_report_is_infra_failure_and_not_fixable(tmp_path, stub, monkeypatch):
    monkeypatch.setenv("STUB_MODE", "guard")
    record = _run(tmp_path)
    assert record["status"] == "test_infra_failure" and record["fixable"] is False
    assert record["guard"]["refused"] is True


def test_unset_entry_key_is_a_typed_refusal_naming_the_key(tmp_path, monkeypatch):
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_: None)
    record = _run(tmp_path)
    assert record["status"] == "test_infra_failure" and record["refusal"] == "ue_automation.headless_entry"
    assert "ue_automation.headless_entry" in record["summary"]


def test_refused_admission_launches_nothing_and_posts_no_start(tmp_path, stub, monkeypatch):
    _entry, lines = stub
    monkeypatch.setattr(slot_wait, "request_and_wait", lambda *a, **k: {"admitted": False, "reason": "timeout"})
    record = _run(tmp_path)
    assert record["status"] == "test_infra_failure" and "timeout" in record["summary"]
    assert not (tmp_path / "argv.json").exists() and lines == []


def test_probe_returns_entry_and_argv_without_launching(tmp_path, stub):
    entry, _lines = stub
    reply = ue_headless_test_leg._verify_ue_headless_test_leg({"probe": True, "uproject": "P.uproject", "filter": "Game.Foo"})
    assert reply["entry_resolved"] is True and reply["argv"][0] == str(entry) and "-nullrhi" in reply["argv"]
    assert not (tmp_path / "argv.json").exists()


def test_probe_with_unset_key_names_the_key(monkeypatch):
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, **_: None)
    reply = ue_headless_test_leg._verify_ue_headless_test_leg({"probe": True})
    assert reply["entry_resolved"] is False and reply["refusal"] == "ue_automation.headless_entry"


def test_non_probe_call_is_refused_never_launches():
    assert "error" in ue_headless_test_leg._verify_ue_headless_test_leg({})
