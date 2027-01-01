"""Replay of a drain-launched fire on an inherited minted run, through the fire seam and the headless land relay.

Five printed lines, each `<case> ok` or `<case> FAIL: <why>`: `token_carried_to_land` (the land the fire relays carries a
run token that `run_token.admits` accepts), `land_route_matches_wrapper` (the op relayed is `dispatch.land_run`, the one
operation the private finalizer wrapper accepts), `verdicts_agree_or_refuse` (an aggregate test leg and a re-verify record
that disagree make `landing_targeted_tests.verdict_disagreement` name both; agreeing records yield none),
`no_custodian_stops_staged` (an inherited run whose owner is not live fires `staged_only`, lands nothing and stops at a
staged stop naming its writes) and `live_custodian_lands` (a live owner is the named custodian and the land goes
through). Each case drives `drain._fire_entry` (the call `drain.run` makes for a minted entry) over a temp git repo, then
`op._fire_authorized` and `headless._land` with the launch and the landing op stubbed to capture what they were given.
Exit 0 only when every case prints `ok`.

Run: `python -m coordinator_core.benchmarks.drain_fire_land_replay`. Scratch lives in a temp dir this script removes.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

CASES = ("token_carried_to_land", "land_route_matches_wrapper", "verdicts_agree_or_refuse", "no_custodian_stops_staged",
         "live_custodian_lands")
RUN_ID = "ask-20261213T191233-5efa86"
OWNER = "01a26790-owner-session"
SOURCE = "pending-oracle"
TRACKER = "tracker.md"
LAND_RUN = "dispatch.land_run"
TERMINAL_COMMIT = "dispatch.terminal_commit"


def _git(repo: Path, *args: str) -> str:
    from coordinator_core.git.run import run_git

    done = run_git(list(args), cwd=str(repo))
    if not done.ok:
        raise subprocess.CalledProcessError(done.returncode, ["git", *args], done.stdout, done.stderr)
    return done.stdout


def _repo(root: Path) -> tuple:
    """A seeded git repo holding an inherited minted run: its script, its escrowed token, its `minted` stage owned by OWNER, one dirty tracker."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, RUN_STAGE_FILE, record_dir

    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / TRACKER).write_text("baseline\n", encoding="utf-8")
    _git(root, "add", TRACKER)
    _git(root, "commit", "-q", "-m", "seed")
    root = root.resolve()
    script = root / RUN_DIR_ROOT / f"{RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// replay script\n", encoding="utf-8")
    rd = record_dir(root, RUN_ID)
    rd.mkdir(parents=True, exist_ok=True)
    stage = {"stage": "minted", "session_id": OWNER, "staged_at": "2026-12-13T19:12:33Z",
             "last_activity_at": "2020-01-01T00:00:00Z"}
    (rd / RUN_STAGE_FILE).write_text(json.dumps(stage), encoding="utf-8")
    requirements_ledger.bind_verified_route(root, RUN_ID, {"version": 1, "session_id": SOURCE, "provider": "codex"})
    token = run_token.mint(root, RUN_ID, str(script), session_id=OWNER)
    run_token.escrow(root, RUN_ID, token)
    (root / TRACKER).write_text("written by the drain fire\n", encoding="utf-8")
    return root, script, token


class World:
    """One inherited run, its fire params, the record the headless start would have written, and what the land relayed."""

    def __init__(self, base: Path, mp: "pytest.MonkeyPatch", *, live: bool) -> None:
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops.dispatch_emit import run_write_prints
        from coordinator_core.ops.workflow_fire import headless, op
        from coordinator_core.session import liveness

        self.root, self.script, self.token = _repo(base / "repo")
        self.art = base / "terminal"
        self.art.mkdir(parents=True, exist_ok=True)
        self.invoked: list = []
        self.start_kwargs: dict = {}
        mp.setattr(liveness, "live_session_ids", lambda cwd=None: frozenset({OWNER}) if live else frozenset())
        mp.setattr(drain, "_verified_mint", lambda *a, **k: True)
        mp.setattr(headless, "_invoke_source", lambda operation, params, repo, art, timeout: self.invoked.append((operation, dict(params))) or {"committed": True, "sha": "a" * 40})

        def start(script_path, **kw) -> dict:
            self.start_kwargs = dict(kw)
            return {"fire_id": "b824c1e42d2c46d6a1b33a11cf37cfb7", "state": "running"}

        mp.setattr(headless, "start", start)
        run_write_prints.record(self.root, RUN_ID, [TRACKER])
        spec = {"principal": {"session_id": SOURCE, "role": "em"}, "executor": "headless", "backend": "codex", "notify_to": None,
                "caller_session_id": None}
        self.header = {"session_id": SOURCE, "run_id": RUN_ID, "script_path": str(self.script), "fire": spec}
        self.drain = drain
        self.headless = headless
        self.op = op

    def fire(self) -> dict:
        """The params `drain._fire_entry` handed `op._fire_authorized`, and the `start` kwargs that reached the headless launch."""
        seen: dict = {}
        real = self.op._fire_authorized

        def capture(params, repo_root, principal, **kw) -> dict:
            seen.update(params)
            return real(params, repo_root, principal, **kw)

        import pytest

        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(self.op, "_fire_authorized", capture)
            self.drain._fire_entry(self.root, self.header, RUN_ID, lambda *_a: {}, b"")
        return seen

    def record(self) -> dict:
        """The fire record a private-engine headless start writes: the engine-visible fields the land reads."""
        carried = {key: self.start_kwargs[key] for key in ("land_mode", "custodian") if key in self.start_kwargs}
        return {"run_id": RUN_ID, "repo_root": str(self.root), "private_engine": {"kind": "native"}, **carried}

    def land(self) -> Optional[str]:
        """Run the terminal relay for the emitted `terminal_commit` action; the staged stop or refusal text it raised, else None."""
        result = {"next_action": {"op": TERMINAL_COMMIT, "params": {"run_id": RUN_ID}}}
        kwargs = {"artifacts": self.art, "timeout": 5}
        if "record" in inspect.signature(self.headless._land).parameters:
            kwargs["record"] = self.record()
        try:
            self.headless._land(result, str(self.script), self.root, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- the relay's typed refusal is the observation
            return f"{type(exc).__name__}: {exc}"
        return None

    def reached(self) -> str:
        if not self.invoked:
            return "no land op reached the wrapper"
        operation, params = self.invoked[-1]
        return f"op {operation} reached the wrapper from headless._land with run_token {'present' if params.get('run_token') else 'absent'}"


def token_carried_to_land(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import run_token

    world = World(base, mp, live=True)
    fired = world.fire()
    refusal = world.land()
    if not world.invoked:
        return f"land never invoked ({refusal}); fire params keys={sorted(fired)}"
    token = world.invoked[-1][1].get("run_token")
    if not isinstance(token, str):
        return f"{world.reached()}; fire params keys={sorted(fired)}, run_token in fire params: {'run_token' in fired}"
    if not run_token.admits(world.root, RUN_ID, token, str(world.script)):
        return f"run_token relayed to the land is not admitted: {token[:8]}"
    return None


def land_route_matches_wrapper(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    world = World(base, mp, live=True)
    world.fire()
    refusal = world.land()
    if not world.invoked:
        return f"land never invoked ({refusal})"
    operation = world.invoked[-1][0]
    if operation != LAND_RUN:
        return f"{world.reached()}; the private finalizer wrapper accepts only {LAND_RUN} (finalizer.OPS operation != assigned)"
    return None


def _verdict_params(*, agree: bool) -> dict:
    """The 26-run pair: the aggregate leg and the re-verify record, agreeing or contradicting on one failing node."""
    node = "coordinator_core/x/tests/test_a.py::test_one"
    aggregate = {"status": "fail" if not agree else "pass", "tests_run": 26, "tests_failed": 0 if agree else 1,
                 "failing": [] if agree else [node]}
    reverify = {"status_before": aggregate["status"], "status_after": None,
                "tests_run": 26, "failing": []}
    return {"targeted_tests": aggregate, "inline_review": {"reverify": reverify}}


def verdicts_agree_or_refuse(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

    check = getattr(ltt, "verdict_disagreement", None)
    if check is None:
        return "landing_targeted_tests.verdict_disagreement absent: the aggregate 26-run/1-failed and the reverify 26-run/no-failing/status_after-null both stand"
    found = check(_verdict_params(agree=False))
    if found is None:
        return "an aggregate failing node the reverify record does not name was not refused"
    detail = f"{getattr(found, 'detail', '')}"
    if "test_one" not in detail or "aggregate" not in detail or "reverify" not in detail:
        return f"the refusal does not name both verdicts and the differing id: {detail!r}"
    other = check(_verdict_params(agree=True))
    return None if other is None else f"agreeing verdicts refused: {getattr(other, 'detail', other)!r}"


def no_custodian_stops_staged(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    world = World(base, mp, live=False)
    fired = world.fire()
    if world.start_kwargs.get("land_mode") != "staged_only":
        return f"fire carried land_mode={world.start_kwargs.get('land_mode')!r} (params land_mode={fired.get('land_mode')!r}), not staged_only"
    stop = world.land()
    if world.invoked:
        return f"a land was invoked with no live custodian: {world.reached()}"
    if stop is None or "staged" not in stop or TRACKER not in stop:
        return f"no staged stop naming {TRACKER}: {stop!r}"
    return None


def live_custodian_lands(base: Path, mp: "pytest.MonkeyPatch") -> Optional[str]:
    world = World(base, mp, live=True)
    fired = world.fire()
    if world.start_kwargs.get("custodian") != OWNER:
        return f"fire named custodian={world.start_kwargs.get('custodian')!r}, not the live owner {OWNER} (params custodian={fired.get('custodian')!r})"
    stop = world.land()
    if stop is not None:
        return f"a live custodian's land was refused: {stop}"
    if len(world.invoked) != 1:
        return f"expected one land, saw {len(world.invoked)}"
    return None


_RUNNERS: dict = {name: globals()[name] for name in CASES}


def replay(base: Path) -> list:
    """Run the cases under `base` and return their printed lines."""
    import pytest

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
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    declare_benchmark_origin()
    base = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="drain-fire-land-")
    try:
        with fixture_settings_home(base):
            lines = replay(base)
    finally:
        rmtree_or_raise(base, label="drain-fire-land replay scratch")
    for line in lines:
        print(line)
    return 0 if lines == [f"{name} ok" for name in CASES] else 1


if __name__ == "__main__":
    sys.exit(main())
