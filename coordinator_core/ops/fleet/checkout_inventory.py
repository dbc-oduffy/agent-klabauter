"""fleet.checkout_inventory — read-only inventory of every git checkout of one repo, with who made it and what it costs.

Reply: ``checkouts[]`` (kind, caller, disk_bytes, cpu_seconds, avoidable), ``by_caller{}`` rollup,
``scratch_trees[]`` (producer, live references, reclaim disposition per top-level ``scratch/`` tree, with its
nested git roots), ``throwaway[]`` (path, folder, maker, maker_pid, maker_alive, age_secs, disk_bytes, truncated per
copy in this repo's throwaway folders and ``scratch/benchmark-clones``) and ``summary``.

Negative-spec: deletes, moves and writes nothing (``summary.deleted`` is always 0, no ``apply`` flag); scans
only roots derived from ``repo_root``, plus this repo's throwaway folder under the configured scratch root
(never a drive walk); the only process spawn is one
``git worktree list --porcelain``; checkouts are identified by reading ``.git``, ``commondir``,
``objects/info/alternates`` and ``config`` directly.
"""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from coordinator_core import run_scratch
from coordinator_core.ipc import register_op
from coordinator_core.ops.fleet.checkout_inventory_contract import (
    REUSE_SLOT_RELPATH,
    CheckoutRecord,
    caller_for_dirname,
)
from coordinator_core.ops.fleet.scratch_hygiene_plan import (
    BENCHMARK_CLONES_DIRNAME,
    MIRROR_PARENT_DIRNAME,
    maker_pid,
    mirror_held,
    throwaway_roots,
)
from coordinator_core.temp_layout import THROWAWAY_DIRNAME
from coordinator_core.win_portability import no_console_creationflags

#: Whole-call allowance for the disk walks; each target gets a fair share of what remains.
DEFAULT_BUDGET_SECS = 0.35

#: Most directory entries one target's disk walk visits before it reports ``truncated``.
DEFAULT_ENTRY_BUDGET = 20_000

#: Nested git roots listed per scratch tree (the count is always exact within the walk).
MAX_NESTED_LISTED = 25

#: Most pids listed per reference set.
MAX_PIDS_LISTED = 10

_AGENT_WORKTREE_MARKER = ".claude/worktrees/"
_HOLD_DIRNAME = "scratch-hold"
#: Ceiling on the op's single `git worktree list` spawn.
_GIT_TIMEOUT_SECS = 20


def _norm(path: os.PathLike[str] | str) -> str:
    """Realpath, case-folded on the case-insensitive hosts: the one comparison form for every path here."""
    return os.path.normcase(os.path.realpath(str(path)))


def _fast_norm(path: os.PathLike[str] | str) -> str:
    """Case-folded absolute path without resolving links: for a path already known real (a walk entry, a cwd)."""
    return os.path.normcase(os.path.abspath(str(path)))


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _gitdir_of(checkout: Path) -> Path | None:
    """The checkout's git dir: its ``.git`` directory, or the target of a ``.git`` file's ``gitdir:`` line."""
    dot_git = checkout / ".git"
    try:
        mode = os.lstat(dot_git).st_mode
        if stat.S_ISDIR(mode):
            return dot_git
        if stat.S_ISREG(mode):
            text = _read_text(dot_git) or ""
            for line in text.splitlines():
                if line.startswith("gitdir:"):
                    target = Path(line[len("gitdir:"):].strip())
                    return target if target.is_absolute() else (checkout / target)
    except OSError:
        return None
    return None


def _common_dir(gitdir: Path) -> Path:
    text = _read_text(gitdir / "commondir")
    if text and text.strip():
        target = Path(text.strip())
        return target if target.is_absolute() else (gitdir / target)
    return gitdir


def _origin_url(common: Path) -> str | None:
    """The ``[remote "origin"]`` url of ``<common>/config``, normalized for comparison, else None."""
    text = _read_text(common / "config")
    if not text:
        return None
    in_origin = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_origin = line.replace(" ", "").lower() == '[remote"origin"]'
        elif in_origin and line.lower().startswith("url"):
            _, _, value = line.partition("=")
            url = value.strip().rstrip("/")
            if url.endswith(".git"):
                url = url[:-4]
            return os.path.normcase(url) if url else None
    return None


@dataclass(frozen=True)
class _Repo:
    """The repo whose checkouts are inventoried: its common dir, object dir and origin url, normalized."""

    root: Path
    common_norm: str
    objects_norm: str
    origin: str | None


def _load_repo(root: Path) -> _Repo | None:
    gitdir = _gitdir_of(root)
    if gitdir is None:
        return None
    common = _common_dir(gitdir)
    return _Repo(root, _norm(common), _norm(common / "objects"), _origin_url(common))


def _shares_repo(candidate: Path, repo: _Repo, gitdir: Path | None = None) -> str | None:
    """Evidence string when `candidate` is a checkout of `repo` (same common dir, alternates or origin), else None."""
    gitdir = gitdir or _gitdir_of(candidate)
    if gitdir is None:
        return None
    common = _common_dir(gitdir)
    if _norm(common) == repo.common_norm:
        return "shares the repo's common git dir"
    alternates = _read_text(common / "objects" / "info" / "alternates")
    if alternates:
        for line in alternates.splitlines():
            entry = line.strip()
            if not entry:
                continue
            alt = Path(entry)
            alt = alt if alt.is_absolute() else (common / "objects" / alt)
            if _norm(alt) == repo.objects_norm:
                return "objects/info/alternates names the repo's object dir"
    origin = _origin_url(common)
    if origin is not None and repo.origin is not None and origin == repo.origin:
        return "same origin url as the repo"
    return None


def _head_sha(gitdir: Path) -> str | None:
    """HEAD's sha read from files (loose ref, then packed-refs); None when unresolvable."""
    text = _read_text(gitdir / "HEAD")
    if not text:
        return None
    head = text.strip()
    if not head.startswith("ref:"):
        return head if len(head) >= 40 else None
    ref = head[4:].strip()
    common = _common_dir(gitdir)
    for base in (gitdir, common):
        loose = _read_text(base / ref)
        if loose and loose.strip():
            return loose.strip()
    packed = _read_text(common / "packed-refs")
    if packed:
        for line in packed.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return parts[0]
    return None


@dataclass
class _Walk:
    bytes: int = 0
    entries: int = 0
    truncated: bool = False
    git_roots: list[str] = field(default_factory=list)


def _walk(root: Path, *, entry_budget: int, deadline: float, skip: frozenset[str], find_git_roots: bool) -> _Walk:
    """Sum apparent file bytes under `root` with os.scandir; symlinks are not followed.

    Stops (``truncated``) past `entry_budget` entries or `deadline` (a ``time.perf_counter`` value). A
    directory in `skip` (normalized) is not entered. With `find_git_roots`, every directory below `root`
    holding a ``.git`` entry is collected."""
    out = _Walk()
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    out.entries += 1
                    if (out.entries & 255) == 0 and time.perf_counter() > deadline:
                        out.truncated = True
                        return out
                    if out.entries > entry_budget:
                        out.truncated = True
                        return out
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.name == ".git" and find_git_roots and current != str(root):
                            out.git_roots.append(current)
                        if entry.is_dir(follow_symlinks=False):
                            if skip and _fast_norm(entry.path) in skip:
                                continue
                            stack.append(entry.path)
                        else:
                            out.bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _git_spawn_worktree_list(repo_root: Path) -> list[dict[str, Any]] | None:
    """Parse ``git worktree list --porcelain``; None when git is unavailable or fails. The op's one spawn."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECS,
            stdin=subprocess.DEVNULL,
            **no_console_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    entries: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for line in proc.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            cur = {"path": line[len("worktree "):], "locked": False, "lock_reason": "", "head": None}
        elif not cur:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip() or None
        elif line.startswith("locked"):
            cur["locked"] = True
            cur["lock_reason"] = line[len("locked"):].strip()
        elif line == "":
            entries.append(cur)
            cur = {}
    return entries


def _mark_caller(directory: Path) -> tuple[str, dict | None]:
    """``<owner_kind>:<owner_id>`` from the directory's owner mark, else ``unknown``; plus the mark."""
    from coordinator_core import owner_mark

    mark = owner_mark.read_mark(directory)
    if mark is None:
        return "unknown", None
    return f"{mark['owner_kind']}:{mark['owner_id']}", mark


def _worktree_caller(entry: dict[str, Any]) -> tuple[str, str]:
    """Caller and basis for a linked worktree, from the lock reason through the one owner reader."""
    from coordinator_core.session.worktree_owner import worktree_owner

    owner = worktree_owner(bool(entry["locked"]), str(entry["lock_reason"]))
    if owner.verdict in ("live", "dead"):
        who = f"session:{owner.session_id}" if owner.session_id else f"pid:{owner.pid}"
        return who, f"worktree lock owner {owner.verdict}: {owner.basis}"
    if owner.verdict == "foreign":
        return "foreign-lock", owner.basis
    return "unattributed", owner.basis


@dataclass
class _Target:
    """One checkout to report, before disk and CPU are attached."""

    path: Path
    kind: str
    caller: str
    head_sha: str | None
    evidence: list[str]


def _collect_mirrors(repo_root: Path) -> list[_Target]:
    """No clean_overlay_verify mirror worktree exists: verification runs in the working tree."""
    return []


def _child_dirs(parent: Path) -> list[Path]:
    try:
        with os.scandir(parent) as it:
            return sorted((Path(e.path) for e in it if e.is_dir(follow_symlinks=False)), key=lambda p: p.name)
    except OSError:
        return []


def _classify_dir(path: Path, repo: _Repo) -> _Target | None:
    """A directory holding a checkout of `repo`: engine snapshot by clone prefix, else an EM duplicate."""
    gitdir = _gitdir_of(path)
    evidence = _shares_repo(path, repo, gitdir) if gitdir is not None else None
    if evidence is None or gitdir is None:
        return None
    engine = caller_for_dirname(path.name)
    if engine is not None:
        return _Target(path, "engine_snapshot", engine, _head_sha(gitdir), [f"clone prefix of {engine}", evidence])
    caller, mark = _mark_caller(path)
    notes = [evidence, "owner mark present" if mark else "no owner mark"]
    return _Target(path, "em_duplicate", caller, _head_sha(gitdir), notes)


def _throwaway_entries(repo_root: Path) -> list[tuple[Path, str]]:
    """``(path, folder)`` for every throwaway folder of this repo, benchmark-clones leftovers included."""
    found: list[tuple[Path, str]] = []
    for root in throwaway_roots(repo_root):
        for child in _child_dirs(root):
            if child.name == "pytest":
                continue
            if child.name == MIRROR_PARENT_DIRNAME:
                found.extend((key, str(child)) for key in _child_dirs(child))
            else:
                found.append((child, str(root)))
    bench = repo_root / "scratch" / BENCHMARK_CLONES_DIRNAME
    found.extend((child, str(bench)) for child in _child_dirs(bench))
    return found


def _maker_of(path: Path) -> tuple[str, int | None, bool | None]:
    """``(maker, maker_pid, maker_alive)``: a mirror key answers from its lock, any other from its name."""
    if path.parent.name == MIRROR_PARENT_DIRNAME:
        return MIRROR_PARENT_DIRNAME, None, mirror_held(path)
    pid = maker_pid(path.name)
    maker = caller_for_dirname(path.name)
    if maker is None:
        prefix = path.name if pid is None else path.name[: path.name.rfind(f"{pid}-")].rstrip("-_")
        maker = prefix or path.name
    return maker, pid, None if pid is None else run_scratch.pid_alive(pid)


def _collect_candidates(repo: _Repo, entries: list[dict[str, Any]] | None, seen: set[str]) -> list[_Target]:
    root = repo.root
    targets: list[_Target] = []

    def add(target: _Target | None) -> None:
        if target is None:
            return
        key = _norm(target.path)
        if key in seen:
            return
        seen.add(key)
        targets.append(target)

    if entries:
        for index, entry in enumerate(entries):
            path = Path(entry["path"])
            if index == 0:
                add(_Target(path, "primary", "primary", entry["head"], ["first entry of git worktree list"]))
            elif _AGENT_WORKTREE_MARKER in path.as_posix() + "/":
                caller, basis = _worktree_caller(entry)
                add(_Target(path, "agent_worktree", caller, entry["head"], [basis]))
            else:
                caller, mark = _mark_caller(path)
                add(
                    _Target(
                        path,
                        "em_duplicate",
                        caller,
                        entry["head"],
                        ["linked worktree outside .claude/worktrees", "owner mark present" if mark else "no owner mark"],
                    )
                )
    else:
        add(_Target(root, "primary", "primary", None, ["git worktree list unavailable; repo_root taken as primary"]))

    for target in _collect_mirrors(root):
        add(target)

    scratch = root.joinpath("scratch")
    slot_dir, bench_dir = scratch.joinpath(*REUSE_SLOT_RELPATH[1:]), scratch / BENCHMARK_CLONES_DIRNAME
    for child in _child_dirs(slot_dir):
        gitdir = _gitdir_of(child)
        if gitdir is not None:
            add(_Target(child, "engine_snapshot", "clean_clone_proof", _head_sha(gitdir), [f"reuse slot under scratch/{slot_dir.name}"]))
    for child in _child_dirs(bench_dir):
        gitdir = _gitdir_of(child)
        if gitdir is not None:
            caller = caller_for_dirname(child.name) or "isolated_clone"
            add(_Target(child, "engine_snapshot", caller, _head_sha(gitdir), ["under scratch/benchmark-clones"]))
    for entry, folder in _throwaway_entries(root):
        if folder == str(bench_dir):
            continue
        # The clone is the folder itself (mkdtemp_for_clone) or a child of it (fresh_git_clone).
        for candidate in (entry, *_child_dirs(entry)):
            gitdir = _gitdir_of(candidate)
            if gitdir is None or _shares_repo(candidate, repo, gitdir) is None:
                continue
            caller = _maker_of(entry)[0]
            add(_Target(candidate, "engine_snapshot", caller, _head_sha(gitdir), [f"under {folder}"]))
    for child in _child_dirs(scratch):
        if child in (slot_dir, bench_dir) or child.name == THROWAWAY_DIRNAME:
            continue
        add(_classify_dir(child, repo))
    for sibling in _child_dirs(root.parent):
        if _norm(sibling) == _norm(root):
            continue
        add(_classify_dir(sibling, repo))
    return targets


def _cpu_buckets(roots: Iterable[Path]) -> tuple[dict[str, float], dict[str, list[int]]]:
    """ONE process pass: live CPU seconds and pids per normalized root, a process counted under its deepest
    matching root (cmdline or cwd under the root, as ``isolated_clone._process_is_rooted_under`` decides)."""
    import psutil

    ordered = sorted({_norm(r) for r in roots}, key=len, reverse=True)
    cpu = {r: 0.0 for r in ordered}
    pids: dict[str, list[int]] = {r: [] for r in ordered}
    fold = sys.platform in ("win32", "darwin")
    me = os.getpid()
    for proc in psutil.process_iter():
        if proc.pid == me:
            continue
        try:
            cmdline = " ".join(proc.cmdline() or ())
        except (psutil.Error, OSError):
            cmdline = ""
        probe = cmdline.casefold() if fold else cmdline
        try:
            cwd = proc.cwd() or ""
        except (psutil.Error, OSError):
            cwd = ""
        cwd_norm = _fast_norm(cwd) if cwd else ""
        hit = None
        for root in ordered:
            if probe:
                idx = probe.find(root)
                while idx != -1:
                    end = idx + len(root)
                    if end == len(probe) or probe[end] in (os.sep, "/"):
                        hit = root
                        break
                    idx = probe.find(root, idx + 1)
            if hit is None and cwd_norm and (cwd_norm == root or cwd_norm.startswith(root + os.sep)):
                hit = root
            if hit is not None:
                break
        if hit is None:
            continue
        try:
            times = proc.cpu_times()
        except (psutil.Error, OSError):
            continue
        cpu[hit] += float(times.user) + float(times.system)
        pids[hit].append(proc.pid)
    return cpu, pids


def _mtime_utc(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return None


def _owner_alive(mark: dict | None) -> bool | None:
    if mark is None:
        return None
    from coordinator_core import owner_mark

    return owner_mark.owner_alive(mark)


def _disposition(*, pinned: bool, referenced: bool, mark: dict | None, alive: bool | None, engine_caller: str | None) -> tuple[str, str]:
    """Reclaim disposition and its basis. Only an owned, dead-owner, unreferenced, unpinned tree is reclaimable."""
    if pinned:
        return "keep", "pinned: an entry of the same name is held in scratch-hold"
    if referenced:
        return "keep", "referenced: a live process has its cmdline or cwd under this tree"
    if mark is not None and alive is False:
        return "reclaimable", "owner mark names an owner that is provably gone and no live process references the tree; reap through fleet.scratch_hygiene or the owner, not this op"
    if mark is not None:
        return "keep", "owner mark present and the owner is alive or its liveness is unprovable"
    if engine_caller is not None:
        return "keep", f"producer known by clone prefix ({engine_caller}) but no owner mark proves it dead"
    return "keep", "producer unestablished: no owner mark and no engine clone prefix; attribute an owner before any reclaim"


def _is_pinned(repo_root: Path, name: str) -> bool:
    return (repo_root / _HOLD_DIRNAME / name).exists()


def inventory(
    repo_root: Path | str,
    *,
    budget_secs: float = DEFAULT_BUDGET_SECS,
    entry_budget: int = DEFAULT_ENTRY_BUDGET,
) -> dict[str, Any]:
    """Inventory every checkout of `repo_root`'s repo; read-only (see the module docstring)."""
    started, cpu_started = time.perf_counter(), time.process_time()
    root = Path(repo_root).resolve()
    if root.parent == root:
        return {"error": "repo_root is a filesystem root; refusing a drive-wide scan", "exit_code": 2}
    repo = _load_repo(root)
    if repo is None:
        return {"error": f"repo_root {root} is not a git checkout (no .git)", "exit_code": 2}

    entries = _git_spawn_worktree_list(root)
    seen: set[str] = set()
    targets = _collect_candidates(repo, entries, seen)

    scratch = root / "scratch"
    trees: list[Path] = []
    for child in _child_dirs(scratch):
        if child.name in (REUSE_SLOT_RELPATH[1], BENCHMARK_CLONES_DIRNAME, THROWAWAY_DIRNAME) or _norm(child) in seen:
            continue
        trees.append(child)
    copies = _throwaway_entries(root)

    cpu, pids = _cpu_buckets([t.path for t in targets] + trees)

    skipped = [t.path for t in targets if t.kind != "primary"] + [scratch, root / ".claude" / "worktrees"]
    primary_skip = frozenset({_norm(p) for p in skipped} | {_fast_norm(p) for p in skipped})
    deadline_total = started + max(budget_secs, 0.0)
    plan: list[tuple[str, Any]] = [("checkout", t) for t in targets] + [("tree", p) for p in trees]
    plan += [("copy", p) for p, _folder in copies]
    walks: dict[str, _Walk] = {}
    copy_walks: dict[str, _Walk] = {}
    for index, (what, item) in enumerate(plan):
        path = item.path if what == "checkout" else item
        remaining = max(deadline_total - time.perf_counter(), 0.0)
        share = remaining / (len(plan) - index)
        skip = primary_skip if (what == "checkout" and item.kind == "primary") else frozenset()
        (copy_walks if what == "copy" else walks)[_norm(path)] = _walk(
            path,
            entry_budget=entry_budget,
            deadline=time.perf_counter() + share,
            skip=skip,
            find_git_roots=(what == "tree"),
        )

    checkouts: list[dict[str, Any]] = []
    by_caller: dict[str, dict[str, Any]] = {}
    for t in targets:
        key = _norm(t.path)
        walk = walks[key]
        record = CheckoutRecord(
            path=str(t.path),
            kind=t.kind,
            caller=t.caller,
            disk_bytes=walk.bytes,
            cpu_seconds=round(cpu.get(key, 0.0), 3),
            avoidable=t.kind == "em_duplicate",
            head_sha=t.head_sha,
            evidence=tuple(t.evidence),
        ).to_json()
        record["truncated"] = walk.truncated
        record["pids"] = pids.get(key, [])[:MAX_PIDS_LISTED]
        checkouts.append(record)
        bucket = by_caller.setdefault(
            t.caller, {"checkouts": 0, "disk_bytes": 0, "cpu_seconds": 0.0, "avoidable_disk_bytes": 0}
        )
        bucket["checkouts"] += 1
        bucket["disk_bytes"] += walk.bytes
        bucket["cpu_seconds"] = round(bucket["cpu_seconds"] + record["cpu_seconds"], 3)
        if record["avoidable"]:
            bucket["avoidable_disk_bytes"] += walk.bytes

    scratch_trees: list[dict[str, Any]] = []
    nested_em = 0
    for tree in trees:
        key = _norm(tree)
        walk = walks[key]
        engine_caller = caller_for_dirname(tree.name)
        owner, mark = _mark_caller(tree)
        alive = _owner_alive(mark)
        referenced = bool(pids.get(key))
        pinned = _is_pinned(root, tree.name)
        verdict, basis = _disposition(pinned=pinned, referenced=referenced, mark=mark, alive=alive, engine_caller=engine_caller)
        if mark is not None:
            producer, producer_basis = owner, "owner mark"
        elif engine_caller is not None:
            producer, producer_basis = engine_caller, "engine clone prefix"
        else:
            producer, producer_basis = "unknown", "no owner mark and no engine clone prefix"
        nested: list[dict[str, Any]] = []
        for git_root in walk.git_roots:
            shared = _shares_repo(Path(git_root), repo)
            nested_caller, _ = _mark_caller(Path(git_root))
            if shared is not None and caller_for_dirname(Path(git_root).name) is None:
                nested_em += 1
            nested.append(
                {
                    "path": git_root,
                    "checkout_of_this_repo": shared is not None,
                    "caller": nested_caller if nested_caller != "unknown" else producer,
                    "caller_basis": "own owner mark" if nested_caller != "unknown" else f"enclosing tree producer ({producer_basis})",
                }
            )
        scratch_trees.append(
            {
                "path": str(tree),
                "disk_bytes": walk.bytes,
                "truncated": walk.truncated,
                "nested_git_roots": len(nested),
                "nested_git_root_list": nested[:MAX_NESTED_LISTED],
                "producer": producer,
                "producer_basis": producer_basis,
                "owner_alive": alive,
                "pinned": pinned,
                "referenced_by_pids": pids.get(key, [])[:MAX_PIDS_LISTED],
                "referenced_cpu_seconds": round(cpu.get(key, 0.0), 3),
                "modified_utc": _mtime_utc(tree),
                "reclaim_disposition": verdict,
                "reclaim_basis": basis,
            }
        )

    throwaway: list[dict[str, Any]] = []
    now = time.time()
    for path, folder in copies:
        walk = copy_walks[_norm(path)]
        maker, pid, alive = _maker_of(path)
        try:
            age = round(max(now - path.stat().st_mtime, 0.0), 1)
        except OSError:
            age = None
        throwaway.append(
            {
                "path": str(path),
                "folder": folder,
                "maker": maker,
                "maker_pid": pid,
                "maker_alive": alive,
                "age_secs": age,
                "disk_bytes": walk.bytes,
                "truncated": walk.truncated,
            }
        )

    by_kind: dict[str, int] = {}
    for rec in checkouts:
        by_kind[rec["kind"]] = by_kind.get(rec["kind"], 0) + 1
    summary = {
        "deleted": 0,
        "written": 0,
        "checkouts": len(checkouts),
        "by_kind": by_kind,
        "avoidable_disk_bytes": sum(r["disk_bytes"] for r in checkouts if r["avoidable"]),
        "scratch_trees": len(scratch_trees),
        "scratch_tree_disk_bytes": sum(t["disk_bytes"] for t in scratch_trees),
        "nested_em_duplicate_roots": nested_em,
        "throwaway": len(throwaway),
        "throwaway_disk_bytes": sum(c["disk_bytes"] for c in throwaway),
        "truncated_any": any(r["truncated"] for r in [*checkouts, *scratch_trees, *throwaway]),
        "git_spawns": 1,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "process_ms": round((time.process_time() - cpu_started) * 1000, 1),
    }
    return {
        "repo_root": str(root),
        "checkouts": checkouts,
        "by_caller": by_caller,
        "scratch_trees": scratch_trees,
        "throwaway": throwaway,
        "summary": summary,
        "exit_code": 0,
    }


def _non_negative_number(value: Any, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
        return default
    return float(value)


@register_op("fleet.checkout_inventory")
async def _handler(params: dict, repo_root=None) -> dict:
    """fleet.checkout_inventory — keyed on the ``repo_root`` param (_OP_KEY_SCOPE="none"), not the caller's tree.

    params: ``repo_root`` (default ``.``), ``budget_secs`` (disk-walk allowance, default 0.35),
    ``entry_budget`` (entries visited per target, default 20000); a walk past either reports ``truncated``.
    """
    p = dict(params or {})
    return await asyncio.to_thread(
        inventory,
        p.get("repo_root") or ".",
        budget_secs=_non_negative_number(p.get("budget_secs"), DEFAULT_BUDGET_SECS),
        entry_budget=int(_non_negative_number(p.get("entry_budget"), DEFAULT_ENTRY_BUDGET)),
    )
