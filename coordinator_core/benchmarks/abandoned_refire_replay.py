"""Replay a {sizing} refire of an ask whose only run is abandoned, through the warm idle tick's real path.

Seeds a tmp repo with an ask run halted `minted-run-abandoned-by-em` whose live token names the sizing, holds the refire
behind a run_end blocker on that run, and drives `drain.held_tick` with a real `server._DrainTrigger` kick and
`drain.run` (its evaluate stubbed to count mints). Prints `abandoned_sizing_refire: minted|noticed|none`, then
`silent_withdraw: none|abandoned_sizing_refire`. Exit 0 when the refire is not silently withdrawn."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

SIZING = "state/sizings/2026-12/2026-12-11-5e8859-2-muse-owner-lingering-handle.yaml"
RUN_ID = "ask-20261211T173443-0e7dd8"
ABANDON_REASON = "minted-run-abandoned-by-em"
MAX_TICKS = 2


def _write(path: Path, text: str) -> None:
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


def replay(root: Path) -> dict:
    """Replay the refire in `root` (a tmp repo; the caller isolates COORDINATOR_SETTINGS_HOME).

    Returns `{outcome, silent_withdraw, minted, notices}`; outcome is minted, noticed or none."""
    from coordinator_core.ask_spool import drain, record
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.warm import recovery_roots, server

    (root / ".git").mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    _write(root / SIZING, "schema: sizing-object\nname: replay\nintent: replay\n")
    spool_id = _hold(root)
    state_dir = root / "state" / "warp" / RUN_ID
    _write(state_dir / "run.json", "{}")
    _write(state_dir / "halted.json", json.dumps({
        "status": "halted", "halted": "co_tenant_dependency", "run_id": RUN_ID, "reason": ABANDON_REASON,
        "sizing_rel": SIZING,
    }))
    token = run_token.mint(root, RUN_ID, "o.mjs", marker=True, session_id="s", sizing_rel=SIZING)
    run_token.escrow(root, RUN_ID, token)

    minted: list = []
    notices: list = []
    saved = (server._spawn_background, server._run_ask_spool_drain, drain._refresh_commits_in_background, drain._notify)
    saved_registered = recovery_roots.registered_roots
    recovery_roots.registered_roots = lambda: frozenset({root.resolve()})

    def counting_evaluate(payload: Any) -> dict:
        minted.append(payload)
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "QUEUED as x"}}

    def run_drain(repo_root: Any) -> None:
        try:
            drain.run(str(repo_root), evaluate=counting_evaluate)
        except Exception:  # noqa: BLE001 -- the observation is the spool state and the notices
            pass

    def capture_notify(repo_root: str, header: dict, fields: dict) -> bool:
        notices.append(dict(fields))
        return saved[3](repo_root, header, fields)

    server._spawn_background = lambda fn, *a: fn(*a)
    server._run_ask_spool_drain = run_drain
    drain._refresh_commits_in_background = lambda r: None
    drain._notify = capture_notify
    trigger = server._DrainTrigger()
    try:
        for _ in range(MAX_TICKS):
            drain.held_tick([root], lambda repo: trigger.maybe_drain(repo, force=True))
            if minted or notices:
                break
        withdrawn = os.path.exists(record.entry_path(str(root), spool_id, record.WITHDRAWN_SUFFIX))
    finally:
        (server._spawn_background, server._run_ask_spool_drain, drain._refresh_commits_in_background,
         drain._notify) = saved
        recovery_roots.registered_roots = saved_registered
    superseded = withdrawn and not minted and any(n.get("reason") == "superseded" for n in notices)
    outcome = "minted" if minted else ("noticed" if notices and not superseded else "none")
    return {"outcome": outcome, "silent_withdraw": bool(superseded), "minted": len(minted), "notices": notices}


def main() -> int:
    os.environ["COORDINATOR_SETTINGS_HOME"] = tempfile.mkdtemp(prefix="abandoned-refire-settings-")
    with tempfile.TemporaryDirectory(prefix="abandoned-refire-") as tmp:
        result = replay(Path(tmp) / "repo")
    print(f"abandoned_sizing_refire: {result['outcome']}")
    print(f"notices: {json.dumps(result['notices'], sort_keys=True)}")
    print("silent_withdraw: " + ("abandoned_sizing_refire" if result["silent_withdraw"] else "none"))
    return 1 if result["silent_withdraw"] or result["outcome"] == "none" else 0


if __name__ == "__main__":
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
