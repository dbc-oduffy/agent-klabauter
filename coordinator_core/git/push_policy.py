"""The push rules commits and pushes share: which branches may be pushed, how a
failed push's stderr is classified, which branch HEAD names, and the
`push-failures.log` writer."""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Optional

from coordinator_core.daily_branch import has_remote_prefix, is_user_branch, is_work_branch
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.push_stall import PUSH_STALL_MARKER
from coordinator_core.win_portability import no_console_creationflags


def _subprocess() -> "ModuleType":
    """Function-local accessor for the `subprocess` module, which is costly to
    import on a hot path that never spawns. Deliberately not memoized:
    `sys.modules` already caches it."""
    import subprocess
    return subprocess


def __getattr__(name: str) -> object:
    """PEP 562: serves `push_policy.subprocess` to tests that monkeypatch it,
    without a module-level `import subprocess`."""
    if name == "subprocess":
        return _subprocess()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


GIT_READ_TIMEOUT_SECS = 30
"""Wall-clock bound for read-only local git queries. A hang detector, not a
performance budget."""

# When a hook runs through a wrapper, sys.executable names the wrapper's
# interpreter rather than the real host interpreter that launched it.
_ENV_HOST_PYTHON = "COORDINATOR_HOST_PYTHON"

#: Generator-provenance declaration: every write in this module (push-
#: failures.log, push-stderr-*.log) lands under resolve_git_common_dir() —
#: inside .git/ — never a tracked repo artifact.
GENERATES: list = []


# ---------------------------------------------------------------------------
# Error classification -- ORDER IS LOAD-BEARING (most specific first; GitHub
# server rejections before generic auth/network so a push-protection block
# doesn't classify as auth).
# ---------------------------------------------------------------------------

_PAT_GH_PUSH_PROTECTION = re.compile(
    r"(GH013|push declined due to repository rule violations|"
    r"push cannot contain secrets|Secret detected|Push Protection)"
)
_PAT_GH_SIZE_LIMIT = re.compile(
    r"(GH001|exceeds GitHub's file size limit|large files detected|file size limit)"
)
_PAT_GH_LFS_QUOTA = re.compile(
    r"(GH008|exceed your.*(data )?quota|LFS.*quota|batch response: .*quota)"
)
_PAT_REF_LOCK = re.compile(
    r"(cannot lock ref|failed to lock|Reference has changed|reference already exists)"
)
# A local branch ref that is gone at push time. Git words it two ways, the
# second when the refspec is branch-shaped (`refs/heads/...`). Kept out of
# `unknown` so a branch rename does not raise a standing failure alarm.
_PAT_DEAD_REF = re.compile(
    r"(src refspec .* does not match any|cannot be resolved to branch)"
)
_PAT_NON_FAST_FORWARD = re.compile(
    r"(non-fast-forward|rejected.*fetch first|tip of your current branch is behind|stale info)"
)
# GitHub server-side transient failures. Matched AFTER non-fast-forward so a
# rejection that also closes the connection can't be misread as transient.
_PAT_GH_TRANSIENT = re.compile(
    r"(fatal error in commit_refs|HTTP 5[0-9][0-9]|send-pack: unexpected disconnect|"
    r"unexpected disconnect while reading sideband)"
)
_PAT_NETWORK = re.compile(
    r"(Could not resolve host|Connection (refused|timed out|reset)|TLS handshake|"
    r"SSL_connect|Temporary failure|Network is unreachable|kex_exchange_identification|"
    r"Broken pipe|early EOF|remote end hung up unexpectedly)"
)
# IGNORECASE is load-bearing: real git prints "Could not read from remote
# repository" capitalized.
_PAT_AUTH = re.compile(
    r"(Permission denied|Authentication failed|Host key verification|publickey|"
    r"could not read from remote|could not read (?:Username|Password) for |access denied)",
    re.IGNORECASE,
)
# Catch-all for server-side rejections not matched above.
_PAT_GH_SERVER_REJECT = re.compile(r"^remote: (error|rejected|fatal):", re.MULTILINE)
# The message a killed-on-timeout push synthesizes.
_PAT_TIMEOUT = re.compile(r"^fatal: push exceeded \d+s and was killed", re.MULTILINE)
# The message a push whose process never started synthesizes. Matched on that
# prefix, never on the OS exception text, which is platform- and locale-dependent.
_PAT_SPAWN_ERROR = re.compile(r"^fatal: git push failed to spawn:", re.MULTILINE)
# A sibling session's repack removing its own temp pack mid-push: contention,
# not an unresolvable git.
_PAT_TRANSIENT_PACK_CONTENTION = re.compile(
    r"^fatal: git push failed to spawn: FileNotFoundError:.*"
    r"objects[/\\]pack[/\\]\.tmp-\d+-pack-",
    re.MULTILINE,
)

# Matches PUSH_STALL_MARKER's stable prefix (the "{secs}" suffix varies).
_PAT_PUSH_STALL = re.compile(
    re.escape(PUSH_STALL_MARKER.split("{secs}")[0]),
)


def classify_error(stderr_text: str) -> str:
    """Classify git-push stderr. Ordered ladder, most specific first."""
    if not stderr_text or not stderr_text.strip():
        return "empty-stderr"
    # Ahead of every other arm: a stall-marked blob is a partial pack-transfer,
    # indeterminate, and must not be claimed by a pattern below.
    if _PAT_PUSH_STALL.search(stderr_text):
        return "push-stalled"
    if _PAT_GH_PUSH_PROTECTION.search(stderr_text):
        return "gh-push-protection"
    if _PAT_GH_SIZE_LIMIT.search(stderr_text):
        return "gh-size-limit"
    if _PAT_GH_LFS_QUOTA.search(stderr_text):
        return "gh-lfs-quota"
    if _PAT_REF_LOCK.search(stderr_text):
        return "ref-lock"
    if _PAT_DEAD_REF.search(stderr_text):
        return "dead-ref"
    if _PAT_NON_FAST_FORWARD.search(stderr_text):
        return "non-fast-forward"
    if _PAT_GH_TRANSIENT.search(stderr_text):
        return "gh-transient"
    if _PAT_NETWORK.search(stderr_text):
        return "network"
    # The three arms below must stay ahead of _PAT_AUTH: the synthesized
    # timeout message carries "Could not read from remote repository".
    if _PAT_TRANSIENT_PACK_CONTENTION.search(stderr_text):
        return "transient-contention"
    if _PAT_SPAWN_ERROR.search(stderr_text):
        return "spawn-error"
    if _PAT_TIMEOUT.search(stderr_text):
        return "timeout"
    if _PAT_AUTH.search(stderr_text):
        return "auth"
    if _PAT_GH_SERVER_REJECT.search(stderr_text):
        return "gh-server-reject"
    return "unknown"


# ---------------------------------------------------------------------------
# Branch resolution + gate
# ---------------------------------------------------------------------------

#: Sentinel distinguishing "not yet looked up" from a cached negative result,
#: so an unresolvable git is looked up exactly once, not once per spawn.
_GIT_EXE_UNRESOLVED = object()
_GIT_EXE_CACHE: object = _GIT_EXE_UNRESOLVED


def git_exe() -> str | None:
    """Resolve `git` to an absolute path, once per process; None when git is
    unresolvable (also cached), never a raise.

    Pass the result to `subprocess.run` as `executable=`, never as argv[0]:
    `coordinator_core/tests/test_shared_git_runner.py` keys on the literal
    `["git", ...]` argv to inventory git spawns.
    """
    global _GIT_EXE_CACHE
    if _GIT_EXE_CACHE is _GIT_EXE_UNRESOLVED:
        import shutil

        _GIT_EXE_CACHE = shutil.which("git") or _git_exe_off_path()
    return _GIT_EXE_CACHE  # type: ignore[return-value]


def _git_exe_off_path() -> str | None:
    """Locate `git.exe` without consulting PATH. Windows-only; None elsewhere.
    Never raises.

    Rungs, in order: `GIT_EXEC_PATH` (names the git that invoked us, when
    present; undocumented, so never the only rung), the Git for Windows
    `InstallPath` registry key, the default install location.
    """
    if os.name != "nt":
        return None

    def _usable(candidate: "str | None") -> "str | None":
        return candidate if candidate and os.path.isfile(candidate) else None

    exec_path = os.environ.get("GIT_EXEC_PATH")
    if exec_path:
        exec_path = exec_path.replace("/", os.sep)
        # libexec/git-core/git.exe, then the ../../bin sibling it hardlinks from.
        for candidate in (
            os.path.join(exec_path, "git.exe"),
            os.path.abspath(os.path.join(exec_path, "..", "..", "bin", "git.exe")),
        ):
            if _usable(candidate):
                return candidate

    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\GitForWindows") as key:
                    install_path = winreg.QueryValueEx(key, "InstallPath")[0]
            except OSError:
                continue  # this registry root has no Git for Windows key; try the next
            found = _usable(os.path.join(str(install_path), "cmd", "git.exe"))
            if found:
                return found
    except Exception:
        pass  # non-Windows host or winreg unavailable; fall through to path probes

    for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles")):
        if base:
            found = _usable(os.path.join(base, "Git", "cmd", "git.exe"))
            if found:
                return found
    return None


def _run_git(repo_root: str | None, args: list[str]) -> str | None:
    """Run a git command, returning stripped stdout on success or None on failure."""
    resolved = git_exe()
    if resolved is None:
        print(
            f"coordinator-auto-push: git {' '.join(args)} skipped: "
            f"git is not resolvable",
            file=sys.stderr,
        )
        return None
    cmd = ["git"]
    if repo_root:
        cmd += ["-C", repo_root]
    cmd += args
    subprocess = _subprocess()
    try:
        result = subprocess.run(
            cmd,
            executable=resolved,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=GIT_READ_TIMEOUT_SECS,
            **no_console_creationflags(),
        )
    except subprocess.TimeoutExpired:
        print(
            f"coordinator-auto-push: git {' '.join(args)} exceeded "
            f"{GIT_READ_TIMEOUT_SECS}s and was killed",
            file=sys.stderr,
        )
        return None
    except Exception as exc:
        print(f"coordinator-auto-push: git {' '.join(args)} failed to spawn: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _resolve_repo_root() -> str | None:
    """The enclosing worktree root, without a `git rev-parse --show-toplevel`
    spawn in the ordinary case. Falls back to the spawn if the helper cannot be
    imported: a commit is never blocked by this."""
    try:
        from coordinator_core.git.repo_root import show_toplevel
    except Exception:
        return _run_git(None, ["rev-parse", "--show-toplevel"])
    return show_toplevel()


def _canonical_branch_case(common_dir: Path, raw_branch: str) -> str:
    """Find `raw_branch`'s on-disk case among `refs/heads/*` (loose refs, then
    `packed-refs`) without spawning `git`; `raw_branch` unchanged when no
    case-insensitive match exists."""
    raw_lower = raw_branch.lower()

    heads_dir = common_dir / "refs" / "heads"
    try:
        if heads_dir.is_dir():
            for path in heads_dir.rglob("*"):
                if not path.is_file():
                    continue
                name = path.relative_to(heads_dir).as_posix()
                if name.lower() == raw_lower:
                    return name
    except OSError:
        pass  # heads dir unreadable; fall back to packed-refs below

    try:
        packed_text = (common_dir / "packed-refs").read_text(encoding="utf-8")
    except OSError:
        packed_text = ""
    for line in packed_text.splitlines():
        line = line.strip()
        if not line or line[0] in "#^":
            continue
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        ref = parts[1].strip()
        if ref.startswith("refs/heads/") and ref[len("refs/heads/"):].lower() == raw_lower:
            return ref[len("refs/heads/"):]

    return raw_branch


def _resolve_branch_no_spawn(repo_root: str) -> tuple[bool, str | None]:
    """Git-free branch resolution from `HEAD` and `refs/heads/*`.

    Returns `(resolved, branch)`. `resolved=True` is a definitive answer
    (`branch` is None for a detached HEAD), so the caller must not fall back to
    the spawn; `resolved=False` means it should.
    """
    try:
        from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir
    except Exception:
        return False, None

    try:
        head_path = resolve_git_dir(repo_root) / "HEAD"
        head_text = head_path.read_text(encoding="utf-8")
    except OSError:
        return False, None

    line = head_text.strip()
    prefix = "ref: refs/heads/"
    if not line.startswith(prefix):
        # Detached HEAD (raw sha) or a symbolic ref outside refs/heads/ --
        # both are a definitive "no current branch", not a walk failure.
        return True, None

    raw_branch = line[len(prefix):].strip()
    if not raw_branch:
        return True, None

    try:
        common_dir = resolve_git_common_dir(repo_root)
    except OSError:
        return False, None

    return True, _canonical_branch_case(common_dir, raw_branch)


def resolve_branch(repo_root: str | None) -> str | None:
    """Resolve the current branch name, canonicalizing its case.

    On a case-insensitive filesystem `.git/HEAD` can carry a different case
    than the ref, and `git push` looks refs up case-sensitively. Falls back to
    the raw name when no canonical form is found. Spawns git only when the
    git-free walk cannot answer, or for `repo_root=None` (use cwd).
    """
    if repo_root:
        resolved, branch = _resolve_branch_no_spawn(repo_root)
        if resolved:
            return branch

    raw_branch = _run_git(repo_root, ["branch", "--show-current"])
    if raw_branch is None or raw_branch == "":
        return None

    refs_output = _run_git(
        repo_root, ["for-each-ref", "--format=%(refname:short)", "refs/heads/"]
    )
    if refs_output:
        raw_lower = raw_branch.lower()
        for ref in refs_output.splitlines():
            if ref.lower() == raw_lower:
                return ref

    return raw_branch


def branch_gate(branch: str, repo_root: str | None = None) -> tuple[bool, str | None]:
    """Return (should_push, message); message is a notice to print when pushing,
    or the skip reason when not.

    `work/*` proceeds. With `repo_root`, a branch whose first segment equals that
    repo's `git config user.name` also proceeds. `origin/work/*` proceeds with a
    rename notice. `migration/*`, `release/*`, `feature/*`, `main`, other users'
    prefixes and every other shape are refused with a message naming the branch,
    never silently.

    `main` is pushed only through `push_with_retry`'s per-call
    `allow_protected_branch=True`; the other refused shapes are pushed by the
    committing operator.
    """
    if has_remote_prefix(branch):
        bare = branch[len("origin/"):]
        return True, (
            f"coordinator-auto-push: pushing {branch} (name carries a remote "
            f"prefix). Rename: git branch -m {branch} {bare}"
        )
    if is_work_branch(branch):
        return True, None
    if branch.startswith(("migration/", "release/", "feature/")):
        msg = (
            f"coordinator-auto-push: skipping {branch} (recognized long-lived "
            "workstream shape; doctrine: work/* or <user.name>/* only). Push manually if intended."
        )
        return False, msg
    if branch != "main" and repo_root is not None and is_user_branch(branch, repo_root):
        return True, None
    msg = (
        f"coordinator-auto-push: skipping {branch} (not a work/* or <user.name>/* branch; "
        "doctrine: work/* or <user.name>/* only). Push manually if intended."
    )
    return False, msg


# ---------------------------------------------------------------------------
# Forensic logging
# ---------------------------------------------------------------------------

def _module_provenance() -> str:
    """Identify the module file, interpreter and Python version that actually ran.

    Paths are emitted with `as_posix()`: these are text fields in a log whose
    rows are forward-slash by contract. `COORDINATOR_HOST_PYTHON`, when set and
    non-empty, is preferred over `sys.executable`.
    """
    try:
        module_path = Path(__file__).resolve().as_posix()
    except (OSError, NameError, ValueError):
        module_path = "<unresolved>"
    interp = os.environ.get(_ENV_HOST_PYTHON, "").strip() or sys.executable
    if interp:
        try:
            interp = Path(interp).as_posix()
        except ValueError:
            pass  # unparsable interpreter path; keep the raw string for the log line
    else:
        interp = "<unknown>"
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return f"module={module_path} interp={interp} python={version}"


# git's own words when an https push reaches the credential step and nothing
# answers. Matched on the prompt wording, never on `_PAT_AUTH`'s broader match.
_PAT_NO_CREDENTIAL_PROMPT = re.compile(r"could not read (Username|Password) for ", re.IGNORECASE)
_PAT_HTTPS_USERINFO = re.compile(r"^https?://[^/@]+@", re.IGNORECASE)
_PAT_HTTPS_URL = re.compile(r"^https?://", re.IGNORECASE)


def _credentialless_https_remote(repo_root: str) -> bool:
    """True when `origin` is an https remote with no credential source at all:
    no userinfo in the URL, no `credential.*helper` in any config scope, no
    `GIT_ASKPASS`.

    Such a push cannot authenticate from this process on any retry. A remote
    that HAS a helper returns False: that failure is genuine.
    """
    if os.environ.get("GIT_ASKPASS", "").strip():
        return False
    url = _run_git(repo_root, ["remote", "get-url", "origin"])
    if not url or not _PAT_HTTPS_URL.match(url) or _PAT_HTTPS_USERINFO.match(url):
        return False
    return not _run_git(repo_root, ["config", "--get-regexp", r"^credential\..*helper$"])


def log_failure(
    repo_root: str,
    branch: str,
    route: str,
    err_class: str,
    attempts: Optional[int],
    first_err: str,
    stderr_text: str,
    unconfirmed: bool = False,
) -> None:
    """Append a one-line failure summary to the git COMMON dir's
    `push-failures.log`, copying the full stderr alongside it.

    The common dir, not `<repo_root>/.git`: in a linked worktree or submodule
    that is a file. A non-empty `stderr_text` (whitespace-only included) is
    copied.

    `unconfirmed` selects only the headline: `PUSH FAILED` is an outcome git
    reported; `PUSH UNCONFIRMED` is a push whose outcome was never observed and
    may still land. Readers count `PUSH FAILED` rows as genuine failures.
    `attempts=None` renders as `?`, never a substituted number.
    """
    # A no-credential https push is not a publication failure: no row and no
    # sidecar.
    if _PAT_NO_CREDENTIAL_PROMPT.search(f"{first_err}\n{stderr_text}") and _credentialless_https_remote(
        repo_root
    ):
        return

    git_dir = resolve_git_common_dir(repo_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    forensic_path = git_dir / f"push-stderr-{stamp}.log"

    if stderr_text:
        try:
            forensic_path.write_text(stderr_text, encoding="utf-8", errors="replace", newline="\n")
            forensic = forensic_path.as_posix()
        except OSError:
            forensic = "<copy-failed>"
    else:
        forensic = "<empty>"

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    attempts_text = "?" if attempts is None else str(attempts)
    headline = "PUSH UNCONFIRMED" if unconfirmed else "PUSH FAILED"
    line = (
        f"[{timestamp}] {headline} on {branch} ({route}/{err_class} after "
        f"{attempts_text}) :: {first_err or '<empty>'} :: stderr={forensic}\n"
    )
    log_path = git_dir / "push-failures.log"
    try:
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except OSError as exc:
        # If this logger cannot write, stderr is the only channel left.
        print(f"coordinator-auto-push: cannot write {log_path}: {exc}", file=sys.stderr)
        print(line, file=sys.stderr, end="")
