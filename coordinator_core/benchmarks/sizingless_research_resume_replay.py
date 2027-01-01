"""Replay of the automatic resume of a halted research run with no sizing, through `unlanded_ask.tick` and `drain.run`.

Run: `python -m coordinator_core.benchmarks.sizingless_research_resume_replay`. The last stdout line is one JSON object;
exit 0 only when every case holds. All state lives in a temp dir this script removes; the worker spawn is replaced.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit import auto_resume_gate, pipeline_run, returned_halt, stranded_wait, unlanded_ask

SESSION = "replay-owner-session"
QUESTION = "What is X?"
REVISION = "narrow to cell A"
PLENTY_MB = 1_000_000.0
SHORT_MB = 10.0
STAGE = "scouts.tool-gate"
_ROUNDS = 5
_OLD_NOTICE = "names no readable sizing"


class ForbiddenStart(BaseException):
    """A start other than the replaced worker spawn; a BaseException so the sweep's catch-alls do not eat it."""


class Spawns:
    """Stands in for `workflow_fire.op._fire_authorized` and records every start it is asked for."""

    def __init__(self) -> None:
        self.started: list = []
        self.forbidden: list = []

    def __call__(self, params: dict, repo_root: Optional[Path], principal: object, *, _plan: Optional[dict] = None) -> dict:
        run_id = params.get("run_id")
        self.started.append(
            {"run_id": run_id, "script_path": params.get("script_path"), "backend": params.get("backend")}
        )
        fire_id = f"fire-{len(self.started)}-{run_id}"
        write_fire(Path(repo_root), fire_id, run_id, str(params.get("script_path")), "running")
        return {"fire_id": fire_id, "run_id": run_id, "state": "running", "execution_started": True}

    def refuse(self, what: str) -> None:
        self.forbidden.append(what)
        raise ForbiddenStart(what)


def _fire_dir(root: Path) -> Path:
    from coordinator_core.session_hub_path import hub_for_common

    return hub_for_common(root / ".git") / "workflow-fires"


def write_fire(root: Path, fire_id: str, run_id: str, script: str, state: str) -> None:
    """A fire record of `run_id`; a `running` one names this process as its driver."""
    path = _fire_dir(root) / f"{fire_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "fire_id": fire_id, "run_id": run_id, "repo_root": str(root), "script_path": script, "state": state,
        "executor": "headless", "backend": "claude", "pid": os.getpid(), "driver_pid": os.getpid(),
        "reserved_at": time.time(),
    }), encoding="utf-8")


def end_fires(root: Path, run_id: str) -> None:
    for path in _fire_dir(root).glob("*.json"):
        body = json.loads(path.read_text(encoding="utf-8"))
        if body.get("run_id") == run_id:
            body.update(state="exited", exit_code=1, outcome="halted", pid=None, driver_pid=None)
            path.write_text(json.dumps(body), encoding="utf-8")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class World:
    """One case's temp repo and settings home, its clock, and what the sweep and drain did in it."""

    def __init__(self, base: Path, spawns: Spawns, mp: "pytest.MonkeyPatch") -> None:
        self.root = (base / "repo").resolve()
        for part in ("objects", "refs/heads"):
            (self.root / ".git" / part).mkdir(parents=True, exist_ok=True)
        (self.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
        self.spawns = spawns
        self.free_mb = PLENTY_MB
        self.spooled: set = set()
        self.notices: set = set()
        self.clock = time.time() + 120.0
        self.first_spawn = len(spawns.started)
        self.switch_on(time.time() - 3600.0)

        from coordinator_core.testing import suite_admission

        # The box's real free memory would make every case depend on the machine it runs on.
        mp.setattr(suite_admission, "_live_free_ram_mb", lambda: self.free_mb)
        unlanded_ask.reset()

    def switch_on(self, moment: float) -> None:
        path = Path(os.environ["COORDINATOR_SETTINGS_HOME"]).joinpath(*auto_resume_gate.SINCE_PARTS)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"since": _iso(moment)}), encoding="utf-8")

    def record_dir(self, run_id: str) -> Path:
        return pipeline_run.state_run_dir(self.root, run_id)

    def emit(self, params: dict) -> dict:
        from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

        reply = _dispatch_emit({**params, "session_id": SESSION})
        if "run_id" not in reply:
            raise RuntimeError(f"dispatch.emit refused: {reply.get('error') or reply}")
        return reply

    def first_run(self) -> str:
        """Emit a research run from a brief with no sizing, authenticate its route and record its ended fire."""
        from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

        reply = self.emit({"research": True, "ask": QUESTION, "target_root": str(self.root)})
        run_id = reply["run_id"]
        self.record_dir(run_id).mkdir(parents=True, exist_ok=True)
        ledger.bind_verified_route(self.root, run_id, {"version": 1, "session_id": SESSION, "provider": "claude"})
        write_fire(self.root, f"first-{run_id}", run_id, str(reply["path"]), "exited")
        return run_id

    def halt(self, run_id: str, result: Optional[dict] = None) -> None:
        end_fires(self.root, run_id)
        auto_resume_gate.release(run_id)
        result = result or {"halted": STAGE, "decision_required": ["tool gate refused"], "results": []}
        if returned_halt.write_research_stage_halt(self.root, run_id, result) is None:
            raise RuntimeError(f"no halt marker was written for {run_id}")

    def halted_run(self, result: Optional[dict] = None) -> str:
        run_id = self.first_run()
        self.halt(run_id, result)
        return run_id

    def launched(self) -> list:
        return self.spawns.started[self.first_spawn:]

    def _collect(self) -> None:
        spool = Path(record.spool_dir(str(self.root)))
        for path in spool.iterdir() if spool.is_dir() else ():
            if not path.is_file():
                continue
            try:
                _, payload = record.read_entry(str(path))
                if json.loads(payload)["tool_input"]["args"].get("research_rerun"):
                    self.spooled.add(path.name.split(".")[0])
            except Exception:  # noqa: BLE001 - other spool files are not entries
                continue
        for repo in unlanded_ask._repos.values():
            self.notices.update(e["line"] for e in repo.notified.values() if e.get("cause") != "refired")
        for path in (spool / drain.NOTICES_DIR).glob("*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line) if line else {}
                if row.get("error"):
                    self.notices.add(f"{row.get('run_id')}: {row['error']}")

    def turn(self) -> None:
        unlanded_ask.tick(self.root, self.clock)
        self._collect()
        drain.run(str(self.root), now=self.clock + 1.0)
        self._collect()
        self.clock += max(unlanded_ask.TICK_INTERVAL_S, drain.FIRE_RETRY_MAX_S) + 30.0

    def turns(self, count: int = _ROUNDS) -> None:
        for _ in range(count):
            self.turn()

    def launch_once(self) -> Optional[str]:
        """Turn until a re-run starts; its run id, else None. The clock stops one turn after that start."""
        before = len(self.launched())
        for _ in range(_ROUNDS):
            self.turn()
            if len(self.launched()) > before:
                return self.launched()[-1]["run_id"]
        return None

    def answer(self, since_launches: int = 0, run_id: str = "") -> dict:
        text = " | ".join(sorted(n for n in self.notices if _OLD_NOTICE not in n and run_id in n))
        return {"launches": len(self.launched()) - since_launches, "owner_notice": text}


def _hold(world: World, run_id: str) -> None:
    directory = world.record_dir(run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "held.json").write_text(json.dumps({"holder_session": SESSION}), encoding="utf-8")


def passing(world: World) -> tuple:
    run_id = world.first_run()
    pipeline_run.append_revision(world.root, run_id, REVISION, "pm", "note")
    world.halt(run_id)
    world.turns(_ROUNDS * 2)
    launched = world.launched()
    carried = bool(launched) and REVISION in json.dumps(
        pipeline_run.revision_entries(world.root, launched[0]["run_id"]), default=str
    )
    kept = any((world.root / "scratch" / "warp").glob(f"*.kept-{run_id}"))
    out = {"spooled": len(world.spooled), "launches": len(launched), "revision_carried": carried,
           "scratch_kept": kept, "starts": launched}
    ok = out["spooled"] == 1 and out["launches"] == 1 and carried and kept and launched[0]["run_id"] != run_id
    return out, bool(ok)


def _none_started(world: World) -> tuple:
    world.turns()
    out = world.answer()
    return out, out["launches"] == 0


def checkout_hold(world: World) -> tuple:
    world.halted_run()
    marker = world.root.joinpath(*auto_resume_gate.HOLD_MARKER_PARTS)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    return _none_started(world)


def held_run(world: World) -> tuple:
    _hold(world, world.halted_run())
    return _none_started(world)


def held_origin(world: World) -> tuple:
    origin = world.halted_run()
    rerun = world.launch_once()
    if rerun is None:
        return {**world.answer(), "precondition": "no first re-run"}, False
    _hold(world, origin)
    world.halt(rerun)
    before = len(world.launched())
    world.clock += stranded_wait.REFIRE_COOLDOWN_S
    world.turns()
    out = world.answer(before)
    return out, out["launches"] == 0


def before_switch_on(world: World) -> tuple:
    world.halted_run()
    world.switch_on(time.time() + 3600.0)
    out, ok = _none_started(world)
    return out, ok and bool(out["owner_notice"])


def third_same_halt(world: World) -> tuple:
    run_id = world.halted_run()
    for number in (1, 2):
        run_id = world.launch_once()
        if run_id is None:
            return {**world.answer(), "precondition": f"no re-run number {number}"}, False
        world.halt(run_id)
        world.clock += stranded_wait.REFIRE_COOLDOWN_S
    before = len(world.launched())
    world.turns()
    out = world.answer(before, run_id)
    return out, out["launches"] == 0 and "for this same reason" in out["owner_notice"]


def inside_cooldown(world: World) -> tuple:
    world.halted_run()
    started_at = world.clock
    rerun = world.launch_once()
    if rerun is None:
        return {**world.answer(), "precondition": "no first re-run"}, False
    world.halt(rerun, {"halted": "scouts.other-gate", "decision_required": ["another cause"], "results": []})
    before = len(world.launched())
    # The first re-run was queued no earlier than `started_at`, so every time below is inside its cooldown.
    world.clock = started_at + unlanded_ask.TICK_INTERVAL_S + 2.0
    moment = world.clock
    if moment >= started_at + stranded_wait.REFIRE_COOLDOWN_S:
        return {**world.answer(before), "precondition": "cooldown shorter than the tick interval"}, False
    unlanded_ask.tick(world.root, moment)
    drain.run(str(world.root), now=moment + 1.0)
    out = world.answer(before)
    return out, out["launches"] == 0


def memory_short_then_free(world: World) -> tuple:
    world.halted_run()
    world.free_mb = SHORT_MB
    world.turns()
    short = len(world.launched())
    world.free_mb = PLENTY_MB
    world.turns()
    out = {**world.answer(), "launches": short, "after_free": len(world.launched()) - short}
    return out, short == 0 and out["after_free"] == 1


def rerun_refused(world: World) -> tuple:
    run_id = world.halted_run()
    receipt = world.root / "scratch" / "warp" / f"{run_id}.workflow.mjs.emitted.json"
    body = json.loads(receipt.read_text(encoding="utf-8"))
    body["segments"] = []
    receipt.write_text(json.dumps(body), encoding="utf-8")
    world.turns()
    out = world.answer(run_id=run_id)
    ok = out["launches"] == 0 and not world.spooled and "research.rerun_emit:" in out["owner_notice"]
    return out, ok


def needs_em(world: World) -> tuple:
    run_id = world.halted_run({"halted": "research_belt_failed", "research_belt": {}, "results": []})
    world.turns()
    out = world.answer(run_id=run_id)
    return out, out["launches"] == 0 and not world.spooled and bool(out["owner_notice"])


def usage_limit(world: World) -> tuple:
    reset = time.time() + 6 * 3600.0
    world.halted_run({"halted": "usage_limit", "decision_required": [f"resets at {_iso(reset)}"], "results": []})
    world.turns(3)
    early = len(world.launched())
    if world.clock >= reset:
        return {**world.answer(), "precondition": "the early turns passed the reset"}, False
    world.clock = reset + 60.0
    world.turns()
    out = {**world.answer(), "launches": early, "after_reset": len(world.launched()) - early}
    return out, early == 0 and out["after_reset"] == 1


def later_live_rerun(world: World) -> tuple:
    from coordinator_core.ops import research_rerun_emit_op
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    origin = world.halted_run()
    # Run ids carry a one-second stamp; the later run must sort after the origin.
    time.sleep(1.1)
    reply = world.emit(research_rerun_emit_op._handler({"run_id": origin}, world.root)["params"])
    later = reply["run_id"]
    world.record_dir(later).mkdir(parents=True, exist_ok=True)
    write_run_stage_at(world.record_dir(later), "staged")
    write_fire(world.root, f"later-{later}", later, str(reply["path"]), "running")
    return _none_started(world)


def _as_multi(world: World, run_id: str) -> None:
    """Make `research.rerun_emit` take the research route for `run_id`, as for a multi-segment run: a second receipt
    segment, and a fire journal holding the emit input."""
    from coordinator_core.ops import research_rerun_emit_op as rerun_op

    receipt = world.root / "scratch" / "warp" / f"{run_id}.workflow.mjs.emitted.json"
    stamp = receipt.stat()
    body = json.loads(receipt.read_text(encoding="utf-8"))
    body["segments"] = [{**body["segments"][0], "segment": name} for name in ("a", "b")]
    receipt.write_text(json.dumps(body), encoding="utf-8")
    # The receipt's mtime orders the runs.
    os.utime(receipt, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    journal = rerun_op._fire_registry(world.root) / "headless" / f"emit-{run_id}" / "journal.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    prompt = rerun_op._EMIT_CALL + json.dumps({"research": True, "ask": QUESTION}) + "'"
    journal.write_text(
        json.dumps({"type": "agent", "id": 1, "prompt": prompt}) + "\n"
        + json.dumps({"type": "agent-response", "id": 1, "result": {"run_id": run_id}}) + "\n",
        encoding="utf-8",
    )


def _emitted_runs(world: World) -> set:
    suffix = ".workflow.mjs.emitted.json"
    return {p.name[: -len(suffix)] for p in (world.root / "scratch" / "warp").glob(f"*{suffix}")}


def _worded(number: int) -> dict:
    return {"halted": STAGE, "decision_required": [f"wording {'x' * number}"], "results": []}


def _multi_two_halts(world: World, mp: "pytest.MonkeyPatch") -> tuple:
    """A multi-segment first run, halted, re-run once with a stop right after the emit, and halted again."""
    origin = world.first_run()
    _as_multi(world, origin)
    world.halt(origin, _worded(1))
    real = drain._stamp_recovery_mint
    stopped: list = []

    def stop_once(*args: object, **kwargs: object) -> object:
        if not stopped:
            stopped.append(True)
            raise RuntimeError("stopped after the emit")
        return real(*args, **kwargs)

    mp.setattr(drain, "_stamp_recovery_mint", stop_once)
    rerun = world.launch_once()
    mp.setattr(drain, "_stamp_recovery_mint", real)
    return origin, rerun, bool(stopped)


def multi_segment_third_halt(world: World) -> tuple:
    with pytest.MonkeyPatch.context() as mp:
        origin, rerun, stopped = _multi_two_halts(world, mp)
    emitted = len(_emitted_runs(world) - {origin})
    if rerun is None or not stopped or not rerun.startswith("pipeline-research-"):
        return {**world.answer(), "precondition": f"no re-run under a research id: {rerun}"}, False
    _as_multi(world, rerun)
    world.halt(rerun, _worded(2))
    world.clock += stranded_wait.REFIRE_COOLDOWN_S
    second = world.launch_once()
    if second is None:
        return {**world.answer(), "precondition": "no second re-run"}, False
    _as_multi(world, second)
    world.halt(second, _worded(3))
    world.clock += stranded_wait.REFIRE_COOLDOWN_S
    before = len(world.launched())
    world.turns()
    out = {**world.answer(before, second), "emitted_across_stop": emitted}
    capped = [n for n in world.notices if "for this same reason" in n]
    return out, out["launches"] == 0 and emitted == 1 and len(capped) == 1 and bool(out["owner_notice"])


def multi_segment_held_origin(world: World) -> tuple:
    with pytest.MonkeyPatch.context() as mp:
        origin, rerun, _ = _multi_two_halts(world, mp)
    if rerun is None:
        return {**world.answer(), "precondition": "no first re-run"}, False
    _hold(world, origin)
    _as_multi(world, rerun)
    world.halt(rerun, _worded(2))
    before = len(world.launched())
    world.clock += stranded_wait.REFIRE_COOLDOWN_S
    world.turns()
    out = world.answer(before)
    return out, out["launches"] == 0


CASES: tuple = (
    passing, checkout_hold, held_run, held_origin, before_switch_on, third_same_halt, inside_cooldown,
    memory_short_then_free, rerun_refused, needs_em, usage_limit, later_live_rerun, multi_segment_third_halt,
    multi_segment_held_origin,
)


def _guard_starts(mp: "pytest.MonkeyPatch", spawns: Spawns) -> None:
    from coordinator_core.ops.dispatch_emit import op as emit_op
    from coordinator_core.ops.workflow_fire import fire, headless, op

    content = Path(emit_op.__file__).parent / "tests" / "fixtures" / "pipeline_research"
    mp.setattr(emit_op, "_pipeline_content_root", lambda: content)
    mp.setattr(op, "_fire_authorized", spawns)
    mp.setattr(headless, "start", lambda *a, **k: spawns.refuse("headless.start"))
    mp.setattr(fire, "fire_workflow", lambda *a, **k: spawns.refuse("fire.fire_workflow"))
    mp.setattr(drain, "_native_handoff", lambda *a, **k: spawns.refuse("drain._native_handoff"))
    mp.setattr(os, "system", lambda command: spawns.refuse(f"os.system {command}"))
    real_init = subprocess.Popen.__init__

    def init(self: subprocess.Popen, args: object, *rest: object, **kwargs: object) -> None:
        first = args[0] if isinstance(args, (list, tuple)) and args else args
        if Path(str(first)).stem.lower() != "git":
            spawns.refuse(f"subprocess {args}")
        real_init(self, args, *rest, **kwargs)

    mp.setattr(subprocess.Popen, "__init__", init)


@contextlib.contextmanager
def _isolated(base: Path) -> Iterator[None]:
    """Homes under `base` and no inherited session identity; the environment is restored on exit."""
    from coordinator_core.benchmarks import fixture_settings_home

    with pytest.MonkeyPatch.context() as mp, fixture_settings_home(base):
        for name in list(os.environ):
            if "SESSION" in name or name.startswith("CLAUDE"):
                mp.delenv(name, raising=False)
        for name in ("HOME", "USERPROFILE", "CLAUDE_HOME", "CODEX_HOME", "MACHINE_LOCAL_REGISTRY_DIR"):
            home = base / name.lower()
            home.mkdir(parents=True, exist_ok=True)
            mp.setenv(name, str(home))
        mp.setenv("COORDINATOR_SESSION_ID", SESSION)
        # The made-up host ships no agent definitions; this is the seam the test suite's conftest uses.
        mp.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
        yield


def _raised_in(exc: BaseException) -> str:
    """`<file>:<function>:<line>` of the frame that raised `exc`, the file as its last three path parts."""
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{'/'.join(Path(frame.filename).parts[-3:])}:{frame.name}:{frame.lineno}"


def _run_case(case: Callable[[World], tuple], base: Path, spawns: Spawns) -> tuple:
    base.mkdir(parents=True, exist_ok=True)
    forbidden_before = len(spawns.forbidden)
    with _isolated(base), pytest.MonkeyPatch.context() as mp:
        _guard_starts(mp, spawns)
        mp.chdir(base)
        world = None
        try:
            world = World(base, spawns, mp)
            out, ok = case(world)
        except (Exception, ForbiddenStart) as exc:  # noqa: BLE001 - one broken case must not hide the others
            traceback.print_exc(file=sys.stderr)
            out = world.answer() if world else {"launches": 0, "owner_notice": ""}
            out, ok = {**out, "error": f"{type(exc).__name__}: {exc}"[:600],
                       "raised_in": _raised_in(exc)}, False
            if case is passing:
                out["spooled"] = len(world.spooled) if world else 0
    refused = spawns.forbidden[forbidden_before:]
    if refused:
        out, ok = {**out, "forbidden_starts": refused}, False
    return out, ok


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

    declare_benchmark_origin()
    base = Path(tempfile.mkdtemp(prefix="srr-"))
    result: dict = {"ok": False}
    failed: list = []
    try:
        with contextlib.redirect_stdout(sys.stderr):
            spawns = Spawns()
            for number, case in enumerate(CASES):
                result[case.__name__], ok = _run_case(case, base / f"c{number}", spawns)
                if not ok:
                    failed.append(case.__name__)
        result.update(ok=not failed, failed=failed)
        print(json.dumps(result, default=str), flush=True)
    finally:
        rmtree_or_raise(base, label="sizingless-research-resume replay scratch")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
