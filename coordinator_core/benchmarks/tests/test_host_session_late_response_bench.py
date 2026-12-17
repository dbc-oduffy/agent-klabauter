"""The late-response bench: JSON shape, late-response detection through a stubbed subprocess, load shape."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.benchmarks import host_session_late_response_bench as bench

pytestmark = pytest.mark.complete

LATE_STDOUT = '{"systemMessage": "coordinator-host-session: degraded: late-response: no warm response within 1.5s"}\n'
ABSENT_STDOUT = '{"systemMessage": "coordinator-host-session: degraded: service-absent: no warm engine endpoint"}\n'
OK_STDOUT = '{"hookSpecificOutput": {"hookEventName": "SessionStart"}}\n'

SHAPE_KEYS = {"p50_ms", "p95_ms", "max_ms", "late_response_count", "trials", "handle_process_ms_p95"}


def _runner(stdouts):
    calls = []
    queue = list(stdouts)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=queue.pop(0), returncode=0)

    run.calls = calls
    return run


def _trials(stdouts):
    runner = _runner(stdouts)
    return [bench.run_trial(["bridge"], {"session_id": "s"}, {}, Path("."), runner) for _ in stdouts], runner


def test_a_late_response_stdout_is_counted_and_a_clean_one_is_not():
    trials, _ = _trials([OK_STDOUT, LATE_STDOUT, OK_STDOUT])
    block = bench.summarize(trials, [12.0, 30.0])
    assert block["late_response_count"] == 1
    assert [t["late_response"] for t in trials] == [False, True, False]
    assert block["meets_budget"] is False


def test_the_json_block_carries_every_pinned_key():
    trials, _ = _trials([OK_STDOUT] * 4)
    block = bench.summarize(trials, [10.0, 20.0, 30.0, 40.0])
    assert SHAPE_KEYS <= set(block)
    assert block["trials"] == 4
    assert block["late_response_count"] == 0
    assert block["handle_process_ms_p95"] == 40.0
    assert block["max_ms"] < bench.DEADLINE_MS
    assert block["meets_budget"] is True


def test_the_first_handled_op_is_split_from_the_warm_ones():
    trials, _ = _trials([OK_STDOUT] * 3)
    block = bench.summarize(trials, [375.0, 40.0, 50.0, 60.0])
    assert block["handle_first_ms"] == 375.0
    assert block["handle_after_first_p95"] == 60.0
    assert block["handle_process_ms_max"] == 375.0
    assert block["handle_process_ms_p95"] == 375.0
    assert block["meets_budget"] is False


def test_no_handle_rows_leaves_the_split_empty():
    block = bench.summarize([], [])
    assert block["handle_first_ms"] is None
    assert block["handle_after_first_p95"] is None
    assert block["handle_process_ms_max"] is None


def test_a_non_late_degrade_is_not_a_pass():
    trials, _ = _trials([ABSENT_STDOUT, ABSENT_STDOUT])
    block = bench.summarize(trials, [10.0])
    assert block["late_response_count"] == 0
    assert block["non_late_degrade_count"] == 2
    assert block["meets_budget"] is False


def test_missing_process_rows_is_not_a_pass():
    trials, _ = _trials([OK_STDOUT])
    block = bench.summarize(trials, [])
    assert block["handle_process_ms_p95"] is None
    assert block["meets_budget"] is False


def test_a_handle_process_p95_over_the_bar_is_not_a_pass():
    trials, _ = _trials([OK_STDOUT])
    block = bench.summarize(trials, [bench.HANDLE_PROCESS_BAR_MS + 1.0])
    assert block["meets_budget"] is False


def test_a_hung_bridge_reads_as_degraded_not_late_response():
    def hang(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1)

    trial = bench.run_trial(["bridge"], {}, {}, Path("."), hang)
    assert trial["degraded"] is True and trial["late_response"] is False and trial["rc"] is None


def test_the_trial_feeds_the_payload_on_stdin_with_no_agent_id():
    runner = _runner([OK_STDOUT])
    payload = bench.session_start_payload(Path.cwd())
    bench.run_trial(["bridge"], payload, {"K": "V"}, Path("."), runner)
    _, kwargs = runner.calls[0]
    assert '"hook_event_name": "SessionStart"' in kwargs["input"]
    assert "agent_id" not in payload
    assert kwargs["env"] == {"K": "V"}


def test_the_bridge_argv_is_the_hook_command_with_the_clone_as_engine_root(tmp_path):
    argv = bench.bridge_argv(Path("/repo"), tmp_path)
    assert argv[1].replace("\\", "/").endswith("coordinator/bin/coordinator-host-session.py")
    assert argv[2:] == ["--event", "SessionStart", "--engine-root", str(tmp_path)]


def test_the_codex_host_copy_is_named_codex_and_wraps_the_bridge_argv(tmp_path):
    command, hosted = bench.codex_host_command(tmp_path / "host", ["python", "bridge.py", "--event", "SessionStart"])
    assert hosted is True
    names = [p.name.lower().removesuffix(".exe") for p in (tmp_path / "host").iterdir()]
    assert names == ["codex"]
    assert "bridge.py" in (command if isinstance(command, str) else " ".join(command))


def test_the_load_alternates_hook_lane_and_git_touching_ops_and_counts_errors(tmp_path):
    seen, lock, gate = [], threading.Lock(), threading.Event()

    def send(op, params, seq):
        with lock:
            seen.append((op, params))
        gate.set()
        if op == bench.GIT_OP:
            raise RuntimeError("boom")
        return {}

    with bench.WarmLoad(4, send, tmp_path) as load:
        gate.wait(2)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with lock:
                if {o for o, _ in seen} == {bench.HOOK_LANE_OP, bench.GIT_OP}:
                    break
            time.sleep(0.01)
    report = load.report()
    assert report["load"] == 4
    assert report["load_ops"] == {"hook_lane": bench.HOOK_LANE_OP, "git_touching": bench.GIT_OP}
    assert report["load_errors"] >= 1
    assert report["load_completed"][bench.HOOK_LANE_OP] >= 1
    git_params = next(p for o, p in seen if o == bench.GIT_OP)
    assert git_params["repo_root"] == str(tmp_path)


def test_a_load_request_carries_the_routing_key_a_common_dir_op_requires(tmp_path):
    sent = []
    fake_bridge = SimpleNamespace(_round_trip=lambda root, request: sent.append((root, request)) or {"result": {}})
    bench._bridge_sender(fake_bridge, tmp_path / "engine", tmp_path)(bench.GIT_OP, {"machine": "m"}, 7)
    root, request = sent[0]
    assert root == tmp_path / "engine"
    assert request["_origin_worktree"] == str(tmp_path)
    assert request["method"] == bench.GIT_OP


def test_a_load_op_the_engine_refuses_raises_so_it_is_counted():
    fake_bridge = SimpleNamespace(_round_trip=lambda root, request: {"error": {"code": -32602, "message": "x"}})
    with pytest.raises(RuntimeError):
        bench._bridge_sender(fake_bridge, Path("e"), Path("r"))(bench.HOOK_LANE_OP, {}, 1)


def test_percentiles_are_upper_rank_and_empty_is_none():
    assert bench.pct([], 0.95) is None
    assert bench.pct([5.0, 1.0, 3.0, 2.0, 4.0], 0.5) == 3.0
    assert bench.pct([float(i) for i in range(1, 21)], 0.95) == 20.0


def test_handle_rows_filter_to_the_handle_op_and_per_op_process_rows(tmp_path, monkeypatch):
    from coordinator_core.benchmarks import warm_saturation_measure as wsm

    rows = [
        {"op": bench.HANDLE_OP, "kind": "process_time", "process_ms": 11.0, "origin": "benchmark"},
        {"op": bench.HANDLE_OP, "kind": "process_time", "process_ms": 55.0, "origin": "production"},
        {"op": bench.HANDLE_OP, "kind": "process_time", "process_ms": 99.0, "measurement_scope": "per_op_handler",
         "origin": "benchmark"},
        {"op": bench.HANDLE_OP, "kind": "complete", "elapsed_ms": 500.0},
        {"op": bench.HOOK_LANE_OP, "kind": "process_time", "process_ms": 7.0},
    ]
    monkeypatch.setattr(wsm, "_common_dir", lambda repo: tmp_path / ".git")
    monkeypatch.setattr(wsm, "_read_rows", lambda sink, cutoff, tail: rows)
    assert bench.handle_process_ms_rows(tmp_path, 0.0) == [11.0]


def _stub_measure(monkeypatch, tmp_path, outputs, rows):
    @contextlib.contextmanager
    def fake_engine(source_root, seed_rows=0):
        yield tmp_path / "engine", {}, tmp_path / "host"

    monkeypatch.setattr(bench, "isolated_engine", fake_engine)
    monkeypatch.setattr(bench, "_load_bridge", lambda root: SimpleNamespace(_round_trip=lambda r, q: {"result": {}}))
    monkeypatch.setattr(bench, "_SETTLE_ROWS_S", 0.0)
    monkeypatch.setattr(bench, "handle_process_ms_rows", lambda root, since: rows)
    queue = list(outputs)
    monkeypatch.setattr(
        bench, "run_trial",
        lambda *a, **k: {"wall_ms": 10.0, "rc": 0, "late_response": queue.pop(0), "degraded": False, "stdout_head": "x"},
    )


def test_measure_end_to_end_reports_the_block_and_names_the_sink(tmp_path, monkeypatch):
    _stub_measure(monkeypatch, tmp_path, [False] * 5, [20.0, 30.0])
    block = bench.measure(load=0, trials=3, warmup=2, repo_root=tmp_path)
    assert SHAPE_KEYS <= set(block)
    assert block["trials"] == 3 and block["warmup"] == 2
    assert block["meets_budget"] is True
    assert block["engine"] == "isolated-clone"
    assert "handle_sink" in block and "handle_sink_exists" in block


def test_measure_with_no_handle_rows_is_not_a_pass_and_says_so(tmp_path, monkeypatch):
    _stub_measure(monkeypatch, tmp_path, [False] * 5, [])
    block = bench.measure(load=0, trials=3, warmup=2, repo_root=tmp_path)
    assert block["handle_rows"] == 0
    assert block["meets_budget"] is False
    assert block["handle_sink_exists"] is False


def test_measure_counts_a_late_trial_and_fails_the_budget(tmp_path, monkeypatch):
    _stub_measure(monkeypatch, tmp_path, [False, False, False, True, False], [20.0])
    block = bench.measure(load=0, trials=3, warmup=2, repo_root=tmp_path)
    assert block["late_response_count"] == 1
    assert block["meets_budget"] is False


def test_the_handle_sink_is_the_repo_common_dir_hub(tmp_path):
    (tmp_path / ".git").mkdir()
    sink = bench.handle_sink_path(tmp_path)
    assert sink.name == "op-latency.jsonl" and sink.parent.name == "logs"
    assert tmp_path in sink.parents
    assert bench.handle_sink_path(tmp_path / "nowhere") is None


def test_seed_alias_rows_writes_live_sized_codex_directory(tmp_path):
    assert bench.seed_alias_rows(tmp_path, 7) == 7
    rows = sorted((tmp_path / "host-sessions" / "codex").glob("*.json"))
    assert len(rows) == 7
    assert json.loads(rows[0].read_text(encoding="utf-8"))["name"].startswith("seed-codex-bench-")


def test_seed_alias_rows_zero_writes_nothing(tmp_path):
    assert bench.seed_alias_rows(tmp_path, 0) == 0
    assert list((tmp_path / "host-sessions" / "codex").glob("*.json")) == []
