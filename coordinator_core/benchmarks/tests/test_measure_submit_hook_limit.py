"""The submit-limit probe's figures and teardown, and the live reader's figures over made-up logs."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
T0 = 1_800_000_000.0


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    return _load("measure_submit_hook_limit")


@pytest.fixture(scope="module")
def live_mod() -> ModuleType:
    return _load("measure_submit_hook_live")


def _ts(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_figures_count_the_cut_pair_once_and_the_served_evaluate_line_never(live_mod, tmp_path) -> None:
    mod = live_mod
    rows = []
    for i in range(1, 10):
        rows.append({"op": mod.OP, "kind": "complete", "t_start": T0 + i, "elapsed_ms": i * 100.0, "corr_id": f"c{i}"})
        rows.append({"op": mod.OP, "kind": "process_time", "measurement_scope": "per_op_handler", "corr_id": f"c{i}", "process_ms": i * 10.0})
        rows.append({"op": mod.OP, "kind": "process_time", "measurement_scope": "per_op_process", "corr_id": f"c{i}", "process_ms": 9999.0})
    sink = tmp_path / "op-latency.jsonl"
    sink.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    evaluate = "deadline_ms=6800 elapsed_ms=6900 op={op} door_pid=- leg=evaluate cause=submit hook outran its answer deadline"
    lines = [
        f"ts={_ts(T0 + 5)} {evaluate.format(op=mod.OP)}",
        f"ts={_ts(T0 + 20)} {evaluate.format(op=mod.OP)}",
        f"ts={_ts(T0 + 21)} session=s1 kind=error deadline_ms=8000 elapsed_ms=7610 op={mod.OP} door_pid=1 detail=server error -32004: cut",
        f"ts={_ts(T0 + 22)} session=s1 kind=cold_run elapsed_ms=10 op={mod.OP} detail=none",
        f"ts={_ts(T0 + 23)} session=s1 kind=error elapsed_ms=4100 op={mod.BLITZ_OP} detail=server error -32004: cut",
    ]
    records = [{"session_id": "s1", "minted_at": T0 + 15}, {"session_id": "other", "minted_at": T0 + 15}]

    out = mod.figures(mod.read_rows([sink]), lines, records, mod.OP, T0, T0 + 100)

    assert (out["n"], out["cut"], out["unnamed_mints"]) == (10, 1, 1)
    assert (out["p50_ms"], out["p95_ms"], out["cpu_p50_ms"]) == (500.0, 7610.0, 50.0)
    assert out["limit_ms"] == mod.limit_ms()


def test_a_cut_without_a_mint_in_its_window_is_named_nothing(live_mod) -> None:
    cuts = [{"ts": T0 + 100, "elapsed_ms": 7600.0, "session": "s1"}]
    assert live_mod.unnamed_mint_count(cuts, [{"session_id": "s1", "minted_at": T0}]) == 0


def test_the_live_reader_prints_one_object_for_its_window(live_mod, monkeypatch, capsys) -> None:
    monkeypatch.setattr(live_mod, "live", lambda repo, since, until: {"mode": "live", "since": since, "until": until})

    assert live_mod.main(["--since", str(T0), "--until", _ts(T0 + 60)]) == 0
    assert json.loads(capsys.readouterr().out) == {"mode": "live", "since": T0, "until": T0 + 60}
    with pytest.raises(SystemExit):
        live_mod.main(["--since", str(T0)])


def test_leg_figures_split_emit_from_compose_and_count_only_the_time_past_the_deadline(mod) -> None:
    stamps = [{"kind": "leg", "leg": leg, "ms": ms} for leg, ms in (("compose", 300.0), ("emit", 500.0), ("evaluate", 7000.0))]
    out = mod.leg_figures(stamps, 6800.0)
    assert (out["compose"], out["emit_outside_compose"], out["after_deadline"], out["settle"]) == (300.0, 200.0, 200.0, None)


def test_leg_tail_compiles(mod) -> None:
    for names, compose in mod._HOOK_LEGS.values():
        compile(mod.leg_tail(names, compose, "stamps.jsonl"), "<leg-tail>", "exec")


def _made_up(shape: str, wall: float, *, cut: bool = False, refused: bool = False) -> dict:
    return {"shape": shape, "wall_ms": wall, "cut": cut, "refused": refused, "cpu_ms": wall / 10, "child_cpu_ms": None}


def test_each_shape_gets_its_own_n_cut_refused_and_percentiles(mod) -> None:
    limit = mod.limit_ms()
    samples = [_made_up("sizing", i * 100.0) for i in range(1, 41)]
    samples += [_made_up("raw", 100.0) for _ in range(36)] + [_made_up("raw", 50.0, cut=True) for _ in range(4)]
    samples += [_made_up("refire", 100.0) for _ in range(39)]
    samples += [_made_up("multi", 200.0) for _ in range(40)] + [_made_up("multi", 7000.0, refused=True) for _ in range(3)]

    by = mod.probe_report(samples, 40)["by_shape"]

    assert [(by[s]["n"], by[s]["cut"], by[s]["refused"]) for s in mod.ENGINE_SHAPES] == [
        (40, 0, 0), (40, 4, 0), (39, 0, 0), (40, 0, 3)]
    assert (by["sizing"]["p50_ms"], by["sizing"]["p95_ms"], by["sizing"]["cpu_p95_ms"]) == (2000.0, 3800.0, 380.0)
    assert by["raw"]["p95_ms"] == limit + 1.0 and by["raw"]["verdict"] == "over_limit"
    assert by["refire"]["verdict"] == "insufficient"
    assert (by["multi"]["p95_ms"], by["multi"]["refused_p95_ms"]) == (200.0, 7000.0)
    assert by["multi"]["verdict"] == "within_limit" and by["multi"]["cpu_bar_ms"] == 500


@pytest.mark.parametrize("stdout, sample", [
    ('{"hookSpecificOutput": {"updatedInput": {}}}', True),
    ('{"hookSpecificOutput": {"additionalContext": "run ask-20261223T000000-abcdef"}}', True),
    ('{"hookSpecificOutput": {"permissionDecision": "deny", "updatedInput": {}}}', False),
    ('{"hookSpecificOutput": {"updatedInput": {}, "additionalContext": "SPOOLED as 0b7f"}}', False),
    ('{"hookSpecificOutput": {"additionalContext": "nothing"}}', False),
    ("", False),
])
def test_a_denied_spooled_or_runless_reply_is_not_a_sample(mod, stdout, sample) -> None:
    assert mod.reply_is_sample(stdout) is sample


class _FakeProc:
    """A started process; `kill` ends it unless it is `stubborn`."""

    def __init__(self, pid: int, live: list, *, stubborn: bool = False) -> None:
        self.pid, self._live, self._stubborn = pid, live, stubborn

    def kill(self) -> None:
        if not self._stubborn:
            self._live.remove(self)


def test_stop_started_ends_every_member_and_nothing_without_a_job(mod, monkeypatch) -> None:
    live: list = []
    live += [_FakeProc(101, live), _FakeProc(102, live)]

    assert mod.stop_started(wait_s=5.0, quiet_s=0.0, members=lambda: list(live)) == []
    assert live == []
    monkeypatch.setattr(mod, "_SELF_JOB", None)
    assert mod._job_members() == []


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
def test_job_members_are_the_jobs_own_pids_without_this_one(mod, monkeypatch) -> None:
    monkeypatch.setattr(mod, "_SELF_JOB", 1)
    monkeypatch.setattr(mod, "_job_pids", lambda job: [os.getpid(), os.getppid()])

    assert [p.pid for p in mod._job_members()] == [os.getppid()]


def test_end_group_is_true_once_the_group_is_gone_and_false_while_it_stays(mod) -> None:
    calls: list = []

    def goes(pgid: int, number: int) -> None:
        calls.append(pgid)
        if len(calls) > 1:
            raise ProcessLookupError

    assert mod.end_group(77, wait_s=5.0, killpg=goes) is True
    assert calls == [77, 77]
    assert mod.end_group(77, wait_s=0.0, killpg=lambda *_: None) is False


def test_a_survivor_makes_end_clone_raise_and_the_probe_exit_2(mod, tmp_path, monkeypatch, capsys) -> None:
    clone, live = tmp_path.resolve() / "legs-1" / "clone", []
    clone.mkdir(parents=True)
    live.append(_FakeProc(4242, live, stubborn=True))
    bounds = {"wait_s": 0.2, "members": lambda: list(live)}

    with pytest.raises(mod.CloneNotStopped):
        mod.end_clone(clone, **bounds)
    monkeypatch.setattr(mod, "contain_self", lambda: None)
    monkeypatch.setattr(mod, "interrupts_raise", lambda: None)
    monkeypatch.setattr(mod, "probe", lambda *a, **k: mod.end_clone(clone, **bounds))

    assert mod.main(["--probe"]) == 2
    err = capsys.readouterr().err
    assert "4242" in err and str(clone) in err
    assert clone.is_dir()


def test_a_stopped_run_keeps_its_whole_rows_only(mod, tmp_path) -> None:
    path = tmp_path / "samples.jsonl"
    mod._append(path, {"kind": "meta", "tree": "t"})
    mod._append(path, {"kind": "sample", "shape": "raw"})
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"kind": "sam')
    meta, samples = mod.read_samples(path)
    assert (meta["tree"], [s["shape"] for s in samples]) == ("t", ["raw"])
    assert mod.read_samples(tmp_path / "absent.jsonl") == (None, [])
