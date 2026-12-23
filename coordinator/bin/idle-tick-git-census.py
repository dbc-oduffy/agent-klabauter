#!/usr/bin/env python3
"""idle-tick-git-census -- count the git spawns and run-dir listings of the warm server's idle tick, per pass.

Calls the warm server's own idle-tick entry points in the order `_idle_tick` does, N times:
`stranded_wait.on_idle_tick([repo])`, then `ask_drain.held_tick([repo], kick)` with a real
`_DrainTrigger` whose background drains run inline. Wraps `subprocess.Popen` (every `git` spawn, `run_git`
included) and `os.scandir` / `os.listdir` (every listing of the repo's `state/warp` and `scratch/warp`) and
prints one JSON line per pass: git_status, git_diff, git_fetch, git_other, run_dir_listings, drains.

    idle-tick-git-census --fixture --passes 3          # throwaway repo with a halted-diverged run + minted entries
    idle-tick-git-census --repo <root> --passes 3      # a live repo (no patching of the engine's gates)
    idle-tick-git-census --fixture --engine-root <dir> # run against another engine tree, e.g. a baseline-export

`--check` exits 1 when any pass after the first reports a nonzero git_status, git_diff, git_fetch or
run_dir_listings. A pass's `now` advances by one tick interval so the engine's own throttle never hides work.
The fixture lives under `paths.scratch_root` and is removed on exit.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

COUNTED = ("git_status", "git_diff", "git_fetch", "run_dir_listings")
_GIT_ARG_TAKING = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_RUN_DIR_ROOTS = (("state", "warp"), ("scratch", "warp"))
_DIVERGED_REASON = "land ref main is 2 ahead of and 3 behind origin/main and has unique local commits"
_SIZING = "state/sizings/2026-11/2026-11-30-thing-aaaaaa.yaml"
_PLAN = "docs/plans/2026-11/thing.md"


def _bootstrap(engine_root: Optional[str]) -> None:
    """Put the engine on `sys.path`: `engine_root` first when given, else the installed engine for this file."""
    if engine_root:
        root = str(Path(engine_root).resolve())
        sys.path.insert(0, root)
        return
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)


def git_subcommand(argv: Any) -> Optional[str]:
    """The git subcommand `argv` spawns (`status`, `diff`, `fetch`, ...), or None when argv is not a git command."""
    if isinstance(argv, (str, bytes, os.PathLike)):
        try:
            argv = shlex.split(os.fsdecode(argv))
        except ValueError:
            return None
    try:
        parts = [os.fsdecode(a) for a in argv]
    except TypeError:
        return None
    if not parts or Path(parts[0]).name.lower() not in ("git", "git.exe"):
        return None
    skip = False
    for token in parts[1:]:
        if skip:
            skip = False
        elif token in _GIT_ARG_TAKING:
            skip = True
        elif not token.startswith("-"):
            return token
    return None


class Counter:
    """Per-pass tallies of git spawns and run-dir listings, fed by the wrapped `Popen`, `scandir` and `listdir`."""

    def __init__(self, repo: Path, attribute: bool = False) -> None:
        self._lock = threading.Lock()
        self.sites: Optional[list] = [] if attribute else None
        self._roots = {os.path.realpath(repo.joinpath(*parts)) for parts in _RUN_DIR_ROOTS}
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.counts = {"git_status": 0, "git_diff": 0, "git_fetch": 0, "git_other": 0, "run_dir_listings": 0}

    def spawn(self, argv: Any) -> None:
        sub = git_subcommand(argv)
        if sub is None:
            return
        key = f"git_{sub}" if sub in ("status", "diff", "fetch") else "git_other"
        with self._lock:
            self.counts[key] += 1

    def listing(self, path: Any) -> None:
        try:
            real = os.path.realpath(os.fspath(path))
        except (TypeError, ValueError):
            return
        if real in self._roots:
            with self._lock:
                self.counts["run_dir_listings"] += 1
                if self.sites is not None:
                    self.sites.append(_engine_site())

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.counts)


def _engine_site() -> str:
    """The innermost `coordinator_core` frame above the census wrappers, as `module.py:line:function`."""
    frame = sys._getframe(2)
    while frame is not None:
        name = frame.f_code.co_filename
        if "coordinator_core" in name and "idle-tick" not in name:
            return f"{Path(name).name}:{frame.f_lineno}:{frame.f_code.co_name}"
        frame = frame.f_back
    return "unknown"


@contextlib.contextmanager
def instrumented(counter: Counter) -> Iterator[None]:
    """Count every `subprocess.Popen` git spawn and every `os.scandir` / `os.listdir` of a run-dir root while open."""
    real_popen, real_scandir, real_listdir = subprocess.Popen, os.scandir, os.listdir

    def popen(*args: Any, **kwargs: Any) -> Any:
        counter.spawn(args[0] if args else kwargs.get("args"))
        return real_popen(*args, **kwargs)

    def scandir(path: Any = ".") -> Any:
        counter.listing(path)
        return real_scandir(path)

    def listdir(path: Any = ".") -> Any:
        counter.listing(path)
        return real_listdir(path)

    subprocess.Popen = popen  # type: ignore[misc]
    os.scandir = scandir  # type: ignore[assignment]
    os.listdir = listdir  # type: ignore[assignment]
    try:
        yield
    finally:
        subprocess.Popen = real_popen  # type: ignore[misc]
        os.scandir = real_scandir  # type: ignore[assignment]
        os.listdir = real_listdir  # type: ignore[assignment]


def _stub_engine(root: Path) -> Any:
    """Stands in for `submit_engine_ask.evaluate` while the fixture mints its spool entries."""
    calls = {"n": 0}

    def evaluate(payload: dict) -> dict:
        calls["n"] += 1
        run_id = f"ask-20261104T14{calls['n']:04d}-{calls['n']:06x}"
        directory = root / "scratch" / "warp" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        submission = {"run_id": run_id, "session_id": payload["session_id"], "tool_use_id": payload["tool_use_id"]}
        (directory / "submission.json").write_text(json.dumps(submission), encoding="utf-8")
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": "x"},
                "permissionDecisionReason": f"Submitted to the engine as run {run_id}.",
            }
        }

    return evaluate


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _git(cwd: Path, args: list) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=census", "-c", "user.email=census@example.invalid", *args],
        cwd=str(cwd), capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


def _commit_file(root: Path, rel: str, text: str) -> None:
    _write(root / rel, text)
    _git(root, ["add", "--", rel])
    _git(root, ["commit", "-q", "-m", f"edit {rel}"])


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _seed_halted_ask(root: Path, now: float, marker: dict) -> str:
    """One ask run quiet at a halted stage with `marker` as its halt record; returns its run id."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_id = "ask-" + time.strftime("%Y%m%dT%H%M%S", time.gmtime(now)) + "-aaaaaa"
    directory = record_dir(root, run_id)
    stage = {
        "stage": "halted", "last_activity_at": _iso(now), "started_at": _iso(now - 60),
        "session_id": "sess-1", "submitter_session_id": "sess-1",
    }
    _write(directory / "run-stage.json", json.dumps(stage))
    _write(directory / "run.json", json.dumps({"sizing_rel": _SIZING}))
    _write(directory / "halted.json", json.dumps(marker))
    return run_id


def build_fixture(base: Path, minted: int) -> Path:
    """A git repo under `base` whose `main` is 2 ahead of and 3 behind `origin/main`, one halted-diverged ask run,
    and `minted` spool entries minted into runs. Returns the repo root."""
    from coordinator_core.ask_spool import drain, record

    root = base / "repo"
    origin, other = base / "origin.git", base / "other"
    root.mkdir(parents=True)
    _git(root, ["init", "-q", "-b", "main"])
    _git(root, ["config", "core.autocrlf", "false"])
    _commit_file(root, "seed", "seed\n")
    _git(base, ["init", "-q", "--bare", "-b", "main", str(origin)])
    _git(root, ["remote", "add", "origin", str(origin)])
    _git(root, ["push", "-q", "-u", "origin", "HEAD"])
    _git(base, ["clone", "-q", str(origin), str(other)])
    for name in ("o1", "o2", "o3"):
        _commit_file(other, name, f"{name}\n")
    _git(other, ["push", "-q", "origin", "HEAD"])
    _git(root, ["fetch", "-q", "origin"])
    _commit_file(root, "o1", "conflicting local edit\n")
    _commit_file(root, "l2", "l2\n")
    _write(root / _SIZING, f'status: routed\nplan: "{_PLAN}"\n')
    _write(root / _PLAN, "# Plan\n")
    _git(root, ["add", "."])
    _git(root, ["commit", "-q", "-m", "state"])
    _commit_file(root, "l3", "l3\n")

    now = time.time()
    marker = {"status": "halted", "halted": "land-ref-behind-upstream", "reason": _DIVERGED_REASON, "sizing_rel": _SIZING}
    _seed_halted_ask(root, now - 7200, marker)
    for n in range(minted):
        payload = json.dumps({
            "tool_name": "Workflow", "session_id": "sess1", "tool_use_id": f"tu{n}",
            "tool_input": {"name": "ask", "args": f"census ask {n}"},
        }).encode()
        record.spool_ask(str(root), payload, session_id="sess1", tool_use_id=f"tu{n}", reason="engine_unreachable")
    drain.run(str(root), evaluate=_stub_engine(root))
    return root


@contextlib.contextmanager
def fixture_environment(base: Path) -> Iterator[None]:
    """Settings home in `base`; the registry gate, session liveness and the notice bridge answered locally."""
    from unittest import mock

    from coordinator_core.agent_pipe import bridge
    from coordinator_core.ops.dispatch_emit import unlanded_ask
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.session import liveness
    from coordinator_core.warm import recovery_roots

    class _Delivered:
        status = "delivered"

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {"COORDINATOR_SETTINGS_HOME": str(base / "settings")}))
        stack.enter_context(mock.patch.object(recovery_roots, "eligible", lambda root, registered: True))
        stack.enter_context(mock.patch.object(liveness, "session_live_with_basis", lambda *a, **k: (False, "host-gone")))
        stack.enter_context(mock.patch.object(bridge, "route", lambda msg: _Delivered()))
        stack.enter_context(mock.patch.object(completion, "recipient_ended", lambda target: False))
        for name, value in (("_chain_owner", lambda r, s: None), ("_live_repo_ems", lambda r: [])):
            if hasattr(unlanded_ask, name):
                stack.enter_context(mock.patch.object(unlanded_ask, name, value))
        yield


def run_passes(repo: Path, passes: int, force_drain: bool = False, attribute: bool = False) -> list:
    """`passes` idle ticks over `repo`, one result row per pass. `force_drain` also asks the trigger for a forced
    drain after each `held_tick`, which exercises the forced-drain gate when no held entry or owed fire is due;
    `attribute` adds the engine call sites of each pass's run-dir listings."""
    from coordinator_core.ask_spool import drain as ask_drain
    from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask
    from coordinator_core.warm import server

    inline = {"count": 0}

    def spawn_inline(fn: Any, *args: Any) -> None:
        inline["count"] += 1
        fn(*args)

    counter = Counter(repo, attribute)
    trigger = server._DrainTrigger()
    step = float(unlanded_ask.TICK_INTERVAL_S) + 1.0
    start = time.time()
    rows = []
    real_spawn = server._spawn_background
    server._spawn_background = spawn_inline
    try:
        with instrumented(counter):
            for n in range(1, passes + 1):
                counter.reset()
                if counter.sites is not None:
                    counter.sites.clear()
                inline["count"] = 0
                moment = start + (n - 1) * step
                stranded_wait.on_idle_tick([repo], moment)
                ask_drain.held_tick([repo], lambda r: trigger.maybe_drain(r, force=True), moment)
                if force_drain:
                    trigger.maybe_drain(repo, force=True)
                row = {"pass": n, **counter.snapshot(), "drains": inline["count"]}
                if counter.sites is not None:
                    sites: dict = {}
                    for site in counter.sites:
                        sites[site] = sites.get(site, 0) + 1
                    row["listing_sites"] = sites
                rows.append(row)
    finally:
        server._spawn_background = real_spawn
    return rows


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="idle-tick-git-census", description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", help="repo root to tick (live mode); omit with --fixture")
    parser.add_argument("--fixture", action="store_true", help="build and tick a throwaway halted-diverged repo")
    parser.add_argument("--passes", type=int, default=3)
    parser.add_argument("--minted", type=int, default=3, help="minted spool entries in the fixture")
    parser.add_argument("--engine-root", help="engine tree to import coordinator_core from, first on sys.path")
    parser.add_argument("--force-drain", action="store_true", help="also request a forced drain after each held_tick")
    parser.add_argument("--attribute", action="store_true", help="add the engine call sites of each pass's listings")
    parser.add_argument("--check", action="store_true", help="exit 1 when a pass after the first counts any work")
    args = parser.parse_args(argv)
    if bool(args.repo) == bool(args.fixture):
        parser.error("give exactly one of --repo and --fixture")
    _bootstrap(args.engine_root)
    import coordinator_core

    print(json.dumps({"engine": str(Path(coordinator_core.__file__).resolve().parent)}), file=sys.stderr)

    if args.fixture:
        from coordinator_core.temp_layout import scratch_root

        base = scratch_root() / f"idle-tick-census-{os.getpid()}"
        from coordinator_core.run_scratch import ensure_root_entry

        ensure_root_entry(base, "idle-tick-git-census", process_bound=True)
        try:
            with fixture_environment(base):
                rows = run_passes(build_fixture(base, args.minted), args.passes, args.force_drain, args.attribute)
        finally:
            shutil.rmtree(base, ignore_errors=True)
    else:
        rows = run_passes(Path(args.repo).resolve(), args.passes, args.force_drain, args.attribute)
    for row in rows:
        print(json.dumps(row))
    if args.check and any(row[key] for row in rows[1:] for key in COUNTED):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
