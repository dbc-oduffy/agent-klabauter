#!/usr/bin/env python3
"""Make example-retrieval-repo ready for a cloud session's work-target repos, and say whether it is.

Usage:
    rag_work_target_index.py [KEYS]   # index; KEYS = "repos.a" or "repos.a,repos.b"
    rag_work_target_index.py --status # print the readiness file; exit 0 only when ready
    rag_work_target_index.py --help

Anything else on the command line, a key that is not `repos.<name>` or one that names no
checkout is refused (exit 2) before the readiness file is touched.

KEYS defaults to the session focus variable (`cloud_setup.SESSION_FOCUS_ENV`), which is
read here because a session runs this with its own environment. Each key resolves to a
mounted checkout by the fleet `repos.<name>` convention.

Per target: register the root with example-retrieval-repo and land the repo's published index bundle.
The structural (Layer 1) pass runs only when example-retrieval-repo reports that no usable bundle exists;
any other pull failure is reported as failed, never answered with a local reindex. Boot's own bundle pull
runs before the egress proxy authenticates GitHub (private repos answer 403/404 there),
so this post-boot pull is the one that normally succeeds.
Both verbs sit behind example-retrieval-repo's `write` profile, which a cloud boot does not install,
so the profile is installed first when absent. That is bulk transfer: `cloud_setup.py`
only ever starts this script detached.

Cloud-only: refuses to run off a cloud host, so a local install is never touched.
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


def write_status(status: dict, path: Path | None = None) -> None:
    path = path or STATUS_PATH
    status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    targets = status.get("targets") or {}
    states = {t.get("state") for t in targets.values()}
    if not targets:
        status["verdict"] = "no_targets"
    elif states == {"ready"}:
        status["verdict"] = "ready"
    elif states & {"queued", "indexing"} or status.get("phase") == "write_profile":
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
        "remedy": f"{sys.executable} {Path(__file__).resolve()} <repos.key[,repos.key]>",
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


def _run(argv: list[str], log) -> int:
    log.write(f"\n$ {' '.join(argv)}\n".encode())
    log.flush()
    try:
        return run_tree(argv, log)
    except subprocess.TimeoutExpired:
        log.write(f"timed out after {RUN_TIMEOUT_S:.0f}s\n".encode())
        log.flush()
        return _TIMEOUT_RC


#: Attempts at the post-boot bundle pull, and the wait between them: GitHub auth at the
#: egress proxy can still be arriving when this worker starts.
BUNDLE_PULL_ATTEMPTS = 3
BUNDLE_PULL_RETRY_S = 30.0
#: `pull-repo-bundle` exit code meaning no verifiable generation exists — not retried.
_PULL_NO_BUNDLE = 3


#: `land.verdict` values after which an index stands under the root, whole or with a layer kept back.
_INDEX_IN_PLACE = frozenset(
    {"landed", "local_index_present", "local_index_newer", "local_index_diverged", "vectors_filled"}
)
#: The local index changed while the pull ran: it still stands, and a new pull is owed.
_PULL_RACED = "retry_source_changed"


def _land_verdict(output: str) -> str | None:
    """`land.verdict` of the last `pull-repo-bundle --json` report in `output`, else None."""
    for line in reversed(output.splitlines()):
        if line.startswith("{"):
            try:
                land = json.loads(line).get("land")
            except ValueError:
                continue
            if isinstance(land, dict):
                return land.get("verdict")
    return None


def pull_bundle(cli: str, root: str, log, *, sleep=time.sleep) -> int:
    """Land `root`'s published index bundle; 0 when an index is in place after it.

    Retries a generic failure (exit 1: network/auth) and a pull that lost a race with a
    local index write, never a precondition refusal or an absent bundle. Exit 2 is both argparse's usage error and a pull that kept a
    layer back, so the report's verdict decides it.
    """
    owner_repo = cloud_setup._github_owner_repo(Path(root))
    if not owner_repo:
        return _PULL_NO_BUNDLE
    argv = [sys.executable, cli, "pull-repo-bundle", "--project-root", root,
            "--repo", owner_repo, "--json"]
    rc = 1
    for attempt in range(BUNDLE_PULL_ATTEMPTS):
        if attempt:
            sleep(BUNDLE_PULL_RETRY_S)
        start = os.path.getsize(LOG_PATH) if LOG_PATH.exists() else 0
        rc = _run(argv, log)
        raced = False
        if rc in (0, 2) and LOG_PATH.exists():
            with open(LOG_PATH, "rb") as written:
                written.seek(start)
                verdict = _land_verdict(written.read().decode("utf-8", "replace"))
            raced = verdict == _PULL_RACED
            if raced or verdict in _INDEX_IN_PLACE:
                rc = 0
        if rc != 1 and not raced:
            break
    return rc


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


def run(keys: list[str], rag_root: str, known: dict[str, str] | None = None) -> dict:
    roots = resolve_roots(keys, known)
    status = initial_status(roots, rag_root)
    status["pid"] = os.getpid()
    write_status(status)
    cli = str(Path(rag_root) / f"{cloud_setup.RETRIEVAL_MODULE_PREFIX}_cli.py")
    with open(LOG_PATH, "ab") as log:
        if _write_profile_missing():
            status["phase"] = "write_profile"
            write_status(status)
            started = time.monotonic()
            with cloud_setup.interpreter_install_lock(RUN_TIMEOUT_S) as held:
                if held:
                    rc = _run(write_profile_argv(rag_root), log)
                else:
                    log.write(b"write profile not installed: another install held the interpreter throughout\n")
                    rc = _TIMEOUT_RC
            status["write_profile"] = {"rc": rc, "elapsed_s": round(time.monotonic() - started, 1)}
        status["phase"] = "index"
        for key, entry in status["targets"].items():
            if entry["state"] != "queued":
                continue
            if status.get("write_profile", {}).get("rc", 0) != 0:
                entry["state"] = "failed"
                entry["reason"] = "write profile install failed; see log"
                continue
            entry["state"] = "indexing"
            write_status(status)
            started = time.monotonic()
            kind = rag_fleet_register.detect_kind(
                sys.executable, rag_root, entry["root"], cloud_setup.RETRIEVAL_MODULE_PREFIX, log)
            entry["kind"] = kind or "host-detected"
            rc = _run([sys.executable, cli, "index", "--project-root", entry["root"], "--register-only"], log)
            if rc == 0:
                entry["source"] = "bundle"
                rc = pull_bundle(cli, entry["root"], log)
                if rc == _PULL_NO_BUNDLE:
                    entry["source"] = "scratch"
                    rc = _run(index_argv(cli, entry["root"], kind), log)
                elif rc != 0:
                    entry["reason"] = f"pull-repo-bundle exited {rc}; not reindexing locally, see log"
            entry.update(state="ready" if rc == 0 else "failed", rc=rc,
                         elapsed_s=round(time.monotonic() - started, 1))
            write_status(status)
        status["phase"] = "done"
        write_status(status)
    return status


def main(argv: list[str]) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if argv == ["--status"]:
        status = read_status()
        print(json.dumps(status, indent=2) if status else f"no readiness file at {STATUS_PATH}")
        return 0 if status and status.get("verdict") == "ready" else 1
    if len(argv) > 1 or any(arg.startswith("-") for arg in argv):
        print(f"[rag_work_target_index] refusing: unrecognised arguments {argv}; see --help", file=sys.stderr)
        return 2
    ok, reason = cloud_setup.host_precondition_met()
    if not ok:
        print(f"[rag_work_target_index] refusing: {reason}")
        return 2
    keys = parse_targets(argv[0] if argv else os.environ.get(cloud_setup.SESSION_FOCUS_ENV))
    rag_root = cloud_setup.locate_existing_checkout(cloud_setup.RETRIEVAL_REPO_SLUG)
    if not keys or rag_root is None:
        print("[rag_work_target_index] nothing to do: no target keys, or no example-retrieval-repo checkout")
        return 2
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
    print(json.dumps(status, indent=2))
    return 0 if status["verdict"] == "ready" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
