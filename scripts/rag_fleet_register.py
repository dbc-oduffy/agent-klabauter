#!/usr/bin/env python3
"""Detached worker: register every fleet repo with example-retrieval-repo, start its index, install the
symbol extractor into each target interpreter that lacks it.

Usage: rag_fleet_register.py <plan.json>

The plan is `coordinator_core.install.rag_fleet_registration.registration_plan(...)` plus
`status_path` and `log_path`. Every example-retrieval-repo call goes through example-retrieval-repo's own CLI under its
pinned interpreter; this worker never writes rag's store. Progress lands in the readiness JSON at
`status_path` (verdict: indexing | ready | not_ready). Only a box whose plan says `index_host`
indexes; any other pulls published bundles. Bulk background work, started only by setup.py.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

RUN_TIMEOUT_S = 3600.0
PROBE_TIMEOUT_S = 30.0
_TIMEOUT_RC = 124
_PULL_NO_BUNDLE = 3
_READY_STATES = {"ready", "pull-only", "unpublished"}
_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def write_status(status: dict, path: Path) -> None:
    status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    states = {t.get("state") for t in status["targets"].values()}
    if status.get("phase") != "done":
        status["verdict"] = "indexing"
    elif states <= _READY_STATES and status.get("extractor", {}).get("rc", 0) == 0:
        status["verdict"] = "ready"
    else:
        status["verdict"] = "not_ready"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(status, indent=2), encoding="utf-8", newline="\n")
    tmp.replace(path)


def _end_child(proc) -> None:
    from coordinator_core.ops import engine_children

    if not engine_children.end_tree(proc) and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        pass


def _run(argv: list[str], log, cwd: str | None = None, owner: str | None = None,
         env: dict[str, str] | None = None) -> int:
    """Run `argv` as a child recorded under `owner` (so a reap finds it); whatever it leaves running is killed."""
    from coordinator_core.ops import engine_children

    log.write(f"\n$ {' '.join(argv)}\n".encode())
    log.flush()
    try:
        proc = engine_children.spawn_recorded(
            argv, owner, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            cwd=cwd, keep_tree=True, env=env, **_NO_CONSOLE,
        )
        try:
            return proc.wait(timeout=RUN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            log.write(f"timed out after {RUN_TIMEOUT_S:.0f}s\n".encode())
            log.flush()
            return _TIMEOUT_RC
        finally:
            _end_child(proc)
    except OSError as exc:
        log.write(f"spawn failed: {exc!r}\n".encode())
        log.flush()
        return 127


_KIND_MARK = "KIND="


def kind_probe_source(module_prefix: str) -> str:
    """The host's own detect-and-cross-check, as `index --non-interactive` runs it.

    trap: the host detects AFTER addon discovery; a bare `detect()` answers `python` for a repo an
    addon's detector calls `unreal`, and the host then refuses the `--kind` it was handed.
    """
    return (
        "import sys\n"
        "from pathlib import Path\n"
        f"from {module_prefix}_core.project_type import PROJECT_TYPES, detect\n"
        "try:\n"
        f"    from {module_prefix}_core.addon_discovery import discover_addons\n"
        f"    from {module_prefix}_mcp.graph.schema import SCHEMA_VERSION\n"
        "    discover_addons(project_root=sys.argv[1], graph_schema_version=SCHEMA_VERSION)\n"
        "except Exception as exc:\n"
        "    print(f'addon discovery failed: {exc!r}', file=sys.stderr)\n"
        "kind = detect(Path(sys.argv[1]))\n"
        f"print('{_KIND_MARK}' + (kind if kind in PROJECT_TYPES else ''))\n"
    )


def parse_kind(stdout: str) -> str | None:
    """The kind on the probe's marker line; None when it printed none."""
    for line in reversed(stdout.splitlines()):
        if line.startswith(_KIND_MARK):
            return line[len(_KIND_MARK):].strip() or None
    return None


def kind_mode_args(kind: str | None) -> list[str]:
    """How `index` is told the kind. An undetected kind is never guessed: the host then detects it itself.

    invariant: never `--kind-force` — the host persists a forced kind as an operator assertion.
    """
    return ["--kind", kind, "--non-interactive"] if kind else ["--strict"]


def detect_kind(interpreter: str, rag_root: str, root: str, module_prefix: str, log=None) -> str | None:
    """The kind the host detects for `root`; None when the probe cannot say."""
    try:
        out = subprocess.run(
            [interpreter, "-c", kind_probe_source(module_prefix), root], cwd=rag_root,
            capture_output=True, text=True, timeout=PROBE_TIMEOUT_S, **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = repr(exc)
    else:
        kind = parse_kind(out.stdout) if out.returncode == 0 else None
        if kind is not None:
            return kind
        failure = out.stderr.strip()[-500:]
    if log is not None:
        log.write(f"detect_kind failed for {root}: {failure}\n".encode())
        log.flush()
    return None


def _owner_repo(root: str) -> str | None:
    """`owner/name` of `root`'s GitHub `origin`, or None when it has none."""
    try:
        out = subprocess.run(
            ["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True,
            timeout=PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL, **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"github\.com[:/]+([^/]+)/(.+?)(?:\.git)?/?$", out.stdout.strip())
    return f"{match.group(1)}/{match.group(2)}" if out.returncode == 0 and match else None


def pull_argv(plan: dict, root: str, owner_repo: str) -> list[str]:
    """`pull-repo-bundle` argv for `root` under the plan's pinned example-retrieval-repo interpreter."""
    return [plan["interpreter"], str(Path(plan["rag_root"]) / "project_rag_cli.py"), "pull-repo-bundle",
            "--project-root", root, "--repo", owner_repo, "--no-scratch"]


def _pull_only(plan: dict, entry: dict, log, owner: str | None) -> int:
    """Land the published index bundle instead of indexing; sets the entry state, returns the rc."""
    owner_repo = _owner_repo(entry["root"])
    rc = _PULL_NO_BUNDLE if owner_repo is None else _run(pull_argv(plan, entry["root"], owner_repo), log, owner=owner)
    if rc == 0:
        entry["state"] = "pull-only"
    elif rc == _PULL_NO_BUNDLE:
        entry["state"] = "unpublished"
    else:
        entry["state"] = "failed"
    return rc


def _owner_key() -> str:
    from coordinator_core.ops import engine_children

    pid = os.getpid()
    birth = engine_children.process_birth(pid)
    return f"{pid}:{birth:.3f}" if birth is not None else f"{pid}:0"


def _install_term_handler():
    """SIGTERM (SIGBREAK on Windows) raises SystemExit so `run`'s finally reaps; returns a restore callable."""
    saved = {}

    def _handler(signum, _frame):
        raise SystemExit(128 + signum)

    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            saved[sig] = signal.signal(sig, _handler)
        except ValueError:
            return lambda: None

    def restore():
        for sig, old in saved.items():
            signal.signal(sig, old)

    return restore


def has_symbol_extract(interpreter: str) -> bool:
    """Whether `interpreter` itself can find `symbol_extract`; unprobeable counts as lacking it.

    `-E` and the dropped '' path entry keep an inherited PYTHONPATH and the working directory
    from answering for the interpreter; user site-packages stays visible.
    """
    probe = (
        "import sys;sys.path[:]=[p for p in sys.path if p];import importlib.util as u;"
        "sys.exit(0 if u.find_spec('symbol_extract') else 1)"
    )
    try:
        return subprocess.run(
            [interpreter, "-E", "-c", probe], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=PROBE_TIMEOUT_S, **_NO_CONSOLE,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def install_extractor(argvs: list[list[str]], log, owner: str | None = None) -> dict:
    """Run each install whose interpreter (`argv[0]`) lacks the package; `rc` is the first failure."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result: dict = {"rc": 0, "targets": {}}
    for argv in argvs:
        if has_symbol_extract(argv[0]):
            result["targets"][argv[0]] = {"state": "present"}
            continue
        rc = _run(argv, log, owner=owner, env=env)
        result["targets"][argv[0]] = {"state": "installed" if rc == 0 else "failed", "rc": rc}
        result["rc"] = result["rc"] or rc
    return result


def run(plan: dict) -> dict:
    """Register, then index (index host) or pull published bundles (any other box), one runner per plan.

    Takes `runner.lock` beside the status file first; a live holder makes this a no-op returning
    verdict `joined`. Every child is recorded under this runner's owner and reaped on any exit.
    """
    from coordinator_core.install import rag_fleet_registration as reg
    from coordinator_core.ops import engine_children

    status_path = Path(plan["status_path"])
    work_dir = status_path.parent
    owner = _owner_key()
    if not reg.acquire_runner_lock(work_dir, owner):
        holder = reg.live_runner(work_dir)
        print(f"[rag_fleet_register] joined live runner {holder}", file=sys.stderr)
        return {"verdict": "joined", "joined_pid": holder}
    restore = _install_term_handler()
    try:
        return _run_locked(plan, owner)
    finally:
        engine_children.reap_owner(owner)
        reg.release_runner_lock(work_dir)
        restore()


def _run_locked(plan: dict, owner: str) -> dict:
    status_path = Path(plan["status_path"])
    log_path = Path(plan.get("log_path") or status_path.with_name("worker.log"))
    index_host = bool(plan.get("index_host", False))
    status = {
        "rag_root": plan["rag_root"],
        "log": str(log_path),
        "pid": os.getpid(),
        "phase": "register",
        "targets": {slug: {"root": root, "state": "queued"} for slug, root in plan["roots"].items()},
    }
    write_status(status, status_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        for slug, entry in status["targets"].items():
            started = time.monotonic()
            entry["state"] = "registering"
            write_status(status, status_path)
            rc = _run(plan["register_argv"][slug], log, owner=owner)
            entry["registered"] = rc == 0
            if rc != 0:
                entry.update(state="failed", rc=rc, reason="register-only failed; see log")
                write_status(status, status_path)
                continue
            entry["state"] = "indexing" if index_host else "pulling"
            write_status(status, status_path)
            if index_host:
                argv = list(plan["index_argv"][slug])
                if plan.get("index_needs_kind"):
                    kind = detect_kind(plan["interpreter"], plan["rag_root"], entry["root"], plan["module_prefix"], log)
                    argv = [arg for arg in argv if arg != "--non-interactive"] + kind_mode_args(kind)
                rc = _run(argv, log, owner=owner)
                entry["state"] = "ready" if rc == 0 else "failed"
            else:
                rc = _pull_only(plan, entry, log, owner)
            entry.update(rc=rc, elapsed_s=round(time.monotonic() - started, 1))
            write_status(status, status_path)
        extractor = plan.get("extractor_argvs")
        if extractor:
            status["phase"] = "extractor"
            write_status(status, status_path)
            status["extractor"] = install_extractor(extractor, log, owner=owner)
        status["phase"] = "done"
        write_status(status, status_path)
    return status


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: rag_fleet_register.py <plan.json>", file=sys.stderr)
        return 2
    try:
        plan = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[rag_fleet_register] unreadable plan {argv[0]}: {exc}", file=sys.stderr)
        return 2
    return 0 if run(plan)["verdict"] in ("ready", "joined") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
