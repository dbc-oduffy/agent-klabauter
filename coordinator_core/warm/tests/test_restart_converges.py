"""Contract of the converging warm handover: `restart_warm_pair` waits one swap-wide budget on the successor
it spawned, then stops the old pair and reports the stamp the next cold start binds (`RESTART_COLD_FALLTHROUGH`).

Attribute reads on `pair_stop` happen inside test bodies so the file collects before the contract lands.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from coordinator_core.warm import pair_stop, skew

_ENTRY = b"sha:installed\n"


class _Pid:
    def __init__(self, pid: int) -> None:
        self.pid = pid


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "converge-root"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(_ENTRY)
    (root / "coordinator_core" / "_engine_source_head").write_bytes(_ENTRY)
    return root


class _Handover:
    """`start_successor` fake: a True answer flips both identity records to `new_*` and ends the old pair,
    as `handover.start_successor_pair_in_hold` does; a False leaves the records and the old pair alone."""

    answers_default = False

    def __init__(self, root: Path, answers: List[bool], old_pids: set) -> None:
        self.root = root
        self.answers = list(answers)
        self.old_pids = old_pids
        self.calls: List[dict] = []

    def __call__(self, root, *, err=None, late_budget_secs: Optional[float] = None, old_stamp, new_stamp,
                 old_source_head, new_source_head) -> bool:
        self.calls.append({"budget": late_budget_secs, "old_stamp": old_stamp, "new_stamp": new_stamp})
        answered = self.answers.pop(0) if self.answers else self.answers_default
        if answered:
            skew.replace_engine_stamp_bytes(Path(root), new_stamp)
            skew.replace_engine_source_head_bytes(Path(root), new_source_head)
            self.old_pids.clear()
        return answered


def _stub_pair(monkeypatch, old_pids: set, stops: list) -> None:
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda *_a, **_k: [_Pid(p) for p in old_pids])

    def _stop(root, **_k):
        stops.append(Path(root))
        old_pids.clear()
        return pair_stop.PairStopResult(stopped=(), survivors=())

    monkeypatch.setattr(pair_stop, "stop_warm_pair", _stop)


def test_the_retry_bound_is_a_module_constant_longer_than_the_first_probe_window() -> None:
    from coordinator_core.warm import handover

    assert pair_stop.SUCCESSOR_RETRY_BUDGET_SECS > handover.NEW_PAIR_READY_BUDGET_SECS


def test_a_late_successor_replaces_the_old_pair(tmp_path, monkeypatch) -> None:
    root = _root(tmp_path)
    old_pids = {101, 102}
    stops: list = []
    _stub_pair(monkeypatch, old_pids, stops)
    start = _Handover(root, [True, True], old_pids)

    result = pair_stop.restart_warm_pair(root, start_successor=start)

    assert result.outcome == pair_stop.RESTART_RESTARTED and result.ok()
    assert old_pids == set(), "no old-pair pid may survive a restarted handover"
    assert stops == [], "the answering successor's handover stops the old pair; no fallback stop"
    assert [c["budget"] for c in start.calls] == [pair_stop.SUCCESSOR_RETRY_BUDGET_SECS] * 2, (
        "one call per swap, each carrying the whole late budget; no retry call respawns the successor"
    )
    assert result.engine_stamp == _ENTRY.decode().strip()
    assert skew.read_engine_stamp_bytes(root) == _ENTRY


def test_a_successor_that_never_answers_falls_through_cold_with_the_old_pair_stopped(tmp_path, monkeypatch) -> None:
    root = _root(tmp_path)
    old_pids = {101, 102}
    stops: list = []
    _stub_pair(monkeypatch, old_pids, stops)
    start = _Handover(root, [], old_pids)

    result = pair_stop.restart_warm_pair(root, start_successor=start)

    assert result.outcome == pair_stop.RESTART_COLD_FALLTHROUGH == "cold-fallthrough"
    assert result.ok(), "a cold fall-through is a success, reported loudly"
    assert stops == [root] and old_pids == set()
    assert [c["budget"] for c in start.calls] == [pair_stop.SUCCESSOR_RETRY_BUDGET_SECS], (
        "a swap that spent its whole budget is not retried"
    )
    assert skew.read_engine_stamp_bytes(root) == _ENTRY
    assert skew.read_engine_source_head_bytes(root) == _ENTRY
    assert result.engine_stamp == _ENTRY.decode().strip()


def test_a_settling_swap_that_never_answers_restores_the_entry_records_before_the_stop(tmp_path, monkeypatch) -> None:
    root = _root(tmp_path)
    old_pids = {101}
    stops: list = []
    seen_at_stop: list = []
    _stub_pair(monkeypatch, old_pids, stops)
    stop = pair_stop.stop_warm_pair

    def _stop_recording(r, **k):
        seen_at_stop.append((skew.read_engine_stamp_bytes(r), skew.read_engine_source_head_bytes(r)))
        return stop(r, **k)

    monkeypatch.setattr(pair_stop, "stop_warm_pair", _stop_recording)

    class _FirstSwapOnly(_Handover):
        def __call__(self, root, **kw) -> bool:
            if self.calls:
                self.calls.append({"budget": kw.get("late_budget_secs")})
                return False
            return super().__call__(root, **kw)

    start = _FirstSwapOnly(root, [True], set())
    result = pair_stop.restart_warm_pair(root, start_successor=start)

    assert seen_at_stop == [(_ENTRY, _ENTRY)]
    assert result.outcome == pair_stop.RESTART_COLD_FALLTHROUGH
    assert result.engine_stamp == _ENTRY.decode().strip()


def test_a_fallback_stop_that_leaves_survivors_is_not_ok(tmp_path, monkeypatch) -> None:
    root = _root(tmp_path)
    old_pids = {101}
    monkeypatch.setattr(pair_stop, "find_pair_processes", lambda *_a, **_k: [_Pid(p) for p in old_pids])
    survivor = pair_stop.PairProcess(pid=101, role=pair_stop.ROLE_POOL_CHILD, cmdline="")
    monkeypatch.setattr(
        pair_stop, "stop_warm_pair",
        lambda *_a, **_k: pair_stop.PairStopResult(stopped=(), survivors=(survivor,), initial_pids=frozenset({101})),
    )

    result = pair_stop.restart_warm_pair(root, start_successor=_Handover(root, [], old_pids))

    assert result.outcome == pair_stop.RESTART_NOT_ANSWERING and not result.ok()


def test_the_answered_path_never_runs_the_fallback_stop(tmp_path, monkeypatch) -> None:
    root = _root(tmp_path)
    old_pids = {101}
    stops: list = []
    _stub_pair(monkeypatch, old_pids, stops)

    result = pair_stop.restart_warm_pair(root, start_successor=_Handover(root, [True, True], old_pids))

    assert result.outcome == pair_stop.RESTART_RESTARTED and stops == []
