"""baseline-export: refuses to build a second tree; shared helpers for removing and linking export trees.

Verification and baseline attribution run in the current working directory on the current branch.
`baseline-export --sha <sha> -- <runner argv...>` resolves `sha` and answers `refused` (exit 5): no
tree is built, no runner spawns. Callers read that as "base not measured" and attribute a failure
in a file the run did not touch to its live owner instead.
What stays: argv grammar, result-line rendering, `remove`/`link` for trees other code still owns,
`export_env`, and the reaper for `scratch/test-base-<sha8>-<pid>` leftovers of earlier builds.
Runs as `python -m coordinator_core.testing.baseline_export`.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_EXPORT_FAILED = 3
EXIT_REMOVAL_FAILED = 4
EXIT_REFUSED = 5

ROOT_PREFIX = "test-base-"
_ROOT_RE = re.compile(re.escape(ROOT_PREFIX) + r"[0-9a-f]{8}-(\d+)")
USAGE = "usage: baseline-export --sha <sha> [--link <repo-relative-path>]... -- <runner argv...>"
NO_SECOND_TREE = (
    "baseline-export builds no second tree: run the tests in the working tree on the current branch; "
    "a failure in a file the run did not touch belongs to its live owner (co_tenant_owner)"
)

_SHA_RE = re.compile(r"[0-9a-fA-F]{4,40}")
_IS_NT = os.name == "nt"
#: Data trees (~60k files) a cache entry links from the live tree instead of holding a copy.
DATA_DIRS = ("state", "archive", "docs", "tasks")


class UsageError(Exception):
    """argv is not a well-formed baseline-export invocation."""


class ExportError(Exception):
    """The commit could not be resolved or linked."""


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
    """The directory an earlier build owned: <toplevel>/scratch/test-base-<sha8>-<pid>."""
    return Path(toplevel) / "scratch" / f"{ROOT_PREFIX}{sha40[:8]}-{pid}"


def counterpart_cwd(toplevel: PurePath | str, cwd: PurePath | str, root: PurePath | str) -> Path:
    """Map the invoking cwd to the same relative position inside the export root."""
    try:
        rel = Path(cwd).relative_to(Path(toplevel))
    except ValueError:
        return Path(root)
    return Path(root) / rel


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
#: points a git spawn at the live repo's lock file.
_GIT_REDIRECT_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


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
    """Raise ExportError when `<root>/.git` is absent: a tree without it lets git climb to an enclosing repo."""
    if not os.path.lexists(Path(root) / ".git"):
        raise ExportError(f"gate tree has no .git: {root}")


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
    """Add only the owner bits a delete or rewrite needs, and only when missing.

    trap: a file here may be a hardlink of a live tree's file, so any other mode change lands there too.
    """
    with contextlib.suppress(OSError):
        mode = stat.S_IMODE(os.stat(path).st_mode)
        want = mode | (0o700 if os.path.isdir(path) else 0o200)
        if want != mode:
            os.chmod(path, want)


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


def _handled_signals() -> list[int]:
    names = ("SIGBREAK", "SIGINT") if _IS_NT else ("SIGTERM", "SIGHUP", "SIGINT")
    return [getattr(signal, n) for n in names if hasattr(signal, n)]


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
    """Resolve `--sha`, reap dead leftovers, answer `refused`: no tree is built and no runner spawns."""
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

    reap_dead_exports(toplevel)
    print(f"baseline-export: {NO_SECOND_TREE}", file=sys.stderr)
    return _finish(sha40, "refused", NO_SECOND_TREE, None, True, EXIT_REFUSED)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
