"""The relay's specs mode returns this box's RAM/CPU/GPU record and degrades per probe."""
import importlib.util
import json
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
KEYS = {"box", "os", "ram_gb", "ram_available_gb", "cpu_cores", "cpu_pct", "load5", "top_cpu", "gpu",
        "gpus", "growth", "ability", "engine_sample_error", "sampled_at"}
FULL = {"ability": {"score": 1}, "growth": {"rate": 2}, "gpus": [{"index": 0}]}
SHA = "0123456789abcdef"


@pytest.fixture(scope="module")
def relay():
    spec = importlib.util.spec_from_file_location("unimatrix_relay_specs", BIN / "unimatrix-relay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _no_programs(relay, monkeypatch) -> None:
    """The process listing and the graphics card, which only a program can tell, are empty."""
    monkeypatch.setattr(relay, "_read_top_cpu", list)
    monkeypatch.setattr(relay, "_gpu_cmd", lambda argv: "")


@pytest.fixture
def no_sample(relay, monkeypatch) -> None:
    _no_programs(relay, monkeypatch)
    monkeypatch.setattr(relay, "_read_engine_sample", lambda: {})


def _sampled(relay, monkeypatch, sample, sha=SHA) -> dict:
    def read() -> object:
        if isinstance(sample, BaseException):
            raise sample
        return sample

    _no_programs(relay, monkeypatch)
    monkeypatch.setattr(relay, "_read_engine_sample", read)
    monkeypatch.setattr(relay, "engine_fields", lambda: {"engine_sha": sha})
    return relay.probe_specs("linux")


@pytest.mark.parametrize("sample,expected", [
    (ImportError("no engine"), "ImportError: no engine"),
    (AttributeError("no attribute 'sample_local'"), "AttributeError: no attribute 'sample_local'"),
    (RuntimeError("boom\nsecond line"), "RuntimeError: boom"),
    (NameError("name '_place_engine' is not defined"), "NameError: name '_place_engine' is not defined"),
    ({"growth": {"rate": 2}}, "engine sample lacks ability"),
    ({"ability": {"score": 1}, "growth": None}, "engine sample lacks growth"),
    (None, "engine sample lacks ability, growth"),
    (["not a dict"], "engine sample lacks ability, growth"),
])
def test_engine_sample_error_names_the_cause_and_the_engine(relay, monkeypatch, sample, expected) -> None:
    record = _sampled(relay, monkeypatch, sample)
    assert record["engine_sample_error"] == f"{expected} (engine 0123456789ab)"
    assert set(record) == KEYS


def test_a_full_sample_gives_no_error_and_its_fields(relay, monkeypatch) -> None:
    record = _sampled(relay, monkeypatch, FULL)
    assert record["engine_sample_error"] is None
    assert {k: record[k] for k in FULL} == FULL


def test_engine_sample_error_cuts_the_message_never_the_engine_part(relay, monkeypatch) -> None:
    error = _sampled(relay, monkeypatch, OSError("x" * 500))["engine_sample_error"]
    assert len(error) == 200 and error.startswith("OSError: xxx") and error.endswith(" (engine 0123456789ab)")
    assert _sampled(relay, monkeypatch, OSError("down"), sha=None)["engine_sample_error"] == "OSError: down"


def test_a_failing_engine_fields_still_reports_the_cause(relay, monkeypatch) -> None:
    def boom() -> None:
        raise OSError("unreadable")

    monkeypatch.setattr(relay, "_read_engine_sample", lambda: {})
    monkeypatch.setattr(relay, "engine_fields", boom)
    assert relay.probe_specs("linux")["engine_sample_error"] == "engine sample lacks ability, growth"


def test_place_engine_places_the_engine_for_this_script(relay, monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(BIN))
    import lib  # noqa: F401
    import cc_invoke

    placed = []
    monkeypatch.setattr(cc_invoke, "ensure_engine_on_path", placed.append)
    relay._place_engine()
    assert placed == [relay.__file__]


def test_probe_specs_reads_the_engine_row_through_the_real_reader(relay, monkeypatch) -> None:
    from coordinator_core.group_em import fleet_live

    top = [{"pid": 1, "comm": "x", "pcpu": 9.0, "session": None, "repo": None}]
    row = {**FULL, "ram_total_mb": 32 * 1024, "ram_free_mb": 8 * 1024, "top_cpu": top}
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(fleet_live, "sample_local", lambda: row)
    monkeypatch.setattr(relay, "_read_top_cpu", lambda: pytest.fail("a second process listing"))
    record = relay.probe_specs("linux")
    assert (record["ram_gb"], record["ram_available_gb"], record["top_cpu"]) == (32.0, 8.0, top)
    assert record["engine_sample_error"] is None and record["ability"] == FULL["ability"]


def test_parse_mode_admits_bare_specs_only(relay):
    assert relay.parse_mode("specs") == ("specs", None)
    assert relay.parse_mode("specs extra") is None
    assert relay.parse_mode("specs; id") is None


def test_probe_specs_record_is_json_with_the_pinned_keys(relay):
    record = json.loads(json.dumps(relay.probe_specs()))
    assert set(record) == KEYS
    assert isinstance(record["cpu_cores"], int)


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_probe_specs_degrades_when_every_probe_raises(relay, monkeypatch, no_sample, platform):
    def boom(*_a, **_k):
        raise OSError("no probe on this OS")

    for name in ("_ram_windows", "_ram_darwin", "_ram_linux", "_gpu_windows", "_gpu_darwin", "_gpu_linux",
                 "_read_engine_sample"):
        monkeypatch.setattr(relay, name, boom)
    record = relay.probe_specs(platform)
    assert record["ram_gb"] is None and record["ram_available_gb"] is None and record["gpu"] is None
    assert set(record) == KEYS


def test_probe_specs_rounds_ram_to_gib(relay, monkeypatch, no_sample):
    monkeypatch.setattr(relay, "_ram_linux", lambda: (16 * relay.GIB, 4 * relay.GIB))
    monkeypatch.setattr(relay, "_gpu_linux", lambda: "Test GPU")
    record = relay.probe_specs("linux")
    assert (record["ram_gb"], record["ram_available_gb"], record["gpu"]) == (16.0, 4.0, "Test GPU")


def test_probe_specs_load_fields_come_from_the_engine_readers(relay, monkeypatch, no_sample):
    top = [{"pid": 1, "comm": "x", "pcpu": 99.0, "session": None, "repo": None}]
    monkeypatch.setattr(relay, "_read_cpu_pct", lambda: 91.0)
    monkeypatch.setattr(relay, "_read_load5", lambda: 12.5)
    monkeypatch.setattr(relay, "_read_top_cpu", lambda: top)
    monkeypatch.setattr(relay, "_read_engine_sample", lambda: None)
    record = relay.probe_specs("darwin")
    assert (record["os"], record["cpu_pct"], record["load5"], record["top_cpu"]) == ("Darwin", 91.0, 12.5, top)


def test_probe_specs_load_fields_degrade_to_none_and_empty(relay, monkeypatch, no_sample):
    def boom():
        raise ImportError("no engine")

    for name in ("_read_cpu_pct", "_read_load5", "_read_top_cpu", "_read_engine_sample"):
        monkeypatch.setattr(relay, name, boom)
    record = relay.probe_specs("linux")
    assert record["cpu_pct"] is None and record["load5"] is None and record["top_cpu"] == []


def test_read_load5_falls_back_to_getloadavg_without_the_engine(relay, monkeypatch):
    import builtins

    real = builtins.__import__

    def deny(name, *a, **k):
        if name.startswith("coordinator_core"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", deny)
    monkeypatch.setattr(relay.os, "getloadavg", lambda: (1.0, 7.25, 3.0), raising=False)
    assert relay._read_load5() == 7.25


PS_OUT = """  101     1   2.5 /usr/bin/idle
  202   101 380.0 /usr/bin/ffmpeg
  303     1  45.5 /bin/node
 garbage line
"""


@pytest.fixture
def no_engine(monkeypatch):
    for name in [n for n in sys.modules if n == "coordinator_core" or n.startswith("coordinator_core.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "coordinator_core", None)


@pytest.fixture
def spawns(relay, monkeypatch):
    calls = []

    def fake_run(argv, **_kw):
        calls.append(argv)
        return types.SimpleNamespace(stdout=PS_OUT, returncode=0)

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    return calls


@pytest.mark.skipif(sys.platform == "win32", reason="posix stdlib path")
def test_top_cpu_without_the_engine_is_one_ps_ranked_with_no_attribution(relay, no_engine, spawns):
    top = relay._read_top_cpu()
    assert [r["pid"] for r in top] == [202, 303, 101]
    assert top[0] == {"pid": 202, "comm": "/usr/bin/ffmpeg", "pcpu": 380.0, "session": None, "repo": None}
    assert len(spawns) == 1 and spawns[0][:2] == ["ps", "-A"]


@pytest.mark.skipif(sys.platform == "win32", reason="posix stdlib path")
def test_cpu_pct_and_load5_without_the_engine_spawn_nothing(relay, no_engine, spawns, monkeypatch):
    monkeypatch.setattr(relay.os, "getloadavg", lambda: (6.0, 7.25, 3.0), raising=False)
    monkeypatch.setattr(relay.os, "cpu_count", lambda: 8)
    assert relay._read_cpu_pct() == 75.0
    assert relay._read_load5() == 7.25
    monkeypatch.setattr(relay.os, "getloadavg", lambda: (40.0, 7.25, 3.0), raising=False)
    assert relay._read_cpu_pct() == 100.0
    assert spawns == []


@pytest.mark.skipif(sys.platform == "win32", reason="posix stdlib path")
def test_probe_specs_without_the_engine_reports_numeric_load_and_a_top_list(relay, no_engine, spawns, monkeypatch):
    monkeypatch.setattr(relay.os, "getloadavg", lambda: (2.0, 3.0, 3.0), raising=False)
    record = relay.probe_specs("linux")
    assert isinstance(record["cpu_pct"], float) and record["load5"] == 3.0
    assert record["top_cpu"] and record["top_cpu"][0]["pid"] == 202


@pytest.mark.skipif(sys.platform == "win32", reason="posix stdlib path")
def test_a_copied_relay_under_a_bare_interpreter_measures_load_and_top(tmp_path):
    copy = tmp_path / "relay" / "unimatrix-relay.py"
    copy.parent.mkdir()
    copy.write_bytes((BIN / "unimatrix-relay.py").read_bytes())
    code = ("import importlib.util, json, sys\n"
            "assert importlib.util.find_spec('coordinator_core') is None\n"
            "spec = importlib.util.spec_from_file_location('r', sys.argv[1])\n"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
            "print(json.dumps({'cpu': m._read_cpu_pct(), 'load5': m._read_load5(), 'top': m._read_top_cpu()}))\n")
    proc = subprocess.run([sys.executable, "-S", "-I", "-c", code, str(copy)], capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert isinstance(out["cpu"], float) and isinstance(out["load5"], float)
    assert out["top"] and all(r["session"] is None and r["repo"] is None for r in out["top"])


def test_windows_branch_measures_from_two_injected_samples_without_the_engine(relay, no_engine, monkeypatch):
    monkeypatch.setattr(relay, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(relay.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(relay, "_win_last", {"at": 0.0, "value": None})
    cpu = iter([(0, 0), (200, 1000)])
    procs = iter([{7: ("a.exe", 0), 8: ("b.exe", 0)}, {7: ("a.exe", 400), 8: ("b.exe", 100), 9: ("new.exe", 5)}])
    slept = []
    monkeypatch.setattr(relay, "_win_cpu_times", lambda: next(cpu))
    monkeypatch.setattr(relay, "_win_proc_times", lambda: next(procs))
    monkeypatch.setattr(time, "sleep", slept.append)
    assert relay._read_cpu_pct() == 80.0
    assert relay._read_top_cpu() == [
        {"pid": 7, "comm": "a.exe", "pcpu": 160.0, "session": None, "repo": None},
        {"pid": 8, "comm": "b.exe", "pcpu": 40.0, "session": None, "repo": None},
    ]
    assert slept == [relay._WIN_SAMPLE_GAP_S]


def test_main_specs_mode_prints_the_record(relay, monkeypatch, capsys):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "specs")
    relay.main()
    assert set(json.loads(capsys.readouterr().out)) == KEYS


def test_probe_specs_takes_card_memory_growth_and_ability_from_one_engine_row(relay, monkeypatch):
    row = {"gpus": [{"index": 0}], "growth": {"ram_mb": 1}, "ability": {"cuda": True}, "top_cpu": [{"pid": 1}]}
    monkeypatch.setattr(relay, "_read_engine_sample", lambda: row)
    monkeypatch.setattr(relay, "_read_top_cpu", lambda: pytest.fail("a second process listing"))
    record = relay.probe_specs()
    assert {k: record[k] for k in row} == row


def test_probe_specs_without_the_engine_leaves_the_three_none(relay, no_engine, spawns):
    record = relay.probe_specs("darwin")
    assert record["gpus"] is record["growth"] is record["ability"] is None and record["top_cpu"]


def test_probe_specs_takes_ram_from_the_engine_row(relay, monkeypatch):
    monkeypatch.setattr(relay, "_read_engine_sample", lambda: {"ram_total_mb": 65536, "ram_free_mb": 23552, "top_cpu": []})
    monkeypatch.setattr(relay, "_ram_darwin", lambda: pytest.fail("a second memory reading"))
    record = relay.probe_specs("darwin")
    assert (record["ram_gb"], record["ram_available_gb"]) == (64.0, 23.0)


def test_mac_ram_without_the_engine_leaves_out_memory_in_use(relay, monkeypatch):
    vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:   100.\nPages inactive:  9000.\n"
          "Pages speculative:  50.\nPages purgeable:  10.\nFile-backed pages:  1000.\n")
    out = {"sysctl": "1024\n", "vm_stat": vm}
    monkeypatch.setattr(relay.subprocess, "run", lambda argv, **_k: types.SimpleNamespace(stdout=out[argv[0]], returncode=0))
    assert relay._ram_darwin() == (1024, 1110 * 16384)


def test_the_engine_row_is_read_through_the_placed_engine(relay, monkeypatch):
    from coordinator_core.group_em import fleet_live

    placed = []
    monkeypatch.setattr(relay, "_place_engine", lambda: placed.append(1))
    monkeypatch.setattr(fleet_live, "sample_local", lambda: {"ram_total_mb": 1024, "ram_free_mb": 512})
    assert relay._read_engine_sample() == {"ram_total_mb": 1024, "ram_free_mb": 512}
    assert placed == [1]


def test_placing_the_engine_never_raises(relay):
    assert relay._place_engine() is None
