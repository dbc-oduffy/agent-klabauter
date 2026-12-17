"""The hook-lane isolation falsifier: payload shape, both axes' report shape, and the `--check` exit contract."""

from __future__ import annotations

import json

import pytest

from coordinator_core.benchmarks import hook_lane_isolation_measure as m


def test_payload_is_the_bash_pretooluse_shape_the_op_reads() -> None:
    payload = m.build_payload("git status", "/repo")
    assert payload["tool_name"] == "Bash"
    assert payload["tool_input"] == {"command": "git status"}
    assert payload["env"] == {}
    assert payload["hook_event_name"] == "PreToolUse"


def test_pinned_payload_set_names_the_five_commands() -> None:
    cmds = " | ".join(m.PAYLOAD_COMMANDS.values())
    for needle in ("git status", "git commit", "rg ", "python -m pytest", ">"):
        assert needle in cmds


def test_verdict_passes_only_when_both_axes_are_under_the_bar() -> None:
    ok = m.verdict({"process_ms": {"p50": 10.0}}, {"queue_wait_ms": 5.0})
    assert ok["ok"] is True
    slow_a = m.verdict({"process_ms": {"p50": 222.0}}, {"queue_wait_ms": 5.0})
    assert (slow_a["axis_a_ok"], slow_a["axis_b_ok"], slow_a["ok"]) == (False, True, False)
    slow_b = m.verdict({"process_ms": {"p50": 10.0}}, {"queue_wait_ms": 900.0})
    assert (slow_b["axis_a_ok"], slow_b["axis_b_ok"], slow_b["ok"]) == (True, False, False)


def test_an_unmeasured_axis_fails_the_verdict() -> None:
    assert m.verdict({"process_ms": {"p50": 10.0}}, {"queue_wait_ms": None})["ok"] is False
    assert m.verdict({"process_ms": {}}, {"queue_wait_ms": 1.0})["ok"] is False


def test_axis_a_reports_p50_p95_and_ranked_legs() -> None:
    result = m.measure_axis_a(n=2, warmup=1)
    assert set(result["per_payload"]) == set(m.PAYLOAD_COMMANDS)
    assert result["process_ms"]["p50"] is not None and result["process_ms"]["p95"] is not None
    legs = result["top_legs_by_cpu"]
    assert legs == sorted(legs, key=lambda r: -r["cpu_ms_total"])


def test_axis_b_reports_queue_wait_and_lane_with_every_worker_held() -> None:
    result = m.measure_axis_b(hold_secs=1.0)
    assert result["all_workers_held"] is True
    assert result["queue_wait_ms"] is not None, result
    assert result["lane"] in ("guard", "worker", "pool"), result


@pytest.mark.parametrize("a_p50, b_wait, rc", [(10.0, 5.0, 0), (222.0, 5.0, 1), (10.0, 900.0, 1)])
def test_check_exit_code_follows_the_verdict(monkeypatch: pytest.MonkeyPatch, capsys, a_p50, b_wait, rc) -> None:
    monkeypatch.setattr(
        m,
        "measure_axis_a",
        lambda n=m.DEFAULT_N, warmup=m.WARMUP: {
            "process_ms": {"p50": a_p50, "p95": a_p50},
            "top_legs_by_cpu": [{"leg": "x", "cpu_ms_total": 1.0}],
        },
    )
    monkeypatch.setattr(m, "measure_axis_b", lambda hold_secs=2.0: {"queue_wait_ms": b_wait, "lane": "guard"})
    assert m.main(["--check"]) == rc
    out = capsys.readouterr().out
    assert "axis A p50" in out and "axis B queue wait" in out
    assert json.loads(out[out.index("{") :])["verdict"]["ok"] is (rc == 0)
    assert m.main([]) == 0
