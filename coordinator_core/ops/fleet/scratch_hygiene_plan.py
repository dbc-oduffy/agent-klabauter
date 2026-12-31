"""Read-only purge planner for ``fleet.scratch_hygiene``: classify each top-level entry of
``<repo>/scratch``, ``<repo>/state/scratch`` and ``coordinator_temp_root(repo)`` into the
contract's action set. Nothing under ``state/queue-grind`` or ``.coordinator-local/coordinator-sessions``
(live claims, commit ledger, run fires; ``session.reap`` owns ended sessions) is ever a candidate.

``scratch/benchmark-clones`` and this repo's ``throwaway.noindex/<repo>`` folders
(``throwaway_roots``) are not entries: their children are, and one whose name carries a live
maker pid is ``skipped-live`` at any age. ``pytest/`` in a throwaway folder is never one, and
each ``warm-idle-mirror/<key>`` is kept while another process holds ``<key>.lock``.

``scratch/warp/`` is not an entry: each run's directory and its ``.workflow.mjs`` and
``.workflow.mjs.emitted.json`` files are. An entry of an open run is ``skipped-live``
(``open-run-close-job:<run_id>``) while its close-job record holds a ``queued`` leg inside
the record's deadline or is not a valid record; with no record it is ``skipped-live``
(``open-run-no-close-job:<name>``) until quiet for 7 days. After that, or with every leg
finished, it is still ``skipped-live`` (``unlanded-run-open-plan:<run_id>``) while the run has
not landed and the plan its sizing names is open: a refire starts from these files.

``scratch/codex-home`` and ``scratch/codex-tmp`` are ``skipped-live`` (``codex-worker-running``)
while a Codex worker runs in the repo.

Negative spec: never deletes, never follows a link, spawns a process
except to ask git about a repository inside an entry it would delete (``unique_git_work``), never walks
scratch-hold, ``_fleet`` or system Temp. The deletion record's one ``git grep`` is made on the
apply side, not here.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from coordinator_core import run_scratch
from coordinator_core.benchmarks.isolated_clone import _MAKER_PID_RE
from coordinator_core.group_em import session_registry
from coordinator_core.install.junction import is_junction
from coordinator_core.ops.deletion_journal import codex_scratch_in_use
from coordinator_core.ops.fleet.scratch_hygiene_nag import hold_pending_marker
from coordinator_core.ops.fleet.scratch_hygiene_records import purge_record
from coordinator_core.ops.unique_git_work import TooBig, work_only_in
from coordinator_core.run_plan_state import (
    OPEN,
    PLAN_STATUS_RE as _STATUS_RE,
    PLAN_TERMINAL_STATUSES as _PLAN_TERMINAL_STATUSES,
    UNREADABLE,
    run_plan_state,
)
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.temp_layout import (
    THROWAWAY_DIRNAME,
    coordinator_temp_root,
    throwaway_dir,
    throwaway_folder_of,
)

BENCHMARK_CLONES_DIRNAME = "benchmark-clones"
MIRROR_PARENT_DIRNAME = "warm-idle-mirror"
_LOCK_SUFFIX = ".lock"
_DAY = 86400.0
_PYTEST_DIRNAME = "pytest"
_WARP_DIRNAME = "warp"
_RUN_FILE_SUFFIXES = (".workflow.mjs.emitted.json", ".workflow.mjs")
OPEN_RUN_NO_RECORD_QUIESCENCE_HOURS = 168
CURSOR_NAME = ".scratch-hygiene-cursor"
#: ``skipped-budget`` reason for an entry cut by its own allowance; it was walked, so the cursor passes it.
ENTRY_OVER_ALLOWANCE = "entry-over-allowance"
_CODEX_ENTRIES = ("scratch/codex-home", "scratch/codex-tmp")


_PLANS_RELDIR = ("docs", "plans")
_SCRATCH_CITE_RE = re.compile(r"scratch/(?:warp/)?[\w.\-]+")


def _plan_files(plans: Path) -> list[tuple[Path, str]]:
    """``(directory, file name)`` for ``docs/plans`` and each month subdirectory beneath it."""
    found: list[tuple[Path, str]] = []
    try:
        top = sorted(os.scandir(plans), key=lambda e: e.name)
    except OSError:
        return found
    for entry in top:
        if entry.is_dir(follow_symlinks=False):
            try:
                found.extend((Path(entry.path), n) for n in sorted(os.listdir(entry.path)))
            except OSError:
                continue
        else:
            found.append((plans, entry.name))
    return found


def _collect(text: str, name: str, cited: dict[str, str]) -> None:
    for m in _SCRATCH_CITE_RE.finditer(text):
        start = m.start()
        lead = "state/" if text.startswith("state/", start - 6) and start >= 6 else ""
        cited.setdefault((lead + m.group(0)).rstrip(".").lower(), name)


def _plan_scratch_citations(repo_root: Path) -> dict[str, str]:
    """Scratch entries (repo-relative, posix) cited by a non-terminal plan body or its evidence
    file, each mapped to one citing file's name. One in-process read of ``docs/plans`` and its
    month subdirectories, no spawn. A plan with no readable status counts as non-terminal."""
    cited: dict[str, str] = {}
    files = _plan_files(repo_root.joinpath(*_PLANS_RELDIR))
    terminal: dict[Path, bool] = {}
    for folder, name in files:
        if not name.endswith(".md"):
            continue
        try:
            with open(folder / name, encoding="utf-8", errors="replace") as fh:
                head = fh.read(2000)
                m = _STATUS_RE.search(head)
                is_terminal = m is not None and m.group(1).lower() in _PLAN_TERMINAL_STATUSES
                terminal[folder / name[:-3]] = is_terminal
                text = "" if is_terminal else head + fh.read()
        except OSError:
            continue
        _collect(text, name, cited)
    for folder, name in files:
        if not name.endswith(".evidence.yaml") or terminal.get(folder / name[: -len(".evidence.yaml")], False):
            continue
        try:
            text = (folder / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        _collect(text, name, cited)
    return cited


KEEP_MANIFEST_RELPATH = "state/scratch-keep.yaml"


def _keep_until_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _keep_manifest(repo_root: Path) -> Optional[dict[str, tuple[date, str]]]:
    """Rows of ``state/scratch-keep.yaml`` (``keep: [{path, keep_until, reason}]``) as repo-relative
    lower-case posix path -> ``(keep_until, reason)``. An absent file is an empty manifest; a file that
    exists but cannot be read or parsed (or has a malformed row) is ``None``, and the caller keeps everything."""
    try:
        text = (repo_root / KEEP_MANIFEST_RELPATH).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    try:
        import yaml

        doc = yaml.safe_load(text)
        if doc is None:
            return {}
        rows = doc.get("keep") if isinstance(doc, dict) else None
        if rows is None and isinstance(doc, dict) and not doc:
            return {}
        if not isinstance(rows, list):
            return None
        kept: dict[str, tuple[date, str]] = {}
        for row in rows:
            path = str(row["path"]).replace("\\", "/").strip("/").lower()
            if not path:
                return None
            until = _keep_until_date(row["keep_until"])
            prior = kept.get(path)
            if prior is None or until > prior[0]:
                kept[path] = (until, str(row.get("reason", "")))
        return kept
    except Exception:
        return None


def kept_scratch_paths(repo_root: Path) -> Optional[frozenset[str]]:
    """Repo-relative lower-case posix paths the manifest still keeps today; None means keep everything."""
    manifest = _keep_manifest(repo_root)
    if manifest is None:
        return None
    today = datetime.now(timezone.utc).date()
    return frozenset(path for path, (until, _reason) in manifest.items() if today <= until)


def manifest_covers(kept: str, rel: str) -> bool:
    """True when keeping ``kept`` means the entry ``rel`` must stay: the same path, inside it, or holding it."""
    rel = rel.lower()
    return rel == kept or rel.startswith(kept + "/") or kept.startswith(rel + "/")


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_link(path: str | os.PathLike[str]) -> bool:
    return os.path.islink(path) or is_junction(path)


def throwaway_roots(repo_root: str | os.PathLike[str]) -> list[Path]:
    """This repo's throwaway folders, existing or not: the configured one, then the repo fallback.

    A ``repo_root`` that is itself inside a throwaway folder answers only its own fallback, so a
    copy never claims the folder holding its siblings."""
    repo_root = Path(repo_root)
    fallback = repo_root / "scratch" / THROWAWAY_DIRNAME / coordinator_temp_root(repo_root).name
    if throwaway_folder_of(repo_root) is not None:
        return [fallback]
    configured = throwaway_dir(repo_root)
    return [fallback] if configured == fallback else [configured, fallback]


def maker_pid(name: str) -> Optional[int]:
    """The maker pid a throwaway folder name carries (``<prefix><pid>-<6 hex>``), else None."""
    match = _MAKER_PID_RE.search(name)
    return int(match.group(1)) if match else None


def is_mirror_entry(entry: str | os.PathLike[str]) -> bool:
    """True for a child of ``throwaway.noindex/<repo>/warm-idle-mirror``."""
    parent = Path(entry).parent
    return parent.name == MIRROR_PARENT_DIRNAME and parent.parent.parent.name == THROWAWAY_DIRNAME


def _is_copy_entry(entry: str) -> bool:
    parent = Path(entry).parent
    if parent.name == BENCHMARK_CLONES_DIRNAME:
        return parent.parent.name == "scratch"
    return parent.parent.name == THROWAWAY_DIRNAME


@contextlib.contextmanager
def mirror_lock(entry: str | os.PathLike[str]) -> Iterator[bool]:
    """Yield False while another holder has the mirror key's ``<key>.lock``; else True, holding it
    for the scope. Never blocks, creates or deletes the lock file; an unopenable one reads as held."""
    from coordinator_core.locked_write import _plat_try_lock, _plat_unlock

    path = os.fspath(entry)
    if not path.endswith(_LOCK_SUFFIX):
        path += _LOCK_SUFFIX
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        yield True
        return
    except OSError:
        yield False
        return
    try:
        if not _plat_try_lock(fd):
            yield False
            return
        try:
            yield True
        finally:
            _plat_unlock(fd)
    finally:
        os.close(fd)


def mirror_held(entry: str | os.PathLike[str]) -> bool:
    """True while the mirror key's lock is held."""
    with mirror_lock(entry) as free:
        return not free


@dataclass
class _Context:
    """Per-plan caches: the registry is read once, the POSIX open-file set is built at most once."""

    registry_dir: Optional[Path] = None
    _live: Optional[list[session_registry.RegistryRow]] = field(default=None, repr=False)
    _open_files: Optional[set[str]] = field(default=None, repr=False)
    _plan_cites: Optional[dict[str, str]] = field(default=None, repr=False)
    _keep: Any = field(default=False, repr=False)
    _roots: Optional[dict[str, Path]] = field(default=None, repr=False)
    _codex: Optional[bool] = field(default=None, repr=False)
    _run_list: Any = field(default=None, repr=False)

    def run_list(self, repo_root: Path):
        if self._run_list is None:
            from coordinator_core.ops import kept_runs

            self._run_list = kept_runs.open_pass(repo_root, "scratch_hygiene")
        return self._run_list

    def run_listed(self, repo_root: Path, entry: str) -> bool:
        try:
            return self.run_list(repo_root).holds(os.path.abspath(entry))
        except Exception:  # noqa: BLE001 -- invariant: an unanswered list keeps
            return True

    def run_list_unmatched(self, repo_root: Path) -> list[str]:
        try:
            return self.run_list(repo_root).report()
        except Exception as exc:  # noqa: BLE001
            return [f"kept-runs: check failed, keeping everything: {exc!r}"]

    def codex_in_use(self, repo_root: Path) -> bool:
        if self._codex is None:
            self._codex = codex_scratch_in_use(repo_root)
        return self._codex

    def root_refusal(self, repo_root: Path, entry: str) -> Optional[str]:
        """The refusal reason when ``entry`` is a candidate root that must not be listed, else None."""
        if self._roots is None:
            self._roots = {_norm(r): a for r, _p, a in _candidate_roots(repo_root)}
        anchor = self._roots.get(_norm(entry))
        return None if anchor is None else _root_refusal(Path(entry), anchor)

    def keep_manifest(self, repo_root: Path) -> Optional[dict[str, tuple[date, str]]]:
        if self._keep is False:
            self._keep = _keep_manifest(repo_root)
        return self._keep

    def plan_cites(self, repo_root: Path) -> dict[str, str]:
        if self._plan_cites is None:
            self._plan_cites = _plan_scratch_citations(repo_root)
        return self._plan_cites

    def live_rows(self) -> list[session_registry.RegistryRow]:
        if self._live is None:
            self._live = [
                r for r in session_registry.read_rows(self.registry_dir) if session_registry.pid_alive(r.pid)
            ]
        return self._live

    def prime(self, repo_root: Path) -> None:
        """Load the registry, keep manifest and plan citations ahead of the first entry."""
        self.live_rows()
        self.keep_manifest(repo_root)
        self.plan_cites(repo_root)
        try:
            self.run_list(repo_root)
        except Exception:  # noqa: BLE001 -- run_listed asks again and keeps
            pass

    def open_files(self) -> set[str]:
        if self._open_files is None:
            found: set[str] = set()
            try:
                import psutil
            except ImportError:
                psutil = None
            if psutil is not None:
                for row in self.live_rows():
                    try:
                        for of in psutil.Process(row.pid).open_files():
                            found.add(_norm(of.path))
                    except (psutil.Error, OSError):
                        continue
            self._open_files = found
        return self._open_files


@dataclass
class _Walk:
    files: int = 0
    bytes: int = 0
    newest: float = 0.0
    young: bool = False
    out_of_time: bool = False
    paths: list[str] = field(default_factory=list)


def _entry_is_junction(e: os.DirEntry) -> bool:
    probe = getattr(e, "is_junction", None)
    return probe() if probe is not None else is_junction(e.path)


def _walk(top: str, cutoff: float, deadline: Optional[float] = None) -> _Walk:
    """No-follow scandir walk; stops at the first node newer than ``cutoff``, or sets
    ``out_of_time`` at the first directory read past ``deadline``.

    A nested link is skipped entirely: its own mtime is not a write into the entry.
    """
    w = _Walk()
    try:
        st = os.lstat(top)
    except OSError:
        return w
    w.newest = st.st_mtime
    if st.st_mtime > cutoff:
        w.young = True
        return w
    if not stat.S_ISDIR(st.st_mode):
        w.files, w.bytes, w.paths = 1, st.st_size, [top]
        return w
    stack = [top]
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            w.out_of_time = True
            return w
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink() or _entry_is_junction(e):
                        continue
                    s = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if s.st_mtime > w.newest:
                    w.newest = s.st_mtime
                if s.st_mtime > cutoff:
                    w.young = True
                    return w
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                    continue
                w.files += 1
                w.bytes += s.st_size
                w.paths.append(e.path)
    return w


#: Clones the benchmark helper makes and reaps itself; what they hold is never anyone's work.
_DISPOSABLE_CLONES = frozenset({BENCHMARK_CLONES_DIRNAME, THROWAWAY_DIRNAME})


def _may_hold_repository(w: _Walk) -> bool:
    inside = os.sep + ".git"
    return any(p.endswith((os.sep + "HEAD", inside)) or inside + os.sep in p for p in w.paths)


def _tree_totals(path: str) -> tuple[int, int]:
    w = _walk(path, float("inf"))
    return w.files, w.bytes


if os.name == "nt":

    def _busy(paths: list[str], deadline: Optional[float] = None) -> Optional[bool]:
        """True when any file refuses a share-mode-0 open: held by a process. None when
        ``deadline`` passes before every file is probed."""
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        invalid = wintypes.HANDLE(-1).value
        generic_read, open_existing = 0x80000000, 3
        for i, p in enumerate(paths):
            if deadline is not None and not i % 256 and time.monotonic() >= deadline:
                return None
            full = os.path.abspath(p)
            h = k32.CreateFileW(full if full.startswith("\\\\") else "\\\\?\\" + full, generic_read, 0, None, open_existing, 0x80, None)
            if h == invalid or h is None:
                return True
            k32.CloseHandle(h)
        return False

    def _has_open_handle(entry: str, walk: _Walk, ctx: _Context, deadline: Optional[float] = None) -> Optional[bool]:
        return _busy(walk.paths, deadline)

else:

    def _has_open_handle(entry: str, walk: _Walk, ctx: _Context, deadline: Optional[float] = None) -> Optional[bool]:
        """POSIX unlink never blocks on an open file; the gate is registry-live pids holding a file under the entry."""
        prefix = _norm(entry) + os.sep
        return any(p.startswith(prefix) or p == prefix[:-1] for p in ctx.open_files())


def _open_run_state(entry: str, repo_root: Path, now: float) -> Optional[tuple[str, str]]:
    """For an entry directly under ``<repo>/scratch/warp``: ``("record", run_id)`` when its
    close-job record marks the run open, ``("none", name)`` when no record exists, and None
    for any other entry or a run whose legs all have an outcome.

    ``run_close`` is imported here, not at module top, and only after the cheap directory
    check: the dispatch_emit package pulls the ops tree into this fleet module.
    """
    if _norm(os.path.dirname(entry)) != _norm(repo_root / "scratch" / _WARP_DIRNAME):
        return None
    from coordinator_core.ops.dispatch_emit.run_close import STATUSES, close_job_path

    name = os.path.basename(entry)
    for suffix in _RUN_FILE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    run_id = f"{name}.workflow"
    try:
        with open(repo_root / close_job_path(run_id), encoding="utf-8") as fh:
            record = json.load(fh)
    except FileNotFoundError:
        return ("none", name)
    except (OSError, ValueError):
        return ("record", run_id)
    legs = record.get("legs") if isinstance(record, dict) else None
    if not isinstance(legs, dict):
        return ("record", run_id)
    unfinished = any(
        not (isinstance(leg, dict) and leg.get("status") in STATUSES and leg.get("status") != "queued")
        for leg in legs.values()
    )
    if not unfinished:
        return None
    try:
        deadline = datetime.fromisoformat(str(record.get("deadline", "")))
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        late = datetime.fromtimestamp(now, timezone.utc) > deadline
    except (ValueError, TypeError):
        late = True
    return None if late else ("record", run_id)


_STAGED_RE = re.compile(r"\.(?:staged|start)-[0-9a-f]+$")
_LAUNCHER_RE = re.compile(r"resume-(.+)-[0-9a-f]{6}\.launcher")


def _warp_run_id(name: str) -> str:
    """The run a ``scratch/warp`` entry belongs to: its folder, script, receipt, staged script or resume launcher."""
    name = name.removesuffix(".start-args.json")
    for suffix in _RUN_FILE_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    launcher = _LAUNCHER_RE.fullmatch(name)
    return launcher.group(1) if launcher else _STAGED_RE.sub("", name)


def _unlanded_run_of_open_plan(entry: str, repo_root: Path) -> Optional[str]:
    """The run id when ``entry`` belongs to a run that has not landed and whose plan is open, else None.

    invariant: a record that exists but cannot be read keeps the entry. A run with no record, no sizing
    or no plan on disk is not held here."""
    if _norm(os.path.dirname(entry)) != _norm(repo_root / "scratch" / _WARP_DIRNAME):
        return None
    run_id = _warp_run_id(os.path.basename(entry))
    return run_id if run_plan_state(repo_root, run_id).state in (OPEN, UNREADABLE) else None


def classify_entry(
    entry: str | os.PathLike[str],
    *,
    repo_root: str | os.PathLike[str],
    quiescence_hours: float = 24,
    verify_copy: Optional[Mapping[str, str]] = None,
    registry_dir: Optional[Path] = None,
    now: Optional[float] = None,
    deadline: Optional[float] = None,
    entry_allowance: Optional[float] = None,
    _ctx: Optional[_Context] = None,
) -> dict[str, Any]:
    """Gate one top-level entry and return its purge record (``would-delete`` or one ``skipped-*``).

    Usable as apply's ``recheck``: it reads current disk state on every call. ``deadline`` is a
    ``time.monotonic()`` instant: past it the entry is reported ``skipped-budget`` unwalked
    (``budget-exhausted``), since the walk and the probe both scale with the entry's file count.
    ``entry_allowance`` (seconds) caps this one entry's walk and probe: an entry that outruns it is
    ``skipped-budget`` with ``ENTRY_OVER_ALLOWANCE``, so the shared ``deadline`` is never spent by it.
    """
    entry = os.fspath(entry)
    repo_root = Path(repo_root)
    repo = repo_root.name
    ctx = _ctx or _Context(registry_dir=registry_dir)
    now = time.time() if now is None else now

    def rec(action: str, w: Optional[_Walk] = None, reason: str = "") -> dict[str, Any]:
        newest = w.newest if w is not None and w.newest else now
        return purge_record(
            repo, entry, action,
            bytes=w.bytes if w else 0,
            files=w.files if w else 0,
            age_days=round(max(now - newest, 0.0) / _DAY, 2),
            reason=reason,
            repo_root=repo_root,
        )

    if deadline is not None and time.monotonic() >= deadline:
        return rec("skipped-budget", reason="budget-exhausted")

    refused = ctx.root_refusal(repo_root, entry)
    if refused is not None:
        return rec("skipped-link", reason=refused)

    if _is_link(entry):
        return rec("skipped-link", reason="link-not-followed")

    if hold_pending_marker(entry) is not None:
        return rec("skipped-hold-pending", reason="move-to-hold-marker")

    if is_mirror_entry(entry):
        if mirror_held(entry):
            return rec("skipped-live", reason="mirror-lock-held")
        if entry.endswith(_LOCK_SUFFIX) and os.path.isdir(entry[: -len(_LOCK_SUFFIX)]):
            return rec("skipped-live", reason="mirror-lock-of-kept-folder")
    elif _is_copy_entry(entry):
        pid = maker_pid(os.path.basename(entry))
        if pid is not None and run_scratch.pid_alive(pid):
            return rec("skipped-live", reason=f"maker-alive:{pid}")

    open_run = _open_run_state(entry, repo_root, now)
    if open_run is not None and open_run[0] == "record":
        return rec("skipped-live", reason=f"open-run-close-job:{open_run[1]}")

    here = _norm(entry)
    for row in ctx.live_rows():
        cwd = _norm(row.cwd) if row.cwd else ""
        if cwd and (cwd == here or cwd.startswith(here + os.sep)):
            return rec("skipped-live", reason=f"live-session-cwd:{row.session_id}")

    try:
        rel = Path(here).relative_to(_norm(repo_root)).as_posix()
    except ValueError:
        rel = ""
    manifest = ctx.keep_manifest(repo_root)
    if manifest is None:
        return rec("skipped-live", reason=f"keep-manifest-unreadable:{KEEP_MANIFEST_RELPATH}")
    today = datetime.fromtimestamp(now, timezone.utc).date()
    held_row = next(
        (row for kept, row in manifest.items() if rel and today <= row[0] and manifest_covers(kept, rel)), None
    )
    if held_row is not None:
        return rec("skipped-live", reason=f"kept-by-manifest:{KEEP_MANIFEST_RELPATH}:until-{held_row[0].isoformat()}:{held_row[1]}")

    if rel.lower() in _CODEX_ENTRIES and ctx.codex_in_use(repo_root):
        return rec("skipped-live", reason="codex-worker-running")

    no_record = open_run is not None and open_run[0] == "none"
    hours = max(quiescence_hours, OPEN_RUN_NO_RECORD_QUIESCENCE_HOURS) if no_record else quiescence_hours
    cutoff = now - hours * 3600.0
    limit = deadline
    if entry_allowance is not None:
        own = time.monotonic() + entry_allowance
        limit = own if deadline is None else min(deadline, own)

    def cut() -> dict[str, Any]:
        shared_spent = deadline is not None and time.monotonic() >= deadline
        return rec("skipped-budget", reason="budget-exhausted" if shared_spent else ENTRY_OVER_ALLOWANCE)

    w = _walk(entry, cutoff, limit)
    if w.out_of_time:
        return cut()
    if w.young and no_record:
        return rec("skipped-live", w, reason=f"open-run-no-close-job:{open_run[1]}")
    if w.young:
        return rec("skipped-young", w, reason=f"written-within-{quiescence_hours:g}h")

    if rel:
        citer = ctx.plan_cites(repo_root).get(rel.lower())
        if citer:
            return rec("skipped-live", w, reason=f"cited-by-open-plan:{citer}")

    held_run = _unlanded_run_of_open_plan(entry, repo_root)
    if held_run is not None:
        return rec("skipped-live", w, reason=f"unlanded-run-open-plan:{held_run}")

    if verify_copy and _norm(verify_copy.get("source", "")) == here:
        src = _tree_totals(entry)
        dst = _tree_totals(verify_copy.get("dest", ""))
        if src != dst:
            return rec("skipped-unverified", w, reason=f"copy-mismatch:files={src[0]}/{dst[0]},bytes={src[1]}/{dst[1]}")

    held = _has_open_handle(entry, w, ctx, limit)
    if held is None:
        return cut()
    if held:
        return rec("skipped-live", w, reason="open-handle")

    if rel and _may_hold_repository(w) and _DISPOSABLE_CLONES.isdisjoint(rel.split("/")):
        try:
            only_here = work_only_in(entry, lambda: limit is not None and time.monotonic() >= limit)
        except TooBig:
            return cut()
        if only_here:
            return rec("skipped-live", w, reason=f"git-work-only-here:{only_here}")

    if ctx.run_listed(repo_root, entry):
        return rec("skipped-live", w, reason="kept-by-run-list")

    return rec("would-delete", w)


def _entries(root: Path) -> list[tuple[str, bool]]:
    """``(path, is_dir)`` for each child of ``root``; the type comes free with the listing."""
    try:
        with os.scandir(root) as it:
            return [(e.path, _is_real_dir(e)) for e in it]
    except OSError:
        return []


def _is_real_dir(e: os.DirEntry) -> bool:
    try:
        return e.is_dir(follow_symlinks=False) and not _entry_is_junction(e)
    except OSError:
        return False


def _candidate_roots(repo_root: Path) -> tuple[tuple[Path, Optional[str], Path], ...]:
    """``(root, per-run subdirectory name, anchor)``: the root's realpath must stay under the anchor's."""
    temp_root = coordinator_temp_root(repo_root)
    return (
        (repo_root / "scratch", _WARP_DIRNAME, repo_root),
        (repo_root / "state" / "scratch", None, repo_root),
        (temp_root, _PYTEST_DIRNAME, temp_root.parent),
        *(
            (root, MIRROR_PARENT_DIRNAME, repo_root if root.is_relative_to(repo_root) else root.parents[1])
            for root in throwaway_roots(repo_root)
        ),
    )


def _real(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(path))


def _root_refusal(root: Path, anchor: Path) -> Optional[str]:
    """Why ``root`` must not be listed: it is a symlink or junction, or its realpath leaves ``anchor``'s
    (a linked ``state`` makes ``state/scratch`` escape without being a link itself). None when listable or absent."""
    if not os.path.lexists(root):
        return None
    target = os.path.realpath(root)
    if _is_link(root):
        return f"link-root-not-followed:target={target}"
    base = _real(anchor)
    if _real(root) != base and not _real(root).startswith(base + os.sep):
        return f"root-outside-anchor:target={target}"
    return None


def _order_key(roots: list[str], path: str, is_dir: bool) -> tuple[int, int, str]:
    """Directories sort before files: a file entry is one stat, a directory is the walk that can hold the bytes."""
    norm = _norm(path)
    for i, root in enumerate(roots):
        if norm.startswith(root + os.sep):
            return (not is_dir, i, norm)
    return (not is_dir, len(roots), norm)


def candidate_scan(repo_root: str | os.PathLike[str]) -> list[tuple[str, bool]]:
    """``(path, is_dir)`` for every top-level entry in ``<repo>/scratch``, ``<repo>/state/scratch`` and
    ``coordinator_temp_root(repo)``, directories first so the shared budget reaches them before the files.
    ``pytest/`` under the Temp root and ``warp/`` under scratch are not entries: their
    per-run children are. The op's own cursor file (``CURSOR_NAME`` and its temp files) is never one."""
    repo_root = Path(repo_root)
    roots = [_norm(root) for root, _per_run, _anchor in _candidate_roots(repo_root)]
    found: list[tuple[str, bool]] = []
    for root, per_run, anchor in _candidate_roots(repo_root):
        if _root_refusal(root, anchor) is not None:
            found.append((str(root), False))
            continue
        for p, is_dir in _entries(root):
            base = os.path.basename(p)
            if base.startswith(CURSOR_NAME):
                continue
            if root == repo_root / "scratch":
                if base == THROWAWAY_DIRNAME:
                    continue
                if base == BENCHMARK_CLONES_DIRNAME and is_dir:
                    found.extend(_entries(Path(p)))
                    continue
            if per_run == MIRROR_PARENT_DIRNAME and base == _PYTEST_DIRNAME:
                continue
            if base == per_run and is_dir:
                found.extend(_entries(Path(p)))
            else:
                found.append((p, is_dir))
    found.sort(key=lambda pd: _order_key(roots, pd[0], pd[1]))
    return found


def purge_candidates(repo_root: str | os.PathLike[str]) -> list[str]:
    """The paths of ``candidate_scan``, in its order."""
    return [p for p, _is_dir in candidate_scan(repo_root)]


def ordered_candidate_scan(
    repo_root: str | os.PathLike[str], cursor: Optional[str] = None, cursor_is_dir: Optional[bool] = None
) -> list[tuple[str, bool]]:
    """``candidate_scan`` rotated to start at the first entry ordered after ``cursor`` (a path),
    wrapping at the end. The cursor names an entry, not a position, so deletions since it was
    written do not shift the resume point. No cursor, or one ordered after every entry, starts at the top.
    ``cursor_is_dir`` is the cursor's recorded type; unrecorded, it is read from disk, and a cursor
    gone from disk counts as a directory."""
    repo_root = Path(repo_root)
    scan = candidate_scan(repo_root)
    if not cursor:
        return scan
    if cursor_is_dir is None:
        try:
            cursor_is_dir = stat.S_ISDIR(os.lstat(cursor).st_mode)
        except OSError:
            cursor_is_dir = True
    roots = [_norm(root) for root, _per_run, _anchor in _candidate_roots(repo_root)]
    key = _order_key(roots, cursor, cursor_is_dir)
    start = next((i for i, (p, d) in enumerate(scan) if _order_key(roots, p, d) > key), 0)
    return scan[start:] + scan[:start]


def plan_purge(
    repo_root: str | os.PathLike[str],
    *,
    quiescence_hours: float = 24,
    verify_copy: Optional[Mapping[str, str]] = None,
    registry_dir: Optional[Path] = None,
    now: Optional[float] = None,
    deadline: Optional[float] = None,
    candidates: Optional[list[str]] = None,
    first_unbounded: bool = False,
    entry_allowance: Optional[float] = None,
    ctx: Optional[_Context] = None,
) -> list[dict[str, Any]]:
    """Dry-run purge records for every candidate entry (``candidates`` when given, else
    ``purge_candidates``). Deletes nothing. A missing root yields no records.
    ``first_unbounded`` exempts the first entry from the shared ``deadline`` (``entry_allowance``
    still caps it), so a call always gates one."""
    repo_root = Path(repo_root)
    ctx = ctx or _Context(registry_dir=registry_dir)
    now = time.time() if now is None else now
    return [
        classify_entry(
            p,
            repo_root=repo_root,
            quiescence_hours=quiescence_hours,
            verify_copy=verify_copy,
            now=now,
            deadline=None if first_unbounded and i == 0 else deadline,
            entry_allowance=entry_allowance,
            _ctx=ctx,
        )
        for i, p in enumerate(purge_candidates(repo_root) if candidates is None else candidates)
    ]
