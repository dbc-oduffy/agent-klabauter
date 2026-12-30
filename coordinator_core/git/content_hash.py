"""coordinator_core.git.content_hash -- in-process reproduction of git's
`core.autocrlf=true`, default-attribute (`text=auto`) checkin-side blob
normalization, plus the "does normalize(worktree bytes) hash to this index
sha" predicate a scoped worktree-vs-index divergence check needs to settle a
stat-mismatch candidate WITHOUT spawning `git`.

MOVED DOWN, not re-derived, from `coordinator_core.ops.ceremony.git_native`
(C3e, docs/dispatch-briefs/2026-08-26-the-commit-op-stops-asking-git-eleven-
times/C3e.md). `git_native` re-exports every name this module defines so its
own existing call sites (`_hash_worktree_blobs`, `commit_authored_new_file`)
keep importing what they imported before this move -- only the definitions'
home changed. The move exists so `coordinator_core/git/divergence.py` (which
sits on `ipc`'s cold-start path, see `git_state.py`'s own import-cost note)
can reach these primitives without importing UPWARD into `ops/` -- that edge
was deliberately retired 2026-08-26 (C1 of the archival-commit-helper plan
moved `_chunk_paths` into `git/argv_batch.py` for the identical reason).

VERIFIED, not derived from convert.c: `_autocrlf_checkin_normalize` was
proven byte-identical to real `git hash-object` over 14 shapes (CRLF-only,
LF-only, mixed, lone-CR-mid, lone-CR-after-a-good-CRLF, trailing lone CR,
NUL early, NUL past 8KB, >5000-line CRLF, empty, bare CR, NUL between CRLF
pairs, CR at end after LF, UTF-16-ish NUL-heavy) -- C3c's spike,
docs/plans/2026-08-26-the-commit-op-stops-asking-git-eleven-times.md,
re-verified independently by the EM ahead of C3e against real git, not a
fixture. `autocrlf=input` performs the same checkin-side conversion but is
DELIBERATELY still refused -- it has no corpus run of its own; widening to
it without one would be exactly the un-spiked claim the spike exists to
forbid.

THE PROHIBITION IS SATISFIED, NOT LIFTED. `coordinator_core/git/git_state.py`
forbids hashing worktree bytes and comparing the result to an index sha,
because the NAIVE comparison is wrong under the checkin filters -- measured
wrong, 326 of 400 clean tracked files on this repo, the reverted `da156a723`
incident. What was forbidden was hashing RAW worktree bytes. NORMALIZE-then-
hash, verified byte-identical to what `git hash-object` itself would write,
is a different operation with a different correctness argument, and this
module never hashes a path this function's own preconditions have not
cleared -- every other shape DECLINES (returns `None`) and the caller keeps
its spawn. See `content_matches_index_sha`'s own docstring for the exact
precondition list.

Spec backlink: docs/dispatch-briefs/2026-08-26-the-commit-op-stops-asking-
git-eleven-times/C3e.md
Spec backlink: docs/plans/2026-08-26-the-commit-op-stops-asking-git-eleven-
times.md
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from coordinator_core.git import call_io_scope
from coordinator_core.git.git_dir import resolve_git_common_dir, resolve_git_dir

__all__ = [
    "eol_folded_sha256",
    "content_matches_index_sha",
    "_autocrlf_checkin_normalize",
    "_repo_autocrlf_true",
    "_text_attribute_pinned",
    "_system_gitconfig_paths",
    "_clean_filter_may_apply",
    "_attributes_pattern_matches",
]

_LOCAL_ATTRIBUTES_FILENAME = ".gitattributes"


def eol_folded_sha256(data: bytes) -> str:
    """sha256 hex of ``data`` with CRLF folded to LF: the one expectation hash shared by
    ``commit_paths``' content-drift check, ``touch_record.compute_content_hash`` and
    ``review_prep``'s ``reviewed_sha256``. A CRLF/LF-only change is not drift; all three
    must fold alike or an expectation minted by one reads as drift in another."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _read_text_scoped(path: Path) -> Optional[str]:
    """Decoded text of `path`, or `None` on any `OSError`; bytes are shared per
    `call_io_scope`, so repeated reads inside one call open the file once."""
    try:
        data = call_io_scope.read_bytes(path)
    except OSError:
        return None
    if data is None:
        return None
    return data.decode("utf-8", errors="replace")


def _read_config_core_autocrlf(config_path: Path) -> Optional[str]:
    text = _read_text_scoped(config_path)
    if text is None:
        return None
    value: Optional[str] = None
    in_core = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_core = stripped.lower().startswith("[core]")
            continue
        if in_core and "=" in stripped:
            key, _, raw_value = stripped.partition("=")
            if key.strip().lower() == "autocrlf":
                value = raw_value.strip().strip('"').lower()
    return value


def autocrlf_setting(root: Path) -> Optional[str]:
    """``"true"``, ``"input"`` or ``"off"`` (false or unset) as git resolves ``core.autocrlf`` for ``root``; None when git
    cannot say. The config files are read here; git answers, once per process and state, when an include, a worktree config or a
    ``GIT_CONFIG_*`` override could decide instead."""
    names = ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
    key = "\0".join((str(root), str(Path.home()), *(os.environ.get(name, "") for name in names)))
    return call_io_scope.memo("autocrlf-setting", key, lambda: _autocrlf_setting_uncached(root))


def _box_config_paths() -> Tuple[Path, ...]:
    """The system and user config files git reads here, lowest precedence first."""
    if os.environ.get("GIT_CONFIG_NOSYSTEM"):
        system: Tuple[Path, ...] = ()
    elif override := os.environ.get("GIT_CONFIG_SYSTEM"):
        system = (Path(override),)
    else:
        system = _system_gitconfig_paths()
    if override := os.environ.get("GIT_CONFIG_GLOBAL"):
        return (*system, Path(override))
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (*system, xdg / "git" / "config", Path.home() / ".gitconfig")


def _autocrlf_setting_uncached(root: Path) -> Optional[str]:
    if os.environ.get("GIT_CONFIG_COUNT", "0") != "0" or os.environ.get("GIT_CONFIG_PARAMETERS"):
        return _autocrlf_from_git(root)
    value = "false"
    for path in (*_box_config_paths(), resolve_git_common_dir(root) / "config"):
        text = _read_text_scoped(path)
        if text is None:
            continue
        if re.search(r"(?im)^\s*(\[\s*include(if)?\b|worktreeconfig\b|autocrlf\s*$)", text):
            return _autocrlf_from_git(root)
        found = _read_config_core_autocrlf(path)
        value = value if found is None else found
    if value in ("true", "yes", "on", "1"):
        return "true"
    if value in ("false", "no", "off", "0", ""):
        return "off"
    return "input" if value == "input" else _autocrlf_from_git(root)


#: `(root, git environment)` -> `({file: bytes or None}, answer)`; one lock, so parallel callers ask git once.
_GIT_AUTOCRLF: "Dict[Tuple[str, ...], Tuple[Dict[Path, Optional[bytes]], Optional[str]]]" = {}
_GIT_AUTOCRLF_LOCK = threading.Lock()
_GIT_AUTOCRLF_ROOTS = 64
_RECENT_WRITE_NS = 50_000_000


def _autocrlf_from_git(root: Path) -> Optional[str]:
    """git's own answer, asked once per repo and process. It holds while every file that can decide it keeps its
    content: the config files git read, each include target, and HEAD (`includeIf onbranch`)."""
    env = (f"{name}={value}" for name, value in sorted(os.environ.items()) if name.startswith("GIT_") or name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME"))
    key = (str(root), *env)
    with _GIT_AUTOCRLF_LOCK:
        held = _GIT_AUTOCRLF.get(key)
        if held is not None and all(_bytes_or_none(path) == data for path, data in held[0].items()):
            return held[1]
        _GIT_AUTOCRLF.pop(key, None)
        gitdir = resolve_git_dir(root)
        before = {path: _bytes_or_none(path) for path in (gitdir / "HEAD", gitdir / "config.worktree", resolve_git_common_dir(root) / "config")}
        started = time.time_ns()
        answer, files = _ask_git_autocrlf(root)
        watched = {path: _bytes_or_none(path) for path in {*before, *files}}
        # trap: a file written while git read it would pin the old answer to the new content.
        settled = all(watched[path] == data for path, data in before.items()) and all(
            _mtime_ns(path) < started - _RECENT_WRITE_NS for path in files if path not in before
        )
        if files and settled:
            if len(_GIT_AUTOCRLF) >= _GIT_AUTOCRLF_ROOTS:
                _GIT_AUTOCRLF.pop(next(iter(_GIT_AUTOCRLF)))
            _GIT_AUTOCRLF[key] = (watched, answer)
        return answer


def _bytes_or_none(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _mtime_ns(path: Path) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _ask_git_autocrlf(root: Path) -> Tuple[Optional[str], Set[Path]]:
    """`(setting, files)` from one `git config --list`: the files git read plus every include target, read or not."""
    from coordinator_core.git.run import run_git

    asked = run_git(["config", "--list", "--show-origin", "-z"], cwd=str(root), binary=True)
    if asked.returncode != 0:
        return None, set()
    files = set(_box_config_paths())
    setting = "off"
    fields = asked.stdout_bytes.decode("utf-8", "surrogateescape").split("\0")
    for origin, entry in zip(fields[::2], fields[1::2]):
        source = root / origin[len("file:"):] if origin.startswith("file:") else None
        if source is not None:
            files.add(source)
        name, given, value = entry.partition("\n")
        if name == "core.autocrlf":
            setting = _autocrlf_word(value) if given else "true"
        elif value and name.startswith(("include.", "includeif.")) and name.endswith(".path"):
            target = Path(os.path.expanduser(value))
            files.add(target if source is None else source.parent / target)
    return setting, files


def _autocrlf_word(value: str) -> Optional[str]:
    word = value.strip().lower()
    if word == "input":
        return "input"
    if word in ("true", "yes", "on"):
        return "true"
    if word in ("false", "no", "off", ""):
        return "off"
    try:
        return "true" if int(word, 0) else "off"
    except ValueError:
        return None


def _system_gitconfig_paths() -> Tuple[Path, ...]:
    """Memoised per open ``call_io_scope``, keyed on PATH; uncached outside one."""
    return call_io_scope.memo(
        "system-gitconfig-paths", os.environ.get("PATH", ""), _system_gitconfig_paths_uncached
    )


def _system_gitconfig_paths_uncached() -> Tuple[Path, ...]:
    candidates: List[Path] = []
    git_exe = shutil.which("git")
    if git_exe:
        bin_dir = Path(git_exe).resolve().parent
        prefix = bin_dir.parent
        candidates.append(prefix / "etc" / "gitconfig")
        candidates.append(prefix / "mingw64" / "etc" / "gitconfig")
        candidates.append(prefix.parent / "etc" / "gitconfig")
    candidates.append(Path(Path.home().anchor) / "etc" / "gitconfig")
    seen: Set[str] = set()
    ordered: List[Path] = []
    for path in candidates:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            ordered.append(path)
    return tuple(ordered)


def _repo_autocrlf_true(root: Path) -> bool:
    """Memoised per open ``call_io_scope``, keyed on the root and the three
    git-config env vars; uncached outside one. See `_repo_autocrlf_true_uncached`."""
    key = "\0".join(
        (
            str(root),
            os.environ.get("GIT_CONFIG_NOSYSTEM", ""),
            os.environ.get("GIT_CONFIG_SYSTEM", ""),
            str(Path.home()),
        )
    )
    return call_io_scope.memo("autocrlf-true", key, lambda: _repo_autocrlf_true_uncached(root))


def _repo_autocrlf_true_uncached(root: Path) -> bool:
    """Is `core.autocrlf` resolvable, from sources this module can read
    without a spawn, to exactly `true`? Reads git's full layer stack in
    git's own precedence -- system, then global `~/.gitconfig`, then
    repo-local (`core.*` is not worktree-private) -- with LAST WINS, so a
    repo-local `false` beats a system `true`. `GIT_CONFIG_SYSTEM` and
    `GIT_CONFIG_NOSYSTEM` are honoured because real git honours them.

    Deliberately narrow: `autocrlf=input` performs the SAME checkin-side
    CRLF->LF conversion `true` does, but only `true` has been verified
    byte-identical against real `git hash-object` -- widening to `input`
    without its own corpus run would be exactly the un-spiked claim that
    spike exists to forbid. `false`/unset/any other value (including a
    read failure) returns `False`, which routes the caller to the spawn
    ladder -- never a silent wrong guess."""
    if os.environ.get("GIT_CONFIG_NOSYSTEM"):
        system_paths: Tuple[Path, ...] = ()
    elif os.environ.get("GIT_CONFIG_SYSTEM"):
        system_paths = (Path(os.environ["GIT_CONFIG_SYSTEM"]),)
    else:
        system_paths = _system_gitconfig_paths()

    value: Optional[str] = None
    for config_path in (
        *system_paths,
        Path.home() / ".gitconfig",
        resolve_git_common_dir(root) / "config",
    ):
        found = _read_config_core_autocrlf(config_path)
        if found is not None:
            value = found
    return value == "true"


def _attributes_pattern_matches(pattern: str, rel_to_attrs_dir: str) -> bool:
    """Does a gitattributes `pattern` match `rel_to_attrs_dir` (the target
    path, relative to the directory the attributes file lives in)?

    Deliberately OVER-matching where it is imprecise, never under-matching:
    `fnmatch`'s `*` crosses `/` where git's single `*` does not, so this
    can answer `True` where git would answer `False`. That error direction
    is the safe one -- a false positive costs the caller a loud refusal it
    can act on, a false negative costs a silently wrong blob in a
    repository we do not own.

    Pattern semantics implemented (gitattributes(5)): a pattern with no
    `/` matches the BASENAME at any depth; a pattern containing a `/` is
    anchored to the attributes file's own directory, with a leading `/`
    stripped; a pattern ending in `/` names a directory and so cannot
    match the file being written."""
    if not pattern or pattern.endswith("/"):
        return False
    if "/" not in pattern:
        return fnmatch(rel_to_attrs_dir.rpartition("/")[2], pattern)
    return fnmatch(rel_to_attrs_dir, pattern.lstrip("/"))


def _text_attribute_pinned(root: Path, normalized: str) -> Optional[str]:
    parent = Path(normalized).parent
    parts = [] if parent == Path(".") else list(parent.parts)

    candidates = [(resolve_git_dir(root) / "info" / "attributes", normalized)]
    for depth in range(len(parts) + 1):
        candidates.append(
            (
                root.joinpath(*parts[:depth]) / _LOCAL_ATTRIBUTES_FILENAME,
                "/".join(normalized.split("/")[depth:]),
            )
        )

    for candidate, rel_to_attrs_dir in candidates:
        text = _read_text_scoped(candidate)
        if text is None:
            continue
        for line in text.splitlines():
            code = line.split("#", 1)[0].strip()
            if not code:
                continue
            tokens = code.split()
            attr_tokens = tokens[1:] if len(tokens) > 1 else []
            has_text_directive = any(
                tok in ("text", "-text") or tok.startswith("text=") or tok.startswith("eol=")
                for tok in attr_tokens
            )
            if not has_text_directive:
                continue
            if code.startswith("[attr]"):
                return (
                    f"{candidate} defines an `[attr]` macro carrying a "
                    "text/eol directive -- macro expansion is not resolved "
                    "here, so the path is refused rather than guessed"
                )
            pattern = tokens[0]
            if _attributes_pattern_matches(pattern, rel_to_attrs_dir):
                return (
                    f"{candidate} routes {pattern!r} through a text/eol "
                    "attribute, and that pattern matches this path"
                )
    return None


def _clean_filter_may_apply(root: Path, normalized: str) -> Optional[str]:
    """`None` when no repo-local attributes file routes `normalized`
    through a `filter.*.clean` driver, else a diagnostic naming the file
    and the pattern that does.

    Zero spawns. Reads `.git/info/attributes` and every `.gitattributes`
    from the repo root down to the path's own directory, and refuses only
    on a `filter=` line whose PATTERN MATCHES this path
    (`_attributes_pattern_matches`). Path-scoped, not repo-scoped: a repo
    declaring an LFS filter for `*.uasset`/`*.png`/`*.exe`-shaped binaries
    still leaves a markdown memo deliverable through this path.

    A `[attr]` MACRO line carrying `filter=` refuses the path outright:
    resolving which patterns then assign that macro is a second pass this
    function does not implement, and guessing in the permissive direction
    is the one error this function must not make. That refusal is
    REPO-WIDE, not path-scoped -- a deliberate safe-direction tradeoff,
    not a bug."""
    parent = Path(normalized).parent
    parts = [] if parent == Path(".") else list(parent.parts)

    candidates = [(resolve_git_dir(root) / "info" / "attributes", normalized)]
    for depth in range(len(parts) + 1):
        candidates.append(
            (
                root.joinpath(*parts[:depth]) / _LOCAL_ATTRIBUTES_FILENAME,
                "/".join(normalized.split("/")[depth:]),
            )
        )

    for candidate, rel_to_attrs_dir in candidates:
        text = _read_text_scoped(candidate)
        if text is None:
            continue
        for line in text.splitlines():
            code = line.split("#", 1)[0].strip()
            if "filter=" not in code:
                continue
            if code.startswith("[attr]"):
                return (
                    f"{candidate} defines an `[attr]` macro carrying `filter=` "
                    "-- macro expansion is not resolved here, so the path is "
                    "refused rather than guessed"
                )
            pattern = code.split()[0]
            if _attributes_pattern_matches(pattern, rel_to_attrs_dir):
                return (
                    f"{candidate} routes {pattern!r} through a `filter=` "
                    "attribute, and that pattern matches this path, so a "
                    "`filter.*.clean` driver may apply to it"
                )
    return None


def _autocrlf_checkin_normalize(content: bytes) -> bytes:
    """Reproduce git's `core.autocrlf=true`, default-attribute (`text=
    auto`) checkin-side normalization for `content`, IN PROCESS, to
    byte-identity with `git hash-object --path=<p> --stdin < <p>` (C3c
    spike, docs/plans/2026-08-26-the-commit-op-stops-asking-git-eleven-
    times.md -- verified against a corpus of CRLF-only, LF-only, mixed,
    lone-CR, NUL-containing, and >8000-byte content run against a real
    `git hash-object` subprocess, byte-identical in every case; this is
    NOT a re-derivation of git's own convert.c logic, it is the transform
    that reproduced it).

    Two refusal-shaped no-ops, matching what real git leaves untouched:
    a NUL byte ANYWHERE in `content` (not sampled/truncated -- the spike's
    >8000-byte-with-late-NUL case confirmed a full-buffer scan, not
    xdiff's diff-heuristic sample) marks the blob binary, so it passes
    through verbatim; a CR byte not immediately followed by LF, ANYWHERE
    in `content`, blocks conversion of the WHOLE buffer, not just the
    offending line (the spike's `trailing_lone_cr_at_end` case: a single
    well-formed CRLF pair earlier in the same buffer was left
    unconverted once a later lone CR appeared). Only when neither
    condition holds does git convert every `\\r\\n` pair to `\\n` --
    exactly `bytes.replace`, with lone CR/LF bytes elsewhere in the
    buffer already ruled out by the two checks above.

    Caller's responsibility, not this function's: this is only correct
    for a path with NO repo-local `text`/`-text`/`eol=` attribute pin
    (`_text_attribute_pinned`) under a repo-config-resolved
    `core.autocrlf=true` (`_repo_autocrlf_true`) -- this function does no
    attribute or config reading of its own and trusts its caller for
    both preconditions."""
    if b"\x00" in content:
        return content
    if re.search(rb"\r(?!\n)", content):
        return content
    return content.replace(b"\r\n", b"\n")


def content_matches_index_sha(root: Path, normalized: str, index_sha: str) -> Optional[bool]:
    """Settle a stat-mismatch ("candidate") worktree-vs-index verdict via
    NORMALIZE-THEN-HASH, with zero spawns, whenever every precondition
    `_autocrlf_checkin_normalize` was verified under actually holds for
    `normalized`. Returns `True`/`False` when determinable, `None` when
    this function DECLINES -- the caller keeps its spawn, exactly as
    `_hash_worktree_blobs` does for the identical precondition set.

    Preconditions (ALL required, checked in cheapest-first order; any
    failure is an immediate `None`):
      - no repo-local `filter=` clean-pipeline attribute for `normalized`
        (`_clean_filter_may_apply`) -- a filter-driven blob is not what
        `_autocrlf_checkin_normalize` reproduces.
      - `core.autocrlf` resolves, through the full config layer stack, to
        exactly `true` (`_repo_autocrlf_true`). `autocrlf=input` is
        deliberately still refused, unverified.
      - no repo-local `text`/`-text`/`eol=` attribute pin for `normalized`
        (`_text_attribute_pinned`) -- git's default `text=auto`
        disposition is the only one the spike measured.
      - `normalized` is readable off disk under `root`.

    `index_sha` is the path's OID as recorded in `.git/index` (an
    `IndexEntry.sha`, not a HEAD sha) -- this settles the WORKTREE-vs-
    INDEX axis only, never worktree-vs-HEAD."""
    if _clean_filter_may_apply(root, normalized) is not None:
        return None
    if not _repo_autocrlf_true(root):
        return None
    if _text_attribute_pinned(root, normalized) is not None:
        return None
    try:
        content = (root / normalized).read_bytes()
    except OSError:
        return None
    # git leaves a file alone when the index already holds it with CRLF, so raw bytes that match are clean.
    return index_sha in {
        hashlib.sha1(b"blob %d\x00" % len(form) + form).hexdigest()
        for form in {content, _autocrlf_checkin_normalize(content)}
    }
