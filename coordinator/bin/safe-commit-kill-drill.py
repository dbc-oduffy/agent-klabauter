#!/usr/bin/env python3
"""Live drill: kill the warm pool worker of a keyed `coordinator-safe-commit` at three points and
read each outcome from a fresh `coordinator-invoke warm.request_status` process.

Cases (each on its own scratch repo under the `paths.scratch_root` machine-local key). Kills are
synchronized on observed milestones, never on sleeps:
  committed      killed after the ref moved and before the terminal mark (HEAD advanced, the land
                 record still `committing`)                      -> `committed <sha>`
  not_committed  killed while the worker holds its `committing` record and a drill-held
                 `.git/index.lock` keeps the ref from moving (pre-ref-update) -> `not_committed retry=<command>`
  inconclusive   worker suspended while it still can write; polled; then killed and re-polled to
                 check the verdict settles                        -> `inconclusive settles_on=worker_end,attributable_commit`

Exit 0 only when every case prints its expected line. Run against the installed warm engine; the
scratch repos are never production repos and the drill commits nothing outside them.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_THREAD_CAPS = {k: "8" for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")}
_PATHS = ("drill_a.txt", "drill_b.txt", "drill_c.txt")
_CASES = ("committed", "not_committed", "inconclusive")
_POLL_SECS = 0.005
_SCRATCH_KEY = "paths.scratch_root"


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


class DrillRefusal(RuntimeError):
    """A precondition the drill refuses to guess around."""


def _bootstrap() -> None:
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)


def scratch_base(prefix: str = "safe-commit-kill-drill-") -> Path:
    """A fresh folder under the throwaway folder; refuses naming `paths.scratch_root` when it is unset."""
    _bootstrap()
    from coordinator_core import run_scratch

    value = os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured(_SCRATCH_KEY)
    if not value:
        raise DrillRefusal(
            f"machine-local key {_SCRATCH_KEY} is unset: set it (or {run_scratch.SCRATCH_PIN_ENV}) so the "
            "drill's scratch repos land under the configured scratch root, never a drive root"
        )
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    return mkdtemp_for_clone(_REPO_ROOT, prefix=prefix)


def ensure_root_entry(folder: Path, writer: str) -> Path:
    """`run_scratch.ensure_root_entry` behind this drill's engine bootstrap; the stall drill shares it."""
    _bootstrap()
    from coordinator_core import run_scratch

    return run_scratch.ensure_root_entry(folder, writer)


def claim_dir(engine_root: Optional[Path]) -> Path:
    """The installed engine's `dispatch-claims` directory (each file is `<key>` holding the worker pid)."""
    _bootstrap()
    from coordinator_core.warm import breadcrumb

    return breadcrumb.svc_dir(engine_root) / "dispatch-claims"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW
    ).stdout.strip()


def make_repo(base: Path, case: str) -> Path:
    """A fresh scratch repo with three committed files, each then edited (the pathspec to commit)."""
    root = base / f"{case}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "drill@example.invalid")
    _git(root, "config", "user.name", "kill-drill")
    _git(root, "config", "core.autocrlf", "false")
    for rel in _PATHS:
        (root / rel).write_text("v1\n", encoding="utf-8", newline="\n")
    _git(root, "add", "--", *_PATHS)
    _git(root, "commit", "-q", "-m", "seed")
    for rel in _PATHS:
        (root / rel).write_text("v2\n", encoding="utf-8", newline="\n")
    return root


def _claims(directory: Path) -> dict:
    out: dict = {}
    try:
        for entry in directory.iterdir():
            try:
                out[entry.name] = entry.stat().st_mtime
            except OSError:
                continue
    except OSError:
        pass
    return out


def wait_for_claim(directory: Path, before: dict, proc: subprocess.Popen, timeout: float) -> "tuple[str, int]":
    """`(key, worker_pid)` of the claim the drill's own safe-commit created; the newest new claim wins."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        fresh = {k: m for k, m in _claims(directory).items() if k not in before}
        for key, _ in sorted(fresh.items(), key=lambda kv: kv[1], reverse=True):
            try:
                pid = int((directory / key).read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                continue
            return key, pid
        if proc.poll() is not None:
            break
        time.sleep(_POLL_SECS)
    raise DrillRefusal(f"no new dispatch claim appeared in {directory} (is a warm engine resident and was the op dispatched warm?)")


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD")


def land_phase(claims: Path, key: str) -> Optional[str]:
    """The `phase` of `key`'s durable land record (`claimed` / `committing` / `committed`), None when absent."""
    _bootstrap()
    from coordinator_core.warm import dispatch_ack

    journal = dispatch_ack.journal_dir_beside(claims)
    record = dispatch_ack.read_land_intent(journal, key) if journal else None
    return record.get("phase") if record else None


def wait_for(predicate: Callable[[], bool], timeout: float) -> bool:
    """True once `predicate()` holds; tight poll so a sub-second milestone window is not slept through."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(_POLL_SECS)
    return predicate()


def kill_worker(pid: int) -> None:
    import psutil

    try:
        psutil.Process(pid).kill()
    except psutil.NoSuchProcess:
        pass


def spawn_safe_commit(root: Path, env_extra: dict) -> subprocess.Popen:
    env = {**os.environ, **_THREAD_CAPS, **env_extra}
    env.setdefault("COORDINATOR_SESSION_ID", str(uuid.uuid4()))
    argv = [_python(), str(_REPO_ROOT / "coordinator" / "bin" / "coordinator-safe-commit.py"), "kill drill commit", "--", *_PATHS]
    return subprocess.Popen(
        argv, cwd=str(root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=_NO_WINDOW
    )


def poll_status(root: Path, key: str, settle_secs: float, *, not_verdict: Optional[str] = None) -> dict:
    """`warm.request_status` for `key` from a FRESH `coordinator-invoke` process; repeats until the
    answer carries a `land_record.verdict` (other than `not_verdict`) or `settle_secs` pass.
    Returns the last parsed answer."""
    argv = [
        _python(), str(_REPO_ROOT / "coordinator" / "bin" / "coordinator-invoke.py"),
        "warm.request_status", json.dumps({"key": key}), "--repo", str(root), "--bare",
    ]
    env = {**os.environ, **_THREAD_CAPS}
    deadline = time.monotonic() + settle_secs
    answer: dict = {}
    while True:
        done = subprocess.run(argv, cwd=str(root), env=env, capture_output=True, text=True, creationflags=_NO_WINDOW)
        try:
            parsed = json.loads(done.stdout)
            answer = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            answer = {"unparsed_stdout": done.stdout[-300:], "stderr": done.stderr[-300:]}
        verdict = (answer.get("land_record") or {}).get("verdict")
        if (verdict and verdict != not_verdict) or time.monotonic() >= deadline:
            return answer
        time.sleep(1.0)


def render(answer: dict) -> str:
    """The one-line drill rendering of a poll answer."""
    land = answer.get("land_record") or {}
    verdict = land.get("verdict")
    retry = land.get("retry") or {}
    if verdict == "committed":
        return f"committed {land.get('sha') or ''}".rstrip()
    if verdict == "not_committed":
        return f"not_committed retry={retry.get('command')}" if retry.get("eligible") else "not_committed retry=<none: gate closed>"
    if verdict == "inconclusive":
        settles = retry.get("settles_on") or land.get("settles_on") or []
        suffix = "" if not retry.get("eligible") else " (retry unexpectedly eligible)"
        return f"inconclusive settles_on={','.join(settles)}{suffix}"
    return f"unresolved state={answer.get('state')} land_record={json.dumps(land, default=str)[:200]}"


def matches(case: str, line: str) -> bool:
    """True when `line` is the expected rendering for `case`."""
    if case == "committed":
        parts = line.split()
        return len(parts) == 2 and parts[0] == "committed" and len(parts[1]) == 40 and all(c in "0123456789abcdef" for c in parts[1])
    if case == "not_committed":
        return line.startswith("not_committed retry=") and "<none" not in line and not line.endswith("retry=None")
    return line == "inconclusive settles_on=worker_end,attributable_commit"


def run_case(case: str, args: argparse.Namespace, base: Path, claims: Path) -> "tuple[bool, str]":
    root = make_repo(base, case)
    head0 = _head(root)
    index_lock = root / ".git" / "index.lock"
    holds_lock = False
    if case != "committed":
        index_lock.write_text("", encoding="ascii")  # the commit's pre-ref index-lock step stays busy
        holds_lock = True
    before = _claims(claims)
    proc = spawn_safe_commit(root, {})
    worker_pid: Optional[int] = None
    suspended = False
    try:
        key, worker_pid = wait_for_claim(claims, before, proc, args.claim_timeout)
        if case == "committed":
            # Milestone: the ref moved (HEAD advanced) while the land record is still not `committed`.
            if not wait_for(lambda: _head(root) != head0, args.claim_timeout):
                return False, f"{case}: no commit landed within {args.claim_timeout}s"
            kill_worker(worker_pid)
            phase = land_phase(claims, key)
            if phase == "committed":
                return False, f"{case}: terminal mark already written before the kill (milestone window missed); re-run"
        else:
            # Milestone: the worker journaled `committing` and the ref cannot have moved (index lock held).
            if not wait_for(lambda: land_phase(claims, key) == "committing", args.claim_timeout):
                return False, f"{case}: land record never reached `committing` (phase={land_phase(claims, key)})"
            if _head(root) != head0:
                return False, f"{case}: the ref moved before the milestone"
            if case == "not_committed":
                kill_worker(worker_pid)
            else:
                import psutil

                psutil.Process(worker_pid).suspend()
                suspended = True
        if case != "inconclusive":
            try:
                proc.wait(timeout=args.wait)
            except subprocess.TimeoutExpired:
                pass
        print(f"[{case}] key {key}", file=sys.stderr)
        line = render(poll_status(root, key, args.settle))
        ok = matches(case, line)
        if case == "not_committed" and _head(root) != head0:
            return False, f"{case}: HEAD moved although the worker was killed pre-ref-update"
        if case == "inconclusive" and ok:
            kill_worker(worker_pid)  # the writer ends; the verdict must now settle
            suspended = False
            settled = poll_status(root, key, args.settle, not_verdict="inconclusive")
            verdict = (settled.get("land_record") or {}).get("verdict")
            moved = _head(root) != head0
            if verdict not in ("committed", "not_committed") or (verdict == "committed") != moved:
                return False, f"{line}; after the worker ended: {render(settled)} (HEAD moved={moved})"
            print(f"[{case}] settled after the worker ended: {render(settled)}", file=sys.stderr)
        return ok, line
    except DrillRefusal as exc:
        return False, f"{case}: {exc}"
    finally:
        if worker_pid is not None:
            try:
                import psutil

                if suspended:
                    psutil.Process(worker_pid).resume()
            except Exception:  # noqa: BLE001 -- best-effort cleanup
                pass
            if case == "inconclusive":
                kill_worker(worker_pid)
        if holds_lock:
            try:
                index_lock.unlink()
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="safe-commit-kill-drill",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--case", choices=_CASES, action="append", help="run only this case (repeatable); default all three")
    parser.add_argument("--engine-root", type=Path, default=None, help="engine clone whose dispatch-claims dir to watch (default: this clone)")
    parser.add_argument("--claim-timeout", type=float, default=60.0, help="seconds to wait for the worker claim")
    parser.add_argument("--wait", type=float, default=120.0, help="seconds to wait for the killed safe-commit to exit")
    parser.add_argument("--settle", type=float, default=30.0, help="seconds to re-poll warm.request_status for a verdict")
    parser.add_argument("--keep", action="store_true", help="keep the scratch repos")
    args = parser.parse_args(argv)
    try:
        base = scratch_base()
        claims = claim_dir(args.engine_root)
    except DrillRefusal as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    ensure_root_entry(base, "safe-commit-kill-drill")
    cases: list = args.case or list(_CASES)
    results: "list[tuple[bool, str]]" = []
    try:
        for case in cases:
            ok, line = run_case(case, args, base, claims)
            print(line if ok else f"MISMATCH [{case}] {line}")
            results.append((ok, line))
    finally:
        if not args.keep:
            import shutil

            shutil.rmtree(base, ignore_errors=True)
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
