"""Replay a held ask behind a run_end blocker whose run ended, through the warm idle tick's real path.

Drives `drain.held_tick` with a real `server._DrainTrigger` kick and `drain.run` (its evaluate stubbed to count mints)
and prints one `<case>: fired_ticks=<n|none>` line per case plus `stall_stage: <name>`. Exit 0 when the halted, landed
and abandoned cases each fire on the first tick."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

SIZING = "state/sizings/2026-12/2026-12-03-4b27e6-1-resume-recomposes-provider-prompts.yaml"
RUN_ID = "warp-2026-12-03-ledger-replan-retires-superseded-rows-e5d4ff-20261203T232047-cf73de"
OBSERVED_HALT = {
    "status": "halted",
    "halted": "co_tenant_dependency",
    "sizing_rel": "state/sizings/2026-12/2026-12-03-ledger-replan-retires-superseded-rows-e5d4ff.yaml",
    "reason": "the live tree needs a symbol no live run holds",
}
LANDED_SHA = "a" * 40
MAX_TICKS = 2
REQUIRED = ("halted", "landed", "abandoned")
CASES = {
    "halted": {"status": "halted"},
    "landed": {"status": "landed"},
    "abandoned": {"status": "superseded"},
    "closed": {"status": "closed"},
    "halted_live_token": {"status": "halted", "live_token": True},
    "halted_scratch_then_state": {"status": "halted", "live_token": True, "scratch_first": True},
}


def _marker(status: str) -> dict:
    if status == "halted":
        return dict(OBSERVED_HALT)
    marker: dict = {"status": status, "sizing_rel": OBSERVED_HALT["sizing_rel"]}
    if status == "landed":
        marker["sha"] = LANDED_SHA
    return marker


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _hold(root: Path) -> str:
    from coordinator_core.ask_spool import held

    payload = {
        "session_id": "s", "tool_use_id": "tu", "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": SIZING}},
    }
    return held.hold(
        root, payload, [{"kind": "run_end", "ref": RUN_ID}],
        session_id="s", tool_use_id="tu", on_blocker_dead="proceed",
    )


def diagnose(root: Path, spool_id: str, kicked: list, drained: list) -> str:
    """The first stage that did not release or advance the held entry."""
    from coordinator_core.ask_spool import drain, held, record
    from coordinator_core.ops.dispatch_emit import blocker_check

    try:
        header, _ = record.read_entry(record.entry_path(str(root), spool_id))
    except OSError:
        return "released after the first tick"
    blocker = header["typed_blockers"][0]
    try:
        verdict = blocker_check.evaluate(root, blocker)
    except Exception as exc:  # noqa: BLE001 -- the stage being named
        return f"blocker_check.evaluate raised {type(exc).__name__}"
    if held.evaluate(root, {**header, "spool_id": spool_id}) != held.READY:
        if getattr(held, "_owner_halted", None) is None:
            return f"blocker_check._run_end returned {verdict.state} and held has no _owner_halted release"
        return f"_owner_halted False (blocker_check verdict {verdict.state})"
    if not kicked:
        return "held_tick not due"
    if not drained:
        return "maybe_drain refused"
    if drain._held_waiting(str(root), spool_id, __import__("time").time()):
        return "_held_waiting True"
    return "drain.run minted nothing"


def run_case(case: str, root: Path) -> dict:
    """Replay `case` in `root` (a tmp repo; the caller isolates COORDINATOR_SETTINGS_HOME); `{fired_ticks, stage}`."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.warm import recovery_roots, server

    spec = CASES[case]
    (root / ".git").mkdir(parents=True, exist_ok=True)
    if not (root / ".git" / "HEAD").exists():
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    _write_text(root / SIZING, "schema: sizing-object\nname: replay\nintent: replay\n")
    spool_id = _hold(root)
    state_dir = root / "state" / "warp" / RUN_ID
    if spec.get("live_token"):
        from coordinator_core.ops.dispatch_emit import run_token

        token = run_token.mint(root, RUN_ID, "o.mjs", marker=True, session_id="sess-" + RUN_ID)
        run_token.escrow(root, RUN_ID, token)
    scratch_dir = root / "scratch" / "warp" / RUN_ID
    if spec.get("scratch_first"):
        _write(scratch_dir / "run.json", {})
    minted: list = []
    drained: list = []
    kicked: list = []
    saved = (server._spawn_background, server._run_ask_spool_drain, drain._refresh_commits_in_background)
    saved_registered = recovery_roots.registered_roots
    recovery_roots.registered_roots = lambda: frozenset({root.resolve()})

    def counting_evaluate(payload: Any) -> dict:
        minted.append(payload)
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "QUEUED as x"}}

    def run_drain(repo_root: Any) -> None:
        drained.append(repo_root)
        try:
            drain.run(str(repo_root), evaluate=counting_evaluate)
        except Exception:  # noqa: BLE001 -- the mint count is the observation
            pass

    server._spawn_background = lambda fn, *a: fn(*a)
    server._run_ask_spool_drain = run_drain
    drain._refresh_commits_in_background = lambda r: None
    trigger = server._DrainTrigger()
    try:
        if spec.get("scratch_first"):
            drain.held_tick([root], lambda r: trigger.maybe_drain(r, force=True))
            kicked.clear(), drained.clear(), minted.clear()
            if scratch_dir.exists():
                (scratch_dir / "run.json").unlink()
                scratch_dir.rmdir()
            _write(state_dir / "run.json", {})
        if spec.get("status") == "halted" and not spec.get("scratch_first"):
            _write(state_dir / "run.json", {})
        _write(state_dir / "halted.json", _marker(spec["status"]))
        fired: Optional[int] = None
        for tick in range(1, MAX_TICKS + 1):
            def kick(repo: Path) -> None:
                kicked.append(repo)
                trigger.maybe_drain(repo, force=True)

            drain.held_tick([root], kick)
            if minted:
                fired = tick
                break
        stage = "none" if fired == 1 else diagnose(root, spool_id, kicked, drained)
    finally:
        server._spawn_background, server._run_ask_spool_drain, drain._refresh_commits_in_background = saved
        recovery_roots.registered_roots = saved_registered
    return {"fired_ticks": fired, "stage": stage}


def main() -> int:
    os.environ["COORDINATOR_SETTINGS_HOME"] = tempfile.mkdtemp(prefix="held-replay-settings-")
    stalled: list = []
    required_ok = True
    for case in CASES:
        with tempfile.TemporaryDirectory(prefix="held-replay-") as tmp:
            result = run_case(case, Path(tmp) / "repo")
        fired = result["fired_ticks"]
        print(f"{case}: fired_ticks={'none' if fired is None else fired}")
        if fired != 1:
            stalled.append(f"{case}: {result['stage']}")
            required_ok = required_ok and case not in REQUIRED
    print("stall_stage: " + ("; ".join(stalled) if stalled else "none"))
    return 0 if required_ok else 1


if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
