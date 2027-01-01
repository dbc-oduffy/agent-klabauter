"""Tests for the process-load meter; job-object tests run on Windows only."""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.benchmarks import process_load, process_load_workload as workload

_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="job objects are Windows only")


def _budget(**units):
    return {"windows": {"units": units}}


def _unit(name="shell", *argvs, needs_warm=False, stdin=b""):
    argvs = argvs or ([getattr(sys, "_base_executable", sys.executable), "-c", "pass"],)
    env = dict(os.environ)
    return workload.Unit(
        name, tuple(workload.Command(tuple(a), os.getcwd(), env, stdin) for a in argvs), needs_warm)


@pytest.mark.parametrize("units,budget,verdict", [
    ({"a": {"processes": 3}}, _budget(a=3), "green"),
    ({"a": {"processes": 4}}, _budget(a=3), "red"),
    ({"a": {"processes": 4}, "b": {"unmeasured": "x"}}, _budget(a=3), "red"),
    ({"a": {"processes": 3}}, None, "unmeasured"),
    ({"a": {"unmeasured": "x"}}, _budget(a=3), "unmeasured"),
    ({}, _budget(a=3), "unmeasured"),
])
def test_judge(units, budget, verdict):
    assert process_load.judge(units, budget)["verdict"] == verdict


@_WINDOWS
def test_a_unit_that_starts_one_extra_child_raises_its_count_by_exactly_one():
    unit = _unit()
    plain = process_load.run_unit(unit)
    extra = process_load.run_unit(unit, extra_child=True)
    assert extra["processes"] == plain["processes"] + 1


@_WINDOWS
def test_a_unit_command_reads_its_stdin_through_the_extra_child_too():
    code = "import sys;sys.exit(0 if sys.stdin.buffer.read()==b'payload' else 7)"
    unit = _unit("shell", [sys.executable, "-c", code], stdin=b"payload")
    assert "processes" in process_load.run_unit(unit)
    assert "processes" in process_load.run_unit(unit, extra_child=True)


@_WINDOWS
def test_a_failing_command_is_unmeasured_not_a_smaller_count():
    unit = _unit("shell", [sys.executable, "-c", "raise SystemExit(5)"])
    out = process_load.run_unit(unit)
    assert out["unmeasured"] == "command 0 exited 5" and set(out) <= {"unmeasured", "cpu_s"}


@_WINDOWS
def test_a_command_over_its_timeout_is_unmeasured():
    unit = _unit("shell", [sys.executable, "-c", "import time;time.sleep(30)"])
    command = dataclasses.replace(unit.commands[0], timeout_s=0.5)
    assert process_load.run_unit(workload.Unit("shell", (command,), False))["unmeasured"] == "TimeoutError"


@pytest.mark.parametrize("second,reason", [
    ({"rc": 9, "procs_per_call": 1, "process_time_ms": 200.0}, "command 1 exited 9"),
    (OSError("x"), "OSError"),
    (TimeoutError("x"), "TimeoutError"),
])
def test_an_unmeasured_unit_reports_the_cpu_it_spent(monkeypatch, second, reason):
    if isinstance(second, TimeoutError):
        second.process_time_ms = 200.0
    spent = 0.5 if not isinstance(second, OSError) or isinstance(second, TimeoutError) else 0.3
    answers = iter([{"rc": 0, "procs_per_call": 1, "process_time_ms": 300.0}, second])

    def runner(*_args, **_kwargs):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    unit = _unit("shell", ["a"], ["b"])
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    out = process_load.check(budget=_budget(shell=3), units_from=_units_from(unit), runner=runner)
    assert out["units"]["shell"] == {"unmeasured": reason, "cpu_s": spent}
    assert out["process_s"] >= spent


@_WINDOWS
def test_a_real_command_timeout_reports_the_cpu_it_spent():
    code = "import time\nwhile time.process_time()<0.3: pass\ntime.sleep(60)"
    unit = _unit("shell", [sys.executable, "-c", code])
    command = dataclasses.replace(unit.commands[0], timeout_s=3.0)
    unit = workload.Unit("shell", (command,), False)
    out = process_load.check(budget=_budget(shell=9), units_from=_units_from(unit))
    reading = out["units"]["shell"]
    assert reading["unmeasured"] == "TimeoutError" and reading["cpu_s"] > 0.2
    assert out["process_s"] >= reading["cpu_s"]


def test_isolated_units_keep_every_state_root_under_scratch(tmp_path, monkeypatch):
    from coordinator_core.warm import breadcrumb

    real = tmp_path / "real"
    real.mkdir()
    (real / "engine-converge.json").write_text(json.dumps({"clone": "clone-dir"}), encoding="utf-8")
    monkeypatch.setattr(workload, "machine_local_dir", lambda: real)
    monkeypatch.setattr(breadcrumb, "runtime_base", lambda: Path("runtime-dir"))
    scratch = tmp_path / "scratch"
    env = workload.isolated_env({"LOCALAPPDATA": "kept"}, scratch)
    for key in ("COORDINATOR_SETTINGS_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_HOME", "HOME", "USERPROFILE"):
        assert Path(env[key]).is_relative_to(scratch)
    assert (env["COORDINATOR_DOOR_ENGINE_ROOT"], env["COORDINATOR_WARM_RUNTIME_BASE"]) == (
        "clone-dir", "runtime-dir")
    assert env["COORDINATOR_ENGINE_ROOT"] == "clone-dir"
    assert env["LOCALAPPDATA"] == "kept"


def test_an_excluded_command_is_left_out_and_named(monkeypatch):
    monkeypatch.setattr(workload, "ISOLATION_EXCLUDED", (("writes.py", "writes the real box"),))
    excluded = []
    unit = workload._exclude(_unit("shell", ["py", "dir/writes.py"], ["py", "ok.py"]), excluded)
    assert [c.argv[-1] for c in unit.commands] == ["ok.py"]
    assert excluded == [{"unit": "shell", "command": "writes.py", "reason": "writes the real box"}]


def test_isolated_units_give_every_child_scratch_state_and_report_the_excluded(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text(
        json.dumps({"statusLine": {"command": "python dir/writes.py --flag"}}), encoding="utf-8")
    (tmp_path / "engine-converge.json").write_text(json.dumps({"clone": "clone-dir"}), encoding="utf-8")
    monkeypatch.setattr(workload, "claude_config_dir", lambda: config)
    monkeypatch.setattr(workload, "machine_local_dir", lambda: tmp_path)
    monkeypatch.setattr(workload, "session_shell", lambda _env: "sh")
    monkeypatch.setattr(workload, "ISOLATION_EXCLUDED", (("writes.py", "writes the real box"),))
    with workload.units(("shell", "statusline"), isolated=True) as built:
        scratch = Path(built.isolation["scratch"])
        env = built[0].commands[0].env
        for key in (
            "COORDINATOR_SETTINGS_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_HOME", "HOME", "USERPROFILE",
            "XDG_STATE_HOME", "CLAUDE_PROJECT_DIR",
        ):
            assert Path(env[key]).is_relative_to(scratch)
        assert built[1].commands == ()
        assert built.isolation["excluded"] == [
            {"unit": "statusline", "command": "writes.py", "reason": "writes the real box"}]


@pytest.mark.parametrize("argv", [
    ("python3", "boot/_hook_boot.py", "x/hooks/writes.py", "PreToolUse"),
    ("bash", "-c", 'python3 "C:\\a b\\writes.py" --quiet'),
])
def test_an_exclusion_matches_a_script_basename_in_any_argument(monkeypatch, argv):
    monkeypatch.setattr(workload, "ISOLATION_EXCLUDED", (("writes.py", "why"),))
    excluded = []
    assert workload._exclude(_unit("shell", list(argv)), excluded).commands == ()
    assert [e["command"] for e in excluded] == ["writes.py"]


@pytest.mark.parametrize("argv", [
    ("python3", "boot/_hook_boot.py", "plugin/bin/hook-dispatch.py", "PreToolUse"),
    ("python3", "plugin/bin/hook-dispatch.py"),
    ("x/bin/hook-run.exe", "hook-dispatch.py"),
    ("sh", "-c", '"x/bin/hook-run" PreToolUse'),
    ("x/bin/hook-run", "PreToolUse"),
])
def test_the_committed_exclusions_never_match_the_coordinator_dispatcher(argv):
    unit = _unit("hook-bash", list(argv))
    excluded = []
    assert workload._exclude(unit, excluded).commands == unit.commands and not excluded
    assert not [s for s, _why in workload.ISOLATION_EXCLUDED if s.startswith(("hook-dispatch", "hook-run"))]


@pytest.mark.parametrize("argv", [
    ("sh", "-c", '"x/bin/statusline.exe"'),
    ("x/bin/coordinator-invoke.exe", "push.outstanding", "{}"),
])
def test_the_commands_the_warm_server_records_are_left_out(argv):
    excluded = []
    assert workload._exclude(_unit("shell", list(argv)), excluded).commands == ()
    assert len(excluded) == 1


def test_a_unit_whose_every_command_is_excluded_reads_unmeasured(monkeypatch):
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    empty = workload.Unit("shell", (), False)
    out = process_load.check(budget=_budget(shell=3), units_from=_units_from(empty), runner=_fake_runner([]))
    assert (out["verdict"], out["units"]["shell"]) == ("unmeasured", {"unmeasured": "no commands"})


def test_a_measured_unit_lists_each_command_by_script_basename(monkeypatch):
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    env = dict(os.environ)
    unit = workload.Unit("shell", (
        workload.Command(("x/python3", "private/dir/a.py", "--token=secret"), "d", env, event="PreToolUse"),
        workload.Command(("x/door", "push.outstanding", "{}"), "d", env),
    ), False)
    out = process_load.check(budget=_budget(shell=9), units_from=_units_from(unit), runner=_fake_runner([2, 1]))
    assert out["units"]["shell"]["commands"] == [
        {"scripts": ["a.py"], "event": "PreToolUse", "processes": 2, "cpu_s": 0.1},
        {"scripts": ["door"], "processes": 1, "cpu_s": 0.1},
    ]


def test_the_watch_check_uses_isolated_units(monkeypatch):
    from coordinator_core.group_em import watch

    asked = []

    @contextlib.contextmanager
    def build(_names, isolated=False):
        asked.append(isolated)
        yield [_unit()]

    monkeypatch.setattr(workload, "units", build)
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_load, "batched_process_time_ms", _fake_runner([2]))
    watch._process_load_check(process_load, "shell", _budget(shell=3), 0, [])
    assert asked == [True]


def test_the_check_isolated_flag_reaches_check(monkeypatch, capsys):
    asked = {}

    def check(**kwargs):
        asked.update(kwargs)
        return {"verdict": "green"}

    monkeypatch.setattr(process_load, "check", check)
    assert process_load.main(["--check", "--isolated"]) == 0
    assert asked["isolated"] is True


def test_check_isolated_asks_for_isolated_units_and_reports_them(monkeypatch):
    class Built(list):
        isolation = {"excluded": [], "session_id": "s", "scratch": "d"}

    @contextlib.contextmanager
    def build(_names, isolated=False):
        assert isolated
        yield Built([_unit()])

    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    out = process_load.check(budget=_budget(shell=3), units_from=build, runner=_fake_runner([2]), isolated=True)
    assert (out["session_id"], out["scratch"], out["excluded"], out["runs"]) == ("s", "d", [], 1)


def test_an_exec_form_hook_command_expands_the_plugin_root(tmp_path, monkeypatch):
    monkeypatch.setattr(workload, "_which", lambda name, _env: name)
    hooks = {"Stop": [{"hooks": [{"command": "${CLAUDE_PLUGIN_ROOT}/bin/x", "args": []}]}]}
    commands = workload.hook_commands(
        ("Stop",), None, {}, sources=[(hooks, tmp_path)], env={}, cwd=str(tmp_path))
    assert commands[0].argv == (f"{tmp_path.as_posix()}/bin/x",)


def _fake_runner(counts):
    it = iter(counts)

    def run(argv, **_kwargs):
        return {"rc": 0, "procs_per_call": next(it), "process_time_ms": 100.0}

    return run


def _units_from(*units):
    @contextlib.contextmanager
    def build(_names):
        yield list(units)

    return build


@pytest.mark.parametrize("counts,verdict", [([4, 3], "green"), ([4, 4], "red")])
def test_a_red_unit_is_confirmed_by_one_rerun(monkeypatch, counts, verdict):
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    out = process_load.check(
        budget=_budget(shell=3), units_from=_units_from(_unit()), runner=_fake_runner(counts))
    assert out["verdict"] == verdict
    assert out["process_s"] >= 0.2


def test_a_unit_needing_the_warm_engine_is_not_started_without_it():
    def runner(*_args, **_kwargs):
        raise AssertionError("must not start")

    out = process_load.measure_units([_unit(needs_warm=True)], warm=lambda: False, runner=runner)
    assert out == {"shell": {"unmeasured": "warm engine not running"}}


@pytest.mark.parametrize("answers", [True, False])
def test_engine_is_warm_is_what_the_installed_clone_endpoint_answers(tmp_path, monkeypatch, answers):
    from coordinator_core.warm import breadcrumb

    (tmp_path / "engine-converge.json").write_text(json.dumps({"clone": str(tmp_path)}), encoding="utf-8")
    monkeypatch.setattr(workload, "machine_local_dir", lambda: tmp_path)
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _root: {"pipe": "endpoint"})
    monkeypatch.setattr(breadcrumb, "pipe_is_alive", lambda _pipe, _timeout_ms: answers)
    assert workload.engine_is_warm() is answers


def test_engine_is_warm_is_true_when_the_probe_errors_and_false_with_no_breadcrumb(tmp_path, monkeypatch):
    import ctypes
    import socket

    from coordinator_core.warm import breadcrumb

    def broken(*_args, **_kwargs):
        raise RuntimeError("probe")

    (tmp_path / "engine-converge.json").write_text(json.dumps({"clone": str(tmp_path)}), encoding="utf-8")
    monkeypatch.setattr(workload, "machine_local_dir", lambda: tmp_path)
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _root: {"pipe": "endpoint"})
    if os.name == "nt":
        monkeypatch.setattr(ctypes, "WinDLL", broken)
    else:
        monkeypatch.setattr(socket, "socket", broken)
    assert workload.engine_is_warm() is True
    monkeypatch.setattr(breadcrumb, "read_breadcrumb", lambda _root: None)
    assert workload.engine_is_warm() is False


def test_a_missing_installed_piece_refuses_the_whole_check(monkeypatch):
    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)

    def units_from(_names):
        raise workload.WorkloadRefusal("statusLine")

    out = process_load.check(budget=_budget(shell=3), units_from=units_from)
    assert (out["verdict"], out["reason"], out["units"]) == ("unmeasured", "missing statusLine", {})


@pytest.mark.parametrize("argv", [["--check"], ["--seconds", "1"]])
def test_off_windows_the_meter_exits_3_unmeasured(argv, monkeypatch, capsys):
    monkeypatch.setattr(process_load, "_IS_WINDOWS", False)
    monkeypatch.setattr(process_load, "load_budget", lambda: _budget(shell=3))
    assert process_load.main(argv) == 3
    assert json.loads(capsys.readouterr().out)["verdict"] == "unmeasured"


def test_hook_commands_take_every_registration_matching_the_tool(tmp_path):
    hooks = {"PreToolUse": [
        {"matcher": "Bash|Write", "hooks": [{"type": "command", "command": sys.executable,
                                            "args": ["${CLAUDE_PLUGIN_ROOT}/a.py"]}]},
        {"matcher": "Read", "hooks": [{"type": "command", "command": sys.executable, "args": ["no.py"]}]},
        {"hooks": [{"type": "command", "command": sys.executable, "args": ["b.py"]},
                   {"type": "prompt", "prompt": "x"}]},
    ]}
    commands = workload.hook_commands(
        ("PreToolUse",), "Bash", {}, sources=[(hooks, tmp_path)], env=dict(os.environ), cwd=str(tmp_path))
    assert [c.argv[1] for c in commands] == [f"{tmp_path.as_posix()}/a.py", "b.py"]
    assert json.loads(commands[0].stdin) == {"hook_event_name": "PreToolUse"}


def _sample(**over):
    out = {
        "window_s": 2.0, "polls": 3, "starts": 10, "short_lived_starts": 8, "short_lived_pct": 5.0,
        "busy_pct": 20.0, "kernel_pct": 2.0, "unattributed_pct": 1.0, "probe_cpu_s": 0.1,
        "kinds": [
            {"kind": "git.exe status", "count": 6, "cpu_pct": 3.0, "session": "abcdef01", "repo": "secret-repo"},
            {"kind": "git.exe status", "count": 3, "cpu_pct": 1.0, "session": "?", "repo": "other-repo"},
            {"kind": "rare.exe", "count": 1, "cpu_pct": 0.0, "session": "?", "repo": "?"},
        ],
    }
    out.update(over)
    return out


def test_reading_merges_kinds_by_name_and_drops_session_and_repo():
    out = process_load.reading([_sample()], 2, None)
    assert out["kinds"][0] == {"kind": "git.exe status", "count": 9, "cpu_pct": 4.0}
    text = json.dumps(out)
    assert "secret-repo" not in text and "abcdef01" not in text and '"repo"' not in text
    assert out["starts_per_s_per_session"] == 2.5
    assert out["short_lived_starts_per_s"] == 4.0
    assert out["short_lived_of_busy_pct"] == 25.0
    assert out["unregistered"] == ["git.exe status", "rare.exe"]


def test_unregistered_applies_the_floor_and_the_entry_globs():
    kinds = process_load.reading([_sample()], 0, None)["kinds"]
    register = {"share_floor_pct": 20.0, "entries": [{"id": "g", "kinds": ["git.exe *"]}]}
    assert process_load.unregistered(kinds, 10, register) == []
    assert process_load.unregistered(kinds, 10, {"share_floor_pct": 5.0, "entries": []}) == [
        "git.exe status", "rare.exe"]


_ATTRIBUTING = {"entries": [
    {"id": "waiters", "kinds": ["sleep.exe"], "attribute_parents": True},
    {"id": "scripts", "kinds": ["sleep.exe", "python*"], "attribute_parents": True},
    {"id": "idle", "kinds": ["gh.exe"], "attribute_parents": True},
    {"id": "other", "kinds": ["git.exe"]},
]}


def test_reading_merges_caller_chains_across_samples_largest_first():
    def chain(kind, count, *names):
        return {"kind": kind, "chain": list(names), "count": count}

    samples = [
        _sample(chains=[chain("sleep.exe", 2, "bash.exe w.sh"), chain("python.exe", 3, "claude.exe")]),
        _sample(chains=[chain("sleep.exe", 4, "bash.exe w.sh"), chain("git.exe", 9, "x.exe")]),
    ]
    out = process_load.reading(samples, 0, _ATTRIBUTING)
    assert out["callers"] == [
        {"group": "waiters", "kind": "sleep.exe", "chain": ["bash.exe w.sh"], "count": 6},
        {"group": "scripts", "kind": "python.exe", "chain": ["claude.exe"], "count": 3},
    ]
    assert out["callers_total"] == {"waiters": 6, "scripts": 3, "idle": 0}


@pytest.mark.parametrize("register", [None, {"entries": []}])
def test_reading_without_a_flagged_entry_lists_no_callers(register):
    out = process_load.reading([_sample()], 0, register)
    assert (out["callers"], out["callers_total"]) == ([], {})


def test_the_meter_asks_the_sampler_for_the_flagged_kinds_and_prints_them(monkeypatch, capsys):
    def sample(window_s, **kwargs):
        wanted = [k for k in ("sleep.exe", "git.exe") if kwargs["chains"](k)]
        return _sample(chains=[{"kind": k, "chain": ["bash.exe"], "count": 1} for k in wanted])

    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_load, "load_register", lambda: _ATTRIBUTING)
    monkeypatch.setattr(process_load, "live_sessions", lambda: 1)
    monkeypatch.setattr(process_load.proc_storm, "sample", sample)
    assert process_load.main(["--seconds", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["callers"] == [
        {"group": "waiters", "kind": "sleep.exe", "chain": ["bash.exe"], "count": 1}]


_SERVICES = ("Defender", "InventorySvc", "WMI", "System", "csrss")
_COST = {"cpu_s": 0.05, "source": "probe"}


def _service_rows(cpu_s=1.0, **over):
    return {**{name: {"cpu_s": cpu_s} for name in _SERVICES}, **over}


def test_reading_gives_service_cores_over_the_merged_window():
    samples = [_sample(services=_service_rows(1.0)), _sample(services=_service_rows(3.0, System={"cpu_s": 0.0}))]
    out = process_load.reading(samples, 0, None)
    assert list(out["services"]) == list(_SERVICES)
    assert out["services"]["Defender"] == {"cores": 1.0}
    assert out["services"]["System"] == {"cores": 0.25}


def test_one_unmeasured_sample_makes_that_service_unmeasured():
    samples = [_sample(services=_service_rows()), _sample(services=_service_rows(WMI={"unmeasured": "gone"}))]
    services = process_load.reading(samples, 0, None)["services"]
    assert services["WMI"] == {"unmeasured": "gone"}
    assert services["csrss"] == {"cores": 0.5}


def test_samples_without_services_read_every_name_unmeasured():
    services = process_load.reading([_sample(services=_service_rows()), _sample()], 0, None)["services"]
    assert list(services) == list(_SERVICES)
    assert all(set(row) == {"unmeasured"} and row["unmeasured"] for row in services.values())


def test_the_estimate_adds_the_cost_of_each_short_lived_start(monkeypatch):
    monkeypatch.setattr(process_load.box_load, "core_count", lambda: 8)
    out = process_load.reading([_sample(), _sample()], 0, None, cost=_COST)
    assert out["estimated_with_services_pct"] == 7.5
    assert out["service_cost_per_start"] == _COST
    assert "estimate_unmeasured" not in out


@pytest.mark.parametrize("cost", [
    None, {}, 0.05, {"cpu_s": 0.05}, {"source": "probe"}, {"cpu_s": 0.05, "source": ""},
    {"cpu_s": 0.05, "source": 3}, {"cpu_s": True, "source": "probe"}, {"cpu_s": "0.05", "source": "probe"},
    {"cpu_s": 0, "source": "probe"}, {"cpu_s": -1.0, "source": "probe"},
    {"cpu_s": float("nan"), "source": "probe"}, {"cpu_s": float("inf"), "source": "probe"},
])
def test_a_missing_or_malformed_cost_gives_a_null_estimate_with_a_reason(cost):
    out = process_load.reading([_sample()], 0, None, cost=cost)
    assert out["estimated_with_services_pct"] is None and out["service_cost_per_start"] is None
    assert out["estimate_unmeasured"]


def _stub_box(monkeypatch, budget, asked=None, **over):
    def sample(window_s, **kwargs):
        if asked is not None:
            asked.append(kwargs)
        return _sample(window_s=window_s, services=_service_rows(), **over)

    monkeypatch.setattr(process_load, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_load, "live_sessions", lambda: 1)
    monkeypatch.setattr(process_load, "load_budget", lambda: budget)
    monkeypatch.setattr(process_load.proc_storm, "sample", sample)


def test_main_at_default_arguments_prints_services_estimate_and_own_cpu(monkeypatch, capsys):
    asked = []
    _stub_box(monkeypatch, {"windows": {"service_cost_per_start": _COST}}, asked)
    monkeypatch.setattr(process_load.time, "process_time", lambda: 3.0)
    monkeypatch.setattr(process_load.box_load, "core_count", lambda: 1)
    assert process_load.main([]) == 0
    out = json.loads(capsys.readouterr().out)
    assert list(out["services"]) == list(_SERVICES)
    assert out["estimated_with_services_pct"] > out["short_lived_pct"]
    assert out["service_cost_per_start"] == _COST
    assert (out["meter_cpu_s"], out["meter_cpu_s_per_min"]) == (3.0, 3.0)
    assert asked[0]["services"] is True
    assert asked[0]["cpu_budget_s"] == pytest.approx(6.0)


@pytest.mark.parametrize("seconds,budget_s", [(1.0, 0.3), (3.0, 0.3), (30.0, 3.0)])
def test_the_sampler_allowance_scales_with_the_window(monkeypatch, seconds, budget_s):
    asked = []
    _stub_box(monkeypatch, None, asked)
    process_load._storm(seconds, None)
    assert asked[0]["cpu_budget_s"] == pytest.approx(budget_s)


def test_a_huge_cost_leaves_a_units_reading_green(monkeypatch):
    budget = {"windows": {"units": {"shell": 3}, "service_cost_per_start": {"cpu_s": 1e9, "source": "probe"}}}
    _stub_box(monkeypatch, budget)
    monkeypatch.setattr(workload, "units", lambda: contextlib.nullcontext([_unit()]))
    monkeypatch.setattr(process_load, "measure_units", lambda *_a, **_k: {"shell": {"processes": 3}})
    out = process_load.meter(2.0, with_workload=False, with_units=True, extra_child=None)
    assert out["verdict"] == "green" and out["estimated_with_services_pct"] > 100
    assert "meter_cpu_s" in out and "meter_cpu_s_per_min" in out


def test_the_workload_reading_prices_the_control_and_spreads_cpu_over_both_arms(monkeypatch):
    _stub_box(monkeypatch, {"windows": {"service_cost_per_start": _COST}})
    monkeypatch.setattr(workload, "units", lambda: contextlib.nullcontext([]))
    monkeypatch.setattr(workload, "engine_is_warm", lambda: True)
    monkeypatch.setattr(process_load, "measure_units", lambda *_a, **_k: {})
    monkeypatch.setattr(process_load.time, "process_time", lambda: 2.0)
    out = process_load.meter(20.0, with_workload=True, with_units=False, extra_child=None)
    assert out["control"]["estimated_with_services_pct"] is not None
    assert out["delta"]["estimated_with_services_pct"] == 0
    assert out["meter_cpu_s_per_min"] == 3.0


def test_the_register_flags_the_three_attributed_groups():
    entries = process_load.load_register()["entries"]
    assert [e["id"] for e in entries if e.get("attribute_parents") is True] == [
        "polling-watches-and-waiters", "cli-and-background-jobs", "test-and-script-runs-outside-budget"]


def test_the_meter_imports_neither_pytest_nor_spawn_counter():
    names = set()
    for module in (process_load, workload):
        for node in ast.walk(ast.parse(Path(module.__file__).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.update([node.module, *(a.name for a in node.names)])
    assert not [n for n in names if "pytest" in n or "spawn_counter" in n]


def test_every_cheap_unit_keeps_a_command_under_the_shipped_exclusions(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    hook = [{"hooks": [{"type": "command", "command": "x/bin/hook-run"}]}]
    (config / "settings.json").write_text(json.dumps({
        "hooks": {event: hook for event in ("PreToolUse", "PostToolUse", "Stop")},
        "statusLine": {"command": "x/bin/statusline.exe"}}), encoding="utf-8")
    (tmp_path / "engine-converge.json").write_text(json.dumps({"clone": "clone-dir"}), encoding="utf-8")
    monkeypatch.setattr(workload, "claude_config_dir", lambda: config)
    monkeypatch.setattr(workload, "machine_local_dir", lambda: tmp_path)
    monkeypatch.setattr(workload, "session_shell", lambda _env: "sh")
    with workload.units(workload.CHEAP_UNITS, isolated=True) as built:
        assert [u.name for u in built if not u.commands] == []
