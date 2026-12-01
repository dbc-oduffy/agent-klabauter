"""Run a test command in the live shared tree and name the peer-dirty paths its failures reached.

`run_live` spawns `argv` at `root` as it stands, bracketed by two `git status` reads, and judges `green`,
`red` or `peer_reach`. It never copies, overlays or pauses anything: a red that reached a peer's uncommitted
path is the EM's quiescence call (`LiveRan.remedy`), not the run's red."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import co_tenant_owner, landing_reach
from coordinator_core.pyimports import module_name_for_file
from coordinator_core.win_portability import no_console_creationflags

GREEN = "green"
RED = "red"
PEER_REACH = "peer_reach"
UNATTRIBUTED = "unattributed"

_STATUS_ARGS = ("--no-optional-locks", "status", "--porcelain=v2", "-z", "--untracked-files=all")
_FAILED_ID_RE = re.compile(r"^(?:FAILED|ERROR) (.+?)(?: - |$)", re.MULTILINE)
_Entry = Tuple[str, Optional[Tuple[int, int, int]]]


class LiveTreeError(RuntimeError):
    """`git status` could not be read, so the run cannot be judged."""


@dataclass(frozen=True)
class LiveRan:
    """One live run. `peer_reach` maps each non-own dirty path the failing tests reached (or that changed
    between the two status reads) to the run ids holding it; an empty tuple is an unattributed holder.
    `verdict` is `green` (exit 0), `peer_reach` (failing with a non-empty `peer_reach`) or `red`."""

    proc: "subprocess.CompletedProcess"
    output: str
    failing: Tuple[str, ...]
    peer_reach: Mapping[str, Tuple[str, ...]]
    argv: Tuple[str, ...] = ()

    @property
    def verdict(self) -> str:
        if self.proc.returncode == 0:
            return GREEN
        return PEER_REACH if self.peer_reach else RED

    @property
    def holders(self) -> Tuple[str, ...]:
        """Sorted run ids holding reached paths, `unattributed` standing for a path no run names."""
        named = {h for held in self.peer_reach.values() for h in held}
        if any(not held for held in self.peer_reach.values()):
            named.add(UNATTRIBUTED)
        return tuple(sorted(named))

    def remedy(self) -> str:
        """The EM's quiescence call as one line: the engine neither pauses nor waits."""
        return f"pause {', '.join(self.holders)} and commit, or wait until they end; then re-run {_render(self.argv)}"

    def detail(self) -> str:
        """One line per holder naming its reached paths, then the remedy line."""
        by_holder: Dict[str, List[str]] = {}
        for path, held in sorted(self.peer_reach.items()):
            for holder in held or (UNATTRIBUTED,):
                by_holder.setdefault(holder, []).append(path)
        lines = [f"{holder}: {', '.join(paths)}" for holder, paths in sorted(by_holder.items())]
        return "\n".join([*lines, self.remedy()])


def _render(argv: Sequence[str]) -> str:
    return shlex.join(argv) if os.name != "nt" else subprocess.list2cmdline(list(argv))


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def _stat(root: Path, rel: str) -> Optional[Tuple[int, int, int]]:
    try:
        st = os.lstat(root / rel)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_mode)


def _status(root: Path) -> Dict[str, _Entry]:
    """`{path: (porcelain record, stat)}` for every dirty path, tracked or untracked, from one status read."""
    done = run_git(list(_STATUS_ARGS), cwd=str(root), binary=True)
    if done.timed_out or done.returncode != 0:
        raise LiveTreeError(f"git status failed in {root}: rc={done.returncode} {done.stderr.strip()}")
    tokens = done.stdout_bytes.decode("utf-8", "surrogateescape").split("\0")
    out: Dict[str, _Entry] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if tok.startswith("? "):
            path, record = tok[2:], tok
        elif tok.startswith("1 "):
            path, record = tok.split(" ", 8)[8], tok
        elif tok.startswith("u "):
            path, record = tok.split(" ", 10)[10], tok
        elif tok.startswith("2 "):
            path = tok.split(" ", 9)[9]
            orig = tokens[i] if i < len(tokens) else ""
            i += 1
            record = f"{tok}\0{orig}"
            if orig:
                out[_norm(orig)] = (record, _stat(root, orig))
        else:
            continue
        out[_norm(path)] = (record, _stat(root, path))
    return out


def failing_files(output: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """`(node ids, test files)` of the FAILED and ERROR lines in a pytest short summary."""
    ids = tuple(dict.fromkeys(m.strip() for m in _FAILED_ID_RE.findall(output)))
    files = []
    for node in ids:
        head = _norm(node.split("::", 1)[0].split(" > ", 1)[0].strip())
        if head.endswith(".py"):
            files.append(head)
    return ids, tuple(dict.fromkeys(files))


def _argv_test_files(argv: Sequence[str]) -> Tuple[str, ...]:
    files = (_norm(a.split("::", 1)[0]) for a in argv if not a.startswith("-"))
    return tuple(dict.fromkeys(f for f in files if f.endswith(".py") and f.rpartition("/")[2].startswith(("test_", "conftest"))))


def _reach(root: Path, seeds: Sequence[str], untracked: Iterable[str]) -> Set[str]:
    """Tracked import reach of `seeds` (`landing_reach.reach_paths`) widened by the untracked modules,
    `conftest.py` and `fixtures/` files that reach, which `reach_paths` never sees."""
    reach = set(landing_reach.reach_paths(root, seeds)) | set(seeds)
    loose = [p for p in untracked if p not in reach]
    if not loose:
        return reach
    modules = dict(landing_reach._module_map(landing_reach.tracked_paths(root)))
    for rel in loose:
        name = module_name_for_file(rel)
        if name:
            modules[name] = rel
    seed_dirs: Set[str] = set()
    for rel in seeds:
        for parent in PurePosixPath(rel).parents:
            seed_dirs.add("" if parent.as_posix() == "." else parent.as_posix())
    for rel in loose:
        leaf = rel.rpartition("/")[2]
        for d in seed_dirs:
            prefix = f"{d}/" if d else ""
            if not rel.startswith(prefix):
                continue
            tail = rel[len(prefix):]
            if (leaf == "conftest.py" and "/" not in tail) or tail.startswith("fixtures/"):
                reach.add(rel)
                break
    frontier = [p for p in reach if p.endswith(".py")]
    for _ in range(landing_reach.DEFAULT_DEPTH):
        nxt: List[str] = []
        for rel in frontier:
            for dep in landing_reach._imported_modules(root, rel, modules):
                if dep not in reach:
                    reach.add(dep)
                    nxt.append(dep)
        frontier = nxt
        if not frontier:
            break
    for rel in list(reach):
        for parent in PurePosixPath(rel).parents:
            init = f"{parent.as_posix()}/__init__.py" if parent.as_posix() != "." else "__init__.py"
            if init in loose:
                reach.add(init)
    return reach


def _is_own(path: str, own: Sequence[str]) -> bool:
    return any(path == o or path.startswith(o.rstrip("/") + "/") for o in own)


def _holders(root: Path, path: str, run_id: str) -> Tuple[str, ...]:
    try:
        return tuple(co_tenant_owner.peer_hunk_runs(root, path, exclude_run_id=run_id))
    except (OSError, ValueError):
        return ()


def run_live(
    root: Path | str,
    argv: Sequence[str],
    own: Iterable[str],
    *,
    timeout: Optional[float],
    env: Optional[Mapping[str, str]] = None,
    run_id: str = "",
) -> LiveRan:
    """Run `argv` with cwd at `root` (no shell, no copy, no overlay, no PYTHONPATH change) between two
    `git status` reads. When it fails, `peer_reach` holds every dirty path outside `own`, tracked or
    untracked, that the failing tests' import reach touches, plus any reached path whose status or stat
    changed between the reads. `run_id` excludes that run's own chain when attributing holders.
    Raises `subprocess.TimeoutExpired` at `timeout` (the process tree is closed first) and `LiveTreeError`
    when `git status` cannot be read."""
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job

    root = Path(root)
    argv = tuple(str(a) for a in argv)
    own_paths = tuple(_norm(p) for p in own)
    before = _status(root)
    proc, close = spawn_in_capped_job(
        list(argv),
        popen_kwargs=dict(
            cwd=str(root), env=None if env is None else dict(env), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", **no_console_creationflags(),
        ),
        background=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        close()
        proc.communicate()
        raise
    finally:
        close()
    after = _status(root)
    done = subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
    output = out + (f"\n{err}" if err else "")
    ids: Tuple[str, ...] = ()
    reached: Dict[str, Tuple[str, ...]] = {}
    if proc.returncode != 0:
        ids, files = failing_files(output)
        seeds = files or _argv_test_files(argv)
        dirty = set(before) | set(after)
        if seeds and dirty:
            untracked = [p for p, (rec, _) in {**before, **after}.items() if rec.startswith("? ")]
            reach = _reach(root, [s for s in seeds], untracked)
            for path in sorted(dirty & reach):
                if not _is_own(path, own_paths):
                    reached[path] = _holders(root, path, run_id)
    return LiveRan(done, output, ids, reached, argv)
