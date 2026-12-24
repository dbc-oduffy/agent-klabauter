"""with-tier-t-slot launches a pytest child inside spawn_in_capped_job with the depth sentinel; other commands stay a plain Popen."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cadence]

_WRAPPER = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "with-tier-t-slot"


@pytest.fixture()
def wrapper():
    loader = importlib.machinery.SourceFileLoader("with_tier_t_slot_capped_under_test", str(_WRAPPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class _Proc:
    def wait(self):
        return 7


def _arrange(wrapper, monkeypatch):
    from coordinator_core.diagnostics import contained_run

    calls = {"capped": [], "closed": 0, "popen": []}

    def fake_capped(argv, *, popen_kwargs=None, **kw):
        calls["capped"].append((list(argv), dict(popen_kwargs or {})))

        def close():
            calls["closed"] += 1

        return _Proc(), close

    monkeypatch.setattr(contained_run, "spawn_in_capped_job", fake_capped)
    calls["popen_env"] = []
    monkeypatch.setattr(wrapper.subprocess, "Popen", lambda argv, **kw: (
        calls["popen"].append(argv), calls["popen_env"].append(kw.get("env"))) and _Proc())
    monkeypatch.setattr(wrapper, "_win32_resolve_command", lambda c, assigned: list(c))
    monkeypatch.setattr(wrapper.tier_t_slots, "acquire_slot", lambda *a, **k: object())
    monkeypatch.setattr(wrapper.tier_t_slots, "release_slot", lambda s: None)
    return calls


@pytest.mark.parametrize(
    "command",
    [["python", "-m", "pytest", "tests/test_x.py"], ["pytest", "tests/test_x.py"],
     ["python3", "-B", "-W", "error", "-m", "pytest", "tests/test_x.py"]],
)
def test_pytest_child_runs_in_capped_job_with_depth_sentinel(wrapper, monkeypatch, command):
    from coordinator_core.testing import spawn_depth

    calls = _arrange(wrapper, monkeypatch)
    rc = wrapper.main(["--", *command])
    assert rc == 7
    assert calls["popen"] == []
    (argv, kwargs), = calls["capped"]
    assert argv == command
    assert kwargs["env"][spawn_depth.ENV_KEY] == str(spawn_depth.child_depth(os.environ))
    assert calls["closed"] == 1


def test_non_pytest_command_stays_a_plain_popen(wrapper, monkeypatch):
    calls = _arrange(wrapper, monkeypatch)
    assert wrapper.main(["--", "npx", "vitest", "run"]) == 7
    assert calls["capped"] == []
    assert calls["popen"] == [["npx", "vitest", "run"]]


def test_leading_assignments_become_the_pytest_childs_environment(wrapper, monkeypatch):
    """The suite guard rewrites `OMP_NUM_THREADS=6 python -m pytest x` to `with-tier-t-slot -- OMP_NUM_THREADS=6 ...`."""
    calls = _arrange(wrapper, monkeypatch)
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    rc = wrapper.main(["--", "OMP_NUM_THREADS=6", "TAG=a=b", "EMPTY=", "python", "-m", "pytest", "t.py", "X=1"])
    assert rc == 7 and calls["popen"] == []
    (argv, kwargs), = calls["capped"]
    assert argv == ["python", "-m", "pytest", "t.py", "X=1"]
    assert (kwargs["env"]["OMP_NUM_THREADS"], kwargs["env"]["TAG"], kwargs["env"]["EMPTY"]) == ("6", "a=b", "")
    assert "OMP_NUM_THREADS" not in os.environ


def test_leading_assignments_reach_a_plain_child_and_none_inherits(wrapper, monkeypatch):
    calls = _arrange(wrapper, monkeypatch)
    assert wrapper.main(["--", "TAG=1", "npx", "vitest"]) == 7
    assert wrapper.main(["--", "npx", "vitest"]) == 7
    assert calls["popen"] == [["npx", "vitest"]] * 2
    assert calls["popen_env"][0]["TAG"] == "1" and len(calls["popen_env"][0]) > 1
    assert calls["popen_env"][1] is None


def test_assignments_without_a_command_are_a_usage_error(wrapper, monkeypatch, capsys):
    calls = _arrange(wrapper, monkeypatch)
    assert wrapper.main(["--", "OMP_NUM_THREADS=6"]) == 2
    assert calls["popen"] == calls["capped"] == [] and "no command after" in capsys.readouterr().err


def test_close_runs_when_the_wait_raises(wrapper, monkeypatch):
    calls = _arrange(wrapper, monkeypatch)

    class _Boom(_Proc):
        def wait(self):
            raise KeyboardInterrupt

    from coordinator_core.diagnostics import contained_run

    def capped(argv, *, popen_kwargs=None, **kw):
        return _Boom(), lambda: calls.__setitem__("closed", calls["closed"] + 1)

    monkeypatch.setattr(contained_run, "spawn_in_capped_job", capped)
    monkeypatch.setattr(wrapper, "_stop_child", lambda p: None)
    assert wrapper.main(["--", "python", "-m", "pytest", "t.py"]) == 130
    assert calls["closed"] == 1


def test_is_pytest_command_refuses_lookalikes(wrapper):
    assert not wrapper._is_pytest_command(["python", "script.py", "-m", "pytest"])
    assert not wrapper._is_pytest_command(["npx", "vitest"])
    assert not wrapper._is_pytest_command(["python", "-c", "x", "-m", "pytest"])
    assert not wrapper._is_pytest_command(["python", "-B", "-m", "pytest_other"])
    assert not wrapper._is_pytest_command([])
