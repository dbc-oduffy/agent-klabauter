"""Replay of the ask-spool recovery entry behind a predecessor that never clears, driven through `drain.run`.

One printed line per case: `never_clearing` (a live owner holds the predecessor forever), `terminal_abandoned`
(the predecessor's stop is `abandoned`), `minted_debt` (a minted recovery debt whose predecessor turns terminal) and
`cleared_after_cap_minus_one` (the predecessor clears one hold short of the cap), and a legacy row with 137 holds. The fixture builders here are the
ones `ask_spool/tests/test_predecessor_never_cleared.py` drives. Exit 0 only when every line matches its expectation.

Run: `python -m coordinator_core.benchmarks.predecessor_never_cleared_replay`. Scratch lives in a temp dir this script removes.
"""

from __future__ import annotations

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

DISPOSITION = "predecessor_never_cleared"
FALLBACK_CAP = 15
NOTICE_SESSION = "sess-owner"
PREDECESSOR = "ask-20261104T090000-bbbbbb"
SIZING = "sizing.yaml"
_LATER_DRAINS = 3
_FAR_S = 1_000_000.0


def hold_cap() -> int:
    """`drain.PREDECESSOR_HOLD_CAP` once the bound exists; the planned value before, so the replay still runs red."""
    return int(getattr(drain, "PREDECESSOR_HOLD_CAP", FALLBACK_CAP))


class Engine:
    """Stands in for the submit hook: mints a run directory and a script for it."""

    def __init__(self, root: Path) -> None:
        self.root, self.calls = root, 0

    def __call__(self, payload: dict) -> dict:
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

        self.calls += 1
        run_id = f"ask-20261104T14{self.calls:04d}-{self.calls:06x}"
        sub = self.root / RUN_DIR_ROOT / run_id
        sub.mkdir(parents=True, exist_ok=True)
        (sub / "submission.json").write_text(
            json.dumps({"run_id": run_id, "session_id": payload["session_id"], "tool_use_id": payload.get("tool_use_id")}),
            encoding="utf-8",
        )
        script = self.root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
        script.write_text("// script " + run_id, encoding="utf-8")
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": str(script), "args": {"runToken": "t"}},
                "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
                "additionalContext": f"Submitted to the engine as run {run_id}.",
            }
        }


class Fire:
    """Stands in for the fire callable; `fail` makes it raise, else it answers a running fire."""

    def __init__(self, fail: bool = False) -> None:
        self.calls, self.fail = 0, fail

    def __call__(self, repo: Path, run_id: str) -> dict:
        self.calls += 1
        if self.fail:
            from coordinator_core.ops.workflow_fire.fire import ChildSpawnFailedError

            raise ChildSpawnFailedError("fixture did not spawn a child")
        return {
            "fire_id": f"fire-{self.calls}", "state": "running", "execution_started": True,
            "script_path": str(repo / "scratch" / "warp" / f"{run_id}.workflow.mjs"),
        }


@dataclass
class Fixture:
    root: Path
    sid: str
    engine: Engine
    fire: Fire
    mp: "pytest.MonkeyPatch"
    clock: float = field(default_factory=time.time)


def build(root: Path, mp: "pytest.MonkeyPatch", *, fire_fails: bool = False) -> Fixture:
    """A tmp repo holding one pending recovery entry whose clearing witness verifies and whose predecessor is clear."""
    from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle

    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    (root / ".git").mkdir(exist_ok=True)
    if not (root / ".git" / "HEAD").exists():
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    (root / SIZING).write_text("deliverable_id: delivery\n", encoding="utf-8")
    mp.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(blocker_check.CLEARED, {"sha": "a" * 40}))
    mp.setattr(drain, "_gem_session", lambda: None)
    mp.setattr(drain, "_resume_owner_session", lambda r, p: NOTICE_SESSION)
    mp.setattr(drain, "_drain_remote_failover", lambda *args: None)
    event = {
        "repo": str(root), "delivery_id": "delivery",
        "clearing_witness": {"kind": "run_landed", "ref": "ask-20261104T090000-aaaaaa", "sha": "a" * 40},
    }
    if not pending_oracle.spool_refire(root, PREDECESSOR, SIZING, 5, prior=4, recovery_event=event):
        raise RuntimeError("the recovery entry could not be spooled")
    (sid,) = record.list_pending(str(root))
    return Fixture(root, sid, Engine(root), Fire(fire_fails), mp)


def obstruct(fx: Fixture, *, owner: bool, stop: Optional[str] = None) -> None:
    """Make `recovery_obstruction` report a live owner (`owner`) and/or the predecessor's fresh `stop` state."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask
    from coordinator_core.warm import live_runs

    fx.mp.setattr(live_runs, "run_owner_holds", lambda root, run_id: owner)
    fx.mp.setattr(unlanded_ask, "_fresh_stop", lambda root, run_id, summary: stop)


def seed_held_count(fx: Fixture, held_count: int) -> None:
    """Stamp the pending entry as already held `held_count` times."""
    path = record.entry_path(str(fx.root), fx.sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "held_count": held_count}, payload)


def entry(fx: Fixture) -> tuple:
    """`(suffix, header)` of the entry in whatever state it is in now; `(None, {})` when none exists."""
    for suffix in (record.WITHDRAWN_SUFFIX, record.PENDING_SUFFIX, record.CLAIMED_SUFFIX, record.MINTED_SUFFIX):
        path = record.entry_path(str(fx.root), fx.sid, suffix)
        if os.path.exists(path):
            return suffix, record.read_entry(path)[0]
    return None, {}


def notices(fx: Fixture) -> list:
    path = fx.root / ".coordinator-local" / "ask-spool" / "notices" / f"{NOTICE_SESSION}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def disposition_notices(fx: Fixture) -> list:
    return [n for n in notices(fx) if n.get("status") == DISPOSITION]


def drain_once(fx: Fixture, *, jump: bool = False) -> dict:
    """One `drain.run` at the entry's next due time (or far past it with `jump`), the clock then moving past it."""
    due = max(fx.clock, float(entry(fx)[1].get("next_attempt_at") or 0.0))
    fx.clock = due + (_FAR_S if jump else 1.0)
    return drain.run(str(fx.root), evaluate=fx.engine, fire=fx.fire, now=fx.clock)


def drain_until_retired(fx: Fixture, limit: int) -> int:
    """Drain until the entry leaves `.json`/`.claimed` for good or `limit` drains ran; the drains run."""
    for ran in range(1, limit + 1):
        drain_once(fx)
        if entry(fx)[0] not in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX):
            return ran
    return limit


def later_emits(fx: Fixture) -> int:
    """Engine mints plus fires made by `_LATER_DRAINS` further drains, each far past the last due time."""
    before = fx.engine.calls + fx.fire.calls
    for _ in range(_LATER_DRAINS):
        drain_once(fx, jump=True)
    return fx.engine.calls + fx.fire.calls - before


def _held(root: Path, mp: "pytest.MonkeyPatch", *, stop: Optional[str], seed: int = 0, limit: int) -> tuple:
    fx = build(root, mp)
    obstruct(fx, owner=True, stop=stop)
    if seed:
        seed_held_count(fx, seed)
    ran = drain_until_retired(fx, limit)
    suffix, header = entry(fx)
    mint_calls_at_stop = fx.engine.calls
    emitted = later_emits(fx)
    return fx, ran, suffix, header, mint_calls_at_stop, emitted


def never_clearing(root: Path, mp: "pytest.MonkeyPatch") -> dict:
    fx, ran, suffix, header, _, emitted = _held(root, mp, stop=None, limit=hold_cap() + 3)
    return _hold_result(fx, ran, suffix, header, emitted)


def already_past_cap(root: Path, mp: "pytest.MonkeyPatch", held_count: int = 137) -> dict:
    fx, ran, suffix, header, _, emitted = _held(root, mp, stop=None, seed=held_count, limit=3)
    return _hold_result(fx, ran, suffix, header, emitted)


def terminal_abandoned(root: Path, mp: "pytest.MonkeyPatch") -> dict:
    fx, ran, suffix, header, _, emitted = _held(root, mp, stop="abandoned", limit=3)
    return _hold_result(fx, ran, suffix, header, emitted)


def _hold_result(fx: Fixture, ran: int, suffix: Optional[str], header: dict, emitted: int) -> dict:
    sent = disposition_notices(fx)
    return {
        "fx": fx, "drains": ran, "suffix": suffix, "header": header, "holds": header.get("holds", header.get("held_count")),
        "disposition": header.get("disposition"), "notices": len(sent), "notice": sent[0] if sent else None,
        "later_emits": emitted, "all_notices": notices(fx),
    }


def hold_line(name: str, result: dict) -> str:
    return (
        f"{name}: holds={result['holds']} disposition={result['disposition']} "
        f"notices={result['notices']} later_emits={result['later_emits']}"
    )


def minted_debt(root: Path, mp: "pytest.MonkeyPatch") -> dict:
    """A minted recovery debt whose fire failed once, then its predecessor turned terminal."""
    fx = build(root, mp, fire_fails=True)
    drain_once(fx)
    fires_before = fx.fire.calls
    if entry(fx)[0] != record.MINTED_SUFFIX or not os.path.exists(drain._retry_path(str(fx.root), fx.sid)):
        raise RuntimeError("the fixture did not leave an owed minted debt")
    obstruct(fx, owner=True, stop="abandoned")
    for _ in range(3):
        drain_once(fx)
    suffix, header = entry(fx)
    fires_after_first_pass = fx.fire.calls
    for _ in range(_LATER_DRAINS):
        drain_once(fx, jump=True)
    sent = disposition_notices(fx)
    return {
        "fx": fx, "suffix": suffix, "header": header, "disposition": header.get("disposition"),
        "owed_fire_left": os.path.exists(drain._retry_path(str(fx.root), fx.sid)),
        "withdrawn": os.path.exists(record.entry_path(str(fx.root), fx.sid, record.WITHDRAWN_SUFFIX)),
        "notices": len(sent), "notice": sent[0] if sent else None,
        "later_fires": fx.fire.calls - fires_before, "fires_after_retire": fx.fire.calls - fires_after_first_pass,
    }


def minted_line(result: dict) -> str:
    return f"minted_debt: disposition={result['disposition']} later_fires={result['later_fires']}"


def cleared_after_cap_minus_one(root: Path, mp: "pytest.MonkeyPatch") -> dict:
    """The predecessor holds for `cap - 1` drains, then clears: the entry mints, whatever its hold count."""
    fx = build(root, mp)
    obstruct(fx, owner=True)
    for _ in range(hold_cap() - 1):
        drain_once(fx)
    held_suffix, held_header = entry(fx)
    obstruct(fx, owner=False)
    counts = drain_once(fx)
    return {
        "fx": fx, "minted": counts["minted"], "engine_calls": fx.engine.calls, "held_suffix": held_suffix,
        "held_header": held_header, "suffix": entry(fx)[0], "disposition_notices": len(disposition_notices(fx)),
    }


def minted_clear_line(result: dict) -> str:
    return f"cleared_after_cap_minus_one: minted={result['minted']}"


def expected_lines() -> list:
    cap = hold_cap()
    return [
        f"never_clearing: holds={cap} disposition={DISPOSITION} notices=1 later_emits=0",
        f"already_past_cap: holds=137 disposition={DISPOSITION} notices=1 later_emits=0",
        f"terminal_abandoned: holds=1 disposition={DISPOSITION} notices=1 later_emits=0",
        f"minted_debt: disposition={DISPOSITION} later_fires=0",
        "cleared_after_cap_minus_one: minted=1",
    ]


def replay(base: Path) -> list:
    """Run the cases under `base` and return their printed lines."""
    lines = []
    with pytest.MonkeyPatch.context() as mp:
        lines.append(hold_line("never_clearing", never_clearing(base / "never-clearing", mp)))
    with pytest.MonkeyPatch.context() as mp:
        lines.append(hold_line("already_past_cap", already_past_cap(base / "already-past-cap", mp)))
    with pytest.MonkeyPatch.context() as mp:
        lines.append(hold_line("terminal_abandoned", terminal_abandoned(base / "terminal-abandoned", mp)))
    with pytest.MonkeyPatch.context() as mp:
        lines.append(minted_line(minted_debt(base / "minted-debt", mp)))
    with pytest.MonkeyPatch.context() as mp:
        lines.append(minted_clear_line(cleared_after_cap_minus_one(base / "cleared", mp)))
    return lines


def main() -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise

    declare_benchmark_origin()
    base = Path(tempfile.mkdtemp(prefix="predecessor-never-cleared-"))
    try:
        with fixture_settings_home(base):
            lines = replay(base)
    finally:
        rmtree_or_raise(base, label="predecessor-never-cleared replay scratch")
    for line in lines:
        print(line)
    return 0 if lines == expected_lines() else 1


if __name__ == "__main__":
    sys.exit(main())
