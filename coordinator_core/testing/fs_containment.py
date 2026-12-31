"""Fail any test that leaves a new top-level entry outside the repo and scratch.

Contract: coordinator-content-repo ``coordinator/docs/wiki/test-design-discipline/
test-filesystem-containment.md``. Watched roots are the real home and the
repo root's parent, snapshotted at depth 1 around every test. Writes under
the repo tree or ``<gettempdir()>/coordinator/`` never count; bare Temp top
level does. An unset basetemp becomes a per-run dir under
``<gettempdir()>/coordinator/<repo>/pytest/`` (xdist workers inherit it).

Cleanup, controller only, at session finish: a run it minted the basetemp for
is deleted on pass (exit 0) or nothing collected (exit 5). Any other exit keeps
the dir, marks it, and removes marked siblings beyond the latest + previous failing run.
An explicit ``--basetemp`` and an xdist worker never delete.
At configure the same controller parks unmarked ``<pid>-<hex>`` siblings whose pid is dead under ``.reap``;
at session finish it empties ``.reap`` inside a time budget.

Redirect: the controller points TMP/TEMP/TMPDIR and ``tempfile.tempdir`` at
``<run-temp parent>/<pid>-<hex>/`` (workers inherit it; a configure already inside
one does not nest). On POSIX the parent is ``/tmp/cc-<uid>-<8 hex of the repo name>`` so a
Unix socket under the redirected Temp fits ``sun_path``; elsewhere, or when /tmp is a
tmpfs that the layout moves to disk, it is ``<gettempdir()>/coordinator/<repo>/run-temp``.
The controller notes the test during which each top-level entry appeared; entries made by xdist workers or
subprocesses outside a test report without a name. At session finish anything
but ``coordinator`` left in it is reported and turns a passing exit status into
1, except a tool first-run cache (``.dotnet``) or pytest's own ``pytest-of-<user>``
dir, which prints an advisory line and
leaves the status alone; the root is then deleted.

Attribution: a new watched-root entry is charged only when an audit hook saw this
process touch it during the test, or a child the test spawned is linked to it by its
spawn event (the entry's name in argv, or the child's cwd being the watched root). An
entry no spawn names is a concurrent session's and is never charged.

Settings home: ``settings_home_guard`` refuses a test's write below the real settings home, from the
set-up of its first fixture on, and fails a test whose repository left an engine record there.

Index guard: the repo root's staged-vs-HEAD set is baselined at configure and
re-read after each test only when the index file's stat changed; a test that
changes it fails, named, with the paths.

Stdlib + pytest only, and no package-relative imports: repos without
``coordinator_core`` load this file by path and register the module object.
Register via ``pytest_plugins`` / ``-p``, never by re-exporting hook names.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import sys
import tempfile
import time
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest

# Trap: sibling repos load this file by path (spec_from_file_location) with no engine on sys.path,
# so the package import needs the engine root this file sits under.
_ENGINE_ROOT = str(Path(__file__).resolve().parents[2])
if _ENGINE_ROOT not in sys.path:
    sys.path.append(_ENGINE_ROOT)

from coordinator_core.owner_safe_rmtree import make_removable  # noqa: E402
from coordinator_core.testing import settings_home_guard  # noqa: E402

# Stable markers of live peer processes, measured in a agent-klabauter fast-suite run
# (2026-10-03): Claude Code's atomic ~/.claude.json writes and a concurrent
# publish round's sibling staging dir, and (2026-10-06, six live sessions) the
# harness's transient `~/.claude.lock`. Exact names or fixed-prefix globs only,
# never a dot-prefix blanket -- a test could create `~/.foo`.
_AMBIENT = (
    ".claude.lock",
    ".claude.json.lock",
    ".claude.json.tmp.*",
    ".*.publish-staging-*",
    ".*.stage-[0-9]*",
    ".*.old-[0-9]*",
)

_WATCHED: "list[Path]" = []
_SANCTIONED: "list[Path]" = []
_MINTED: "Path | None" = None
_REDIRECT: "_Redirect | None" = None
_INDEX_GUARD: "dict" = {}
_GIT_ENV_POISON = ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY")

# Mirrors coordinator_core.temp_layout.RUN_TEMP_DIRNAME (pinned by a test).
_RUN_TEMP_DIRNAME = "run-temp"
_TEMP_ENV = ("TMP", "TEMP", "TMPDIR")
_LEFT_REPORT_CAP = 20
_TOOL_CACHES = (".dotnet",)
# pytest's own `pytest-of-<user>` basetemp dir: an advisory like a tool cache, reaped with the root.
_PYTEST_BASETEMP_PREFIX = "pytest-of-"
_CREATORS: "dict[str, str]" = {}


# Mirrors coordinator_core.temp_layout.PYTEST_KEPT_MARKER (pinned by a test).
_KEPT_MARKER = ".coordinator-kept-failing"
# invariant: equals coordinator_core.temp_layout.KEEP_FAILING_BASETEMPS (the engine path keeps the same count).
_KEEP_FAILING = 2

# Coordinator temp roots this session parked a run dir in; `empty_parked` drains them at session finish.
_PARKED_IN: "set[Path]" = set()
_DRAIN_MIN_S = 3.0
_DRAIN_SESSION_SHARE = 0.02
_LOADED_AT = time.monotonic()


def _run_temp_names() -> "set[str]":
    if _REDIRECT is None:
        return set()
    try:
        return {p.name for p in _REDIRECT.root.iterdir()}
    except OSError:
        return set()


def _resolve(p) -> Path:
    return Path(p).resolve()


def _contains(parent: Path, child: Path) -> bool:
    return child == parent or parent in child.parents


def _in_enclosing_repo_scratch(root: Path) -> bool:
    """True when `root` sits at or under a `scratch/` directory directly inside a git repo.

    A gate clone placed there shares that scratch/ with every other process of the enclosing
    repo, so a gain in it cannot be attributed to the test tearing down.
    """
    for parent in (root, *root.parents):
        if parent.name == "scratch" and (parent.parent / ".git").exists():
            return True
    return False


def _coordinator_temp() -> Path:
    # Mirrors coordinator_core.temp_layout; inlined because this file loads by path.
    return Path(tempfile.gettempdir()) / "coordinator"


class _Redirect:
    def __init__(self, root: Path, saved_env: "dict[str, str | None]", saved_tempdir):
        self.root = root
        self.saved_env = saved_env
        self.saved_tempdir = saved_tempdir


_SHORT_RUN_TEMP_RE = re.compile(r"cc-\d+-[0-9a-f]{8}")


def _short_run_temp_base() -> "Path | None":
    """The short POSIX base for the run-temp parent, or None to keep the long layout."""
    if os.name != "posix":
        return None
    base = Path("/tmp")
    if not base.is_dir() or not os.access(base, os.W_OK):
        return None
    try:
        from coordinator_core import temp_layout

        if temp_layout._disk_backed_parent(base) != base:
            return None
    except Exception:  # noqa: BLE001 -- this file loads by path; the layout module may be absent
        pass
    return base


def _run_temp_parent(rootpath: Path) -> Path:
    """Directory holding the per-run redirect roots: short on POSIX, the managed layout elsewhere."""
    base = _short_run_temp_base()
    if base is not None:
        uid = os.getuid()
        tag = hashlib.sha1(rootpath.name.encode("utf-8")).hexdigest()[:8]
        parent = base / f"cc-{uid}-{tag}"
        try:
            parent.mkdir(mode=0o700, exist_ok=True)
            st = parent.lstat()
            if parent.is_dir() and not parent.is_symlink() and st.st_uid == uid:
                return parent
        except OSError:
            pass
    return _pytest_root(rootpath).parent / _RUN_TEMP_DIRNAME


def _is_run_temp_dir(path: Path) -> bool:
    """True when `path` is a per-run redirect root (either layout)."""
    return path.parent.name == _RUN_TEMP_DIRNAME or _SHORT_RUN_TEMP_RE.fullmatch(path.parent.name) is not None


def _redirect_temp(rootpath: Path) -> _Redirect:
    run_temp = _run_temp_parent(rootpath)
    root = run_temp / f"{os.getpid()}-{os.urandom(3).hex()}"
    root.mkdir(parents=True, exist_ok=True)
    # A killed run skips its teardown; its dir is reaped here once its pid is dead.
    _sweep_dead_runs(run_temp)
    saved = {k: os.environ.get(k) for k in _TEMP_ENV}
    redirect = _Redirect(root, saved, tempfile.tempdir)
    for key in _TEMP_ENV:
        os.environ[key] = str(root)
    tempfile.tempdir = str(root)
    return redirect


def force_exit_status(session: pytest.Session, status, cause: str) -> None:
    """Set `session.exitstatus` and name `cause` on stderr; the one door a hook forces a non-zero exit through."""
    session.exitstatus = status
    print(f"[forced-exit] rc={int(status)}: {cause}", file=sys.stderr, flush=True)


def _end_redirect(session: pytest.Session, exitstatus) -> None:
    global _REDIRECT
    redirect, _REDIRECT = _REDIRECT, None
    if redirect is None:
        return
    try:
        left = sorted(p.name for p in redirect.root.iterdir() if p.name != "coordinator" and not p.name.startswith("torchinductor_"))
    except OSError:
        left = []
    creators = dict(_CREATORS)
    _CREATORS.clear()
    tool_caches = [n for n in left if n in _TOOL_CACHES or n.startswith(_PYTEST_BASETEMP_PREFIX)]
    left = [n for n in left if n not in tool_caches]

    def _by(name: str) -> str:
        return f" (created during {creators[name]})" if name in creators else ""

    for name in tool_caches[:_LEFT_REPORT_CAP]:
        print(f"fs_containment: advisory: tool cache left in run Temp: {name}{_by(name)}", file=sys.stderr)
    for name in left[:_LEFT_REPORT_CAP]:
        print(f"fs_containment: left in run Temp: {name}{_by(name)}", file=sys.stderr)
    if left and exitstatus == 0:
        force_exit_status(
            session, 1, f"{len(left)} entr{'y' if len(left) == 1 else 'ies'} remain under run-temp root {redirect.root}: {', '.join(left[:3])}"
        )
    for key, value in redirect.saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    tempfile.tempdir = redirect.saved_tempdir
    _rmtree(redirect.root)
    if _SHORT_RUN_TEMP_RE.fullmatch(redirect.root.parent.name):
        try:
            redirect.root.parent.rmdir()
        except OSError:
            pass


def _enclosing_git_root(path: Path) -> "Path | None":
    """Nearest ancestor of `path` (itself included) holding a `.git` dir or file."""
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _refuse_in_repo_basetemp(config: pytest.Config) -> None:
    """Usage error for an explicit `--basetemp` inside any git working tree.

    Trap: a test that resolves its repo by walking up from cwd or basetemp finds the real repo
    when the basetemp sits inside one, and commits into it.
    """
    try:
        base = _resolve(config.option.basetemp)
    except (OSError, RuntimeError):
        return
    repo = _enclosing_git_root(base)
    if repo is not None:
        raise pytest.UsageError(
            f"--basetemp {config.option.basetemp} is inside the git working tree {repo}; "
            f"omit it or use a dir under {_pytest_root(config.rootpath)}"
        )


def _pytest_root(rootpath: Path) -> Path:
    """``temp_layout.pytest_basetemp_root`` (off tmpfs on Linux); the inlined layout when it cannot load."""
    try:
        from coordinator_core import temp_layout

        return temp_layout.pytest_basetemp_root(rootpath)
    except Exception:  # noqa: BLE001 -- this file loads by path; the layout module may be absent
        return _coordinator_temp() / rootpath.name / "pytest"


def _per_run_basetemp(rootpath: Path) -> Path:
    suffix = os.urandom(3).hex()
    return _pytest_root(rootpath) / f"{os.getpid()}-{suffix}"


# tryfirst: pytest's tmpdir plugin reads option.basetemp in its own configure.
_NEXT_NUMBER: "dict[tuple[str, str], int]" = {}


def _counted_numbered_dir(root: Path, prefix: str, mode: int = 0o700) -> Path:
    """`_pytest.pathlib.make_numbered_dir` without the per-call scan of `root`.

    pytest's version lists all of `root` to find the next number and re-points a
    `<prefix>current` symlink on every call; a worker's basetemp reaches ~27k entries over a
    fast tier, so each tmp_path/mktemp grew to ~50ms of kernel time and workers crawled into
    the 300s timeout. Trap: the counter is per process, which is safe only because each
    xdist worker owns its basetemp; a name another process made is skipped on FileExistsError.
    """
    key = (str(root), prefix.lower())
    number = _NEXT_NUMBER.get(key, 0)
    while True:
        path = root.joinpath(f"{prefix}{number}")
        number += 1
        try:
            path.mkdir(mode=mode)
        except FileExistsError:
            continue
        _NEXT_NUMBER[key] = number
        return path


def _counted_make_counted_dir(self, prefix: str) -> Path:
    """`TempPathFactory._make_counted_dir` (pytest >= 9) routed through `_counted_numbered_dir`.

    Drops the per-call `<prefix>current` symlink re-point the stock maker does.
    """
    return _counted_numbered_dir(self.getbasetemp(), prefix)


def _mark_suite_tier(base: Path) -> None:
    """Stamp a `<pid>-<hex>` basetemp with the tier the suite runner exported (`SUITE_TIER_ENV`); never raises."""
    try:
        from coordinator_core.ops.fleet.pytest_basetemp_sweep import SUITE_TIER_ENV, write_tier_marker
        from coordinator_core.temp_layout import parse_pytest_run_dir

        tier = os.environ.get(SUITE_TIER_ENV, "").strip().lower()
        if tier and parse_pytest_run_dir(Path(base).name) is not None:
            write_tier_marker(Path(base), tier)
    except Exception:
        pass


def _refusing_getbasetemp(original):
    def getbasetemp(self) -> Path:
        """`TempPathFactory.getbasetemp` that refuses an explicit in-repo basetemp before `rm_rf` and `mkdir`.

        The plugin's configure-time refusal never loads for a `coordinator_core/pytest.ini` run
        (the repo-root conftest sits above confcutdir), so the package conftest's install of
        this module reaches the same refusal here. Controller only; the minted per-run
        basetemp is exempt.
        """
        given = getattr(self, "_given_basetemp", None)
        if self._basetemp is None and given is not None and not os.environ.get("PYTEST_XDIST_WORKER") and given != _MINTED:
            repo = _enclosing_git_root(_resolve(given))
            if repo is not None:
                raise pytest.UsageError(
                    f"--basetemp {given} is inside the git working tree {repo}; "
                    f"omit it or use a dir under {_pytest_root(repo)}"
                )
        first = self._basetemp is None
        base = original(self)
        if first and not os.environ.get("PYTEST_XDIST_WORKER"):
            _mark_suite_tier(base)
        return base

    getbasetemp._refuses_in_repo = True  # type: ignore[attr-defined]
    return getbasetemp


def _install_counted_numbered_dir() -> None:
    """Hook whichever numbered-dir maker the installed pytest's `mktemp` uses; also guard `getbasetemp`."""
    import _pytest.tmpdir as tmpdir_mod

    current = tmpdir_mod.TempPathFactory.getbasetemp
    if not getattr(current, "_refuses_in_repo", False):
        tmpdir_mod.TempPathFactory.getbasetemp = _refusing_getbasetemp(current)  # type: ignore[method-assign]

    if getattr(tmpdir_mod.TempPathFactory, "_make_counted_dir", None) is not None:
        tmpdir_mod.TempPathFactory._make_counted_dir = _counted_make_counted_dir  # type: ignore[method-assign]
    elif getattr(tmpdir_mod, "make_numbered_dir", None) is not None:
        setattr(tmpdir_mod, "make_numbered_dir", _counted_numbered_dir)


def _sweep_dead_runs(parent: Path) -> None:
    """Remove unmarked `<pid>-<hex>` run dirs under `parent` whose owning pid is dead.

    A run killed before sessionfinish (suite ceiling, ENOSPC) never deletes or marks its
    basetemp. Marked dirs belong to `_prune_kept`; a live or unreadable pid is kept, so a
    concurrent run is never reaped. A pytest dir is only renamed into `.reap` (no rmtree);
    `empty_parked` removes it at session finish.
    """
    if parent.name == "pytest":
        try:
            from coordinator_core.ops.fleet.pytest_basetemp_sweep import tombstone_dead_runs

            tombstone_dead_runs(roots=[parent.parent.parent], check=lambda: False, count_entries=False)
        except (ImportError, OSError):
            return
        _PARKED_IN.add(parent.parent.parent)
        return
    try:
        from coordinator_core.group_em.session_registry import pid_alive
        from coordinator_core.temp_layout import parse_pytest_run_dir

        children = list(parent.iterdir())
    except (ImportError, OSError):
        return
    for child in children:
        try:
            pid = parse_pytest_run_dir(child.name)
            if (
                pid is None
                or pid == os.getpid()
                or child.is_symlink()
                or not child.is_dir()
                or (child / _KEPT_MARKER).exists()
                or pid_alive(pid)
            ):
                continue
            _rmtree(child)
        except OSError:
            continue


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    global _MINTED, _REDIRECT
    _MINTED = None
    _install_counted_numbered_dir()
    controller = not hasattr(config, "workerinput")
    if config.option.basetemp is not None and controller:
        _refuse_in_repo_basetemp(config)
    if config.option.basetemp is None and controller:
        basetemp = _per_run_basetemp(config.rootpath)
        basetemp.parent.mkdir(parents=True, exist_ok=True)
        _sweep_dead_runs(basetemp.parent)
        config.option.basetemp = str(basetemp)
        _MINTED = basetemp
    nested = _is_run_temp_dir(Path(tempfile.gettempdir()))
    if controller and not nested:
        _REDIRECT = _redirect_temp(config.rootpath)
    # Captured here, before any fixture sandboxes HOME/USERPROFILE: a later
    # Path.home() read would watch the sandbox instead of the real home.
    repo = _resolve(config.rootpath)
    # Needed for the sanctioned managed dir only: every worker and subprocess writes the
    # run-temp root, so a per-test snapshot cannot attribute an entry to a test.
    if _REDIRECT is not None:
        redirect_root: "Path | None" = _REDIRECT.root
    elif nested:
        redirect_root = Path(tempfile.gettempdir())
    else:
        redirect_root = None
    managed = redirect_root / "coordinator" if redirect_root else _coordinator_temp()
    _SANCTIONED[:] = [repo, _resolve(managed)]
    pytest_dir = _resolve(_pytest_root(config.rootpath))
    coordinator_dir = pytest_dir.parent.parent
    # trap: an unplaced base sanctions the pytest dir only; the system-temp coordinator dir also holds the run-temp redirect root, whose strays must stay flagged.
    sanctioned = pytest_dir if coordinator_dir == _resolve(_coordinator_temp()) else coordinator_dir
    if not _contains(_SANCTIONED[1], sanctioned):
        _SANCTIONED.append(sanctioned)
    roots: "list[Path]" = []
    candidates = [Path.home(), config.rootpath.parent]
    for candidate in candidates:
        try:
            root = _resolve(candidate)
        except (OSError, RuntimeError):
            continue
        if (
            root not in roots
            and not any(_contains(s, root) for s in _SANCTIONED)
            and not _in_enclosing_repo_scratch(root)
        ):
            roots.append(root)
    _WATCHED[:] = roots
    _arm_index_guard(repo)


def _rmtree(path: Path) -> None:
    def handler(func, p, _exc):
        try:
            make_removable(p)
            func(p)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=handler)
    else:
        shutil.rmtree(path, onerror=handler)
    if path.exists():
        print(f"fs_containment: {path} left for the sweep", file=sys.stderr)


def remove_or_tombstone(path: Path) -> None:
    if path.exists():
        _rmtree(path)
    if path.exists():
        from coordinator_core.ops.fleet.pytest_basetemp_sweep import tombstone_one

        tombstone_one(path)
        _PARKED_IN.add(path.parent.parent.parent)


def empty_parked() -> None:
    """Remove the run dirs parked under `.reap`, this session's and those earlier ones left, inside a time budget.

    The budget is a share of the session, so a long run also pays for the large run dirs it parked.
    """
    if not _PARKED_IN:
        return
    from coordinator_core.ops.fleet.pytest_basetemp_sweep import drain_tombstones

    roots = sorted(_PARKED_IN)
    _PARKED_IN.clear()
    budget = max(_DRAIN_MIN_S, _DRAIN_SESSION_SHARE * (time.monotonic() - _LOADED_AT))
    try:
        drain_tombstones(roots=roots, budget_seconds=budget)
    except OSError:
        return


def _prune_kept(parent: Path) -> None:
    from coordinator_core.temp_layout import retain_latest

    for moved in retain_latest(parent, keep=_KEEP_FAILING, marker=_KEPT_MARKER):
        _rmtree(moved)


# trylast: after xdist stops its workers and orphan_reaper scans the tree.
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus) -> None:
    if not hasattr(session.config, "workerinput"):
        try:
            _end_redirect(session, exitstatus)
        except Exception:
            pass
        # A redirect leftover turns a pass into a failure; the basetemp is kept to match.
        exitstatus = getattr(session, "exitstatus", exitstatus)
    try:
        minted = _MINTED
        if hasattr(session.config, "workerinput") or minted is None:
            return
        if exitstatus in (0, 5):
            remove_or_tombstone(minted)
        elif minted.is_dir():
            (minted / _KEPT_MARKER).touch()
            _prune_kept(minted.parent)
        empty_parked()
    except Exception:
        pass


def _snapshot() -> "dict[Path, set[str] | None]":
    snap: "dict[Path, set[str] | None]" = {}
    for root in _WATCHED:
        try:
            snap[root] = set(os.listdir(root))
        except OSError as exc:
            warnings.warn(f"fs_containment: cannot list {root}: {exc}")
            snap[root] = None
    return snap


def _leads_into_sanctioned(root: Path, name: str) -> bool:
    entry = root / name
    return any(_contains(entry, s) or _contains(s, entry) for s in _SANCTIONED)


def _git_dir(repo: Path) -> "Path | None":
    dot = repo / ".git"
    try:
        if dot.is_dir():
            return dot
        text = dot.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if text.startswith("gitdir:"):
        return (repo / text[len("gitdir:"):].strip()).resolve()
    return None


def _index_fingerprint(git_dir: Path) -> "tuple | None":
    try:
        st = (git_dir / "index").stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))


def _index_vs_head(repo: Path) -> "frozenset[tuple[str, str]] | None":
    """Staged differences of `repo` against HEAD as (status, path); None when unreadable."""
    try:
        from coordinator_core.git.run import run_git
    except ImportError:
        return None

    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_POISON}
    proc = run_git(
        ["--no-optional-locks", "diff", "--cached", "--name-status", "--no-renames", "-z"],
        cwd=str(repo),
        env=env,
        timeout=10,
        binary=True,
    )
    if proc.returncode != 0:
        return None
    tokens = proc.stdout_bytes.decode("utf-8", "replace").split("\0")
    return frozenset(zip(tokens[0::2], tokens[1::2]))


def _arm_index_guard(repo: Path) -> None:
    """Baseline the repo-under-test's staged-vs-HEAD set; disables itself off a git repo."""
    _INDEX_GUARD.clear()
    git_dir = _git_dir(repo)
    if git_dir is None:
        return
    baseline = _index_vs_head(repo)
    if baseline is None:
        return
    _INDEX_GUARD.update(
        repo=repo, git_dir=git_dir, baseline=baseline, fingerprint=_index_fingerprint(git_dir)
    )


def _index_changes() -> "list[str]":
    """Entries newly staged against HEAD since the last call; one git spawn, and none while
    the index file's stat is unchanged. Trap: a peer staging into the same tree during a
    test is indistinguishable from the test, so it is named too."""
    if not _INDEX_GUARD:
        return []
    fingerprint = _index_fingerprint(_INDEX_GUARD["git_dir"])
    if fingerprint == _INDEX_GUARD["fingerprint"]:
        return []
    current = _index_vs_head(_INDEX_GUARD["repo"])
    _INDEX_GUARD["fingerprint"] = fingerprint
    if current is None:
        return []
    new = sorted(current - _INDEX_GUARD["baseline"])
    _INDEX_GUARD["baseline"] = current
    return [f"{status} {path}" for status, path in new]


_PATH_EVENTS = {
    "open": (0,),
    "os.mkdir": (0,),
    "os.rename": (0, 1),
    "os.remove": (0,),
    "os.rmdir": (0,),
    "os.symlink": (0, 1),
    "os.link": (0, 1),
    "shutil.copyfile": (0, 1),
    "shutil.copytree": (0, 1),
    "shutil.move": (0, 1),
    "shutil.rmtree": (0,),
    "tempfile.mkdtemp": (0,),
    "tempfile.mkstemp": (0,),
}
_SPAWN_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile"}
)
_TRACE: "dict" = {"on": False, "installed": False, "touched": set(), "spawns": []}


def _audit(event: str, args) -> None:
    if not _TRACE["on"]:
        return
    if event in _SPAWN_EVENTS:
        try:
            _TRACE["spawns"].append(_spawn_record(event, args))
        except Exception:  # noqa: BLE001 -- an audit hook never raises into the test
            _TRACE["spawns"].append(("", ""))
        return
    positions = _PATH_EVENTS.get(event)
    if positions is None:
        return
    for pos in positions:
        try:
            raw = args[pos]
            if isinstance(raw, bytes):
                raw = os.fsdecode(raw)
            elif not isinstance(raw, (str, os.PathLike)):
                continue
            path = os.path.normcase(os.path.abspath(os.fspath(raw)))
        except (IndexError, TypeError, ValueError, OSError):
            continue
        for root in _WATCHED:
            prefix = os.path.normcase(str(root)) + os.sep
            if path.startswith(prefix):
                _TRACE["touched"].add((os.path.normcase(str(root)), path[len(prefix):].split(os.sep, 1)[0]))


def _install_audit() -> None:
    if not _TRACE["installed"]:
        _TRACE["installed"] = True
        sys.addaudithook(_audit)


def _fold(value: str) -> str:
    return os.path.normcase(value).replace("\\", "/")


def _spawn_record(event: str, args) -> "tuple[str, str]":
    """(cwd, blob) of a spawn event: the child's cwd and every string in its argv/command line, folded."""
    parts: "list[str]" = []

    def walk(value) -> None:
        if isinstance(value, bytes):
            value = os.fsdecode(value)
        if isinstance(value, (str, os.PathLike)):
            parts.append(_fold(os.fspath(value)))
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(args)  # an env mapping is a dict: not walked
    cwd = ""
    if event == "subprocess.Popen" and len(args) > 2 and isinstance(args[2], (str, bytes, os.PathLike)):
        try:
            cwd = _fold(os.path.abspath(os.fsdecode(os.fspath(args[2])))).rstrip("/")
        except (TypeError, ValueError, OSError):
            cwd = ""
    return cwd, "\n".join(parts)


def _own_process_gain(root: Path, name: str) -> bool:
    """True when this process touched `root/name`, or a child it spawned plausibly did.

    Trap: a child's writes are invisible to the audit hook, so a spawn is linked to an entry
    only through what the spawn event shows: the entry's name in its argv/command line, or
    its cwd being the watched root (a relative write). An entry no spawn names is a
    concurrent session's and never fails the test; a child that writes a watched root by an
    absolute path it computes itself is not seen.
    """
    key = (os.path.normcase(str(root)), os.path.normcase(name))
    if key in _TRACE["touched"]:
        return True
    root_key = _fold(str(root)).rstrip("/")
    name_key = _fold(name)
    for cwd, blob in _TRACE["spawns"]:
        if cwd == root_key or name_key in blob:
            return True
    return False


_SETTINGS_GUARD = settings_home_guard.Guard(settings_home_guard.real_homes())
sys.addaudithook(_SETTINGS_GUARD.audit)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item) -> Iterator[object]:
    # Not in the fixture below: a module's or a session's fixture is set up before it.
    _SETTINGS_GUARD.refused.clear()
    _SETTINGS_GUARD.watching = item.get_closest_marker("real_machine_mutation") is None
    try:
        return (yield)
    finally:
        _SETTINGS_GUARD.watching = False


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item) -> Iterator[object]:
    # Before the teardown: a passed test's own folder goes with it, and names its repositories.
    folders = [Path(item.config._tmp_path_factory.getbasetemp()), Path(tempfile.gettempdir())]
    left = _SETTINGS_GUARD.new_records(folders) if _SETTINGS_GUARD.watching else []
    result = yield
    if left or _SETTINGS_GUARD.refused:
        written = sorted(set(_SETTINGS_GUARD.refused))
        pytest.fail(
            f"{item.nodeid} wrote below the real settings home: {(left + written)[:_LEFT_REPORT_CAP]}. Give the test a "
            "settings home of its own (COORDINATOR_SETTINGS_HOME below tmp_path) and set it for every program it starts.",
            pytrace=False,
        )
    return result


@pytest.fixture(autouse=True)
def _fs_containment(request: pytest.FixtureRequest) -> "Iterator[None]":
    _install_audit()
    before = _snapshot()
    run_temp_before = _run_temp_names()
    _TRACE["touched"] = set()
    _TRACE["spawns"] = []
    _TRACE["on"] = True
    yield
    _TRACE["on"] = False
    for name in _run_temp_names() - run_temp_before:
        _CREATORS.setdefault(name, request.node.nodeid)
    staged = _index_changes()
    if staged:
        pytest.fail(
            f"{request.node.nodeid} changed the repo-under-test's index against HEAD: "
            f"{staged}. A git op that stages or un-tracks must run in a tmp_path repo "
            "with an explicit cwd/repo_root.",
            pytrace=False,
        )
    after = _snapshot()
    gained = [
        f"{root / name}"
        for root, names in after.items()
        if names is not None and before.get(root) is not None
        for name in sorted(names - before[root])  # type: ignore[operator]
        if not _leads_into_sanctioned(root, name)
        and not any(fnmatch.fnmatchcase(name, pat) for pat in _AMBIENT)
        and _own_process_gain(root, name)
    ]
    if gained:
        pytest.fail(
            f"{request.node.nodeid} left new entries outside the repo and "
            f"scratch: {gained}. Root paths under tmp_path; for a home, use "
            "coordinator_core.testing.home_sandbox.sandbox_home.",
            pytrace=False,
        )
