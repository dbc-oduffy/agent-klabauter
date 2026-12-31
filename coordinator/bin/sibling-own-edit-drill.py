#!/usr/bin/env python3
"""Live-path drill: two sibling live runs in one session, each edit route lands in its own run's journal only.

Builds temp git repos with live run tokens owned by one session, workflow transcripts under a temp
CLAUDE_CONFIG_DIR and engine records under a temp settings home. It first drives `_bind_leg_to_run` and
`record_run_own_edit.check` directly, then sends each write route (Edit, Write, heredoc, Python script, sed,
NotebookEdit) through `event_dispatch.dispatch_event` as PreToolUse, really makes the change, and sends
PostToolUse. Also drills an agent of no run, a concurrent writer and two overlapping windows of two runs in
both closing orders. Prints one line per outcome, the process time of each hook call and the process starts
the hooks made; exits 1 on any wrong outcome, a started process or a hook call over 200 ms process time.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

RUN_A = "ask-20261219T000000-aaaaaa"
RUN_B = "ask-20261219T000001-bbbbbb"
SESSION = "drillsession1"
BUDGET_S = 0.200
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _names(runs: list) -> str:
    return ",".join(sorted("A" if r == RUN_A else "B" for r in runs))


def _transcript(config: Path, root: Path, agent_id: str, prompt: str, folder_name: str = "workflows/wf1") -> Path:
    """Write the spawn transcript of `agent_id` where the harness keeps it; return the session transcript.
    `folder_name` is relative to the session's `subagents` folder; "" is an Agent-tool agent."""
    session_dir = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / SESSION
    folder = session_dir / "subagents" / folder_name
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


def _miss_rows(root: Path, run_id: str, agent_id: str) -> list:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.write_guards import record_run_own_edit

    path = record_dir(root, run_id) / record_run_own_edit.MISS_FILE
    if not path.exists():
        return []
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]
    return [x for x in rows if x.get("agent_id") == agent_id]


def _miss_runs(root: Path, agent_id: str) -> list:
    return [r for r in (RUN_A, RUN_B) if len(_miss_rows(root, r, agent_id)) == 1]


def _edit(root: Path, agent_id: str, rel: str, timings: list) -> None:
    from coordinator_core.write_guards import record_run_own_edit

    payload = {
        "session_id": SESSION, "agent_id": agent_id, "cwd": str(root), "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel), "content": f"{agent_id}\n"},
    }
    start = time.process_time()
    record_run_own_edit.check(payload)
    timings.append((agent_id, time.process_time() - start))


def _git_in(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)


def _make_repo(root: Path, runs: tuple, files: dict) -> None:
    """A git repo at `root` with `files` committed (so the index proves them clean) and a live token per run."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, creationflags=_NO_WINDOW, stdout=subprocess.DEVNULL)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(text.encode("utf-8"))
    if files:
        _git_in(root, "config", "core.autocrlf", "false")
        _git_in(root, "add", "--", *files)
        _git_in(root, "-c", "user.name=drill", "-c", "user.email=drill@localhost", "-c", "commit.gpgsign=false",
                "commit", "-q", "--no-verify", "-m", "base")
    for run_id in runs:
        run_token.mint(root, run_id, f"scratch/warp/{run_id}/run.mjs", session_id=SESSION)
        directory = record_dir(root, run_id)
        directory.mkdir(parents=True, exist_ok=True)
        footprint = ["shared.txt", "src/shared.txt", "src/order.txt", "src/order_last.txt"]
        footprint += [] if run_id == RUN_A else ["b-only.txt"]
        (directory / "manifest.json").write_text(json.dumps({"rows": [{"writes": footprint}]}), encoding="utf-8")


def _bind(config: Path, root: Path, agent_id: str, prompt: str, folder_name: str = "workflows/wf1") -> None:
    from coordinator_core.hooks import cater_subagent_start

    session_file = _transcript(config, root, agent_id, prompt, folder_name)
    cater_subagent_start._bind_leg_to_run(
        {"agent_id": agent_id, "cwd": str(root), "transcript_path": str(session_file)}, str(root)
    )


def _resolver_checks(root: Path, config: Path) -> tuple:
    """Binding, journal, miss and contradiction outcomes through the recorder itself; `(ok, timings)`."""
    from coordinator_core.ops.dispatch_emit import run_write_prints

    ok = True
    timings: list = []

    _bind(config, root, "agentone", f"Brief: scratch/warp/{RUN_A}/briefs/C1.md")
    _bind(config, root, "agentboth", f"Briefs: scratch/warp/{RUN_A}/briefs/C1.md and scratch/warp/{RUN_B}/briefs/C1.md")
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
    return ok, timings


class _Hooks:
    """Sends payloads through the real dispatcher, timing each call and counting the processes it starts."""

    def __init__(self) -> None:
        self.calls: list = []
        self.starts: list = []
        self.denied: list = []

    def send(self, label: str, root: Path, event: str, agent_id: str, tool: str, call: str, tool_input: dict) -> None:
        from coordinator_core.hooks import event_dispatch

        payload = {
            "hook_event_name": event, "session_id": SESSION, "agent_id": agent_id, "cwd": str(root),
            "tool_name": tool, "tool_use_id": call, "tool_input": tool_input,
        }
        if event == "PostToolUse":
            payload["tool_response"] = {"stdout": "", "stderr": ""}
        starts = self.starts
        real = subprocess.Popen

        class Counting(real):
            def __init__(self, *args, **kwargs) -> None:
                starts.append((label, event, args[0] if args else kwargs.get("args")))
                super().__init__(*args, **kwargs)

        real_system = os.system

        def counting_system(command: str) -> int:
            starts.append((label, event, command))
            return real_system(command)

        subprocess.Popen = Counting
        os.system = counting_system
        try:
            start = time.process_time()
            out = event_dispatch.dispatch_event(payload)
            spent = time.process_time() - start
        finally:
            subprocess.Popen = real
            os.system = real_system
        self.calls.append((label, event, spent))
        if (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny":
            self.denied.append((label, out["hookSpecificOutput"].get("permissionDecisionReason")))


def _bash() -> str:
    """Git's bash on Windows (never the WSL launcher), else the `bash` on PATH."""
    git = shutil.which("git")
    if os.name == "nt" and git:
        for parent in Path(git).resolve().parents:
            candidate = parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("bash") or "bash"


def _shell(hooks: _Hooks, label: str, root: Path, agent_id: str, command: str, call: str, between=None) -> None:
    """PreToolUse, the real command, PostToolUse. `between` runs after the command, before PostToolUse."""
    tool_input = {"command": command}
    hooks.send(label, root, "PreToolUse", agent_id, "Bash", call, tool_input)
    subprocess.run(
        [_bash(), "-c", command], cwd=str(root), check=True, capture_output=True, creationflags=_NO_WINDOW
    )
    if between:
        between()
    hooks.send(label, root, "PostToolUse", agent_id, "Bash", call, tool_input)


def _file_tool(hooks: _Hooks, label: str, root: Path, agent_id: str, tool: str, rel: str, text: str) -> None:
    """An Edit (whole old content replaced) or Write of `rel` to `text`, between its two hook calls."""
    path = root / rel
    tool_input = {"file_path": str(path), "content": text}
    if tool == "Edit":
        tool_input = {"file_path": str(path), "old_string": path.read_text(encoding="utf-8"), "new_string": text}
    hooks.send(label, root, "PreToolUse", agent_id, tool, f"{label}-call", tool_input)
    path.write_bytes(text.encode("utf-8"))
    hooks.send(label, root, "PostToolUse", agent_id, tool, f"{label}-call", tool_input)


def _entries(root: Path, run_id: str, rel: str) -> list:
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return own_edit_journal.entries(record_dir(root, run_id)).get(rel, [])


ROUTES = ("edit", "write", "heredoc", "python", "sed", "notebook")


def _target(route: str) -> str:
    return "src/notebook.ipynb" if route == "notebook" else f"src/{route}.txt"


def _notebook_text(source: str) -> str:
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": [source]}
    return json.dumps({"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}, indent=1) + "\n"


def _files() -> dict:
    """The committed tree of a drill repo: one target per route, the shared and ordering files, the scripts."""
    stems = (*(r for r in ROUTES if r != "notebook"), "shared", "order", "order_last")
    files = {f"src/{stem}.txt": f"{stem} base\n" for stem in stems}
    files[_target("notebook")] = _notebook_text("notebook base")
    # trap: the scripts build their target path, so no command or script text names it and only the sweep sees it.
    for script, stem in (("edit", "python"), ("shared", "shared"), ("order", "order"), ("order_last", "order_last")):
        files[f"tools/{script}.py"] = (
            "import os\n"
            f"with open(os.path.join('src', '{stem}' + '.txt'), 'w', newline='\\n') as handle:\n"
            f"    handle.write('{stem} new\\n')\n"
        )
    return files


def _python() -> str:
    return f'"{Path(sys.executable).as_posix()}"'


def _route(hooks: _Hooks, root: Path, route: str) -> None:
    rel = _target(route)
    new = f"{route} new\n"
    if route == "notebook":
        path = root / rel
        tool_input = {"notebook_path": str(path), "new_source": f"{route} new"}
        hooks.send(route, root, "PreToolUse", "agentA", "NotebookEdit", f"{route}-call", tool_input)
        path.write_bytes(_notebook_text(f"{route} new").encode("utf-8"))
        hooks.send(route, root, "PostToolUse", "agentA", "NotebookEdit", f"{route}-call", tool_input)
        return
    if route in ("edit", "write"):
        _file_tool(hooks, route, root, "agentA", route.capitalize(), rel, new)
        return
    command = {
        "heredoc": f"cat > {rel} <<'EOF'\n{new}EOF",
        "python": f"{_python()} tools/edit.py",
        # -i.bak is the one in-place spelling both GNU and BSD sed take.
        "sed": f"sed -i.bak 's/base/new/' {rel}",
    }[route]
    _shell(hooks, route, root, "agentA", command, f"{route}-call")


def _route_checks(hooks: _Hooks, root: Path) -> bool:
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    ok = True
    for route in ROUTES:
        rel = _target(route)
        base = (root / rel).read_bytes()
        _route(hooks, root, route)
        after = (root / rel).read_bytes()
        mine, peer = _entries(root, RUN_A, rel), _entries(root, RUN_B, rel)
        replayed = own_edit_journal.replay(base, mine) if mine else None
        good = after != base and replayed == after and not peer
        ok &= good
        if good:
            print(f"{route}: journal A only")
        else:
            why = [row.get("reason") for row in _miss_rows(root, RUN_A, "agentA") if row.get("path") == rel]
            print(f"{route}: WRONG, A entries {len(mine)}, B entries {len(peer)}, "
                  f"replay matches {replayed == after}, misses {why}")
    return ok


def _records(root: Path) -> dict:
    """The bytes of every journal and miss file of both runs."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.write_guards import record_run_own_edit

    found = {}
    for run_id in (RUN_A, RUN_B):
        for name in (own_edit_journal.JOURNAL_FILE, record_run_own_edit.MISS_FILE):
            path = record_dir(root, run_id) / name
            if path.exists():
                found[(run_id, name)] = path.read_bytes()
    return found


def _no_run_check(hooks: _Hooks, config: Path, label: str, root: Path) -> bool:
    _transcript(config, root, "agentnone", "Read the README and fix a typo.", "")
    before = _records(root)
    _file_tool(hooks, f"no-run-{label}", root, "agentnone", "Write", "src/write.txt", f"no run {label}\n")
    _shell(hooks, f"no-run-{label}", root, "agentnone",
           "sed -i.bak 's/.*/none/' src/sed.txt", f"no-run-{label}-sh")
    return _records(root) == before and (root / "src/sed.txt").read_text(encoding="utf-8") == "none\n"


def _no_run_checks(hooks: _Hooks, config: Path, two: Path, one: Path) -> bool:
    """An agent whose own prompt names no run, in a repo with two live runs and in one with a single one."""
    ok = _no_run_check(hooks, config, "two", two)
    ok &= _no_run_check(hooks, config, "one", one)
    print("no-run agent: none" if ok else "no-run agent: WRONG, a journal or miss file changed")
    return ok


def _concurrent_check(hooks: _Hooks, config: Path, root: Path) -> bool:
    """Run B's still-running writer names the file while run A's opaque command changes it."""
    rel = "src/shared.txt"
    _bind(config, root, "agentB", f"Brief: scratch/warp/{RUN_B}/briefs/C1.md", "workflows/wf2")
    peer_input = {"command": f"sed -i.bak 's/absent-token/x/' {rel}"}
    hooks.send("concurrent-B", root, "PreToolUse", "agentB", "Bash", "peer-call", peer_input)
    _shell(hooks, "concurrent-A", root, "agentA", f"{_python()} tools/shared.py", "shared-call")

    rows = [x for x in _miss_rows(root, RUN_A, "agentA") if x.get("path") == rel]
    hashed = bool(rows) and all(x.get("sha") and (x.get("text") or x.get("blob")) for x in rows)
    credited = [r for r in (RUN_A, RUN_B) if _entries(root, r, rel)]
    changed = (root / rel).read_bytes() == b"shared new\n"
    ok = changed and hashed and not credited
    print("concurrent: miss with hash" if ok else
          f"concurrent: WRONG, miss rows {len(rows)}, hashed {hashed}, journaled in {_names(credited) or 'none'}")
    return ok


def _close_order_check(hooks: _Hooks, root: Path, peer_first: bool) -> bool:
    """Run B's window names the file run A's opaque command changes; `peer_first` closes B's window first,
    else A's. Neither run may journal it, and each run's miss rows must name the other run and carry the bytes."""
    stem, order = ("order", "first") if peer_first else ("order_last", "last")
    rel = f"src/{stem}.txt"
    call = f"{stem}-peer"
    peer_input = {"command": f"sed -i.bak 's/absent-token/x/' {rel}"}
    hooks.send(f"{stem}-B", root, "PreToolUse", "agentB", "Bash", call, peer_input)

    def peer_closes() -> None:
        hooks.send(f"{stem}-B", root, "PostToolUse", "agentB", "Bash", call, peer_input)

    _shell(hooks, f"{stem}-A", root, "agentA", f"{_python()} tools/{stem}.py", f"{stem}-call",
           between=peer_closes if peer_first else None)
    if not peer_first:
        peer_closes()

    named = []
    for run_id, agent_id, other in ((RUN_A, "agentA", RUN_B), (RUN_B, "agentB", RUN_A)):
        rows = [x for x in _miss_rows(root, run_id, agent_id) if x.get("path") == rel]
        if rows and all(
            other in str(x.get("reason")) and x.get("sha") and (x.get("text") or x.get("blob")) for x in rows
        ):
            named.append(run_id)
    credited = [r for r in (RUN_A, RUN_B) if _entries(root, r, rel)]
    ok = (root / rel).read_bytes() == f"{stem} new\n".encode() and named == [RUN_A, RUN_B] and not credited
    print(f"peer closes {order}: miss in both" if ok else
          f"peer closes {order}: WRONG, good misses {_names(named) or 'none'}, "
          f"journaled in {_names(credited) or 'none'}")
    return ok


def _run(work: Path) -> int:
    from coordinator_core.ops.dispatch_emit import run_token

    work = work.resolve()
    config = work / "claude-config"
    os.environ["CLAUDE_CONFIG_DIR"] = str(config)
    os.environ["COORDINATOR_SETTINGS_HOME"] = str(work / "settings")

    resolver_root = work / "resolver"
    _make_repo(resolver_root, (RUN_A, RUN_B), {})
    live = {r["run_id"] for r in run_token.live_records(resolver_root)}
    if live != {RUN_A, RUN_B}:
        print(f"setup: live runs {sorted(live)}")
        return 1
    ok, timings = _resolver_checks(resolver_root, config)

    two, one, warm = work / "two-runs", work / "one-run", work / "warm"
    for root, runs in ((two, (RUN_A, RUN_B)), (one, (RUN_A,)), (warm, (RUN_A, RUN_B))):
        _make_repo(root, runs, _files())
    for root in (two, warm):
        _bind(config, root, "agentA", f"Brief: scratch/warp/{RUN_A}/briefs/C1.md")

    # The hooks run in a warm engine: one unmeasured pass over every route pays the first-call imports, and one
    # write call per repo pays what a guard resolves once per repo and then caches (the git root).
    warmup = _Hooks()
    for route in ROUTES:
        _route(warmup, warm, route)
    for root in (two, one):
        _transcript(config, root, "agentwarm", "Warm up.", "")
        warmup.send("warm-up", root, "PreToolUse", "agentwarm", "Bash", "warm-call",
                    {"command": "cat > scratch/warm.txt <<'EOF'\nwarm\nEOF"})

    hooks = _Hooks()
    ok &= _route_checks(hooks, two)
    ok &= _no_run_checks(hooks, config, two, one)
    ok &= _concurrent_check(hooks, config, two)
    ok &= _close_order_check(hooks, two, peer_first=True)
    ok &= _close_order_check(hooks, two, peer_first=False)

    ok &= not hooks.starts
    print(f"processes started: {len(hooks.starts)}")
    for label, event, argv in hooks.starts:
        print(f"  started by {label} {event}: {argv}")
    print(f"processes started by the unmeasured warm-up (first call per repo): {len(warmup.starts)}")
    for label, reason in warmup.denied + hooks.denied:
        ok = False
        print(f"denied {label}: {reason}")
    for label, event, spent in [(f"check {a}", "", s) for a, s in timings] + hooks.calls:
        over = spent > BUDGET_S
        ok &= not over
        print(f"{label}{' ' + event if event else ''}: {spent * 1000:.1f}ms{' OVER 200ms' if over else ''}")
    print("drill: PASS" if ok else "drill: FAIL")
    return 0 if ok else 1


def main() -> int:
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise  # noqa: PLC0415

    work = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="sibling-own-edit-drill-")
    try:
        return _run(work)
    finally:
        rmtree_or_raise(work, label="sibling-own-edit-drill")


if __name__ == "__main__":
    if sys.argv[1:2] in (["--help"], ["-h"]):
        print("usage: sibling-own-edit-drill.py [-h]\nrun the sibling-run edit-attribution drill in a temp repo; exits 1 on failure")
        sys.exit(0)
    sys.exit(main())
