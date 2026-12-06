"""baseline-export: check out a commit, run a runner argv inside it, remove the tree in a finally.

The CLI builds a shared-object git repository at the exact commit and owns the runner's process group
(POSIX) or job object (Windows). Without `--link` the runner's tree is
the shared read-only `baseline_cache` entry for the sha (built once, leased for the run,
evicted on drift); with `--link` it is a per-pid root with the links, removed afterwards.
Git spawns per run: one `rev-parse`, plus repository setup and `checkout` only on a cache miss (or any
`--link` run). A cache miss holds the single box-wide build slot; a hit needs none.
A tree without `.git` is refused (`require_git_root`) before the runner spawns.
Runs as `python -m coordinator_core.testing.baseline_export`.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from coordinator_core.win_portability import no_console_passthrough_kwargs

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_EXPORT_FAILED = 3
EXIT_REMOVAL_FAILED = 4
EXIT_REFUSED = 5

ROOT_PREFIX = "test-base-"
#: One extract box-wide (extraction is disk-bound); a cache hit needs no slot.
EXPORT_SLOT_CAP = 1
SLOTS_DIRNAME = "baseline-export-slots"
_ROOT_RE = re.compile(re.escape(ROOT_PREFIX) + r"[0-9a-f]{8}-(\d+)")
USAGE = "usage: baseline-export --sha <sha> [--link <repo-relative-path>]... -- <runner argv...>"

_SHA_RE = re.compile(r"[0-9a-fA-F]{4,40}")
_IS_NT = os.name == "nt"
_TERM_GRACE_S = 1.0
#: Data trees (~60k files) linked from the live tree instead of extracted: extracting them per
#: export saturated the disk for every peer. Trap: a baseline run reads these at the live
#: tree's content, not at --sha's, and a test that writes into them writes the live tree.
DATA_DIRS = ("state", "archive", "docs", "tasks")


class UsageError(Exception):
    """argv is not a well-formed baseline-export invocation."""


class ExportError(Exception):
    """The commit could not be resolved, extracted or linked."""


class _Interrupted(BaseException):
    """A handled termination signal; unwinds to the `finally` that removes the export."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


@dataclass(frozen=True)
class Invocation:
    sha: str
    links: tuple[str, ...]
    runner: tuple[str, ...]


def _bad_link(path: str) -> bool:
    if not path:
        return True
    if PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute():
        return True
    if path.startswith(("/", "\\")):
        return True
    return ".." in re.split(r"[\\/]", path)


def parse_argv(argv: list[str]) -> Invocation:
    """Parse argv (without the program name); raise UsageError when malformed."""
    if "--" not in argv:
        raise UsageError("missing '--' before the runner argv")
    cut = argv.index("--")
    head, runner = argv[:cut], argv[cut + 1:]
    if not runner:
        raise UsageError("no runner argv after '--'")
    sha: str | None = None
    links: list[str] = []
    i = 0
    while i < len(head):
        flag = head[i]
        if flag not in ("--sha", "--link"):
            raise UsageError(f"unknown argument: {flag}")
        if i + 1 >= len(head):
            raise UsageError(f"{flag} needs a value")
        value = head[i + 1]
        if flag == "--sha":
            if sha is not None:
                raise UsageError("--sha given more than once")
            if not value:
                raise UsageError("--sha is empty")
            sha = value
        else:
            if _bad_link(value):
                raise UsageError(f"--link must be a non-empty repo-relative path without '..': {value!r}")
            links.append(value)
        i += 2
    if sha is None:
        raise UsageError("--sha is required")
    return Invocation(sha=sha, links=tuple(links), runner=tuple(runner))


def export_root(toplevel: PurePath | str, sha40: str, pid: int) -> Path:
    """The directory this run owns: <toplevel>/scratch/test-base-<sha8>-<pid>."""
    return Path(toplevel) / "scratch" / f"{ROOT_PREFIX}{sha40[:8]}-{pid}"


def counterpart_cwd(toplevel: PurePath | str, cwd: PurePath | str, root: PurePath | str) -> Path:
    """Map the invoking cwd to the same relative position inside the export root."""
    try:
        rel = Path(cwd).relative_to(Path(toplevel))
    except ValueError:
        return Path(root)
    return Path(root) / rel


_INTERPRETER_NAME = re.compile(r"^pythonw?[\d.]*(\.exe)?$", re.IGNORECASE)


def resolve_runner(runner: tuple[str, ...], cwd: PurePath | str, run_cwd: PurePath | str,
                   toplevel: PurePath | str) -> tuple[str, ...]:
    """`runner` with argv[0] resolved to an existing executable: as given, a relative path under the invoking
    cwd or the export cwd, a PATH hit, else for an interpreter name the export leg's pinned test python.
    An unresolvable argv[0] is returned unchanged for the spawn to report. Raises `InterpreterPinDefect` for a
    foreign toplevel whose pin does not resolve: no unpinned interpreter replaces it."""
    head = runner[0]
    if os.path.isfile(head) and os.path.isabs(head):
        return runner
    found: str | None = None
    if os.sep in head or "/" in head:
        found = next((str(p) for p in (Path(cwd) / head, Path(run_cwd) / head) if p.is_file()), None)
    found = found or shutil.which(head)
    if found is None and _INTERPRETER_NAME.fullmatch(Path(head).name):
        from coordinator_core import pyresolve
        from coordinator_core.ops.dispatch_emit.interpreter_pin import InterpreterPinDefect

        try:
            pinned = pyresolve.pytest_python(Path(toplevel))
            found = pinned if os.path.isfile(pinned) else shutil.which(pinned)
        except InterpreterPinDefect:
            raise
        except Exception:
            found = None
    return (found, *runner[1:]) if found else runner


def render_result_line(sha: str, export: str, why: str | None, runner_exit: int | None, removed: bool) -> str:
    """One JSON object, keys in the memo's order; `sha` is the resolved 40-hex, else --sha as supplied."""
    return json.dumps(
        {"baseline_export": {
            "sha": sha,
            "export": export,
            "why": why,
            "runner_exit": runner_exit,
            "removed": removed,
        }}
    )


#: Handoffs a parent binds to its own pid (`<pid>=<payload>` entries joined by os.pathsep); the
#: receiver honours only entries stamped by its TRUE parent. This trampoline sits between them
#: (percolate-round's clean-export retry), so it re-stamps entries its own parent stamped, and
#: only those. Trap: without this the child drops the round's publish-slot token, takes the slot
#: itself (same session is reclaimable) and releases it on exit, leaving the round slot-less.
_PID_BOUND_INHERIT_ENVS = ("PUBLISH_SLOT_INHERITED", "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS")


def _rebind_pid_bound_inherits(env: dict[str, str]) -> None:
    parent, me = str(os.getppid()), str(os.getpid())
    for key in _PID_BOUND_INHERIT_ENVS:
        raw = env.get(key)
        if not raw:
            continue
        kept = []
        for entry in raw.split(os.pathsep):
            pid, sep, rest = entry.partition("=")
            if sep and pid == parent:
                kept.append(f"{me}={rest}")
        if kept:
            env[key] = os.pathsep.join(kept)
        else:
            env.pop(key)


def export_env(root: PurePath | str, base: dict[str, str] | None = None, *, shared: bool = False) -> dict[str, str]:
    """Environment for a process running inside the export `root`: git discovery cannot climb to an
    enclosing repository (ceiling = root's parent) and no inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE/GIT_COMMON_DIR.
    `shared` (a cache entry) also redirects bytecode and pytest-cache writes away from the tree."""
    env = dict(os.environ if base is None else base)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    _rebind_pid_bound_inherits(env)
    env["GIT_CEILING_DIRECTORIES"] = os.fspath(Path(root).parent)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    # Engine root leads PYTHONPATH on purpose: the live engine shadows any coordinator_core shipped in the export.
    engine_root = os.fspath(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (engine_root, env.get("PYTHONPATH", "")) if p)
    if shared:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        opts = env.get("PYTEST_ADDOPTS", "")
        if "no:cacheprovider" not in opts:
            env["PYTEST_ADDOPTS"] = f"{opts} -p no:cacheprovider".strip()
    return env


def _git_popen(args: list[str], cwd: str | os.PathLike[str], **kw) -> contextlib.AbstractContextManager:
    """The only door to git, a `run_git_stream` context manager; tests count spawns here."""
    from coordinator_core.git.run import run_git_stream

    if "env" not in kw:
        kw["env"] = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_ENV}
    return run_git_stream(args, cwd=os.fspath(cwd), **kw)


#: trap: a partial commit's git parent exports GIT_INDEX_FILE=.git/next-index-<pid>.lock; inherited, it
#: points an export's checkout at the live repo's lock file.
_GIT_REDIRECT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")

_NEXT_INDEX_LOCK_RE = re.compile(r"Unable to create '([^']*next-index-(\d+)\.lock(?:\.lock)?)'")


class _LockHeldError(ExportError):
    """A next-index lock's owner is alive; no fetch or retry can help."""


def _reclaim_dead_next_index_lock(message: str) -> bool:
    """Remove the `next-index-<pid>.lock[.lock]` git's error `message` names when its pid is dead.

    True when a lock was removed (retry is worthwhile); False when the message names none.
    A live owner raises ExportError naming the holder pid; the lock is left in place.
    """
    m = _NEXT_INDEX_LOCK_RE.search(message)
    if not m:
        return False
    named, pid = Path(m.group(1)), int(m.group(2))
    import psutil

    if psutil.pid_exists(pid):
        raise _LockHeldError(f"{message}; next-index lock {named} is held by live pid {pid}")
    victims = [named]
    if named.name.endswith(".lock.lock"):
        victims.append(named.with_name(named.name[: -len(".lock")]))
    removed = False
    for victim in victims:
        try:
            victim.unlink()
            removed = True
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ExportError(f"{message}; cannot remove dead-pid lock {victim}: {exc}") from exc
    return removed


def _checkout_detached(root: Path, sha40: str) -> None:
    """`git checkout --detach sha40` in `root`; one retry after reclaiming a dead-pid next-index lock."""
    what = f"checkout of {sha40}"
    try:
        _git_checked(["checkout", "-q", "--detach", sha40], root, what)
    except ExportError as exc:
        if not _reclaim_dead_next_index_lock(str(exc)):
            raise
        _git_checked(["checkout", "-q", "--detach", sha40], root, what)


def resolve(sha: str, cwd: str | os.PathLike[str]) -> tuple[str, str]:
    """(toplevel, sha40) for `sha` as a commit; one git spawn. Raises ExportError."""
    if not _SHA_RE.fullmatch(sha):
        raise ExportError(f"--sha is not a 4-40 hex commit id: {sha!r}")
    with tempfile.TemporaryFile() as errf:
        with _git_popen(
            ["rev-parse", "--show-toplevel", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
            cwd, stderr=errf, text=True,
        ) as proc:
            out = proc.stdout.read()
            rc = proc.wait()
        errf.seek(0)
        err = errf.read().decode("utf-8", "replace")
    lines = out.splitlines()
    if rc != 0 or len(lines) != 2 or not re.fullmatch(r"[0-9a-f]{40}", lines[1]):
        raise ExportError(f"cannot resolve {sha!r} to a commit: {(err or out).strip() or 'git rev-parse failed'}")
    return os.path.realpath(lines[0]), lines[1]


def _git_checked(args: list[str], cwd: str | os.PathLike[str], what: str) -> None:
    """Run one git spawn to completion; ExportError carrying git's stderr on a non-zero exit."""
    with tempfile.TemporaryFile() as errf:
        with _git_popen(args, cwd, stderr=errf) as proc:
            proc.stdout.read()
            rc = proc.wait()
        if rc != 0:
            errf.seek(0)
            err = errf.read().decode("utf-8", "replace").strip()
            raise ExportError(f"{what} failed: {err or f'git exited {rc}'}")


def require_git_root(root: PurePath | str) -> None:
    """Raise ExportError when `<root>/.git` is absent: a gate tree without it lets git climb to an enclosing repo."""
    if not os.path.lexists(Path(root) / ".git"):
        raise ExportError(f"gate tree has no .git: {root}")


def clone_tree(toplevel: str, sha40: str, root: Path) -> None:
    """Build `root` as a real clone of `toplevel` checked out detached at `sha40`.

    Spawns clone then checkout; a further fetch and a retried checkout run
    only when the first checkout cannot read `sha40`; a failed fetch raises ExportError naming the sha.
    `root` must be an existing empty directory. Objects stay in `toplevel` (alternates). DATA_DIRS
    are excluded from the checkout by non-cone sparse patterns, leaving them skip-worktree. Trap:
    sparseCheckout is switched back off after the checkout, because git clears skip-worktree for
    any path present in the worktree (a linked data dir) whenever it is on, and the entries then
    read as deleted. The links are excluded via `info/exclude` so they read as neither untracked nor
    deleted. autocrlf is pinned off so bytes match the committed blobs.
    """
    from coordinator_core.git.git_dir import resolve_git_common_dir

    source_git = resolve_git_common_dir(toplevel)
    git_dir = Path(root) / ".git"
    try:
        if (source_git / "shallow").is_file():
            _git_checked(["init", "-q"], root, f"initialize export of {sha40}")
            shutil.copyfile(source_git / "shallow", git_dir / "shallow")
            object_store = (source_git / "objects").resolve().as_posix()
            (git_dir / "objects/info/alternates").write_text(f"{object_store}\n", encoding="utf-8")
        else:
            _git_checked(["clone", "-q", "--shared", "--no-checkout", toplevel, os.fspath(root)],
                         toplevel, f"clone of {sha40}")
        info = git_dir / "info"
        info.mkdir(exist_ok=True)
        patterns = ["/*", *(f"!/{d}/" for d in DATA_DIRS)]
        (info / "sparse-checkout").write_text("\n".join(patterns) + "\n", encoding="utf-8", newline="\n")
        (info / "exclude").write_text("".join(f"/{d}\n" for d in DATA_DIRS), encoding="utf-8", newline="\n")
        with open(git_dir / "config", "a", encoding="utf-8", newline="\n") as cfg:
            cfg.write("[core]\n\tsparseCheckout = true\n\tautocrlf = false\n")
    except OSError as exc:
        raise ExportError(f"cannot write sparse-checkout for {root}: {exc}") from exc
    try:
        _checkout_detached(root, sha40)
    except _LockHeldError:
        raise
    except ExportError as first:
        try:
            _git_checked(
                ["fetch", "-q", "--depth=1", "--no-tags", toplevel, sha40], root, f"fetch of {sha40} from {toplevel}",
            )
        except ExportError as fetch_failure:
            raise ExportError(f"{first}; {fetch_failure}") from fetch_failure
        _checkout_detached(root, sha40)
    try:
        with open(git_dir / "config", "a", encoding="utf-8", newline="\n") as cfg:
            cfg.write("[core]\n\tsparseCheckout = false\n")
    except OSError as exc:
        raise ExportError(f"cannot finalize config for {root}: {exc}") from exc


def _alternates_ok(entry: Path) -> bool:
    """True when the entry's `.git` alternates name object stores that still exist."""
    try:
        lines = (entry / ".git" / "objects" / "info" / "alternates").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    stores = [ln for ln in lines if ln.strip()]
    return bool(stores) and all(os.path.isdir(ln) for ln in stores)


def _head_is(entry: Path, sha40: str) -> bool:
    """True when the entry's detached `.git/HEAD` still names `sha40` (a runner's checkout moves it)."""
    try:
        return (entry / ".git" / "HEAD").read_text(encoding="utf-8").strip() == sha40
    except OSError:
        return False


def link(toplevel: str, root: Path, paths: tuple[str, ...]) -> None:
    """Link each <toplevel>/<path> to <root>/<path>: symlink, else a Windows junction. Raises ExportError."""
    for rel in paths:
        src = Path(toplevel) / rel
        dst = root / rel
        if not os.path.lexists(src):
            raise ExportError(f"--link target does not exist: {rel}")
        if os.path.lexists(dst):
            raise ExportError(f"--link path already exists in the export: {rel}")
        is_dir = os.path.isdir(src)
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(src, dst, target_is_directory=is_dir)
            except OSError:
                if not (_IS_NT and is_dir):
                    raise
                from coordinator_core.install.junction import create_junction

                create_junction(dst, src)
        except OSError as exc:
            raise ExportError(f"cannot link {rel}: {exc}") from exc


def _is_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if _IS_NT:
        from coordinator_core.install.junction import is_junction

        return is_junction(path)
    return False


def _make_writable(path: str) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, os.stat(path).st_mode | 0o700)


def _retry_writable(fn, path: str) -> None:
    try:
        fn(path)
    except PermissionError:
        _make_writable(path)
        _make_writable(os.path.dirname(path))
        fn(path)


def _unlink_link(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _remove_tree(root: Path) -> None:
    """Remove `root`: every symlink/junction as a link first, never descending into one."""
    dirs: list[str] = []
    for cur, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        keep = []
        for name in dirnames:
            p = os.path.join(cur, name)
            if _is_link(p):
                _unlink_link(p)
            else:
                keep.append(name)
                dirs.append(p)
        dirnames[:] = keep
        for name in filenames:
            p = os.path.join(cur, name)
            if _is_link(p):
                _unlink_link(p)
            else:
                _retry_writable(os.unlink, p)
    for d in reversed(dirs):
        _retry_writable(os.rmdir, d)
    _retry_writable(os.rmdir, str(root))


def remove(root: Path) -> bool:
    """Remove `root` and report whether it is absent afterwards."""
    try:
        _remove_tree(root)
    except OSError as exc:
        print(f"baseline-export: removal error under {root}: {exc}", file=sys.stderr)
    return not os.path.lexists(root)


class _Group:
    """The runner's process group (POSIX) or job object (Windows)."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self._job = None

    def spawn(self, argv: tuple[str, ...], cwd: Path, root: Path, shared: bool = False) -> subprocess.Popen:
        if not _IS_NT:
            self.proc = subprocess.Popen(
                list(argv), cwd=cwd, start_new_session=True, env=export_env(root, shared=shared),
                **no_console_passthrough_kwargs(),
            )
            return self.proc
        from coordinator_core.diagnostics import contained_run as cr

        self._job = cr._create_kill_on_close_job()
        flags = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | cr.CREATE_SUSPENDED
        )
        try:
            passthrough = no_console_passthrough_kwargs()
            passthrough["creationflags"] = flags
            self.proc = subprocess.Popen(list(argv), cwd=cwd, env=export_env(root, shared=shared), **passthrough)
        except OSError:
            self.close_job()
            raise
        try:
            cr._assign_to_job(self._job, int(self.proc._handle))
        finally:
            cr._resume_suspended_process(self.proc.pid)
        return self.proc

    def close_job(self) -> None:
        if self._job is not None:
            from coordinator_core.diagnostics import contained_run as cr

            cr._kernel32.CloseHandle(self._job)
            self._job = None

    def terminate(self) -> None:
        """Take down every process the runner started; returns when the group is empty."""
        proc = self.proc
        if proc is None:
            return
        if _IS_NT:
            self.close_job()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
            return
        pgid = proc.pid
        deadline = time.monotonic() + _TERM_GRACE_S
        sig = signal.SIGTERM
        while True:
            proc.poll()
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return
            except PermissionError:
                return
            if sig == signal.SIGKILL:
                if time.monotonic() >= deadline + 5.0:
                    return
                time.sleep(0.01)
            elif time.monotonic() >= deadline:
                sig = signal.SIGKILL
            else:
                time.sleep(0.02)


@contextlib.contextmanager
def _signals_blocked(sigs):
    """Defer delivery of `sigs` across a spawn so a child is never orphaned unrecorded."""
    if _IS_NT or not hasattr(signal, "pthread_sigmask"):
        yield
        return
    old = signal.pthread_sigmask(signal.SIG_BLOCK, sigs)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _handled_signals() -> list[int]:
    names = ("SIGBREAK", "SIGINT") if _IS_NT else ("SIGTERM", "SIGHUP", "SIGINT")
    return [getattr(signal, n) for n in names if hasattr(signal, n)]


def _slot_path(index: int) -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / SLOTS_DIRNAME / f"slot-{index}.lock"


def _acquire_slot() -> tuple[int, str] | None:
    """Take a free box-wide export slot (dead/stale holders reclaimed by suite_mutex); None when all are held."""
    import uuid

    from coordinator_core.testing import suite_mutex

    for i in range(EXPORT_SLOT_CAP):
        path = _slot_path(i)
        token = f"baseline-export#{uuid.uuid4().hex}"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if suite_mutex.holder(path=path) is None and suite_mutex.acquire(
                token, "baseline-export", 0.0, path=path
            ):
                return i, token
        except Exception as exc:
            print(f"baseline-export: slot {i} unavailable: {exc}", file=sys.stderr)
    return None


def _release_slot(slot: tuple[int, str]) -> None:
    from coordinator_core.testing import suite_mutex

    with contextlib.suppress(Exception):
        suite_mutex.release(slot[1], path=_slot_path(slot[0]))


def _no_slot_why() -> str:
    return f"no free export slot (cap {EXPORT_SLOT_CAP}); retry later"


class _SlotRefused(ExportError):
    """A cache miss found the box-wide extract slot held."""


class _AlreadyBuilt(Exception):
    """Another process published the entry while this one waited for the slot."""


def _cache_extractor(toplevel: str, sha40: str, entry: Path) -> Callable[[Path], None]:
    """The `ensure_entry` extractor: takes the slot only here (a miss), skips if a peer published meanwhile."""

    def extract(partial: Path) -> None:
        from coordinator_core.testing import baseline_cache as bc

        slot = _acquire_slot()
        if slot is None:
            raise _SlotRefused(_no_slot_why())
        try:
            if entry.is_dir() and bc._manifest(entry).exists():
                raise _AlreadyBuilt
            clone_tree(toplevel, sha40, partial)
            data = tuple(d for d in DATA_DIRS if os.path.isdir(os.path.join(toplevel, d)))
            link(toplevel, partial, data)
        finally:
            _release_slot(slot)

    return extract


def _ensure_cached(toplevel: str, sha40: str, entry: Path) -> None:
    """Publish or reuse the cache entry; a hit whose alternates no longer resolve is drift: evicted and rebuilt."""
    from coordinator_core.testing import baseline_cache as bc

    for attempt in range(3):
        try:
            _, built = bc.ensure_entry(toplevel, sha40, _cache_extractor(toplevel, sha40, entry))
        except _AlreadyBuilt:
            if attempt:
                raise ExportError("cache entry kept vanishing between peers' publish and this run's lease")
            continue
        if built or (_alternates_ok(entry) and _head_is(entry, sha40)):
            return
        if not bc._evict_one(bc.cache_root(toplevel), sha40, ignore_pid=os.getpid()):
            raise ExportError(f"cache entry {sha40[:8]} lost its objects and a peer holds a lease on it")
    raise ExportError(f"cache entry {sha40[:8]} could not be rebuilt")


def _evict_if_drifted(toplevel: str, sha40: str, entry: Path | None) -> None:
    """Evict the shared entry when the run changed its directory tree; the next call re-extracts."""
    if entry is None:
        return
    from coordinator_core.testing import baseline_cache as bc

    with contextlib.suppress(Exception):
        if bc.check_drift(entry) and bc._evict_one(bc.cache_root(toplevel), sha40):
            print(f"baseline-export: cache entry {sha40[:8]} drifted during the run; evicted", file=sys.stderr)


def reap_dead_exports(toplevel: str) -> list[str]:
    """Remove scratch/test-base-<sha8>-<pid> trees whose pid is dead; returns the names removed."""
    from coordinator_core.testing import suite_mutex

    scratch = Path(toplevel) / "scratch"
    reaped: list[str] = []
    try:
        names = os.listdir(scratch)
    except OSError:
        return reaped
    for name in names:
        m = _ROOT_RE.fullmatch(name)
        if m is None or int(m.group(1)) == os.getpid():
            continue
        if suite_mutex._pid_alive(int(m.group(1))) is not False:
            continue
        if remove(scratch / name):
            reaped.append(name)
    return reaped


def _finish(sha: str, export_state: str, why: str | None, runner_exit: int | None, removed: bool, code: int) -> int:
    sys.stdout.flush()
    sys.stderr.flush()
    print(render_result_line(sha, export_state, why, runner_exit, removed), flush=True)
    return code


def main(argv: list[str]) -> int:
    try:
        inv = parse_argv(list(argv))
    except UsageError as exc:
        print(f"baseline-export: {exc}\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE

    cwd = os.path.realpath(os.getcwd())
    try:
        toplevel, sha40 = resolve(inv.sha, cwd)
    except ExportError as exc:
        print(f"baseline-export: {exc}", file=sys.stderr)
        return _finish(inv.sha, "failed", str(exc), None, True, EXIT_EXPORT_FAILED)

    cached = not inv.links
    slot = None
    if not cached:
        slot = _acquire_slot()
        if slot is None:
            why = _no_slot_why()
            print(f"baseline-export: {why}", file=sys.stderr)
            return _finish(sha40, "refused", why, None, True, EXIT_REFUSED)

    root = export_root(toplevel, sha40, os.getpid())
    sigs = _handled_signals()
    previous: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        def _on_signal(signum, _frame):
            for s in sigs:
                signal.signal(s, signal.SIG_IGN)
            raise _Interrupted(signum)

        for s in sigs:
            previous[s] = signal.signal(s, _on_signal)

    owned = False
    group = _Group()
    export_state, why, runner_exit = "failed", None, None
    interrupted: int | None = None
    refused = False
    slot_refused = False
    entry: Path | None = None
    lease_cm = None
    try:
        try:
            reap_dead_exports(toplevel)
            if cached:
                from coordinator_core.testing import baseline_cache as bc

                entry = bc.entry_path(toplevel, sha40)
                lease_cm = bc.lease(entry)
                lease_cm.__enter__()
                _ensure_cached(toplevel, sha40, entry)
                run_root = entry
            else:
                with _signals_blocked(sigs):
                    root.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        root.mkdir()
                        owned = True
                    except FileExistsError:
                        refused = True
                if refused:
                    raise ExportError(f"export root already exists: {root}")
                clone_tree(toplevel, sha40, root)
                data = tuple(d for d in DATA_DIRS if os.path.isdir(os.path.join(toplevel, d)))
                links = tuple(p for p in inv.links if p.split("/", 1)[0] not in data)
                link(toplevel, root, data + links)
                run_root = root
            require_git_root(run_root)
            export_state = "ok"
            run_cwd = counterpart_cwd(toplevel, cwd, run_root)
            from coordinator_core.ops.dispatch_emit.interpreter_pin import InterpreterPinDefect

            runner = None
            try:
                runner = resolve_runner(inv.runner, cwd, run_cwd, toplevel)
            except InterpreterPinDefect as exc:
                why = str(exc)
                print(f"baseline-export: {why}", file=sys.stderr)
            if runner is not None:
                try:
                    with _signals_blocked(sigs):
                        proc = group.spawn(runner, run_cwd, run_root, shared=cached)
                except OSError as exc:
                    why = f"runner spawn failed: {runner[0]}: {exc}"
                else:
                    runner_exit = proc.wait()
        except _SlotRefused as exc:
            slot_refused = True
            why = str(exc)
            print(f"baseline-export: {why}", file=sys.stderr)
        except ExportError as exc:
            why = str(exc)
            print(f"baseline-export: {why}", file=sys.stderr)
        except _Interrupted as exc:
            interrupted = exc.signum
    finally:
        for s in sigs:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(s, signal.SIG_IGN)
        group.terminate()
        removed = remove(root) if owned else True
        if slot is not None:
            _release_slot(slot)
        if lease_cm is not None:
            with contextlib.suppress(Exception):
                lease_cm.__exit__(None, None, None)
            if group.proc is not None:
                _evict_if_drifted(toplevel, sha40, entry)
        if interrupted is None and group.proc is not None and runner_exit is None:
            runner_exit = group.proc.poll()
        for s, handler in previous.items():
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(s, handler)

    if slot_refused:
        return _finish(sha40, "refused", why, None, True, EXIT_REFUSED)

    if interrupted is not None:
        why = f"interrupted: {signal.Signals(interrupted).name}"
        if group.proc is not None:
            runner_exit = group.proc.poll()
    if not removed:
        print(f"baseline-export: export root not removed: {root}", file=sys.stderr)
        return _finish(sha40, export_state, why, runner_exit, False, EXIT_REMOVAL_FAILED)
    if export_state == "failed" and interrupted is None:
        return _finish(sha40, "failed", why, None, True, EXIT_EXPORT_FAILED)
    if interrupted is not None:
        return _finish(sha40, export_state, why, runner_exit, True, 128 + interrupted)
    return _finish(sha40, export_state, why, runner_exit, True, EXIT_OK)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
