"""
coordinator_core.win_portability -- bootstrap-safe cross-platform path/exec primitives.

Purpose: `coordinator_core/tests/test_home_resolution_lint.py` (commit c1545206)
counted 98 sites of a recurring cross-platform-portability defect class across this
repo -- resolutions that hold on the author's host and degrade on a peer's (today
that peer is always Windows, which is why the primitives below read Windows-shaped).
This module is the ONE correct implementation of the three sub-shapes it covers, so
future call-site migrations (Wave 2 of this dispatch) call a shared primitive instead
of hand-writing a 71st variant of the same mistake. It does NOT migrate any call
site itself -- see the module's own "Not done here" note below.

The three primitives, and the platform-semantics gap each one exists to absorb:

  1. ``is_executable(path)`` -- absorbs the ``os.access(path, os.X_OK)`` defect
     (70 of the 98 counted sites). ``os.X_OK`` is a POSIX permission-bit query; on
     Windows, ``os.access(path, os.X_OK)`` silently degrades to an ``F_OK``
     (existence-only) check -- NTFS has no POSIX exec bit, so the call never raises
     and never tells the caller anything about launchability, it just quietly lies
     that any *existing* file is "executable". The Windows-real predicate is
     completely different: existence, PLUS whether the file is something
     ``CreateProcess`` (or a PATHEXT-consulting shell resolving a bareword) would
     actually treat as invocable -- which for an extensionless path (coordinator
     ships bareword CLI entrypoints resolved this way, e.g. ``machine-local``)
     means checking for a sibling file carrying one of the ``PATHEXT`` extensions,
     because a full path with no extension is ALSO subject to PATHEXT expansion by
     cmd.exe / CreateProcess, not just a bareword PATH search.

  2. ``split_path_list`` / ``join_path_list`` -- absorb the literal ``":"``
     PATH-list-join/split defect (1 of the 98 sites, a strangler-facade seam-
     detection join that silently failed open on Windows because ``;`` is the
     real separator there, not ``:``). ``os.pathsep`` is the correct primitive;
     these two functions exist so the literal character never needs to be
     retyped at a new call site.

  3. ``split_path`` -- absorbs the forward-slash-only path-split defect (9 of the
     98 sites). ``"C:\\coordinator-content-repo\\coordinator".rsplit("/", 1)`` returns the
     whole string unsplit (there is no ``"/"`` in it at all), so a caller
     expecting ``(parent, leaf)`` silently gets ``(whole_string,)`` and a
     downstream tree-membership check double-adds the same clone. Folding
     backslash to forward-slash BEFORE splitting makes a native Windows path
     (``C:\\a\\b``), a POSIX path (``/a/b``), and an MSYS/Git-Bash mount-form
     path (``/x/a/b`` for ``C:\\a\\b``) all split into the same segment shape.

  4. ``no_console_creationflags()`` -- absorbs the console-popup defect
     (`docs/plans/2026-08-07-no-window-subprocess-primitive.md`, this repo): a
     subprocess spawned without console suppression allocates a fresh
     ``conhost.exe`` window on Windows that flashes and steals keyboard focus,
     with no POSIX equivalent to omit -- there is nothing to suppress there.
     Returns a kwargs mapping meant to be splatted into ``subprocess.run`` /
     ``subprocess.Popen`` as ``**no_console_creationflags()``: empty on POSIX,
     ``{"creationflags": <CREATE_NO_WINDOW>, "startupinfo": <hidden,
     no-feedback STARTUPINFO>}`` on Windows. A call site that also passes
     ``shell=True`` still needs care, because
     with ``shell=True`` Python spawns ``cmd.exe`` as an intermediary and
     ``CREATE_NO_WINDOW`` does not suppress that intermediary's own window;
     see the function's own docstring for the ``shell=True`` case.

AC-2 finding (home-resolution primitive): NOT built here, by design.
``coordinator_core._settings_home.py`` already implements this correctly --
``Path.home()`` (which honours ``USERPROFILE`` on Windows via CPython's own
``ntpath.expanduser`` delegation) plus ``_require_rooted()`` for the relative-
path foot-gun. A second implementation is exactly the failure that produced
this defect class (a competing resolver, hand-written per call site, each one
a fresh chance to drop the ``USERPROFILE`` rung). Callers needing home
resolution import ``coordinator_core._settings_home.settings_home`` directly;
nothing in this module re-derives it.

Not done here: migrating any of the 98 counted call sites onto these primitives.
That is Wave 2 of this dispatch, a separate, disjoint-scope change. This module
only builds and proves the primitives in isolation.

Bootstrap-safety (mirrors ``_settings_home.py``'s own contract): stdlib only
(``os``, ``pathlib``), zero external calls, zero subprocess, safe to import
before the venv exists or PATH is populated.

Negative-spec:
    - NEVER call ``shutil.which`` here. ``which`` searches PATH for a bareword;
      ``is_executable`` answers a different question -- "is THIS path, already
      resolved, actually invocable" -- and conflating the two is how a caller
      ends up silently resolving the wrong sibling binary.
    - NEVER treat an extensionless file's own existence as sufficient on
      Windows. A shebang script with no extension is real and readable but is
      NOT invocable by ``CreateProcess`` without an explicit interpreter (see
      ``coordinator_core.launchable`` for that separate, argv-construction
      concern) -- ``is_executable`` must return ``False`` for it, not
      degrade to an existence check the way the banned ``os.access(X_OK)``
      idiom does.
    - ``split_path`` folds backslash unconditionally, on every platform, not
      only when ``os.name == "nt"`` -- a POSIX host processing a Windows-
      authored path string (e.g. a foreign-platform ``settings.json`` value)
      needs the same folding, and gating on the *host* OS instead of the
      *input shape* is the exact bug this primitive exists to remove.
    - Does NOT validate that a path exists before folding/splitting it --
      ``split_path`` is a pure string transform, no filesystem access,
      matching the forward-slash lint rule's own scope (string-shape
      defects, not I/O).

Spec backlink: docs/research/2026-07-28-windows-simulation-test-harness-design.md
  (coordinator-content-repo) -- Component Design, the AC-1/AC-3/AC-4 primitives this module
  builds toward. coordinator_core/tests/test_home_resolution_lint.py (this repo,
  commit c1545206) -- the standing gate whose baseline enumerates every site
  these primitives will eventually replace.
"""

from __future__ import annotations

import os
import shutil
import stat as stat_module
import sys
from pathlib import Path, PureWindowsPath
from typing import Iterable, List, Sequence, Union

__all__ = [
    "LaunchableRefusal",
    "resolve_launchable",
    "is_executable",
    "split_path_list",
    "join_path_list",
    "split_path",
    "no_console_creationflags",
    "console_python",
    "STARTF_FORCEOFFFEEDBACK",
    "no_console_passthrough_kwargs",
    "leaf_spawn_creationflags",
    "same_path",
    "run_forwarding",
]

StrPath = Union[str, "os.PathLike[str]"]

_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def _is_windows() -> bool:
    return os.name == "nt"


def _pathext_list() -> List[str]:
    raw = os.environ.get("PATHEXT", _DEFAULT_PATHEXT)
    return [ext.upper() for ext in raw.split(";") if ext]


class LaunchableRefusal(OSError):
    """Raised by ``resolve_launchable`` when a name resolves only to a ``.ps1`` shim.

    ``CreateProcess`` cannot exec a PowerShell script; ``.ps1`` is the one
    PATH match that must never reach a spawn. ``str(exc)`` names the shim and
    the remedy.
    """


_WINDOWS_LAUNCH_EXTS = (".exe", ".com", ".cmd", ".bat")


def resolve_launchable(
    name: str,
    *,
    path: "str | None" = None,
    windows: "bool | None" = None,
) -> "str | None":
    """Resolve ``name`` to a path ``CreateProcess`` can exec directly, or ``None``.

    Off Windows this is ``shutil.which(name, path=path)``. On Windows it walks
    ``path`` (default ``$PATH``) trying ``.exe``, ``.com``, ``.cmd``, ``.bat`` in
    that order per directory, and never returns a ``.ps1``. When no launchable
    form exists but a ``.ps1`` does, raises ``LaunchableRefusal`` (an ``OSError``)
    naming the shim and the remedy. ``windows`` and ``path`` are injectable.
    """
    is_win = _is_windows() if windows is None else windows
    if not is_win:
        return shutil.which(name, path=path)

    search = os.environ.get("PATH", "") if path is None else path
    dirs = [d for d in search.split(";") if d]
    lowered = name.lower()
    if lowered.endswith(_WINDOWS_LAUNCH_EXTS):
        candidates = [name]
        stem = name[: name.rfind(".")]
    elif lowered.endswith(".ps1"):
        candidates = []
        stem = name[:-4]
    else:
        stem = name
        candidates = [name + ext for ext in _WINDOWS_LAUNCH_EXTS]
    if os.path.dirname(name):
        dirs = [""]
        probe = lambda d, c: c  # noqa: E731
    else:
        probe = lambda d, c: os.path.join(d, c)  # noqa: E731

    for d in dirs:
        for cand in candidates:
            full = probe(d, cand)
            if os.path.isfile(full):
                return full

    for d in dirs:
        shim = probe(d, stem + ".ps1")
        if os.path.isfile(shim):
            raise LaunchableRefusal(
                f"{stem!r} resolves only to the PowerShell shim {shim}, which "
                f"CreateProcess cannot exec; expose {os.path.basename(stem)}.cmd "
                f"(run `corepack enable` or `npm i -g {os.path.basename(stem)}`)"
            )
    return None


def is_executable(path: StrPath) -> bool:
    """True if ``path`` is a file this OS would actually launch directly.

    POSIX: reads the file's own mode bits (``stat.S_IXUSR`` /
    ``S_IXGRP`` / ``S_IXOTH``) via ``os.stat`` rather than
    ``os.access(path, os.X_OK)``. Deliberate: this module's own home-
    resolution-lint gate (``coordinator_core/tests/test_home_resolution_lint.py``)
    bans that exact call shape repo-wide with no suppression mechanism --
    the primitive meant to REPLACE the 70 banned sites must not itself add a
    71st, and `os.stat` mode-bit inspection is a genuine, not cosmetic,
    alternative: it answers "does this file's mode carry an exec bit for
    anyone" rather than "can the CURRENT process execute it" (the latter also
    accounts for ACLs the former does not) -- close enough for every
    accept/reject-a-launch-candidate use this repo has, and it sidesteps the
    banned shape by actually using a different mechanism, not by renaming a
    variable to dodge the AST match.

    Windows: NTFS has no POSIX exec bit, so ``os.access(path, os.X_OK)``
    silently degrades to existence-only there -- exactly the defect this
    function replaces. The real predicate is existence PLUS PATHEXT
    resolvability:
      - A file whose own extension (e.g. ``.EXE``, ``.CMD``) is in the active
        ``PATHEXT`` list is directly invocable -- return ``True``.
      - A file with a *different* extension (``.py``, ``.md``, ``.txt``, ...)
        is not something ``CreateProcess`` treats as launchable on its own --
        return ``False``. (Whether some interpreter could run it is a
        separate concern -- see ``coordinator_core.launchable``.)
      - An EXTENSIONLESS path (coordinator's own bareword CLI entrypoints,
        e.g. ``machine-local``) is the case the banned idiom gets most wrong:
        the bare file itself, even if it exists and even if it is a valid
        shebang script, is NOT what Windows launches. What Windows launches
        is a PATHEXT-suffixed sibling (``machine-local.cmd``) if one exists --
        cmd.exe/``CreateProcess`` performs this same PATHEXT expansion for a
        full extensionless path, not only for a bareword PATH search. So the
        extensionless case checks for that sibling, not for the bare file.
    """
    p = Path(os.fspath(path))

    if not _is_windows():
        try:
            mode = os.stat(p).st_mode
        except OSError:
            return False
        return bool(mode & (stat_module.S_IXUSR | stat_module.S_IXGRP | stat_module.S_IXOTH))

    suffix = p.suffix
    if suffix:
        return p.is_file() and suffix.upper() in _pathext_list()

    for ext in _pathext_list():
        if (p.parent / (p.name + ext.lower())).is_file():
            return True
    return False


def same_path(a: StrPath, b: StrPath) -> bool:
    try:
        return os.path.samefile(a, b)
    except Exception:
        pass
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except Exception:
        return False


def split_path_list(value: str) -> List[str]:
    return value.split(os.pathsep)


def join_path_list(parts: Iterable[str]) -> str:
    return os.pathsep.join(parts)


def split_path(value: str, sep: str = "/", maxsplit: int = -1, *, from_right: bool = False) -> List[str]:
    folded = value.replace("\\", "/")
    if from_right:
        return folded.rsplit(sep, maxsplit)
    return folded.split(sep, maxsplit)


def _model_windows_split(value: str, maxsplit: int = -1, *, from_right: bool = False) -> Sequence[str]:
    normalized = str(PureWindowsPath(value.replace("/", "\\"))).replace("\\", "/")
    if from_right:
        return normalized.rsplit("/", maxsplit)
    return normalized.split("/", maxsplit)


def no_console_creationflags() -> dict:
    """Kwargs mapping to splat into ``subprocess.run`` / ``subprocess.Popen``
    as ``**no_console_creationflags()``: the child opens no ``conhost.exe``
    window, shows no window of its own, and raises no AppStarting (arrow +
    hourglass) cursor.

    POSIX: returns ``{}`` -- there is nothing to suppress, and an empty mapping
    splats to no-op kwargs, leaving stdio semantics on every call site unchanged.

    Windows: returns ``{"creationflags": CREATE_NO_WINDOW, "startupinfo": <fresh
    STARTUPINFO>}`` with ``dwFlags = STARTF_USESHOWWINDOW |
    STARTF_FORCEOFFFEEDBACK`` and ``wShowWindow = SW_HIDE``. ``CREATE_NO_WINDOW``
    stops the console window; ``SW_HIDE`` hides a GUI child's first window;
    ``STARTF_FORCEOFFFEEDBACK`` stops the busy cursor a windowless GUI-subsystem
    child otherwise raises until it pumps messages. None of it touches
    ``stdin``/``stdout``/``stderr``, so ``capture_output=True`` / ``PIPE`` wiring
    is unaffected.

    The mapping is not JSON-serializable and does not equal
    ``{"creationflags": ...}``: callers compare ``["creationflags"]`` instead.
    Each call builds a NEW ``STARTUPINFO`` -- ``subprocess`` mutates the object it
    is handed, so a shared instance would leak one spawn's handles into the next.
    Never add a ``startupinfo=`` beside the splat (duplicate keyword); spawn through
    ``console_python()`` for an interpreter and never ``pythonw`` or
    ``CREATE_NEW_CONSOLE``.

    THE CATCH, and it is not optional reading: "unaffected" holds only for a
    caller that wires SOMETHING. A spawn passing this flag and NO
    ``stdin=``/``stdout=``/``stderr=``/``capture_output=`` at all silently
    LOSES the child's output on Windows. CPython sets ``STARTF_USESTDHANDLES``
    only when at least one of those is given; without it the child binds its
    standard handles to the fresh, window-less console this flag allocates
    instead of inheriting the parent's, and everything the child prints goes
    into a console nobody can read. Measured, not inferred. Passing any ONE of
    them is enough -- CPython then fills the unspecified handles from the
    parent's own real handles -- so ``capture_output=True``, ``stdout=PIPE``,
    and ``stderr=PIPE`` alone are all safe. If the child's output is meant to
    reach the operator, use ``no_console_passthrough_kwargs()`` below instead
    of this function. Gate: ``coordinator_core/tests/
    test_no_output_swallowing_no_console_spawn.py``.

    ``shell=True``: Python spawns ``cmd.exe`` as an intermediary, and
    ``CREATE_NO_WINDOW`` alone does not suppress that intermediary's window
    (python.org ``subprocess`` docs); the ``SW_HIDE`` STARTUPINFO this mapping
    now carries covers it. Prefer an argv list over ``shell=True``.

    SECOND GAP -- REPORTED, THEN UNREPRODUCED; do not cite it as measured.
    This docstring previously stated that applying the flag to a **git-bash /
    MSYS child** breaks the child's own stdio: a script doing ``echo "got: $1"``
    under ``C:\\Program Files\\Git\\bin\\bash.exe`` returning rc 0 unsuppressed
    and rc 1 under ``CREATE_NO_WINDOW``. Re-run verbatim on the same host later
    the same day, then widened to 22 comparisons across ``bin\\bash.exe``,
    ``usr\\bin\\bash.exe``, ``sh.exe`` and ``rm.EXE``, four stdio shapes, and
    LF/CRLF/``set -euo pipefail`` script variants, the flag changed no return
    code and truncated no output. The one rc 1 reachable that way comes from
    ``set -u`` with an unbound ``$1`` and is identical bare and suppressed --
    the shape that yields a spurious "rc 0 before, rc 1 after" when argv changes
    in the same edit that adds the flag. Evidence:
    ``state/audits/2026-08-07-create-no-window-git-bash-stdio-claim-does-not-reproduce.md``.

    One host is not a proof of absence, so treat a shell child as unproven
    rather than safe: prefer leaving one unsuppressed when its stdio is
    load-bearing. What does NOT rest on the retracted claim, and still holds: a
    process whose console behaviour is itself the thing under test must never be
    suppressed -- see ``coordinator_core/ops/verify_no_powershell_flash.py``'s
    exemption for the worked case.

    ``import subprocess`` is function-local, not module-scope: this module's
    own docstring declares "stdlib only (os, pathlib), zero external calls,
    zero subprocess, safe to import before the venv exists" -- a module-scope
    import here would falsify that contract for every existing importer.
    """
    if not _is_windows():
        return {}

    import subprocess

    # getattr with a fallback, not a bare attribute access: CREATE_NO_WINDOW
    # only exists on subprocess when the REAL host is Windows. _is_windows()
    # is this module's documented monkeypatch seam (see its own docstring),
    # so a test exercising this branch on a real POSIX host must not raise
    # AttributeError reaching for a Windows-only constant that isn't there.
    kwargs: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        info = startupinfo_cls()
        info.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x1) | STARTF_FORCEOFFFEEDBACK
        info.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = info
    return kwargs


def console_python(executable: StrPath) -> str:
    """The console-subsystem interpreter for ``executable``.

    A ``pythonw.exe`` path maps to its ``python.exe`` sibling when that file
    exists; anything else is returned unchanged, so the result is never a
    different interpreter. A console exe never raises the AppStarting cursor, and
    under ``CREATE_NO_WINDOW`` it opens no window.
    """
    path = os.fspath(executable)
    p = Path(path)
    if p.name.lower() == "pythonw.exe":
        sibling = p.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return path


def leaf_spawn_creationflags() -> dict:
    """Kwargs mapping to splat into ``subprocess.run`` / ``subprocess.Popen``
    as ``**leaf_spawn_creationflags()`` for a spawn that is a true LEAF --
    the caller knows nothing further will ever be spawned from the child,
    so the child needs no console at all, not merely a windowless one.

    POSIX: returns ``{}``, mirroring ``no_console_creationflags()``.

    Windows: returns ``{"creationflags": <DETACHED_PROCESS>}``.
    ``DETACHED_PROCESS`` gives the child NO console object whatsoever
    (stronger than ``CREATE_NO_WINDOW``, which still allocates a windowless
    one) -- the correct choice for a spawn this process never expects to
    have a further console-subsystem descendant.

    SUBTREE HAZARD, not optional reading: a ``DETACHED_PROCESS`` child has
    no console AT ALL, so if that child itself later spawns any
    console-subsystem process (``cmd.exe``, a bare Python interpreter
    without its own suppression, `git.exe`, ...), THAT grandchild allocates
    its own fresh, VISIBLE console -- there is no windowless console for it
    to inherit the way there is under ``no_console_creationflags()``'s
    ``CREATE_NO_WINDOW``. This primitive is for a proven LEAF spawn only --
    a process with no further descendants of its own. A spawn that fans out
    further must use ``no_console_creationflags()`` instead, precisely so
    the windowless console propagates down the whole subtree.

    NAMED SITES THAT MUST NEVER MIGRATE onto this primitive:
    ``spawn-hidden.py :: _NO_WINDOW`` and ``detached_spawn.py ::
    _windows_detached_flags`` -- both already carry their own, deliberately
    different, hand-tuned creation-flag composition for reasons specific to
    each site (see each site's own docstring), and neither is a "just use
    the shared leaf helper" candidate: migrating either one onto
    ``DETACHED_PROCESS`` reintroduces the exact subtree-console-storm defect
    ``_windows_detached_flags`` itself was created to fix (see that
    function's own docstring measurement: 6 visible ``conhost.exe`` windows
    across 3 spawns before ``DETACHED_PROCESS`` was dropped there).

    ``import subprocess`` is function-local, not module-scope, for the same
    bootstrap-safety reason ``no_console_creationflags()`` documents: this
    module promises stdlib-only (``os``, ``pathlib``) at import time.
    """
    if not _is_windows():
        return {}

    import subprocess

    # getattr with a fallback, not a bare attribute access -- same
    # monkeypatch-seam reason `no_console_creationflags()` documents:
    # `DETACHED_PROCESS` only exists on `subprocess` when the REAL host is
    # Windows, and `_is_windows()` is this module's documented patchable
    # seam, so a test exercising this branch on a real POSIX host must not
    # raise `AttributeError` reaching for a Windows-only constant.
    return {"creationflags": getattr(subprocess, "DETACHED_PROCESS", 0)}


_CREATE_NEW_CONSOLE = 0x00000010
_CREATE_NO_WINDOW = 0x08000000
STARTF_FORCEOFFFEEDBACK = 0x00000080


def _process_has_no_console() -> bool:
    try:
        import ctypes

        return ctypes.windll.kernel32.GetConsoleCP() == 0
    except Exception:  # noqa: BLE001 -- unknown leaves launches untouched
        return False


def install_console_less_spawn_default() -> None:
    """Make every Windows spawn from a console-less process default to ``CREATE_NO_WINDOW``.

    Purpose: a process with no console (``pythonw`` pool workers, detached legs)
    that spawns a console program with default flags makes Windows allocate a
    NEW VISIBLE console -- under Windows Terminal, a focus-stealing window. Per-
    call-site ``no_console_creationflags()`` cannot reach spawns made by stdlib
    (multiprocessing), third-party code, or a site that forgot; patching
    ``_winapi.CreateProcess`` (which subprocess and multiprocessing both call via
    the module attribute) closes all of them, and the child's windowless console
    is then inherited by its whole subtree.

    Invariants: acts only while this process has NO console attached
    (``GetConsoleCP() == 0``), checked per spawn. Not ``GetConsoleWindow() == 0``:
    a ``CREATE_NO_WINDOW`` child has a console but no window, and re-flagging its
    handle-less children would strand their output in a fresh unread console.
    Never alters a launch that chose ``CREATE_NEW_CONSOLE`` or ``DETACHED_PROCESS``.
    Every launch, console or not, also gets ``STARTF_FORCEOFFFEEDBACK`` ORed into
    its ``startupinfo.dwFlags`` (a ``None`` startupinfo is replaced by a fresh
    one carrying only that bit); the caller's other flags are kept.
    Idempotent; composes with any other wrapper of the same attribute.
    """
    if not _is_windows():
        return
    try:
        import _winapi
    except ImportError:
        return
    _DETACHED_PROCESS = 0x00000008
    if getattr(_winapi.CreateProcess, "_console_less_default", False):
        return
    orig = _winapi.CreateProcess

    def CreateProcess(app, cmd, proc_attrs, thread_attrs, inherit, flags, env, cwd, startupinfo) -> tuple[int, int, int, int]:
        if not (flags & (_CREATE_NEW_CONSOLE | _DETACHED_PROCESS)) and _process_has_no_console():
            flags |= _CREATE_NO_WINDOW
        if startupinfo is None:
            import subprocess

            startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= STARTF_FORCEOFFFEEDBACK
        return orig(app, cmd, proc_attrs, thread_attrs, inherit, flags, env, cwd, startupinfo)

    CreateProcess._console_less_default = True  # type: ignore[attr-defined]
    _winapi.CreateProcess = CreateProcess


def no_console_passthrough_kwargs() -> dict:
    """Kwargs mapping for a spawn that must suppress the console popup AND
    still let the child's output reach this process's stdout/stderr.

    Use this, not ``no_console_creationflags()``, whenever the child writes
    something an operator is meant to see -- a passthrough delegation, a
    progress-reporting installer step, a nested test run. Use
    ``no_console_creationflags()`` when the caller captures the output itself
    (``capture_output=True``/``PIPE``) or genuinely discards it.

    Windows: the flag alone is not enough. With no ``stdout=``/``stderr=``
    passed, CPython omits ``STARTF_USESTDHANDLES``, so the child binds its
    standard handles to the fresh window-less console ``CREATE_NO_WINDOW``
    allocates rather than inheriting this process's -- the output is written
    into a console nobody can read and is lost. Handing the fds over
    explicitly restores ``STARTF_USESTDHANDLES`` and the output lands where
    the operator expects it.

    Real fds, not ``sys.stdout``/``sys.stderr``: the child inherits OS
    handles, and the fd is what a redirection (a shell ``>``, a pytest
    ``capfd``) actually moved. A detached process (``pythonw``, a service) or
    a captured-object stream has no fd at all -- there is nothing to pass
    through, so those route through ``subprocess.PIPE`` instead (captured
    onto the returned ``CompletedProcess``, never silently inherited).

    POSIX: the returned mapping is the fds alone (``no_console_creationflags()``
    contributes ``{}`` there), which is what inheritance already does -- so
    this is behaviour-neutral off Windows, by construction rather than by a
    platform branch.

    Fileno-less stream (the in-process warm-server path -- ``sys.stdout``/
    ``sys.stderr`` swapped for a capture buffer, e.g. under
    ``contextlib.redirect_stderr``): there is no real fd to hand over, but
    silently omitting the key is not behaviour-neutral there the way it is
    for a genuinely detached/console-less launcher -- ``subprocess.run``
    then defaults that stream to ``None``, which inherits THIS process's
    real OS-level handle rather than the warm server's redirected stream,
    so the child's output lands somewhere the warm server never reads and
    is lost. Route that leg through ``subprocess.PIPE`` instead: the child's
    output is captured onto the returned ``CompletedProcess`` (observable),
    never silently inherited past the redirect.
    """
    import subprocess
    import sys

    kwargs: dict = dict(no_console_creationflags())
    for key, stream in (("stdout", sys.stdout), ("stderr", sys.stderr)):
        try:
            fd = stream.fileno()
        except (AttributeError, ValueError, OSError):
            kwargs[key] = subprocess.PIPE
            continue
        if fd >= 0:
            kwargs[key] = fd
        else:
            kwargs[key] = subprocess.PIPE
    return kwargs


def _has_usable_fileno(stream: object) -> bool:
    fileno = getattr(stream, "fileno", None)
    if fileno is None:
        return False
    try:
        fd = fileno()
    except (AttributeError, ValueError, OSError):
        return False
    return fd is not None and fd >= 0


def run_forwarding(argv: Sequence[str], *, stdout: object = None, stderr: object = None, **kwargs) -> "subprocess.CompletedProcess":
    """``subprocess.run`` wrapper for a caller whose intended ``stdout``/
    ``stderr`` target may be a fileno-less, Python-level stream (an
    ``io.StringIO`` capture buffer, e.g. under `contextlib.redirect_stderr`)
    rather than a real console handle.

    THE DEFECT THIS REPLACES: ``subprocess.run(..., stdout=sys.stderr,
    stderr=sys.stderr)`` needs an OS-level ``fileno()`` on whatever it is
    handed, unconditionally -- ``subprocess`` inherits handles, it does not
    write through a Python file object. When the caller's ``sys.stderr`` has
    already been swapped for a capture buffer (as
    ``coordinator_core.workday_complete.apply._invoke_cli_main`` does for
    every in-process directive dispatch), the call raises
    ``io.UnsupportedOperation("fileno")`` before the child is ever spawned --
    silently, because the surrounding halt contract catches the exception
    per-directive and the diagnostic collapses to the single word
    ``fileno`` (see ``apply.py``'s own exception-formatting fix, same
    dispatch). Every call site this function replaces is unconditionally
    reachable through that capture path.

    NOT ``coordinator/lib/spawn-hidden.py::_resolve_stdio_stream``'s
    disposition: that function substitutes ``subprocess.DEVNULL`` for a
    fileno-less stream, which is correct THERE because its caller is a
    detached/console-less launcher relaying to nothing an operator will
    ever read. Doing the same here would silently discard the child's
    entire output a second time, under a different mechanism -- the
    capture-buffer caller DOES want the text, just routed through the
    buffer rather than an OS handle. So: capture via ``subprocess.PIPE``
    and forward the captured text onto the Python-level stream after the
    child exits, never DEVNULL.

    A stream that DOES carry a usable ``fileno()`` is passed through
    completely unchanged -- the existing inherit-the-console behavior for
    every call site not running under a capture buffer is preserved
    bit-for-bit; this function is a no-op wrapper for that caller.

    Same-target ordering: when ``stdout`` and ``stderr`` are the SAME
    fileno-less object (every current call site passes
    ``stdout=sys.stderr, stderr=sys.stderr`` under the capture buffer), the
    child's stderr is merged into stdout (``stderr=subprocess.STDOUT``)
    rather than captured as a second independent PIPE -- two independent
    pipes reassembled after the fact cannot preserve the interleaving
    order the child actually wrote in, merging at the OS level can.

    ``check=True`` is honored, but not by delegating it to the inner
    ``subprocess.run`` call: that would raise ``CalledProcessError`` before
    this function's own forwarding step ever runs, silently dropping the
    captured text on the exact failure path a caller most wants to see it
    on. Instead ``check`` is popped, the inner call always runs without it,
    output is forwarded, and only THEN is ``CalledProcessError`` raised
    (carrying the same captured ``stdout``/``stderr`` `subprocess.run`
    itself would have attached) if the child's `returncode` is non-zero.

    Returns the `subprocess.CompletedProcess` unchanged otherwise --
    `returncode` propagates exactly as a direct `subprocess.run` call
    would, which existing callers branch on.
    """
    import subprocess

    check = kwargs.pop("check", False)
    run_kwargs = dict(kwargs)

    stdout_needs_capture = stdout is not None and not _has_usable_fileno(stdout)
    stderr_needs_capture = stderr is not None and not _has_usable_fileno(stderr)
    same_target = stdout is not None and stdout is stderr and stdout_needs_capture

    forward_stdout = None
    if stdout is not None:
        if stdout_needs_capture:
            run_kwargs["stdout"] = subprocess.PIPE
            forward_stdout = stdout
        else:
            run_kwargs["stdout"] = stdout

    forward_stderr = None
    if stderr is not None:
        if same_target:
            run_kwargs["stderr"] = subprocess.STDOUT
        elif stderr_needs_capture:
            run_kwargs["stderr"] = subprocess.PIPE
            forward_stderr = stderr
        else:
            run_kwargs["stderr"] = stderr

    if (forward_stdout is not None or forward_stderr is not None) and not (
        "text" in run_kwargs or "encoding" in run_kwargs or run_kwargs.get("universal_newlines")
    ):
        run_kwargs["text"] = True

    # Console suppression, chosen from what the stdio wiring above actually
    # settled on, and never overriding a caller who asked for creationflags of
    # its own. The two helpers are not interchangeable here: with at least one
    # of stdin/stdout/stderr set, CPython sets STARTF_USESTDHANDLES and the
    # flag alone is safe; with NONE set, the child would bind its handles to
    # the window-less console CREATE_NO_WINDOW allocates and its output would
    # be lost — which is the exact defect this function exists to prevent, so
    # that branch takes the passthrough helper instead. Gates:
    # `coordinator_core/tests/test_no_bare_hot_path_spawn.py` and
    # `test_no_output_swallowing_no_console_spawn.py`.
    if "creationflags" not in run_kwargs:
        wires_stdio = any(
            key in run_kwargs for key in ("stdin", "stdout", "stderr", "capture_output")
        )
        console_kwargs = (
            no_console_creationflags() if wires_stdio else no_console_passthrough_kwargs()
        )
        if "creationflags" in console_kwargs:
            run_kwargs["creationflags"] = console_kwargs["creationflags"]
        for key, value in console_kwargs.items():
            if key != "creationflags":
                run_kwargs.setdefault(key, value)

    # RESIDUAL ARM, closed 2026-08-25. Reached when the caller wires no stdio at
    # all AND `no_console_passthrough_kwargs()` contributed no fds either, which
    # happens precisely when `sys.stdout`/`sys.stderr` are themselves fileno-less
    # — the capture-buffer caller `workday_complete.apply._invoke_cli_main`
    # creates exactly that. `run_kwargs` then carries `creationflags` and no
    # stream key, so CPython omits `STARTF_USESTDHANDLES` and the child's output
    if "creationflags" in run_kwargs and not any(
        key in run_kwargs for key in ("stdin", "stdout", "stderr", "capture_output")
    ):
        import sys as _sys

        run_kwargs["stdout"] = subprocess.PIPE
        run_kwargs["stderr"] = subprocess.PIPE
        run_kwargs.setdefault("text", True)
        if forward_stdout is None:
            forward_stdout = _sys.stdout
        if forward_stderr is None:
            forward_stderr = _sys.stderr

    # provably wires stdio, but does so by BUILDING `run_kwargs` above rather than
    proc = subprocess.run(
        argv, **run_kwargs
    )

    if forward_stdout is not None and proc.stdout:
        forward_stdout.write(proc.stdout)
    if forward_stderr is not None and proc.stderr:
        forward_stderr.write(proc.stderr)

    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, argv, proc.stdout, proc.stderr)

    return proc


BACKGROUND_NICE = 10


def lower_child_priority(pid: int) -> None:
    """Drop a just-spawned test leg's CPU priority (nice 10; BelowNormal on Windows); its later children inherit it.

    Call it before the child starts workers. A child already at or below that priority is left alone, and a
    failure leaves the child running as it was. CPU only: lowered I/O priority makes Windows file creation
    about 30 times slower."""
    try:
        if sys.platform == "win32":
            import psutil

            child = psutil.Process(pid)
            if child.nice() not in (psutil.IDLE_PRIORITY_CLASS, psutil.BELOW_NORMAL_PRIORITY_CLASS):
                child.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        elif os.getpriority(os.PRIO_PROCESS, pid) < BACKGROUND_NICE:
            os.setpriority(os.PRIO_PROCESS, pid, BACKGROUND_NICE)
    except Exception:  # noqa: BLE001 -- priority is a courtesy to the box, never a gate on the run
        pass
