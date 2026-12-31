#!/usr/bin/env python3
"""Install the Unreal Engine retrieval tier a cloud session can serve, and say whether it is ready.

Usage:
    rag_ue_retrieval_install.py --run     # install, in the order below
    rag_ue_retrieval_install.py --plan    # print the commands a run would execute; changes nothing
    rag_ue_retrieval_install.py --status  # print the last run's readiness; exit 0 only when ready
    rag_ue_retrieval_install.py --help

Anything else on the command line is refused (exit 2) before any state is touched.

One run at a time: `--run` holds an OS file lock from before its first step until it ends,
however it ends; a second `--run` while one is in flight is refused (exit 2) and changes
nothing. `--status` only reads. A run recorded in flight that no longer holds the lock
reads `interrupted`. A step that times out, or a run that is terminated, ends every process
the step started.

A run executes, from the UE addon checkout and in this order:
  1. reach       the addon's corpus downloader, dry run: retried until its release answers
  2. structural  the addon's hydrating install, light tier (structural index, no engine vector store)
  3. docs        the addon's corpus downloader, latest published docs set
  4. restart     the retrieval host's own restart verb, only when the running daemon does
                 not serve what was installed yet
  5. serving     the daemon's own engine status: the structural index is mounted and the
                 docs band is loaded

Every command is the addon's installer, downloader or daemon client, or the host's CLI.
Nothing here fetches a corpus asset itself, and the engine version is the one the addon
resolves. The addon's pre-boot install is the retrieval host installer's step, not this
script's. A step that fails is recorded with the line of its output that says why, and
the later steps still run.

Ready means `structural`, `docs` and `serving` all passed. The addon installer's exit 20
is a working, degraded install: the step is ready, the readiness file lists what the
release does not serve (`not_served`), and the same list is written into the cloud
orientation rule. A ready run with a failed step elsewhere is degraded too, and names
the step (`failed_steps`). This is bulk transfer (several GB): `cloud_setup.py` only ever
starts this script detached.

Cloud-only: refuses to run off a cloud host, so a local install is never touched.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_setup  # noqa: E402
import rag_work_target_index as worker  # noqa: E402

STATUS_PATH = worker.STATUS_PATH.with_name("rag-ue-retrieval-readiness.json")
LOG_PATH = worker.LOG_PATH.with_name("rag-ue-retrieval-install.log")
LOCK_PATH = STATUS_PATH.with_name("rag-ue-retrieval-install.lock")
ADDON_PACKAGE = f"{cloud_setup.RETRIEVAL_MODULE_PREFIX}_ue_addon"
ENGINE_VERSION_ENV = "COORDINATOR_UE_ENGINE_VERSION"
_VERSION_MARK = "ENGINE_VERSION="
#: external-constraint: the addon installer exits 20 (its `EXIT_PARTIAL_INSTALL`) for an install
#: that landed everything the release supplies but not the whole requested tier. That is a
#: working, degraded install: never retried, never a failure. Every other non-zero exit fails.
PARTIAL_INSTALL_EXIT = 20
SERVED_EXIT_CODES = {"structural": (0, PARTIAL_INSTALL_EXIT)}
#: external-constraint: the addon installer's receipt, written at its checkout root; `not_served`
#: is present only for a partial install.
ADDON_RECEIPT = "setup-state.json"
#: external-constraint: the retrieval host's engine status tool, by its two names. `engine_structural_boot_loaded`
#: is true when the live daemon mounted an engine structural index; the docs band's row is
#: `collection_loaded` when its store is open. A booting daemon answers `verdict: warming`.
#: trap: `engine_queryable`, and the addon's `verify_live` checks built on it, need the engine
#: vector store, which the light tier never installs; they read a working light install as broken.
ENGINE_STATUS_TOOLS = ("engine_domain_status", "status")
_STATUS_MARK = "ENGINE_STATUS="
STRUCTURAL_SERVED_FIELD = "engine_structural_boot_loaded"
DOCS_BAND = "ue_docs"
#: One attempt per `BUNDLE_PULL_RETRY_S`: a restarted daemon warms for minutes on a loaded box.
SERVING_ATTEMPTS = 10
#: The steps a ready verdict rests on; a failure elsewhere degrades it.
REQUIRED_STEPS = ("structural", "docs", "serving")
#: Longest the restart waits for a work-target indexing run to finish before going ahead.
RESTART_WAIT_S = 900.0
RESTART_POLL_S = 15.0
#: A queued run that holds no lock yet is still starting while its readiness file is younger than this.
QUEUED_GRACE_S = 60.0
LOCK_ATTEMPTS = 10
LOCK_RETRY_S = 0.1
_IN_FLIGHT = {"queued", "running"}
_STEP_OUTPUT_MAX_BYTES = 256 * 1024
_REASON_MAX_CHARS = 300
_REASON_MARKS = (
    "VERDICT:", "Error:", "Conflict:", "Exception:", "ERROR", "error:", "REFUSING", "refusing",
    "timed out", "could not start",
)


def engine_version_probe_source() -> str:
    return (
        f"from {ADDON_PACKAGE}_scripts.ops.install.wrappers import resolve_engine_version\n"
        f"print({_VERSION_MARK!r} + resolve_engine_version(''))\n"
    )


def serving_probe_source() -> str:
    """Ask the running daemon for its engine status through the addon's own client, by the name that client's server lists."""
    return (
        "import json\n"
        f"from {ADDON_PACKAGE}.doctor_probes._host_mcp import mcp_call_tool, mcp_list_tools\n"
        f"from {ADDON_PACKAGE}.doctor_probes._shared import _resolve_http_port\n"
        f"from {ADDON_PACKAGE}.verify_live import _make_daemon_ctx\n"
        "port = _resolve_http_port(_make_daemon_ctx(None))\n"
        "listed = {tool['name'] for tool in mcp_list_tools(port)['tools']}\n"
        f"name = next((name for name in {ENGINE_STATUS_TOOLS!r} if name in listed), {ENGINE_STATUS_TOOLS[0]!r})\n"
        "answer = mcp_call_tool(port, name, arguments={})\n"
        f"print({_STATUS_MARK!r} + json.dumps(answer))\n"
    )


def parse_engine_version(stdout: str) -> str | None:
    for line in reversed(stdout.splitlines()):
        if line.startswith(_VERSION_MARK):
            return line[len(_VERSION_MARK):].strip() or None
    return None


def engine_version(addon_root: str) -> str | None:
    """The engine version to hydrate: `ENGINE_VERSION_ENV` when set, else the addon's own resolver."""
    override = os.environ.get(ENGINE_VERSION_ENV, "").strip()
    if override:
        return override
    try:
        out = subprocess.run(
            [sys.executable, "-c", engine_version_probe_source()], cwd=addon_root, capture_output=True,
            text=True, timeout=worker.PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_engine_version(out.stdout) if out.returncode == 0 else None


def plan(addon_root: str, rag_root: str | None, version: str | None) -> list[dict]:
    """The ordered steps of a run: `{"name", "argv"}`, or `{"name", "error"}` for one that cannot be built."""
    steps: list[dict] = []
    if version:
        docs = [sys.executable, "-m", f"{ADDON_PACKAGE}_scripts.ops.corpus.download",
                "--engine-version", version, "--docs-tag", "latest"]
        # trap: boot starts this before the egress proxy authenticates GitHub, where a private
        # release answers 403/404; the dry run is retried until the release resolves.
        steps.append({"name": "reach", "argv": [*docs, "--dry-run"], "attempts": worker.BUNDLE_PULL_ATTEMPTS})
        steps.append({"name": "structural", "argv": [
            sys.executable, f"{ADDON_PACKAGE}_scripts/agent-consumer-install.py",
            "--engine-version", version, "--structural-only"]})
        steps.append({"name": "docs", "argv": docs})
    else:
        unresolved = f"the addon resolved no engine version; set {ENGINE_VERSION_ENV}"
        steps.extend({"name": name, "error": unresolved} for name in ("reach", "structural", "docs"))
    if rag_root:
        steps.append({"name": "restart", "argv": [
            sys.executable, str(Path(rag_root) / f"{cloud_setup.RETRIEVAL_MODULE_PREFIX}_cli.py"),
            "session-restart", "--reason", "serve the UE addon corpus after cloud hydration"]})
    else:
        steps.append({"name": "restart", "error": "no retrieval host checkout; restart its daemon by hand"})
    steps.append({"name": "serving", "argv": [sys.executable, "-c", serving_probe_source()],
                  "attempts": SERVING_ATTEMPTS})
    return steps


def read_status(path: Path | None = None) -> dict | None:
    return worker.read_status(path or STATUS_PATH)


def write_status(status: dict, path: Path | None = None) -> None:
    path = path or STATUS_PATH
    status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    steps = status.get("steps") or {}
    states = {name: step.get("state") for name, step in steps.items()}
    if not states:
        status["verdict"] = status.get("verdict") or "not_ready"
    elif set(states.values()) & _IN_FLIGHT:
        status["verdict"] = "installing"
    else:
        ready = all(states.get(name) == "ready" for name in REQUIRED_STEPS)
        failed = sorted(name for name, state in states.items() if state != "ready")
        status["verdict"] = "ready" if ready else "not_ready"
        status["failed_steps"] = failed
        status["degraded"] = ready and bool(failed or status.get("not_served"))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(status, indent=2), encoding="utf-8", newline="\n")
    tmp.replace(path)


def _finished_summary(previous: dict | None) -> dict | None:
    """The last finished run a new one is about to overwrite, so `--status` can still report it."""
    if not previous:
        return None
    if previous.get("finished_at"):
        return {key: previous[key] for key in
                ("verdict", "finished_at", "degraded", "not_served", "failed_steps") if key in previous}
    return previous.get("last_finished")


def initial_status(addon_root: str, rag_root: str | None, steps: list[dict], previous: dict | None = None) -> dict:
    status = {
        "addon_root": addon_root,
        "rag_root": rag_root,
        "log": str(LOG_PATH),
        "remedy": f"{sys.executable} {Path(__file__).resolve()} --run",
        "steps": {
            step["name"]: (
                {"state": "failed", "reason": step["error"]}
                if "error" in step
                else {"state": "queued", "argv": step["argv"]}
            )
            for step in steps
        },
    }
    last = _finished_summary(previous)
    if last:
        status["last_finished"] = last
    return status


def reported_status(path: Path | None = None) -> dict | None:
    """The readiness file as `--status` reports it. A run recorded in flight that does not hold
    the lock did not finish: it reads `interrupted`, and nothing is rewritten. One still queued
    gets the starter grace first."""
    path = path or STATUS_PATH
    status = read_status(path)
    if not status or status.get("verdict") != "installing" or lock_holder() is not None:
        return status
    if "pid" in status:
        latest = read_status(path)
        if latest and latest.get("verdict") != "installing":
            return latest
        reason = f"the run (pid {status['pid']}) ended before it finished; nothing is installing"
    else:
        if _age_s(path) < QUEUED_GRACE_S:
            return status
        reason = f"the queued run never started; nothing is installing (log: {status.get('log')})"
    steps = {
        name: ({**step, "state": "interrupted"} if step.get("state") in _IN_FLIGHT else step)
        for name, step in (status.get("steps") or {}).items()
    }
    return {
        **status, "steps": steps, "verdict": "interrupted",
        "reason": reason,
    }


def not_served(addon_root: str) -> list[str]:
    """What the addon's installer recorded as not served by its last install; empty when it
    recorded a whole install or left no readable receipt."""
    try:
        receipt = json.loads((Path(addon_root) / ADDON_RECEIPT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = receipt.get("not_served") if isinstance(receipt, dict) else None
    return [str(entry) for entry in entries] if isinstance(entries, list) else []


def blocked_status(reasons: list[str]) -> dict:
    """The readiness of a container that needs UE retrieval and has no addon checkout to install it from."""
    return {
        "verdict": "blocked",
        "needed_because": reasons,
        "reason": f"no {cloud_setup.RETRIEVAL_UE_ADDON_SLUG} checkout is on this box",
        "remedy": f"add the {cloud_setup.RETRIEVAL_UE_ADDON_SLUG} repository to the session, then run "
                  f"{sys.executable} {Path(__file__).resolve()} --run",
        "steps": {},
    }


def failure_reason(output: str) -> str:
    """The line of a failed step's output that says why: its last verdict or error line, joined
    to the detail under it when that line ends in a colon; else its last line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for index in range(len(lines) - 1, -1, -1):
        if any(mark in lines[index] for mark in _REASON_MARKS):
            reason = lines[index]
            if reason.endswith(":") and index + 1 < len(lines):
                reason = f"{reason} {lines[index + 1]}"
            return reason[:_REASON_MAX_CHARS]
    return (lines[-1] if lines else "the step wrote no output")[:_REASON_MAX_CHARS]


def serving_problem(output: str) -> str | None:
    """None when the daemon's engine status shows the structural index and docs band served; else why not."""
    line = next((ln for ln in reversed(output.splitlines()) if ln.startswith(_STATUS_MARK)), None)
    try:
        answer = json.loads(line[len(_STATUS_MARK):]) if line else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        return f"the daemon gave no engine status: {failure_reason(output)}"[:_REASON_MAX_CHARS]
    status = answer if STRUCTURAL_SERVED_FIELD in answer else answer.get("data")
    if not isinstance(status, dict) or STRUCTURAL_SERVED_FIELD not in status:
        return f"the daemon answered {answer.get('verdict')}: {answer.get('hint')}"[:_REASON_MAX_CHARS]
    if status[STRUCTURAL_SERVED_FIELD] is not True:
        return "the running daemon has no engine structural index mounted"
    bands = {band.get("band_name"): band for band in status.get("bands") or [] if isinstance(band, dict)}
    if not (bands.get(DOCS_BAND) or {}).get("collection_loaded"):
        return f"the running daemon does not serve the {DOCS_BAND} band"
    return None


def _run_step(step: dict, addon_root: str, log) -> tuple[int, str]:
    """Run one step with its output appended to the log; returns its exit code and that output."""
    log.write(f"\n$ {' '.join(step['argv'])}\n".encode())
    log.flush()
    start = log.tell()
    try:
        rc = worker.run_tree(step["argv"], log, cwd=addon_root)
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {worker.RUN_TIMEOUT_S:.0f}s\n".encode())
        rc = worker._TIMEOUT_RC
    except OSError as exc:
        log.write(f"could not start: {exc}\n".encode())
        rc = 127
    log.flush()
    try:
        with open(log.name, "rb") as written:
            end = written.seek(0, os.SEEK_END)
            # The tail: `failure_reason` reads the last error line.
            written.seek(max(start, end - _STEP_OUTPUT_MAX_BYTES))
            output = written.read(_STEP_OUTPUT_MAX_BYTES).decode("utf-8", errors="replace")
    except OSError:
        output = ""
    return rc, output


def _run_structural(step: dict, addon_root: str, log, sleep) -> tuple[int, str]:
    """trap: the addon's installer runs `uv pip install` into the interpreter it is given before it
    downloads anything, so this step never overlaps another install into that interpreter."""
    _wait_for_write_profile(sleep)
    with cloud_setup.interpreter_install_lock(worker.RUN_TIMEOUT_S, sleep=sleep) as held:
        if not held:
            return worker._TIMEOUT_RC, "ERROR: another install held the retrieval interpreter throughout"
        return _run_step(step, addon_root, log)


def _wait_for_indexing(sleep=time.sleep, clock=time.monotonic) -> float:
    """trap: restarting the daemon under a work-target indexing run fails that run, so the
    restart waits (bounded) while the indexing readiness file says one is in flight."""
    started = clock()
    while clock() - started < RESTART_WAIT_S:
        indexing = worker.read_status()
        if not indexing or indexing.get("verdict") != "indexing":
            break
        sleep(RESTART_POLL_S)
    return round(clock() - started, 1)


def _wait_for_exit(pid: int, sleep=time.sleep, clock=time.monotonic) -> float:
    """trap: a retrieval host install `cloud_setup` moved to the background is still writing the
    interpreter the addon installs into; the run waits (bounded) for that process to end."""
    started = clock()
    while clock() - started < cloud_setup.RAG_INSTALL_TIMEOUT_S and cloud_setup._pid_alive(pid):
        sleep(RESTART_POLL_S)
    return round(clock() - started, 1)


def _wait_for_write_profile(sleep=time.sleep, clock=time.monotonic) -> float:
    """The work-target worker installs its write profile into the interpreter the structural step
    installs into; the profile goes first (bounded), so a long download never holds up indexing."""
    started = clock()
    while clock() - started < worker.RUN_TIMEOUT_S:
        indexing = worker.read_status()
        if not indexing or indexing.get("verdict") != "indexing" or indexing.get("phase") not in (None, "write_profile"):
            break
        if "pid" in indexing:
            if not cloud_setup._pid_alive(indexing["pid"]):
                break
        elif _age_s(worker.STATUS_PATH) >= QUEUED_GRACE_S:
            break
        sleep(RESTART_POLL_S)
    return round(clock() - started, 1)


def _age_s(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return 0.0


def lock_holder() -> int | None:
    """None when no run holds the lock; else the pid the readiness file names, 0 when it names none."""
    fd = cloud_setup.try_file_lock(LOCK_PATH)
    if fd is not None:
        cloud_setup.release_file_lock(fd)
        return None
    pid = (read_status() or {}).get("pid")
    return pid if isinstance(pid, int) else 0


def acquire_lock(sleep=time.sleep) -> int | None:
    """The single-flight lock's descriptor, held until released or this process ends; None when a
    live run holds it. trap: `lock_holder` takes the lock for an instant to probe it, so one refusal
    is not a run in flight."""
    for attempt in range(LOCK_ATTEMPTS):
        if attempt:
            sleep(LOCK_RETRY_S)
        fd = cloud_setup.try_file_lock(LOCK_PATH)
        if fd is not None:
            return fd
    return None


def run(addon_root: str, rag_root: str | None, *, sleep=time.sleep) -> dict:
    previous = read_status() or {}
    steps = plan(addon_root, rag_root, engine_version(addon_root))
    status = initial_status(addon_root, rag_root, steps, previous)
    status["pid"] = os.getpid()
    status["needed_because"] = previous.get("needed_because") or [
        f"{cloud_setup.RETRIEVAL_UE_ADDON_SLUG} is on this box"
    ]
    write_status(status)
    host_install = previous.get("after_pid")
    if isinstance(host_install, int) and cloud_setup._pid_alive(host_install):
        status["waited_for_host_install_s"] = _wait_for_exit(host_install, sleep)
        write_status(status)
    by_name = {step["name"]: step for step in steps}
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "ab") as log:
        for step in steps:
            name = step["name"]
            entry = status["steps"][name]
            if entry["state"] != "queued":
                continue
            if name == "restart":
                landed = [n for n in ("structural", "docs") if status["steps"][n]["state"] == "ready"]
                if not landed:
                    entry.update(state="failed", reason="nothing landed to serve; see the earlier steps")
                    write_status(status)
                    continue
                not_serving = serving_problem(_run_step(by_name["serving"], addon_root, log)[1])
                if not_serving is None:
                    entry.update(state="ready", skipped="the running daemon already serves the install")
                    write_status(status)
                    continue
                entry["because"] = not_serving
                entry["waited_for_indexing_s"] = _wait_for_indexing(sleep)
            entry["state"] = "running"
            write_status(status)
            started = time.monotonic()
            accepted = SERVED_EXIT_CODES.get(name, (0,))
            for attempt in range(step.get("attempts", 1)):
                if attempt:
                    sleep(worker.BUNDLE_PULL_RETRY_S)
                if name == "structural":
                    rc, output = _run_structural(step, addon_root, log, sleep)
                else:
                    rc, output = _run_step(step, addon_root, log)
                problem = serving_problem(output) if name == "serving" else None
                served = rc in accepted and problem is None
                if served:
                    break
            entry.update(state="ready" if served else "failed", rc=rc,
                         elapsed_s=round(time.monotonic() - started, 1))
            if not served:
                entry["reason"] = problem or failure_reason(output)
            if name == "structural" and served:
                missing = not_served(addon_root)
                if rc == PARTIAL_INSTALL_EXIT or missing:
                    entry["degraded"] = True
                    status["not_served"] = missing
            write_status(status)
    status["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_status(status)
    cloud_setup.refresh_ue_orientation(
        status["needed_because"], Path(__file__).resolve(), status.get("not_served")
    )
    return status


def _started_from_a_test() -> bool:
    """trap: a run started by a test would install into the box's live addon data and restart its
    shared daemon; the retrieval host's restart verb refuses on the same signal."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _exit_on_terminate() -> None:
    """A terminated run unwinds like an interrupted one: its step's processes end, then its lock."""

    def _unwind(*_args):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sys.exit(143)

    try:
        signal.signal(signal.SIGTERM, _unwind)
    except ValueError:
        pass


def main(argv: list[str]) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv == ["--status"]:
        status = reported_status()
        print(json.dumps(status, indent=2) if status else f"no readiness file at {STATUS_PATH}")
        return 0 if status and status.get("verdict") == "ready" else 1
    if argv not in (["--run"], ["--plan"]):
        print(f"[rag_ue_retrieval_install] refusing: unrecognised arguments {argv}; see --help", file=sys.stderr)
        return 2
    ok, reason = cloud_setup.host_precondition_met()
    if not ok:
        print(f"[rag_ue_retrieval_install] refusing: {reason}")
        return 2
    # invariant: the same resolution `cloud_setup` starts this script on, mounted checkouts included.
    addon_root = cloud_setup.ue_addon_checkout(cloud_setup.Report())
    if addon_root is None:
        print(f"[rag_ue_retrieval_install] nothing to do: no {cloud_setup.RETRIEVAL_UE_ADDON_SLUG} checkout")
        return 2
    rag_root = cloud_setup.locate_existing_checkout(cloud_setup.RETRIEVAL_REPO_SLUG)
    rag_root = str(rag_root) if rag_root else None
    if argv == ["--plan"]:
        steps = plan(str(addon_root), rag_root, engine_version(str(addon_root)))
        print(json.dumps({"cwd": str(addon_root), "steps": steps}, indent=2))
        return 0
    if _started_from_a_test():
        print("[rag_ue_retrieval_install] refusing: started from a test run; nothing was changed", file=sys.stderr)
        return 2
    lock = acquire_lock()
    if lock is None:
        holder = lock_holder()
        print(f"[rag_ue_retrieval_install] refusing: a run is in flight (pid {holder or 'not yet recorded'}, "
              f"lock {LOCK_PATH}); nothing was changed", file=sys.stderr)
        return 2
    try:
        _exit_on_terminate()
        status = run(str(addon_root), rag_root)
    finally:
        cloud_setup.release_file_lock(lock)
    print(json.dumps(status, indent=2))
    return 0 if status["verdict"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
