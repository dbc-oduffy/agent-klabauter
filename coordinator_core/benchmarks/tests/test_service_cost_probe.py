"""`service_cost_probe`: per-start arithmetic, refusals and `--write`, with the load and sampler stubbed."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.benchmarks import service_cost_probe as probe

_NAMES = ("Defender", "InventorySvc", "WMI", "System", "csrss")
_BUDGET = {"windows": {"units": {"shell": 3, "hook-bash": 10}, "other": 1}, "linux": {"units": {}}}


@pytest.fixture(autouse=True)
def _as_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(probe, "_IS_WINDOWS", True)
    monkeypatch.setattr(probe, "declare_benchmark_origin", lambda: None)
    monkeypatch.setattr(probe.box_load, "core_count", lambda: 8)
    budget = tmp_path / "budget.json"
    budget.write_bytes(json.dumps(_BUDGET, indent=1).encode("utf-8"))
    monkeypatch.setenv("COORDINATOR_PROCESS_LOAD_BUDGET", str(budget))
    return budget


def _services(cpu_s: float) -> dict:
    return {name: {"cpu_s": cpu_s} for name in _NAMES}


def _stub(monkeypatch, loaded: list, *, control: float = 1.0, starts: int = 10, override=None) -> dict:
    """Stub the load and the sampler. Round i uses `loaded[i]` CPU s per service under load.

    Both windows are 20 s. `override(call_index, result)` may replace any sample result.
    """
    state: dict = {"calls": [], "logged": [], "loading": False, "finished": 0, "round": 0}

    def start_load():
        state["loading"] = True
        state["logged"] = []

        def finish():
            state["loading"] = False
            state["finished"] += 1
            state["round"] += 1
            return state["logged"]

        return finish

    def sample(window_s, **kwargs):
        state["calls"].append((window_s, kwargs))
        cpu = control
        if state["loading"]:
            cpu = loaded[state["round"]]
            now = time.time()
            state["logged"].extend([100 + i, now, now] for i in range(starts))
            state["logged"].extend([[1, now - 100, now - 99], [2, now + 100, now + 101]])
        result = {"window_s": 20.0, "services": _services(cpu)}
        return override(len(state["calls"]) - 1, result) if override else result

    monkeypatch.setattr(probe.watch_storm_probe, "_start_load", start_load)
    monkeypatch.setattr(probe.proc_storm, "sample", sample)
    return state


def _run(capsys, *argv):
    code = probe.main(list(argv))
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def test_cost_is_the_extra_cpu_of_five_services_per_load_start(monkeypatch, capsys):
    state = _stub(monkeypatch, [3.0])
    code, out, _ = _run(capsys, "--rounds", "1")
    assert code == 0
    assert out["cpu_s"] == pytest.approx(1.0)
    (only,) = out["rounds"]
    assert only["load_starts"] == 10
    assert only["cpu_s_per_start"] == pytest.approx(1.0)
    assert only["services"]["WMI"]["cpu_s_per_start"] == pytest.approx(0.2)
    assert state["calls"] == [(20.0, {"cpu_budget_s": 2.0, "services": True})] * 2


def test_unequal_windows_are_compared_per_second(monkeypatch, capsys):
    def half_control(index, result):
        return {**result, "window_s": 10.0} if index == 0 else result

    _stub(monkeypatch, [3.0], override=half_control)
    _, out, _ = _run(capsys, "--rounds", "1")
    assert out["cpu_s"] == pytest.approx(0.5)


def test_default_is_five_rounds_and_the_median(monkeypatch, capsys):
    state = _stub(monkeypatch, [3.0, 2.0, 9.0, 4.0, 5.0])
    code, out, _ = _run(capsys)
    assert code == 0
    assert len(out["rounds"]) == 5
    assert state["finished"] == 5
    assert out["cpu_s"] == pytest.approx(1.5)


def test_one_non_positive_round_is_allowed(monkeypatch, capsys):
    _stub(monkeypatch, [3.0, 1.0, 5.0])
    code, out, _ = _run(capsys, "--rounds", "3")
    assert code == 0
    assert out["cpu_s"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "loaded,reason",
    [
        ([1.0], "median is not positive"),
        ([0.5], "median is not positive"),
        ([3.0, 1.0, 0.5, 4.0, 5.0], "2 rounds are not positive"),
    ],
)
def test_refuses_when_other_work_hides_the_load(monkeypatch, capsys, _as_windows, loaded, reason):
    before = _as_windows.read_bytes()
    _stub(monkeypatch, loaded)
    code, out, err = _run(capsys, "--rounds", str(len(loaded)), "--write")
    assert code == 1
    assert out["cpu_s"] is None and reason in out["refused"]
    assert reason in err
    assert _as_windows.read_bytes() == before


@pytest.mark.parametrize("bad_call", [0, 1])
@pytest.mark.parametrize(
    "broken,reason",
    [
        (lambda result: None, "sampler returned no result"),
        (
            lambda result: {**result, "services": {**result["services"], "WMI": {"unmeasured": "not running"}}},
            "WMI unmeasured",
        ),
        (lambda result: {k: v for k, v in result.items() if k != "services"}, "Defender unmeasured"),
    ],
)
def test_refuses_an_unusable_sample_in_either_window(monkeypatch, capsys, _as_windows, bad_call, broken, reason):
    before = _as_windows.read_bytes()
    state = _stub(monkeypatch, [3.0], override=lambda i, r: broken(r) if i == bad_call else r)
    code, out, _ = _run(capsys, "--rounds", "1", "--write")
    assert code == 1
    assert reason in out["refused"]
    assert len(out["rounds"]) == 1
    assert state["loading"] is False
    assert _as_windows.read_bytes() == before


def test_refuses_a_loaded_window_with_no_load_starts(monkeypatch, capsys):
    _stub(monkeypatch, [3.0], starts=0)
    code, out, _ = _run(capsys, "--rounds", "1")
    assert code == 1
    assert "no load starts" in out["refused"]


def test_refuses_when_the_load_cannot_start(monkeypatch, capsys):
    _stub(monkeypatch, [3.0])

    def fail():
        raise RuntimeError("load child did not start")

    monkeypatch.setattr(probe.watch_storm_probe, "_start_load", fail)
    code, out, _ = _run(capsys, "--rounds", "1")
    assert code == 1
    assert "load child did not start" in out["refused"]


@pytest.mark.parametrize("newline", [b"", b"\n"])
def test_write_sets_the_constant_and_keeps_everything_else(monkeypatch, capsys, _as_windows, newline):
    _as_windows.write_bytes(_as_windows.read_bytes() + newline)
    _stub(monkeypatch, [3.0, 2.0, 5.0])
    code, _, _ = _run(capsys, "--rounds", "3", "--write")
    assert code == 0
    raw = _as_windows.read_bytes()
    data = json.loads(raw)
    cost = data["windows"].pop("service_cost_per_start")
    assert data == _BUDGET
    assert cost["cpu_s"] == pytest.approx(1.0)
    for part in ("service_cost_probe", "3 rounds", "0.5", "2", "8 cores", "Python", "Defender exclusions"):
        assert part in cost["source"]
    assert b'\n "windows"' in raw and b"\r" not in raw
    assert raw.endswith(b"}\n") is bool(newline)


def test_a_run_without_write_leaves_the_budget_alone(monkeypatch, capsys, _as_windows):
    before = _as_windows.read_bytes()
    _stub(monkeypatch, [3.0])
    assert _run(capsys, "--rounds", "1")[0] == 0
    assert _as_windows.read_bytes() == before


def test_write_to_an_unreadable_budget_exits_1(monkeypatch, capsys, _as_windows):
    _as_windows.write_bytes(b"not json")
    _stub(monkeypatch, [3.0])
    code, out, _ = _run(capsys, "--rounds", "1", "--write")
    assert code == 1
    assert "budget file" in out["refused"]
    assert _as_windows.read_bytes() == b"not json"


def test_off_windows_exits_3(monkeypatch, capsys):
    monkeypatch.setattr(probe, "_IS_WINDOWS", False)
    monkeypatch.setattr(probe.watch_storm_probe, "_start_load", lambda: pytest.fail("loaded off Windows"))
    assert probe.main([]) == 3
    assert "Windows only" in capsys.readouterr().err


def test_zero_rounds_is_refused():
    with pytest.raises(SystemExit) as exc:
        probe.main(["--rounds", "0"])
    assert exc.value.code == 2
