#!/usr/bin/env python3
"""Live-path drill: two sibling live runs in one session, an executor's edit lands in its own run only.

Builds a temp git repo with two live run tokens owned by one session and a workflow transcript dir under a temp
CLAUDE_CONFIG_DIR, then drives `cater_subagent_start._bind_leg_to_run` and the installed
`record_run_own_edit.check` with real payloads. Prints `bind: A`, `journal: A only`, `miss: A,B`,
`contradiction: A,B` and the `time.process_time()` of each `check` call; exits 1 on any wrong outcome or a call over 200ms.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import lib  # noqa: E402,F401 -- bootstraps coordinator/bin/lib onto sys.path
from cc_invoke import ensure_engine_on_path  # noqa: E402

ensure_engine_on_path(__file__)

RUN_A = "ask-20261219T000000-aaaaaa"
RUN_B = "ask-20261219T000001-bbbbbb"
SESSION = "drillsession1"
BUDGET_S = 0.200
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _names(runs: list) -> str:
    return ",".join(sorted("A" if r == RUN_A else "B" for r in runs))


def _transcript(config: Path, root: Path, agent_id: str, prompt: str) -> Path:
    """Write the workflow spawn transcript of `agent_id` where the harness keeps it; return the session transcript."""
    session_dir = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / SESSION
    folder = session_dir / "subagents" / "workflows" / "wf1"
    folder.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"type": "user", "message": {"role": "user", "content": prompt}})
    (folder / f"agent-{agent_id}.jsonl").write_text(line + "\n", encoding="utf-8")
    return session_dir.with_name(SESSION + ".jsonl")


def _bound(root: Path, run_id: str) -> list:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    path = record_dir(root, run_id) / "agent_runs.json"
    return list(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else []


def _journal_runs(root: Path) -> list:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return [r for r in (RUN_A, RUN_B) if (record_dir(root, r) / own_edit_journal.JOURNAL_FILE).exists()]


def _miss_runs(root: Path, agent_id: str) -> list:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.write_guards import record_run_own_edit

    hit = []
    for run_id in (RUN_A, RUN_B):
        path = record_dir(root, run_id) / record_run_own_edit.MISS_FILE
        if path.exists():
            lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]
            if sum(1 for x in lines if x.get("agent_id") == agent_id) == 1:
                hit.append(run_id)
    return hit


def _edit(root: Path, agent_id: str, rel: str, timings: list) -> None:
    from coordinator_core.write_guards import record_run_own_edit

    payload = {
        "session_id": SESSION, "agent_id": agent_id, "cwd": str(root), "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel), "content": f"{agent_id}\n"},
    }
    start = time.process_time()
    record_run_own_edit.check(payload)
    timings.append((agent_id, time.process_time() - start))


def _run(work: Path) -> int:
    from coordinator_core.hooks import cater_subagent_start
    from coordinator_core.ops.dispatch_emit import run_token, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = work.resolve() / "repo"
    config = work.resolve() / "claude-config"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, creationflags=_NO_WINDOW)
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)

    for run_id in (RUN_A, RUN_B):
        run_token.mint(root, run_id, f"scratch/warp/{run_id}/run.mjs", session_id=SESSION)
        directory = record_dir(root, run_id)
        directory.mkdir(parents=True, exist_ok=True)
        footprint = ["shared.txt"] if run_id == RUN_A else ["shared.txt", "b-only.txt"]
        (directory / "manifest.json").write_text(json.dumps({"rows": [{"writes": footprint}]}), encoding="utf-8")
    live = {r["run_id"] for r in run_token.live_records(root)}
    if live != {RUN_A, RUN_B}:
        print(f"setup: live runs {sorted(live)}")
        return 1

    def bind(agent_id: str, prompt: str) -> None:
        session_file = _transcript(config, root, agent_id, prompt)
        cater_subagent_start._bind_leg_to_run(
            {"agent_id": agent_id, "cwd": str(root), "transcript_path": str(session_file)}, str(root)
        )

    ok = True
    timings: list = []

    bind("agentone", f"Brief: scratch/warp/{RUN_A}/briefs/C1.md")
    bind("agentboth", f"Briefs: scratch/warp/{RUN_A}/briefs/C1.md and scratch/warp/{RUN_B}/briefs/C1.md")
    bound = [r for r in (RUN_A, RUN_B) if "agentone" in _bound(root, r)]
    ok &= bound == [RUN_A] and not any("agentboth" in _bound(root, r) for r in (RUN_A, RUN_B))
    print(f"bind: {_names(bound)}")

    _edit(root, "agentone", "work.txt", timings)
    journal = _journal_runs(root)
    ok &= journal == [RUN_A]
    print(f"journal: {_names(journal)} only")

    _edit(root, "agentamb", "shared.txt", timings)
    miss = _miss_runs(root, "agentamb")
    ok &= miss == [RUN_A, RUN_B] and _journal_runs(root) == [RUN_A]
    print(f"miss: {_names(miss)}")

    _transcript(config, root, "agentcross", f"Brief: scratch/warp/{RUN_A}/briefs/C1.md")
    run_write_prints.bind_leg(root, RUN_B, "agentcross")
    _edit(root, "agentcross", "work.txt", timings)
    cross = _miss_runs(root, "agentcross")
    ok &= cross == [RUN_A, RUN_B] and _journal_runs(root) == [RUN_A]
    print(f"contradiction: {_names(cross)}")

    for agent_id, spent in timings:
        over = spent > BUDGET_S
        ok &= not over
        print(f"check {agent_id}: {spent * 1000:.1f}ms{' OVER 200ms' if over else ''}")
    print("drill: PASS" if ok else "drill: FAIL")
    return 0 if ok else 1


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sibling-own-edit-drill-") as work:
        return _run(Path(work))


if __name__ == "__main__":
    sys.exit(main())
