#!/usr/bin/env python3
"""Make example-retrieval-repo ready for a cloud session's work-target repos, and say whether it is.

Usage:
    rag_work_target_index.py [KEYS]   # pull; KEYS = "repos.a" or "repos.a,repos.b"
    rag_work_target_index.py --session-start
                                      # the SessionStart hook: pull what is missing, wait for it
    rag_work_target_index.py --status # print the readiness file; exit 0 only when ready
    rag_work_target_index.py --help

Anything else on the command line, a key that is not `repos.<name>` or one that names no
checkout is refused (exit 2) before the readiness file is touched.

KEYS defaults to every repo still owed an index (`unfinished_keys`). Each key resolves to a
mounted checkout by the fleet `repos.<name>` convention, else through the machine-local registry.

Per target: pull the repo's published index and register the root, with the packages the read
profile already has. A failed pull is retried, then reported as failed; it is never answered
with a local build. Only a repo that publishes no index at all, and that was asked for (KEYS, or
the session focus when none is given), gets the structural (Layer 1) pass, which first installs
Example-retrieval-repo's `write` profile. That is bulk transfer: `cloud_setup.py` only ever starts this
script detached.

`--session-start` runs before the session's first turn, the first moment with GitHub access.
It ends by SESSION_START_LIMIT_S, exits 0 whatever happens, says nothing when nothing is
missing, and never builds. Runs take turns: the second finds the first one's work done.

Cloud-only: refuses to run off a cloud host, so a local install is never touched.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_setup  # noqa: E402
import rag_fleet_register  # noqa: E402

sys.path.insert(1, str(Path(__file__).resolve().parent.parent))
from coordinator_core import machine_local_spawn  # noqa: E402

STATUS_PATH = Path("/root/rag-work-target-readiness.json")
LOG_PATH = Path("/root/rag-work-target-index.log")
WRITE_PROFILE_MODULES = ("torch", "sentence_transformers", "transformers", "einops")
#: Structural producers that need no SCIP build and no embed model (cloud-fleet-index
#: skill, Step 3 "lite pass").
LITE_PRODUCERS = (
    "structural_index_lite_python,structural_index_treesitter,structural_index_typescript,"
    "doc_links_producer"
)


def parse_targets(raw: str | None) -> list[str]:
    """`repos.a` or `repos.a,repos.b` -> ordered, de-duplicated keys."""
    seen: list[str] = []
    for part in (raw or "").split(","):
        key = part.strip()
        if key and key not in seen:
            seen.append(key)
    return seen


_KEY_RE = re.compile(r"repos\.[A-Za-z0-9_.]+")


def malformed_targets(keys: list[str]) -> list[str]:
    return [key for key in keys if not _KEY_RE.fullmatch(key)]


def _registry_root(key: str) -> str | None:
    """`key` as the machine-local registry holds it: the read a session's own `machine-local get` makes."""
    try:
        out = machine_local_spawn.run_bounded([*cloud_setup._machine_local_argv(), "get", key])
    except OSError:
        return None
    if out is None:
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and value and Path(value).is_dir() else None


def resolve_roots(keys: list[str], known: dict[str, str] | None = None) -> dict[str, str | None]:
    """Each key's checkout path: `known`, else a mounted checkout, else the registry; None when none answers."""
    mounted = {k: str(v) for k, v in cloud_setup.mounted_sibling_checkouts().items()}
    mounted.update(known or {})
    return {key: mounted.get(key) or _registry_root(key) for key in keys}


def read_status(path: Path | None = None) -> dict | None:
    try:
        return json.loads((path or STATUS_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def unfinished_keys() -> list[str]:
    """Every repo still owed an index: recorded as anything but settled, or mounted and unrecorded.

    A repo another live run is building is not owed; one whose run died is.
    """
    targets = (read_status() or {}).get("targets") or {}
    settled = {"ready", cloud_setup.INDEX_NOT_PUBLISHED}
    owed = [
        key for key, entry in targets.items()
        if entry.get("state") not in settled
        and not (entry.get("state") == "indexing" and entry.get("pid") and cloud_setup._pid_alive(entry["pid"]))
    ]
    recorded = {entry.get("root") for entry in targets.values()}
    return owed + [
        key for key, root in cloud_setup.mounted_sibling_checkouts().items()
        if key not in targets and str(root) not in recorded and cloud_setup._github_owner_repo(root)
    ]


@contextlib.contextmanager
def _exclusive(name: str = "pull"):
    """Hold the `name` lock, or yield False once `_time_left()` is spent waiting for it."""
    path = STATUS_PATH.with_suffix(f".{name}.lock")
    fd = cloud_setup.try_file_lock(path)
    waited_from = time.monotonic()
    while fd is None and _time_left() and time.monotonic() - waited_from < RUN_TIMEOUT_S:
        time.sleep(0.2)
        fd = cloud_setup.try_file_lock(path)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            cloud_setup.release_file_lock(fd)


def write_status(status: dict, path: Path | None = None) -> None:
    path = path or STATUS_PATH
    status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    targets = status.get("targets") or {}
    states = {t.get("state") for t in targets.values()}
    if not targets:
        status["verdict"] = "no_targets"
    elif states <= {"ready", cloud_setup.INDEX_NOT_PUBLISHED}:
        status["verdict"] = "ready"
    elif states & {"queued", "indexing"}:
        status["verdict"] = "indexing"
    else:
        status["verdict"] = "not_ready"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(status, indent=2), encoding="utf-8", newline="\n")
    tmp.replace(path)


def initial_status(roots: dict[str, str | None], rag_root: str) -> dict:
    return {
        "rag_root": rag_root,
        "log": str(LOG_PATH),
        "remedy": f"{sys.executable} {Path(__file__).resolve()}",
        "targets": {
            key: {"root": root, "state": "queued" if root else "unresolved"}
            for key, root in roots.items()
        },
    }


#: Ceiling for one logged step (bundle pull, pip install of the write profile); a hung egress
#: proxy otherwise leaves the worker status at "indexing" forever. Probes use PROBE_TIMEOUT_S.
RUN_TIMEOUT_S = 1800.0
PROBE_TIMEOUT_S = 30.0
KILL_WAIT_S = 5.0
_TIMEOUT_RC = 124


def _kill_tree(proc: subprocess.Popen) -> None:
    """End `proc` and everything it started, and wait (bounded) for the group to be gone."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL, timeout=PROBE_TIMEOUT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # popup-intentional-last-resort: cloud-only script
        proc.kill()
        proc.wait(timeout=KILL_WAIT_S)
        return
    deadline = time.monotonic() + KILL_WAIT_S
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=KILL_WAIT_S)
        while time.monotonic() < deadline:
            os.killpg(proc.pid, 0)
            time.sleep(0.05)
    except (ProcessLookupError, PermissionError):
        pass


def run_tree(argv: list[str], log, *, cwd: str | None = None, timeout: float | None = None) -> int:
    """Run one command, output to `log`. trap: `subprocess.run(timeout=)` kills only the direct
    child; here a timeout or a signal that unwinds this process ends every descendant first."""
    isolation = {} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(argv, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **isolation)  # popup-intentional-last-resort: cloud-only script
    try:
        return proc.wait(timeout=RUN_TIMEOUT_S if timeout is None else timeout)
    except BaseException:
        _kill_tree(proc)
        raise


#: Whole-hook ceiling. Three repos land in about 45 s; the settings.json timeout sits above this.
SESSION_START_LIMIT_S = 100.0
GITHUB_PROBE_S = 5.0

#: `time.monotonic()` by which a `--session-start` run must be done; None for every other run.
_deadline: float | None = None


def _time_left() -> float:
    return RUN_TIMEOUT_S if _deadline is None else max(0.0, min(RUN_TIMEOUT_S, _deadline - time.monotonic()))


def _run(argv: list[str], log) -> int:
    limit = _time_left()
    if not limit:
        log.write(b"not run: the session-start time limit was spent\n")
        log.flush()
        return _TIMEOUT_RC
    log.write(f"\n$ {' '.join(argv)}\n".encode())
    log.flush()
    try:
        return run_tree(argv, log, timeout=limit)
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {limit:.0f}s\n".encode())
        log.flush()
        return _TIMEOUT_RC


def _run_captured(argv: list[str], log) -> tuple[int, str]:
    """`_run`, also returning the command's output. Its own file: pulls share `log` in parallel."""
    with tempfile.TemporaryFile() as own:
        rc = _run(argv, own)
        own.seek(0)
        output = own.read()
    log.write(output)
    log.flush()
    return rc, output.decode("utf-8", "replace")


#: Attempts at the pull, and the wait between them.
BUNDLE_PULL_ATTEMPTS = 3
BUNDLE_PULL_RETRY_S = 30.0
#: The local index changed while the pull ran: it still stands, and a new pull is owed.
_PULL_RACED = "retry_source_changed"


def pull_index(cli: str, root: str, log, *, replace: bool = False, sleep=time.sleep) -> dict:
    """Land `root`'s published index; the last attempt's `cloud_setup.pull_outcome`.

    `replace`: only for a root boot left without an index. A replacing pull swaps the store in
    and rebinds the running daemon, whose handles are otherwise on the empty one it booted with.
    """
    owner_repo = cloud_setup._github_owner_repo(Path(root))
    if not owner_repo:
        return {"state": cloud_setup.INDEX_NOT_PUBLISHED, "reason": "the checkout has no GitHub origin"}
    argv = cloud_setup.pull_index_argv(cli, root, owner_repo, replace=replace)
    outcome: dict = {}
    for attempt in range(BUNDLE_PULL_ATTEMPTS if _deadline is None else 1):
        if attempt:
            sleep(BUNDLE_PULL_RETRY_S)
        rc, output = _run_captured(argv, log)
        outcome = cloud_setup.pull_outcome(rc, output)
        # trap: exit 2 with no index in place is a usage error, and a pull that hung once is not waited on again.
        settled = outcome["state"] != cloud_setup.INDEX_FAILED or rc in (2, _TIMEOUT_RC)
        if settled and outcome.get("verdict") != _PULL_RACED:
            break
    if outcome.get("verdict") == _PULL_RACED:
        return {**outcome, "state": cloud_setup.INDEX_READY, "note": "a local index write outlasted every pull"}
    return outcome


def _write_profile_missing() -> bool:
    probe = "import importlib.util,sys;sys.exit(any(importlib.util.find_spec(m) is None for m in sys.argv[1:]))"
    try:
        return subprocess.run([sys.executable, "-c", probe, *WRITE_PROFILE_MODULES], timeout=PROBE_TIMEOUT_S).returncode != 0  # popup-intentional-last-resort: cloud-only script
    except subprocess.TimeoutExpired:
        return True


def write_profile_argv(rag_root: str) -> list[str]:
    # external-constraint: `--use-pep517` (the host's own installers pass it): an sdist without
    # pyproject.toml otherwise builds through `setup.py bdist_wheel` against the distro setuptools.
    return [sys.executable, "-m", "pip", "install", "-q", "--use-pep517", "-e", f"{rag_root}[write]",
            "-c", str(Path(rag_root) / f"{cloud_setup.RETRIEVAL_MODULE_PREFIX}_scripts" / "constraints.txt"),
            "--extra-index-url", "https://download.pytorch.org/whl/cpu"]


def index_argv(cli: str, root: str, kind: str | None) -> list[str]:
    """The structural lite pass for `root`."""
    return [sys.executable, cli, "index", "--project-root", root, *rag_fleet_register.kind_mode_args(kind),
            "--require-uproject", "false", f"--producers={LITE_PRODUCERS}"]


def _ensure_write_profile(rag_root: str, status: dict, keys: list[str], log) -> bool:
    """Install the write profile once per run, if absent; whether a local build can go ahead."""
    if "write_profile" not in status:
        if not _write_profile_missing():
            return True
        status["phase"] = "write_profile"
        _save(status, keys)
        started = time.monotonic()
        with cloud_setup.interpreter_install_lock(RUN_TIMEOUT_S) as held:
            if held:
                rc = _run(write_profile_argv(rag_root), log)
            else:
                log.write(b"write profile not installed: another install held the interpreter throughout\n")
                rc = _TIMEOUT_RC
        status["write_profile"] = {"rc": rc, "elapsed_s": round(time.monotonic() - started, 1)}
    return status["write_profile"]["rc"] == 0


def _build_locally(cli: str, rag_root: str, key: str, status: dict, keys: list[str], log) -> None:
    entry = status["targets"][key]
    if not _ensure_write_profile(rag_root, status, keys, log):
        entry.update(state="failed", reason="no published index, and the write profile install failed; see log")
        return
    status["phase"] = "index"
    _save(status, keys)
    kind = rag_fleet_register.detect_kind(
        sys.executable, rag_root, entry["root"], cloud_setup.RETRIEVAL_MODULE_PREFIX, log)
    entry["kind"] = kind or "host-detected"
    rc = _run(index_argv(cli, entry["root"], kind), log)
    entry.update(state="ready" if rc == 0 else "failed", rc=rc, source="scratch")
    if rc != 0:
        entry["reason"] = f"no published index, and the local build exited {rc}; see log"


def _save(status: dict, keys: list[str]) -> None:
    """Write `keys`' entries, taking every other repo's from the file: a build can outlast another run's pulls."""
    with _exclusive("status"):
        others = (read_status() or {}).get("targets") or {}
        status["targets"] = {**others, **{key: status["targets"][key] for key in keys}}
        write_status(status)


def run(keys, rag_root: str, known: dict[str, str] | None = None,
        may_build: list[str] | None = None) -> dict | None:
    """Finish `keys` (a list, or a callable read once this run holds the lock).

    Pulls run side by side; registering does not, since it writes one shared registry. A build
    runs last, after the lock is released, so it never holds up another run's pulls. None when
    the lock could not be had in time.

    invariant: `phase` stays absent until it is known whether the write profile is installed. The
    UE worker waits on that, so the profile goes into the shared interpreter first.
    """
    cli = str(Path(rag_root) / f"{cloud_setup.RETRIEVAL_MODULE_PREFIX}_cli.py")
    with open(LOG_PATH, "ab") as log:
        with _exclusive() as held:
            if not held:
                return None
            keys = keys() if callable(keys) else keys
            may_build = keys if may_build is None else may_build
            boot_failed = set(unfinished_keys())
            recorded = {
                key: entry["root"] for key, entry in ((read_status() or {}).get("targets") or {}).items()
                if entry.get("root") and Path(entry["root"]).is_dir()
            }
            status = {**initial_status(resolve_roots(keys, {**recorded, **(known or {})}), rag_root), "pid": os.getpid()}
            queued = [key for key in keys if status["targets"][key]["state"] == "queued"]
            for key in queued:
                status["targets"][key].update(state="indexing", pid=os.getpid())
            _save(status, keys)
            started = time.monotonic()
            to_build = []
            with ThreadPoolExecutor(max_workers=4) as pool:
                pulls = {
                    key: pool.submit(pull_index, cli, status["targets"][key]["root"], log, replace=key in boot_failed)
                    for key in queued
                }
                for key in queued:
                    entry = status["targets"][key]
                    outcome = pulls[key].result()
                    build = outcome["state"] == cloud_setup.INDEX_NOT_PUBLISHED and key in may_build
                    if build or outcome["state"] == cloud_setup.INDEX_READY:
                        rc = _run(cloud_setup.register_index_argv(cli, entry["root"]), log)
                        if rc != 0:
                            outcome = {"state": "failed", "reason": f"registering the root exited {rc}; see log"}
                        elif build:
                            to_build.append(key)
                            continue
                        else:
                            outcome["source"] = "bundle"
                    entry.update(outcome, elapsed_s=round(time.monotonic() - started, 1))
                    _save(status, keys)
        for key in to_build:
            started = time.monotonic()
            _build_locally(cli, rag_root, key, status, keys, log)
            status["targets"][key]["elapsed_s"] = round(time.monotonic() - started, 1)
            _save(status, keys)
        status["phase"] = "done"
        _save(status, keys)
    return status


def _github_answers() -> bool:
    try:
        urllib.request.urlopen("https://api.github.com/", timeout=GITHUB_PROBE_S).close()
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


def session_start(rag_root: str) -> str:
    """Land what is missing; the line the session is shown, or "" when there is nothing to say."""
    global _deadline
    if not unfinished_keys():
        return ""
    _deadline = time.monotonic() + SESSION_START_LIMIT_S
    retry = f"run `{sys.executable} {Path(__file__).resolve()}` to try again"
    if not _github_answers():
        return f"project index: not downloaded, GitHub did not answer; {retry}."
    if run(unfinished_keys, rag_root, may_build=[]) is None:
        return "project index: another run is still downloading it; check with --status."
    targets = (read_status() or {}).get("targets") or {}
    ready = [key for key, entry in targets.items() if entry.get("state") == "ready"]
    failed = [f"{key} ({entry.get('reason')})" for key, entry in targets.items() if entry.get("state") == "failed"]
    said = f"project index: ready for {', '.join(ready) or 'no repo'}"
    return f"{said}; failed for {'; '.join(failed)}; {retry}." if failed else f"{said}."


def main(argv: list[str]) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv == ["--status"]:
        status = read_status()
        print(json.dumps(status, indent=2) if status else f"no readiness file at {STATUS_PATH}")
        return 0 if status and status.get("verdict") == "ready" else 1
    hook = argv == ["--session-start"]
    if not hook and (len(argv) > 1 or any(arg.startswith("-") for arg in argv)):
        print(f"[rag_work_target_index] refusing: unrecognised arguments {argv}; see --help", file=sys.stderr)
        return 2
    ok, reason = cloud_setup.host_precondition_met()
    if not ok:
        print(f"[rag_work_target_index] refusing: {reason}")
        return 2
    if hook:
        try:
            rag_root = cloud_setup.locate_existing_checkout(cloud_setup.RETRIEVAL_REPO_SLUG)
            said = session_start(str(rag_root)) if rag_root else ""
        except Exception as exc:  # noqa: BLE001 - a hook never fails the session it starts
            said = f"project index: the download step failed ({type(exc).__name__}: {exc})."
        if said:
            print(said)
        return 0
    rag_root = cloud_setup.locate_existing_checkout(cloud_setup.RETRIEVAL_REPO_SLUG)
    if rag_root is None or (argv and not parse_targets(argv[0])):
        print("[rag_work_target_index] nothing to do: no target keys, or no example-retrieval-repo checkout")
        return 2
    if argv:
        keys = parse_targets(argv[0])
        roots = {} if malformed_targets(keys) else resolve_roots(keys)
        refused = malformed_targets(keys) or [key for key, root in roots.items() if not root]
        if refused:
            print(
                f"[rag_work_target_index] refusing: {', '.join(refused)} names no checkout; nothing was changed. "
                f"Mounted: {', '.join(sorted(cloud_setup.mounted_sibling_checkouts())) or 'none'}",
                file=sys.stderr,
            )
            return 2
        status = run(keys, str(rag_root), roots)
    else:
        focus = parse_targets(os.environ.get(cloud_setup.SESSION_FOCUS_ENV))
        status = run(unfinished_keys, str(rag_root), may_build=focus)
    if status is None:
        print("[rag_work_target_index] another run held the lock for too long; check with --status")
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["verdict"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
