"""Replay of the FIFA Stats duplicate-research witness through the live entry points.

Seven printed lines, each `<case> ok` or `<case> FAIL: <why>`: `finished_research_not_halted` (a finished research run
whose driver exited clean is never classified never-staged by `fire._not_landed_basis` and `failed_fire_halt.halt_unlanded_fire`
writes no halted.json), `halted_research_sizing_from_submission` (the same run without finished.md halts with the sizing
named by its submission.json, never null) and `closed_research_not_relaunched` (a sizing whose research trail record is on
disk is refused by `pending_oracle.spool_refire`, while the same recovery event with no trail record is spooled) and `halt_notice_owner_routed` (a halt writer's run-stage rewrite naming a foreign session leaves both
`notify._halt_notice` and the unlanded-ask sweep's notice step writing under the fire-intake session only),
`parent_ask_closed_on_research` (`halt_unlanded_fire` on a clean research fire record closes the sizing's parent ask),
`closed_ask_no_wall_timeout` (an over-wall ask whose research run finished is never wall-halted, while an over-wall ask with no research run is) and
`closed_ask_drain_no_wake` (`drain.run` withdraws a minted entry for that ask: no fire, mint or notice). Exit 0
only when every case prints `ok`.

Run: `python -m coordinator_core.benchmarks.research_closed_replay`. Scratch lives in a temp dir this script removes.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

CASES = ("finished_research_not_halted", "halted_research_sizing_from_submission", "closed_research_not_relaunched",
         "halt_notice_owner_routed", "parent_ask_closed_on_research", "closed_ask_no_wall_timeout", "closed_ask_drain_no_wake")
RESEARCH_RUN = "pipeline-research-20261213T010517-40c2b9"
CLOSED_RUN = "pipeline-research-20261212T231433-40c2b9"
SIZING = "state/sizings/2026-12/2026-12-12-ddct-shell-mmm-verification-1752c9.yaml"
PREDECESSOR = "ask-20261212T231154-1752c9"
FIRE_ID = "eb39f5ade3074c85ada89ce650b23f9e"
_SCRATCH = ("scratch", "warp")


def _repo(root: Path) -> Path:
    """A minimal engine-served repo root: a `.git/HEAD` stub, no process spawned."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return root.resolve()


def _research_run(root: Path, run_id: str, *, finished: bool, sizing: str = SIZING) -> Path:
    """The duplicate run's file set: script and receipt, synthesis, advisory, submission, recovery launch and, when finished, its markers."""
    scratch = root.joinpath(*_SCRATCH)
    run = scratch / run_id
    (run / "outputs").mkdir(parents=True, exist_ok=True)
    (scratch / f"{run_id}.workflow.mjs").write_text(f'research.close({{"sizing": {json.dumps(sizing)}}})', encoding="utf-8")
    (scratch / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (run / "submission.json").write_text(json.dumps({"run_id": run_id, "sizing_rel": sizing}), encoding="utf-8")
    (run / "synthesis.md").write_text("synthesis\n", encoding="utf-8")
    (run / "outputs" / "advisory.md").write_text("advisory\n", encoding="utf-8")
    (run / "recovery-launch.jsonl").write_text(
        json.dumps({"fire_id": FIRE_ID, "clearing_witness": {"kind": "run_ended", "ref": PREDECESSOR}}) + "\n", encoding="utf-8")
    if finished:
        (run / "finished.md").write_text("done\n", encoding="utf-8")
        (run / "ledger-gate.json").write_text('{"ok": true}', encoding="utf-8")
    return run


def _fire_record(root: Path) -> dict:
    return {
        "fire_id": FIRE_ID, "state": "exited", "outcome": "not_landed", "exit_code": 0, "run_id": RESEARCH_RUN,
        "repo_root": str(root), "driver_session_id": "drv-1", "caller_session_id": "sess-firer",
        "outcome_basis": f"the driver exited cleanly but run {RESEARCH_RUN} has no readable run-stage: it never staged",
    }


def _quiet_halt(mp: "pytest.MonkeyPatch", base: Path) -> None:
    """Keep the halt writer to its marker: no resume-build spawn, no split-tree scan, a fire registry under `base`."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.workflow_fire import fire

    mp.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    mp.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    mp.setattr(fire, "_registry_dir", lambda cwd=None: base / "fires")


def finished_research_not_halted(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.workflow_fire import fire

    root = _repo(base / "finished")
    _quiet_halt(mp, base)
    run = _research_run(root, RESEARCH_RUN, finished=True)
    record = _fire_record(root)
    basis = fire._not_landed_basis(record)
    stamp = failed_fire_halt.halt_unlanded_fire(record)
    halted = [p for p in (run / "halted.json", record_dir(root, RESEARCH_RUN) / "halted.json") if p.exists()]
    if basis is not None:
        return f"_not_landed_basis={basis!r}"
    if stamp.get("skipped") != "research finished" or stamp.get("runs"):
        return f"stamp={stamp!r}"
    return f"halted.json written: {halted}" if halted else None


def halted_research_sizing_from_submission(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = _repo(base / "unfinished")
    _quiet_halt(mp, base)
    _research_run(root, RESEARCH_RUN, finished=False)
    stamp = failed_fire_halt.halt_unlanded_fire(_fire_record(root))
    if stamp.get("runs") != [RESEARCH_RUN]:
        return f"stamp={stamp!r}"
    sizing = (halted_run.read_strict(record_dir(root, RESEARCH_RUN)) or {}).get("sizing_rel")
    return None if sizing == SIZING else f"sizing_rel={sizing!r}"


def _recovery_root(root: Path, mp: "pytest.MonkeyPatch") -> tuple:
    """A repo holding the sizing, its closed first research run, a halted `ask-` predecessor and a verifying recovery event."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = _repo(root)
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("deliverable_id: delivery\n", encoding="utf-8")
    _research_run(root, CLOSED_RUN, finished=True)
    halted_run.write_halt_marker(record_dir(root, PREDECESSOR), halted="run_failed", sizing_rel=SIZING, reason="halted")
    mp.setattr(drain, "_gem_session", lambda: None)
    event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": {"kind": "run_ended", "ref": PREDECESSOR}}
    return root, event


def closed_research_not_relaunched(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ask_spool import record
    from coordinator_core.ops.dispatch_emit import pending_oracle

    control, event = _recovery_root(base / "control", mp)
    if not pending_oracle.spool_refire(control, PREDECESSOR, SIZING, 5, prior=4, recovery_event=event):
        return "control: a recovery event with no trail record was not spooled"
    closed, event = _recovery_root(base / "closed", mp)
    trail = closed / "docs" / "research" / "ddct-shell-mmm-verification-1752c9" / CLOSED_RUN
    trail.mkdir(parents=True)
    (trail / "trail.yaml").write_text(f"run_id: {json.dumps(CLOSED_RUN)}\n", encoding="utf-8")
    if pending_oracle.spool_refire(closed, PREDECESSOR, SIZING, 5, prior=4, recovery_event=event):
        return "spool_refire spooled a sizing with a closed research record"
    pending = record.list_pending(str(closed))
    return f"spool entries={pending!r}" if pending else None


class _SweepRepo:
    """The slice of the unlanded-ask sweep's repo state `unlanded_ask._notify` touches."""

    def __init__(self, root: Path, notified: dict) -> None:
        self.root = root
        self.notified = notified

    def touch_state(self) -> None:
        """No state file to persist in the replay."""


def halt_notice_owner_routed(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ask_spool import notice
    from coordinator_core.ops.dispatch_emit import unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.workflow_fire import fire, notify

    root = _repo(base / "notice")
    owner, foreign = "S-owner", "S-foreign"
    run_id = RESEARCH_RUN
    _research_run(root, run_id, finished=False)
    state = record_dir(root, run_id)
    state.mkdir(parents=True, exist_ok=True)
    (state / "fire-intake.json").write_text(json.dumps({"caller_session_id": owner}), encoding="utf-8")
    (state / "run-stage.json").write_text(json.dumps({
        "stage": "halted", "submitter_session_id": foreign, "session_id": foreign, "staged_at": "2026-12-13T02:47:00Z",
        "started_at": "2026-12-13T03:41:00Z", "last_activity_at": "2026-12-13T03:42:00Z"}), encoding="utf-8")
    mp.setattr(fire, "_write_record", lambda _path, rec: rec)
    record = {"repo_root": str(root), "fire_id": FIRE_ID,
              "unlanded_halt": {"runs": [run_id], "halted": "run_failed", "reason": "never staged"}}
    if not notify._halt_notice(root / "fire.json", record).get("halt_notice_at"):
        return "_halt_notice appended no notice"
    summary = unlanded_ask._summarise(state, root.joinpath(*_SCRATCH) / run_id)
    entry = {"run": run_id, "halted": "run_failed", "line": "halted", "cause": "run_failed", "ses": summary["ses"],
             "hold": True, "em_at": -1.0, "sub": None}
    stub: Any = _SweepRepo(root, {run_id: entry})
    unlanded_ask._notify(stub, 1.0)
    notices = Path(notice.notices_dir(str(root)))
    found = {p.stem: [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] for p in notices.glob("*.jsonl")}
    if set(found) != {owner} or len(found[owner]) != 2:
        return f"notices by session={ {k: len(v) for k, v in found.items()} }"
    return None


PARENT_ASK = "ask-20261212T231154-1752c9"
PARENT_SESSION = "5e1f0000-0000-4000-8000-0000000000b2"


def _parent_root(base: Path, mp: "pytest.MonkeyPatch", *, age_seconds: float) -> Path:
    """A repo holding the clean research run and its sizing's live parent ask, started `age_seconds` ago, token held."""
    import time
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
    from coordinator_core.session import touch_record

    root = _repo(base)
    _quiet_halt(mp, base)
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("deliverable_id: delivery\n", encoding="utf-8")
    _research_run(root, RESEARCH_RUN, finished=True)
    mp.setattr(touch_record, "session_live", lambda *_a, **_k: True)
    rd = record_dir(root, PARENT_ASK)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    (rd / "manifest.json").write_text(json.dumps({"rows": [], "doc_writes": []}), encoding="utf-8")
    run_token.mint(root, PARENT_ASK, "parent.mjs", session_id=PARENT_SESSION)
    started = datetime.fromtimestamp(time.time() - age_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_run_stage_at(rd, "staged", now=started, session_id=PARENT_SESSION)
    return root


def _trail(root: Path) -> None:
    """The research run's trail record, which makes `closed_research_run` name it."""
    trail = root / "docs" / "research" / "ddct-shell-mmm-verification-1752c9" / RESEARCH_RUN
    trail.mkdir(parents=True, exist_ok=True)
    (trail / "trail.yaml").write_text(f"run_id: {json.dumps(RESEARCH_RUN)}\n", encoding="utf-8")


def parent_ask_closed_on_research(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

    root = _parent_root(base / "parent", mp, age_seconds=3600)
    stamp = failed_fire_halt.halt_unlanded_fire(_fire_record(root))
    marker = halted_run._read(record_dir(root, PARENT_ASK)) or {}
    stage = (read_run_stage(root, PARENT_ASK) or {}).get("stage")
    if stamp.get("skipped") != "research finished" or stamp.get("runs"):
        return f"stamp={stamp!r}"
    if marker.get("status") != "closed" or marker.get("closed", {}).get("reason") != f"research_completed: {RESEARCH_RUN}":
        return f"parent marker={marker!r} parents_closed={stamp.get('parents_closed')!r}"
    if stage != "halted":
        return f"parent run-stage={stage!r}"
    if (record_dir(root, RESEARCH_RUN) / "halted.json").exists():
        return "the clean research run itself was halted"
    return None


def closed_ask_no_wall_timeout(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = _parent_root(base / "wall", mp, age_seconds=wrd.RUN_WALL_TIMEOUT_SECONDS + 600)
    rd = record_dir(root, PARENT_ASK)
    control = _parent_root(base / "wall-control", mp, age_seconds=wrd.RUN_WALL_TIMEOUT_SECONDS + 600)
    wrd._live_peer_tail(control, PARENT_ASK, PARENT_SESSION, str(control))
    control_marker = halted_run._read(record_dir(control, PARENT_ASK)) or {}
    if control_marker.get("halted") != "wall_timeout":
        return f"control: an over-wall ask with no research trail was not wall-halted: {control_marker!r}"
    _trail(root)
    wrd._live_peer_tail(root, PARENT_ASK, PARENT_SESSION, str(root))
    marker = halted_run._read(rd)
    return f"wall marker written: {marker!r}" if marker else None


def closed_ask_drain_no_wake(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ask_spool import drain, notice, record

    root = _parent_root(base / "drain", mp, age_seconds=3600)
    _trail(root)
    mp.setattr(drain, "_gem_session", lambda: None)
    sid, _ = record.spool_ask(str(root), b'{"a":1}', session_id=PARENT_SESSION, tool_use_id="tu", reason="engine_unreachable")
    path = record.claim(str(root), sid)
    if path is None:
        return "the spooled entry could not be claimed"
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "run_id": PARENT_ASK, "minted_here": True}, payload)
    record.mark_minted(str(root), sid)
    fired: list = []

    def fire(_root: Path, run_id: str) -> dict:
        fired.append(run_id)
        return {"fire_id": "fire-1", "state": "running"}

    counts = drain.run(str(root), fire=fire)
    retired = record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))[0].get("recovery_retired")
    notices = list(Path(notice.notices_dir(str(root))).glob("*.jsonl")) if Path(notice.notices_dir(str(root))).is_dir() else []
    if fired or counts.get("minted") or counts.get("notified") or notices:
        return f"fired={fired!r} counts={counts!r} notices={[p.name for p in notices]!r}"
    if not retired:
        return f"the minted entry was not withdrawn (counts={counts!r})"
    return None


_RUNNERS: dict = {
    "finished_research_not_halted": finished_research_not_halted,
    "halted_research_sizing_from_submission": halted_research_sizing_from_submission,
    "closed_research_not_relaunched": closed_research_not_relaunched,
    "halt_notice_owner_routed": halt_notice_owner_routed,
    "parent_ask_closed_on_research": parent_ask_closed_on_research,
    "closed_ask_no_wall_timeout": closed_ask_no_wall_timeout,
    "closed_ask_drain_no_wake": closed_ask_drain_no_wake,
}


def replay(base: Path) -> list:
    """Run the cases under `base` and return their printed lines."""
    lines = []
    for name in CASES:
        runner: Callable = _RUNNERS[name]
        try:
            with pytest.MonkeyPatch.context() as mp:
                why = runner(base / name, mp)
        except Exception as exc:  # noqa: BLE001 -- a crashed case prints FAIL, the others still run
            why = f"{type(exc).__name__}: {exc}"
        lines.append(f"{name} ok" if why is None else f"{name} FAIL: {why}")
    return lines


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

    declare_benchmark_origin()
    base = Path(tempfile.mkdtemp(prefix="research-closed-"))
    try:
        with fixture_settings_home(base):
            lines = replay(base)
    finally:
        rmtree_or_raise(base, label="research-closed replay scratch")
    for line in lines:
        print(line)
    return 0 if lines == [f"{name} ok" for name in CASES] else 1


if __name__ == "__main__":
    sys.exit(main())
