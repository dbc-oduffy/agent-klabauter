#!/usr/bin/env python3
"""warm-forkserver-recovery-probe.py — live probe that the warm engine's long-op pool recovers
from a deleted multiprocessing forkserver socket dir.

Reads the warm breadcrumb pid, finds the `pymp-*` dir holding a `sock-*` that pid (or one of its
descendants, the forkserver) listens on, removes it, then sends one `review.reverify` through
`coordinator-invoke`. Prints `recovered: <old dir> -> <new dir> pid=<pid>` and exits 0 when the op
succeeds and the same server now listens in a new dir; otherwise prints the envelope and exits 1.

COLD-PATH RULE: naked argparse, no session or agent surface imported. Linux only: socket ownership
comes from /proc/net/unix; any other host prints "unsupported host" and exits 2.

Usage:
    python3 coordinator/bin/warm-forkserver-recovery-probe.py --repo <repo root>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

from pathlib import Path

_EXIT_OK = 0
_EXIT_FAILED = 1
_EXIT_UNSUPPORTED = 2

BREADCRUMB_FILENAME = "warm.json"
_INTERNAL_ERROR_CODE = re.compile(r'"code"\s*:\s*-32603\b')
_PROC_NET_UNIX = "/proc/net/unix"


def _real_runtime_base() -> Path:
    """The operator's real warm runtime base, resolved without the test override."""
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / ".cache"
    return base / "coordinator" / "warm"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _live_breadcrumb_pids(base: Path) -> list[int]:
    """Pids named by any breadcrumb under `base` that is still running, sorted."""
    pids: set[int] = set()
    try:
        entries = [entry for entry in base.iterdir() if entry.is_dir()]
    except OSError:
        return []
    for entry in entries:
        try:
            record = json.loads((entry / BREADCRUMB_FILENAME).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        pid = record.get("pid") if isinstance(record, dict) else None
        if isinstance(pid, int) and _pid_alive(pid):
            pids.add(pid)
    return sorted(pids)


def _process_tree(root: int) -> set[int]:
    """`root` plus every descendant, from /proc/<pid>/stat parent links."""
    children: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                stat = handle.read().decode("utf-8", "replace")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(name))
    tree = {root}
    stack = [root]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in tree:
                tree.add(child)
                stack.append(child)
    return tree


def _socket_inodes(pids: set[int]) -> set[str]:
    inodes: set[str] = set()
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        for name in names:
            try:
                target = os.readlink(f"{fd_dir}/{name}")
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[len("socket:["):-1])
    return inodes


def pymp_dirs_listened_by(pid: int) -> list[str]:
    """`pymp-*` dirs holding a `sock-*` bound by `pid` or a descendant, via /proc/net/unix."""
    inodes = _socket_inodes(_process_tree(pid))
    found: set[str] = set()
    with open(_PROC_NET_UNIX, "rb") as handle:
        lines = handle.read().splitlines()[1:]
    for raw in lines:
        parts = raw.split(None, 7)
        if len(parts) < 8 or parts[6].decode() not in inodes:
            continue
        path = os.fsdecode(parts[7])
        parent = os.path.dirname(path)
        if os.path.basename(path).startswith("sock-") and os.path.basename(parent).startswith("pymp-"):
            found.add(parent)
    return sorted(found)


def _invoke_binary() -> str | None:
    home = os.environ.get("COORDINATOR_SETTINGS_HOME") or str(Path.home() / ".agent-coordinator-settings")
    candidate = Path(home) / "bin" / "coordinator-invoke"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("coordinator-invoke")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="repo root the warm engine serves")
    args = parser.parse_args(argv)

    if not sys.platform.startswith("linux") or not os.path.exists(_PROC_NET_UNIX):
        print("unsupported host: the probe reads /proc/net/unix (Linux only)")
        return _EXIT_UNSUPPORTED

    pids = _live_breadcrumb_pids(_real_runtime_base())
    if len(pids) != 1:
        print(f"expected exactly one live warm breadcrumb pid under {_real_runtime_base()}, found {pids}")
        return _EXIT_FAILED
    pid = pids[0]

    old_dirs = pymp_dirs_listened_by(pid)
    if len(old_dirs) != 1:
        print(f"expected exactly one pymp-* dir listened on by warm pid {pid} or its children, found {old_dirs}")
        return _EXIT_FAILED
    old = old_dirs[0]

    invoke = _invoke_binary()
    if invoke is None:
        print("coordinator-invoke not found under COORDINATOR_SETTINGS_HOME/bin or PATH")
        return _EXIT_FAILED

    shutil.rmtree(old)
    print(f"removed forkserver socket dir {old} (warm pid {pid})")

    params = json.dumps({"base": "HEAD", "slice_prefix": "coordinator_core/warm/"})
    result = subprocess.run(
        [invoke, "--repo", args.repo, "review.reverify", params],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    envelope = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 or "FileNotFoundError" in envelope or _INTERNAL_ERROR_CODE.search(envelope):
        print(envelope.strip())
        return _EXIT_FAILED

    if not _pid_alive(pid):
        print(f"warm pid {pid} is gone after the op; not a recovery\n{envelope.strip()}")
        return _EXIT_FAILED
    new_dirs = [d for d in pymp_dirs_listened_by(pid) if d != old]
    if len(new_dirs) != 1 or not os.path.isdir(new_dirs[0]):
        print(f"op succeeded but no new pymp-* dir is listened on by pid {pid}: {new_dirs}\n{envelope.strip()}")
        return _EXIT_FAILED

    print(f"recovered: {old} -> {new_dirs[0]} pid={pid}")
    return _EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
