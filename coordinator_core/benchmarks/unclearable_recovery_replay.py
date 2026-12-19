"""Replay of the ask-spool minted recovery entries whose obstruction can never clear, driven through `drain.run`.

One printed line per case. `halted_yet_staged` (the run is halted yet staged, waiting on itself), `witness_void` (the
witness no longer verifies) and `bounded_other` (a live sizing owner, attempts seeded at the cap) each print
`<case>: retired=<status> notices=1 later_fires=0`. `live_own_run`, `fire_indeterminate` and `launch_receipt`, each seeded
at 1398 attempts, print `<case>: retired=None later_fires=0`. Exit 0 only when every line matches its expectation.

Run: `python -m coordinator_core.benchmarks.unclearable_recovery_replay`. Scratch lives in a temp dir this script removes.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.ask_spool import drain, record

OWN_RUN_ENDED = "own_run_ended_before_launch"
WITNESS_VOID = "recovery_witness_void"
NEVER_CLEARED = "obstruction_never_cleared"
STATUSES = (OWN_RUN_ENDED, WITNESS_VOID, NEVER_CLEARED)
FALLBACK_UNREADABLE_CAP = 288
SEEDED_ATTEMPTS = 1398
RUN = "ask-20261129T211524-d9664c"
PREDECESSOR = "ask-20261104T090000-aaaaaa"
OTHER_RUN = "ask-20261104T150000-eeeeee"
SIZING = "state/sizings/2026-12/unclearable-fixture.yaml"
SID = "a1b2c3d4e5f60718"
OWNER_SESSION = "sess-owner"
LAUNCHER_SUFFIX = "ba9a95"
_LATER_DRAINS = 3
_FAR_S = 7200.0


def hold_cap() -> int:
    """`drain.PREDECESSOR_HOLD_CAP`."""
    return int(drain.PREDECESSOR_HOLD_CAP)


def unreadable_cap() -> int:
    """`drain.HOLD_UNREADABLE_ATTEMPT_CAP` once the bound exists; the planned value before, so the replay still runs red."""
    return int(getattr(drain, "HOLD_UNREADABLE_ATTEMPT_CAP", FALLBACK_UNREADABLE_CAP))


class Fire:
    """Stands in for the fire callable: counts calls and answers a running fire."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, repo: Path, run_id: str) -> dict:
        self.calls += 1
        return {"fire_id": f"fire-{self.calls}", "state": "running", "execution_started": True}


@dataclass
class Fixture:
    root: Path
    sid: str
    fire: Fire
    mp: "pytest.MonkeyPatch"
    run_id: str = RUN
    clock: float = field(default_factory=time.time)


def make_root(root: Path, mp: "pytest.MonkeyPatch") -> Path:
    """A tmp checkout holding the sizing, with the drain's outside reach stubbed and the run_landed witness verifying."""
    from coordinator_core.ops.dispatch_emit import blocker_check

    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    (root / ".git").mkdir(exist_ok=True)
    if not (root / ".git" / "HEAD").exists():
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("deliverable_id: delivery\n", encoding="utf-8")
    mp.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(blocker_check.CLEARED, {"sha": "a" * 40}))
    mp.setattr(drain, "_gem_session", lambda: None)
    mp.setattr(drain, "_resume_owner_session", lambda r, p: OWNER_SESSION)
    mp.setattr(drain, "_drain_remote_failover", lambda *args: None)
    return root


def _record_dir(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(root, run_id)


def write_marker(root: Path, run_id: str, status: str) -> Path:
    """The run's `halted.json` at `status` (`halted` carries a plain halt kind a `run_ended` witness verifies against)."""
    marker = _record_dir(root, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    body = {"status": status, "sizing_rel": SIZING}
    if status == "halted":
        body["halted"] = "ledger-check"
    marker.write_text(json.dumps(body), encoding="utf-8")
    os.utime(marker, (5.0, 5.0))
    return marker


def write_stage(root: Path, run_id: str, stage: str) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage_at

    rdir = _record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rdir, stage)


def mint_entry(
    root: Path, mp: "pytest.MonkeyPatch", *, witness_kind: str = "run_ended", attempts: int = 0,
    predecessor: Optional[str] = None, run_id: str = RUN, held_count: int = 0,
) -> Fixture:
    """A minted recovery entry owing a fire, its witness verifying now.

    Without `predecessor` the entry is a same-handle recovery (its predecessor is its own run, launched by
    `resume-<run>-<hex>.launcher.workflow.mjs`); with one it is a child run of that predecessor. `run_ended` needs the run's
    `halted` marker at mint time, so the caller flips the marker afterwards."""
    from coordinator_core.ops.dispatch_emit import pending_oracle
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, RUN_DIR_ROOT

    same_handle = predecessor is None
    resumed_run = run_id if same_handle else predecessor
    if witness_kind == "run_ended":
        write_marker(root, resumed_run, "halted")
        witness = {"kind": "run_ended", "ref": resumed_run}
    else:
        witness = {"kind": "run_landed", "ref": PREDECESSOR, "sha": "a" * 40}
    event = {"repo": str(root), "delivery_id": "delivery", "clearing_witness": witness}
    key = pending_oracle.recovery_identity(root, resumed_run, SIZING, event)
    if key is None:
        raise RuntimeError("the fixture's recovery witness does not verify")
    name = f"resume-{run_id}-{LAUNCHER_SUFFIX}.launcher.workflow.mjs" if same_handle else f"{run_id}.workflow.mjs"
    script = root / RUN_DIR_ROOT / name
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b"// recovery launcher")
    payload = json.dumps({
        "tool_name": "Workflow", "session_id": "pending-oracle", "tool_use_id": key,
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": SIZING, RESUME_RUN_ID_ARG: resumed_run, "repo": str(root)}},
    }, sort_keys=True).encode()
    header = {
        "spool_id": SID, "session_id": "pending-oracle", "spooled_at": 1.0, "minted_at": 10.0, "minted_here": True,
        "run_id": run_id, "recovery_event": event, "script_path": str(script), "queued": True,
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "fire_attempts": attempts,
    }
    if held_count:
        header["held_count"] = held_count
    path = record.entry_path(str(root), SID, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, payload)
    fx = Fixture(root, SID, Fire(), mp, run_id=run_id)
    drain._owe_fire(str(root), SID, fx.clock)
    return fx


def seed_attempts(fx: Fixture, attempts: int) -> None:
    path = record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fire_attempts": attempts}, payload)


def add_receipt(fx: Fixture) -> None:
    """A launch receipt naming another recovery event, as a live entry's run carries; a matching one would settle the entry as fired."""
    receipt = _record_dir(fx.root, fx.run_id) / "recovery-launch.jsonl"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({"fire_id": "fire-earlier", "recovery_event": {"delivery_id": "another"}}), encoding="utf-8")


def mark_fire_indeterminate(fx: Fixture) -> None:
    path = record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fire_indeterminate": True}, payload)


def own_run_live(fx: Fixture) -> None:
    """Every run reads as having a live headless fire."""
    from coordinator_core.ops.dispatch_emit import halted_run

    fx.mp.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)


def live_sizing_owner(root: Path) -> None:
    """Another run holds a live token for the sizing, so the recovery waits behind it."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    run_dir = root / RUN_DIR_ROOT / OTHER_RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "submission.json").write_text(
        json.dumps({"run_id": OTHER_RUN, "session_id": "other", "tool_use_id": "zz", "sizing_rel": SIZING}), encoding="utf-8",
    )
    (run_dir / "x.workflow.mjs").write_bytes(b"// launcher")
    run_token.mint(root, OTHER_RUN, "scratch/warp/x.js", session_id="other", sizing_rel=SIZING)
    write_stage(root, OTHER_RUN, "staged")


def entry(fx: Fixture) -> dict:
    """Header of the `.minted` entry as it is now."""
    return record.read_entry(record.entry_path(str(fx.root), fx.sid, record.MINTED_SUFFIX))[0]


def owed(fx: Fixture) -> bool:
    return os.path.exists(drain._retry_path(str(fx.root), fx.sid))


def notices(fx: Fixture) -> list:
    path = Path(record.spool_dir(str(fx.root))) / drain.NOTICES_DIR / f"{OWNER_SESSION}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []


def retirement_notices(fx: Fixture) -> list:
    return [n for n in notices(fx) if n.get("status") in STATUSES]


def drain_once(fx: Fixture, *, jump: bool = False) -> dict:
    """One `drain.run` at the entry's next due time (far past it with `jump`), the clock then moving past it."""
    due = max(fx.clock, float(entry(fx).get("next_attempt_at") or 0.0))
    fx.clock = due + (_FAR_S if jump else 1.0)
    return drain.run(str(fx.root), fire=fx.fire, now=fx.clock)


def run_case(fx: Fixture) -> dict:
    """One drain, then `_LATER_DRAINS` further ones each far past the last due time."""
    drain_once(fx)
    after_first = fx.fire.calls
    first_notices = len(retirement_notices(fx))
    for _ in range(_LATER_DRAINS):
        drain_once(fx, jump=True)
    header = entry(fx)
    return {
        "fx": fx, "header": header, "retired": header.get("recovery_retired"), "owed": owed(fx),
        "notices": len(retirement_notices(fx)), "first_notices": first_notices,
        "first_fires": after_first, "later_fires": fx.fire.calls - after_first, "notice": (retirement_notices(fx) or [None])[0],
    }


def halted_yet_staged(root: Path, mp: "pytest.MonkeyPatch", attempts: int = 0) -> Fixture:
    """The run is halted yet staged: its launch state names itself as the obstruction."""
    root = make_root(root, mp)
    fx = mint_entry(root, mp, attempts=attempts)
    write_stage(root, RUN, "staged")
    return fx


def witness_void(root: Path, mp: "pytest.MonkeyPatch", attempts: int = 0) -> Fixture:
    """The `run_ended` witness verified at mint; the halt was resumed since, and the run sits at its staged stage."""
    root = make_root(root, mp)
    fx = mint_entry(root, mp, attempts=attempts)
    write_stage(root, RUN, "staged")
    write_marker(root, RUN, "resumed")
    return fx


def bounded_other(root: Path, mp: "pytest.MonkeyPatch", attempts: Optional[int] = None) -> Fixture:
    """An obstruction no proof covers (another run holds the sizing), with attempts at the cap."""
    root = make_root(root, mp)
    fx = mint_entry(root, mp, witness_kind="run_landed", attempts=hold_cap() if attempts is None else attempts)
    live_sizing_owner(root)
    return fx


def _retired_line(name: str, result: dict) -> str:
    return f"{name}: retired={result['retired']} notices={result['notices']} later_fires={result['later_fires']}"


def _kept_line(name: str, result: dict) -> str:
    return f"{name}: retired={result['retired']} later_fires={result['later_fires']}"


def expected_lines() -> list:
    return [
        f"halted_yet_staged: retired={OWN_RUN_ENDED} notices=1 later_fires=0",
        f"witness_void: retired={WITNESS_VOID} notices=1 later_fires=0",
        f"bounded_other: retired={NEVER_CLEARED} notices=1 later_fires=0",
        "live_own_run: retired=None later_fires=0",
        "fire_indeterminate: retired=None later_fires=0",
        "launch_receipt: retired=None later_fires=0",
    ]


def replay(base: Path) -> list:
    """Run the cases under `base` and return their printed lines."""
    lines = []
    for name, build in (("halted_yet_staged", halted_yet_staged), ("witness_void", witness_void), ("bounded_other", bounded_other)):
        with pytest.MonkeyPatch.context() as mp:
            lines.append(_retired_line(name, run_case(build(base / name, mp))))
    for name in ("live_own_run", "fire_indeterminate", "launch_receipt"):
        with pytest.MonkeyPatch.context() as mp:
            fx = halted_yet_staged(base / name, mp, attempts=SEEDED_ATTEMPTS)
            if name == "live_own_run":
                own_run_live(fx)
            elif name == "fire_indeterminate":
                mark_fire_indeterminate(fx)
            else:
                add_receipt(fx)
            lines.append(_kept_line(name, run_case(fx)))
    return lines


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

    declare_benchmark_origin()
    base = Path(tempfile.mkdtemp(prefix="unclearable-recovery-"))
    try:
        with fixture_settings_home(base):
            lines = replay(base)
    finally:
        rmtree_or_raise(base, label="unclearable-recovery replay scratch")
    for line in lines:
        print(line)
    return 0 if lines == expected_lines() else 1


if __name__ == "__main__":
    sys.exit(main())
