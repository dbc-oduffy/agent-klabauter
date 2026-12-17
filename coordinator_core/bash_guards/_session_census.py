"""Session anchor and descendant census for guard-heavy-command-admission.

Stdlib only, spawn-free: every process fact comes from the injected ProcessPrimitives snapshot.
One snapshot per call, no cache; callers that need both the anchor and the census pass one
snapshot to both.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence

from coordinator_core.bash_guards._heavy_admission_contract import ProcessPrimitives, ProcRow

HEAVY_IMAGES = frozenset(
    {"tsc", "node", "next", "vite", "cargo", "rustc", "pytest", "python", "python3", "pnpm",
     "npm", "npx", "vitest", "unrealeditor", "unrealeditor-cmd", "unrealbuildtool", "dotnet",
     "ubt", "runuat"}
)
SHELL_IMAGES = frozenset({"bash", "sh", "zsh", "pwsh", "powershell", "cmd"})
# The harness runs Bash/PowerShell tool commands under one of these as a direct child of the session host.
# MCP and language servers are direct children too, but never under these (Windows wraps a
# stdio MCP server in cmd.exe, which is why cmd is not a tool shell).
TOOL_SHELL_IMAGES = frozenset({"bash", "sh", "zsh", "pwsh", "powershell"})
_MAX_HOPS = 64


@dataclass(frozen=True)
class SessionCensus:
    """shells are the anchor's live tool shells; heavy is the heavy-image processes under them."""

    anchor: ProcRow
    heavy: Sequence[ProcRow]
    shells: Sequence[ProcRow]


def _stem(name: str) -> str:
    low = name.lower()
    return low[:-4] if low.endswith(".exe") else low


# invariant: same shapes as session.host_session_registry._NATIVE_CODEX.
# A codex- prefix matches codex-windows-sandbox-service, which is not a session.
_NATIVE_CODEX = re.compile(
    r"codex(-(aarch64|arm64|x86_64|x64)-(apple-darwin|unknown-linux-(musl|gnu)|pc-windows-msvc))?"
)


def _is_claude(name: str) -> bool:
    stem = _stem(name)
    return (
        stem == "agy"
        or _NATIVE_CODEX.fullmatch(stem) is not None
        or stem.startswith(("claude", "agy-", "agy_", "antigravity"))
    )


def _is_grok(stem: str) -> bool:
    # trap: the macOS image is grok-<version>-<os>-<arch>, not grok.
    # grok-coordinator is the launcher above that image and is not a session.
    if stem == "grok":
        return True
    return stem.startswith("grok-") and stem[5:6].isdigit()


def _is_muse_vibe(stem: str) -> bool:
    # trap: muse-coordinator and vibe-coordinator are the launchers above the image and are not sessions.
    # A Vibe running as a python image has no `vibe` name in a name-only ProcRow and is not admitted.
    # vibe 3.2.0's binary is `vibe-rs` (measured on machine-b 2026-12-02): the session host,
    # unlike vibe-coordinator/vibe-app-server, which stay launchers and are never anchors.
    return stem in ("muse", "vibe", "vibe-rs") or stem.startswith("muse-bin")


def _is_session_host(name: str) -> bool:
    stem = _stem(name)
    return _is_claude(name) or stem == "codex" or _is_grok(stem) or _is_muse_vibe(stem)


def _payload_pid(payload: Mapping[str, Any]) -> Optional[int]:
    raw = payload.get("pid")
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def resolve_anchor(
    payload: Mapping[str, Any],
    primitives: ProcessPrimitives,
    snapshot: Optional[Sequence[ProcRow]] = None,
) -> Optional[ProcRow]:
    """Nearest Claude, Codex, Grok, Muse, or Vibe ancestor of payload["pid"], or None (the guard then denies).

    None on: no usable pid, unreadable snapshot, a hop whose parent is not older than its child
    (pid reuse), a cycle, or no session host ancestor. A chain that ends at a missing parent
    (a detached or reparented process) is None except on Linux, where the sole session host
    older than the caller is its anchor (see _reparented_anchor).
    """
    pid = _payload_pid(payload)
    if pid is None:
        return None
    rows = snapshot if snapshot is not None else primitives.snapshot()
    if rows is None:
        return None
    by_pid: Dict[int, ProcRow] = {r.pid: r for r in rows}
    start = node = by_pid.get(pid)
    for _ in range(_MAX_HOPS):
        if node is None:
            return None
        if _is_session_host(node.name):
            return node
        parent = by_pid.get(node.ppid)
        if parent is None:
            if start is not None and _reparent_fallback_enabled():
                return _reparented_anchor(start, rows)
            return None
        if parent.pid == node.pid or parent.ctime > node.ctime:
            return None
        node = parent
    return None


def _reparent_fallback_enabled() -> bool:
    return sys.platform.startswith("linux")


def _reparented_anchor(start: ProcRow, rows: Sequence[ProcRow]) -> Optional[ProcRow]:
    """The one session host older than start, for a caller whose ppid chain a detached or
    reparented background shell broke on its way to init.

    TRAP: two or more older hosts is ambiguous and yields None; attributing the caller to the
    wrong session would charge its heavy launch to a stranger, so a busy box stays fail-closed.
    """
    hosts = [r for r in rows if r.pid != start.pid and r.ctime <= start.ctime and _is_session_host(r.name)]
    return hosts[0] if len(hosts) == 1 else None


def session_census(
    anchor: ProcRow,
    primitives: ProcessPrimitives,
    snapshot: Optional[Sequence[ProcRow]] = None,
    exclude_pids: Collection[int] = (),
) -> Optional[SessionCensus]:
    """The session's tool shells and the heavy processes under them; None when the process table
    is unreadable.

    Only the anchor's direct tool-shell children (TOOL_SHELL_IMAGES) are descended, so MCP and
    language servers, which the harness starts as other direct children, are never counted.
    shells is those tool shells; heavy is every heavy-image process below them. Descent stops at
    a nested session host. A child older than its parent is a reused pid and is not descended.
    exclude_pids drops the caller's own wrapper chain from the counts.

    TRAP: a process whose parent has exited cannot be attributed to a session on Windows, so it is
    not counted. Counting every such orphan on the box charged other sessions' leftovers to this one.
    """
    rows = snapshot if snapshot is not None else primitives.snapshot()
    if rows is None:
        return None
    children: Dict[int, List[ProcRow]] = {}
    for r in rows:
        children.setdefault(r.ppid, []).append(r)

    skip = set(exclude_pids)
    heavy: List[ProcRow] = []
    shells: List[ProcRow] = []
    tool_shells = [
        c for c in children.get(anchor.pid, ())
        if c.ctime >= anchor.ctime and _stem(c.name) in TOOL_SHELL_IMAGES
    ]
    seen = {anchor.pid}
    stack: List[ProcRow] = []
    for shell in tool_shells:
        seen.add(shell.pid)
        if shell.pid not in skip:
            shells.append(shell)
        stack.append(shell)
    while stack:
        cur = stack.pop()
        for child in children.get(cur.pid, ()):
            if child.pid in seen or child.ctime < cur.ctime:
                continue
            seen.add(child.pid)
            if _is_session_host(child.name):
                continue
            if child.pid not in skip and _stem(child.name) in HEAVY_IMAGES:
                heavy.append(child)
            stack.append(child)

    return SessionCensus(anchor=anchor, heavy=tuple(heavy), shells=tuple(shells))


def heavy_roots(
    heavy: Sequence[ProcRow], rows: Sequence[ProcRow], anchor_pid: Optional[int] = None
) -> List[ProcRow]:
    """The heavy rows with no heavy ancestor: one per command, so `pnpm -> tsx -> node` is one.

    Ancestry is walked through rows by ppid and ends at anchor_pid (whatever launched the session
    is not part of it), at a missing parent, or at an older-than-child parent (pid reuse).
    """
    heavy_pids = {r.pid for r in heavy}
    by_pid = {r.pid: r for r in rows}
    roots: List[ProcRow] = []
    for row in heavy:
        node, nested = row, False
        for _ in range(_MAX_HOPS):
            parent = by_pid.get(node.ppid)
            if parent is None or parent.pid == node.pid or parent.ctime > node.ctime:
                break
            if parent.pid == anchor_pid:
                break
            if parent.pid in heavy_pids:
                nested = True
                break
            node = parent
        if not nested:
            roots.append(row)
    return roots


# Scripts that only poll a remote API; a python process running one is not a heavy command.
LIGHT_SCRIPTS = frozenset({"pr_watch.py"})
_PROCESS_COMMAND_LINE = 60


def _windows_command_line(pid: int) -> Optional[str]:
    import ctypes

    k32, nt = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    nt.NtQueryInformationProcess.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p
    ]
    handle = k32.OpenProcess(0x1000, 0, int(pid))
    if not handle:
        return None
    try:
        buf = ctypes.create_string_buffer(8192)
        need = ctypes.c_uint32(0)
        if nt.NtQueryInformationProcess(handle, _PROCESS_COMMAND_LINE, buf, 8192, ctypes.byref(need)) != 0:
            return None
        length = ctypes.c_uint16.from_buffer(buf).value
        ptr = ctypes.c_void_p.from_buffer(buf, 8).value
        return ctypes.wstring_at(ptr, length // 2) if ptr else None
    finally:
        k32.CloseHandle(handle)


def command_line(pid: int) -> Optional[str]:
    """The process's command line, or None when unreadable (macOS included): the caller then
    treats the process as heavy."""
    import sys

    try:
        if sys.platform == "win32":
            return _windows_command_line(pid)
        if sys.platform.startswith("linux"):
            with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
                return fh.read(4096).replace(b"\0", b" ").decode("utf-8", "replace")
    except Exception:
        return None
    return None


def _is_light_poller(row: ProcRow, command_line_of) -> bool:
    if _stem(row.name) not in ("python", "python3"):
        return False
    line = command_line_of(row.pid)
    if not line:
        return False
    script = next((t for t in line.split()[1:] if not t.startswith("-")), "")
    return script.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1] in LIGHT_SCRIPTS


def live_heavy_commands(
    roots: Sequence[ProcRow], primitives: ProcessPrimitives, command_line_of=None
) -> List[ProcRow]:
    """roots minus those that have exited since the snapshot and minus light poller scripts,
    each pid once.

    The census counts the process-table snapshot; a pid that exited after it, or a python script
    that only polls an API, is not a heavy command.
    """
    read = command_line_of or command_line
    out: List[ProcRow] = []
    seen: set = set()
    for r in roots:
        if r.pid in seen:
            continue
        seen.add(r.pid)
        if primitives.alive(r.pid, r.ctime) and not _is_light_poller(r, read):
            out.append(r)
    return out


def _children(rows: Sequence[ProcRow]) -> Dict[int, List[ProcRow]]:
    out: Dict[int, List[ProcRow]] = {}
    for r in rows:
        out.setdefault(r.ppid, []).append(r)
    return out


def _subtree(root: ProcRow, children: Mapping[int, List[ProcRow]]) -> List[ProcRow]:
    """root and its live descendants, never descending into a reused pid or a nested session host."""
    out = [root]
    stack = [root]
    seen = {root.pid}
    while stack:
        cur = stack.pop()
        for child in children.get(cur.pid, ()):
            if child.pid in seen or child.ctime < cur.ctime or _is_session_host(child.name):
                continue
            seen.add(child.pid)
            out.append(child)
            stack.append(child)
    return out


@dataclass(frozen=True)
class OrphanTree:
    """A live process tree: an orphan tree (its root's parent has exited, as a Git Bash fork stub
    or a detached launch leaves) or one session command's tree."""

    root: ProcRow
    heavy: Sequence[ProcRow]

    @property
    def lead(self) -> str:
        """Image stem of the tree's earliest heavy process: the command the tree runs.

        TRAP: match a lease's class on this, never on any image in the tree -- a python run
        that later spawns node is not a typecheck.
        """
        return _stem(min(self.heavy, key=lambda p: p.ctime).name)


def _is_orphan_root(row: ProcRow, by_pid: Mapping[int, ProcRow]) -> bool:
    """A non-session-host row whose parent has exited, or whose ppid now names a younger (reused) pid."""
    if _is_session_host(row.name):
        return False
    parent = by_pid.get(row.ppid)
    return parent is None or parent.ctime > row.ctime


def orphan_trees(rows: Sequence[ProcRow], since_ctime: int) -> List[OrphanTree]:
    """Orphan trees whose root was created at or after since_ctime and that hold a heavy image.

    TRAP: on Windows a Git Bash command's real process tree is orphaned from launch (its fork-stub
    parent exits at once), so ppid descent from the session never reaches it.
    """
    by_pid = {r.pid: r for r in rows}
    children = _children(rows)
    out: List[OrphanTree] = []
    for r in rows:
        if r.ctime < since_ctime or not _is_orphan_root(r, by_pid):
            continue
        tree = _subtree(r, children)
        heavy = tuple(p for p in tree if _stem(p.name) in HEAVY_IMAGES)
        if heavy:
            out.append(OrphanTree(r, heavy))
    return out


def command_trees(roots: Sequence[ProcRow], rows: Sequence[ProcRow]) -> List[OrphanTree]:
    """One tree per heavy root, for matching a lease to the command its admission launched."""
    children = _children(rows)
    out: List[OrphanTree] = []
    for r in roots:
        tree = _subtree(r, children)
        out.append(OrphanTree(r, tuple(p for p in tree if _stem(p.name) in HEAVY_IMAGES)))
    return out


def claimed_heavy(rows: Sequence[ProcRow], roots: Collection[tuple]) -> List[ProcRow]:
    """One row per live tree rooted at a (pid, ctime) key: its earliest heavy-image process.

    One per tree because a lease is one command; an `npx tsc` tree holds two node processes.
    """
    if not roots:
        return []
    children = _children(rows)
    out: List[ProcRow] = []
    for r in rows:
        if (r.pid, r.ctime) in roots:
            heavy = [p for p in _subtree(r, children) if _stem(p.name) in HEAVY_IMAGES]
            if heavy:
                out.append(min(heavy, key=lambda p: p.ctime))
    return out
