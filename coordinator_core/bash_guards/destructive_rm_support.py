"""coordinator_core.bash_guards.destructive_rm_support -- target-resolution,
batched-status attribution and touch-record helpers behind
``_dc_rm.check_destructive_rm`` and ``stale_write_guard.check_stale_write``.

Also judges protected recursive-delete targets (roots, home, settings home,
repository ancestors). Imports only ``_dc_shell_text`` from this package at module
level; never the ``dispatch_checks`` facade or a guard module at import time.
"""

from __future__ import annotations

import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from coordinator_core.bash_guards._dc_shell_text import _RM_WRAPPER_WORDS

_RM_CMD_RE = re.compile(
    r"^\s*((sudo|command|time|exec|nice|nohup)\s+|env\s+(\S+=\S*\s+)*|"
    r"[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(/\S*/)?rm(\s|$)"
)
def _rm_is_rm_segment(seg: str) -> bool:
    prev = None
    s = seg
    while s != prev:
        prev = s
        s = s.lstrip()
        if s.startswith("$("):
            s = s[2:]
        elif s.startswith("("):
            s = s[1:]
        elif s.startswith("{"):
            s = s[1:]
        elif s.startswith("!"):
            s = s[1:]
        elif s.startswith("`"):
            s = s[1:]
        elif s.startswith("\\"):
            s = s[1:]
    probe = s.replace("'", "").replace('"', "")
    # Bundled `-c`: `sh -ic '...'` behaves as `sh -i -c '...'`, so an exact
    # `-c` token missed it. Same tolerance as `_BUNDLED_C_FLAG_RE`.
    if re.match(r"^(bash|sh|zsh|dash)\s+(\S+\s+)*-[a-zA-Z]*c[a-zA-Z]*(\s|$)|^eval(\s|$)", probe):
        return bool(re.search(r"\brm\b", probe))
    firstword = s.split(None, 1)[0] if s.split(None, 1) else ""
    if firstword in _RM_WRAPPER_WORDS:
        # Searched on `probe` as well as `s`: reading only `s` let
        # `sudo 'r''m' -rf <path>` past. Quote-stripping leaves the `(){}` and
        # backtick boundaries this pattern anchors on intact.
        return bool(
            re.search(r"(^|[\s({`])(/\S*/)?rm([\s)}`]|$)", s)
            or re.search(r"(^|[\s({`])(/\S*/)?rm([\s)}`]|$)", probe)
        )
    return bool(_RM_CMD_RE.search(probe))


def _abs_path(p: str, base: Optional[str] = None) -> str:
    """Resolve p to an absolute path, forward-slash-normalized.

    Windows pathlib.Path.resolve() renders backslashes; the legacy bash
    checks this ports (block-destructive-rm.sh and siblings) run under
    Git-Bash / git own path plumbing, which emits forward slashes
    unconditionally (git itself always prints forward-slash-separated
    paths, even for Windows targets). A raw backslash rendering here is a
    PARITY BREAK against the golden corpus (deny-message paths and the
    git -C / status / stash command lines it prints), not an intentional
    platform difference -- normalize before returning so every caller
    (including the verbatim-quoted git -C "<path>" lines in the deny
    message) matches legacy byte-for-byte.
    """
    try:
        resolved = str(Path(p if os.path.isabs(p) else os.path.join(base or os.getcwd(), p)).resolve())
    except OSError:
        # Resolution failure (e.g. broken symlink loop, permission denied on an
        # ancestor dir) -- fall back to the raw input unresolved/unnormalized;
        # callers treat this the same as any other unresolved-but-present path.
        return p
    return resolved.replace("\\", "/")


_HOME_VAR_RE = re.compile(r"\$(?:HOME\b|\{HOME\})")


def _expand_home_var(tok: str) -> Optional[str]:
    """Expand a ``$HOME``/``${HOME}`` reference in ``tok`` using this
    process's own ``HOME`` env var.

    Narrow and deliberate, not a general shell-variable expander: this hook
    runs out-of-band from the invoking shell and has no access to its
    environment or expansion rules, so expanding an ARBITRARY `$VAR` would
    be guessing, not resolving. `$HOME`/`${HOME}` is the one exception --
    it is well-known, essentially always matches the current process's own
    HOME, and skipping a recursive-rm target solely because it spells the
    home directory as ``$HOME/.claude`` instead of ``~/.claude`` is exactly
    the 2026-07-31 incident class (a target silently bypassing every check
    below because the token filter gave up on it).

    Returns ``None`` (never raises) when the token still contains an
    unresolved ``$`` afterward -- an unknown variable, or ``HOME`` unset --
    so the caller can fall back to skipping the token, same as before this
    fix, rather than acting on a partially-resolved path.
    """
    if "$" not in tok:
        return tok
    home = os.environ.get("HOME")
    if not home:
        return None
    # negative-spec: the replacement MUST stay a callable. A plain-string `home`
    # is parsed as a re.sub TEMPLATE, so a Windows HOME of `C:\Users\<name>`
    # raises `PatternError: bad escape \U` and the fail-closed guard denies
    # every `rm` naming `$HOME` uninspected. A callable is returned verbatim.
    expanded = _HOME_VAR_RE.sub(lambda _m: home, tok)
    if "$" in expanded:
        return None
    return expanded


def _is_same_dir(a: str, b: str) -> bool:
    """True when a and b name the SAME directory on disk.

    Identity is st_dev/st_ino via os.path.samefile, not a string compare,
    because the two are not equivalent on the filesystems this runs on:
      - case-insensitive APFS/HFS+ (macOS default) and NTFS make
        `~/.Claude` and `~/.claude` one directory, while os.path.normcase
        is an identity function off Windows and reports them different;
      - symlinks and bind-style mounts alias two spellings onto one inode.
    Both aliasing modes matter to a caller deciding whether a path about to
    be irreversibly deleted is a repository root.

    Returns False (never raises) when either side is missing or unstattable
    -- callers use this to ARM a deny, so an unresolvable path must not
    assert an identity it cannot prove. NOTE this is not an equivalent
    backstop for every caller: for `check_destructive_rm`'s root-deny branch
    on a CLEAN repo root, the only other leg left once this returns False is
    the dirty-work check a few lines down, which denies nothing when `git
    status --porcelain` is empty -- an unstattable path on an otherwise-clean
    root therefore gets no protection at all here, not a softer one.

    Also note: because `os.path.samefile` follows symlinks (as does the
    `_abs_path` resolution callers run first), a target that is a SYMLINK
    pointing at a repo root is reported identical to the root itself, even
    though `rm -rf <symlink>` (no trailing slash forcing traversal) would
    only unlink the symlink on POSIX, not delete the store. Accepted
    over-blocking (safe direction, not a regression) -- not narrowed here.
    """
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return False


def _is_within(path: str, root: str) -> bool:
    """True when `path` is `root` or lies underneath it. Pure string/normcase work --
    no filesystem probe and no spawn, so it is safe to run over every target."""
    p = os.path.normcase(os.path.normpath(path))
    r = os.path.normcase(os.path.normpath(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _resolves_under_machine_scratch_root(resolved: str) -> bool:
    """True when `resolved` lies strictly below the machine-local `paths.scratch_root`.
    In-process registry read, no spawn. An unset or unreadable key, or a root that is
    a filesystem root, never matches; the root itself is not exempt."""
    try:
        from coordinator_core import machine_resolver

        raw = machine_resolver.registry_get("paths.scratch_root")
        if not raw:
            return False
        root = os.path.realpath(raw)
    except Exception:  # noqa: BLE001 -- a guard that cannot resolve the root withholds the exemption
        return False
    if os.path.dirname(root) == root:
        return False
    target = os.path.normcase(os.path.normpath(resolved.replace("/", os.sep)))
    base = os.path.normcase(os.path.normpath(root))
    return target != base and target.startswith(base.rstrip(os.sep) + os.sep)


_SCRATCH_DIR_NAMES = frozenset({"scratch", "temp", "tmp"})


def _resolves_under_temp_or_scratch_dir(resolved: str) -> bool:
    """True when the realpath of `resolved` (symlinks followed, never the lexical path)
    lies strictly below the OS temp dir or below a whole path component named
    scratch/temp/tmp (case-insensitive), and no directory between the target and that
    ancestor (the target included) holds a `.git` entry or is a `.git` component. The ancestor itself is never matched. Pure string work plus `.git`
    stats, no spawn; a substring such as `tmpfile` never matches."""
    import tempfile

    try:
        resolved = os.path.realpath(resolved.replace("/", os.sep))
    except (OSError, ValueError):
        return False
    path = os.path.normcase(os.path.normpath(resolved))
    parts = path.split(os.sep)
    anchors = [i + 1 for i, name in enumerate(parts[:-1]) if name in _SCRATCH_DIR_NAMES]
    try:
        tmp_root = os.path.normcase(os.path.normpath(os.path.realpath(tempfile.gettempdir())))
        tmp_parts = tmp_root.split(os.sep)
        if os.path.dirname(tmp_root) != tmp_root and parts[: len(tmp_parts)] == tmp_parts:
            anchors.append(len(tmp_parts))
    except Exception:  # noqa: BLE001 -- an unresolvable temp dir withholds only that anchor
        pass
    if not anchors:
        return False
    depth = min(anchors)
    if len(parts) <= depth or ".git" in parts[depth:]:
        return False
    cur = path
    while len(cur.split(os.sep)) > depth:
        if os.path.exists(os.path.join(cur, ".git")):
            return False
        cur = os.path.dirname(cur)
    return True


def _resolves_under_repo_scratch(resolved: str) -> bool:
    """True when `resolved` (already symlink/junction/`..`-resolved) lies strictly
    below a `<repo>/scratch` directory, `<repo>` being a directory holding a `.git`
    entry, strictly below the machine-local `paths.scratch_root`, or strictly below
    the OS temp dir / a scratch|temp|tmp path component outside any repo. Filesystem
    stats and an in-process registry read only, no spawn. A scratch dir that is
    itself a link resolves elsewhere and never matches. A nested repo root or clone
    below scratch is exempt like any other path there."""
    cur = os.path.dirname(resolved.replace("/", os.sep))
    while True:
        parent = os.path.dirname(cur)
        if parent == cur:
            return _resolves_under_machine_scratch_root(resolved) or _resolves_under_temp_or_scratch_dir(
                resolved
            )
        if os.path.normcase(os.path.basename(cur)) == "scratch" and os.path.exists(
            os.path.join(parent, ".git")
        ):
            return True
        cur = parent


def _attribute_porcelain(
    out: str, root: str, targets: List[str]
) -> Optional[Dict[str, str]]:
    """Split one batched `git status --porcelain` over many pathspecs back into
    per-target status text, or return None if that cannot be done with certainty.

    NEGATIVE SPEC -- THIS FUNCTION MAY NOT GUESS. Its caller uses the result to
    decide whether `rm` is about to destroy a peer's uncommitted work, so an
    unattributable line is not a clean target, it is an unanswered question. Every
    shape below that this cannot parse exactly returns None, and the caller then
    pays the un-batched per-target spawn it was trying to avoid. Batching is an
    optimisation; the deny is not.

    Declines on: a quoted path (`core.quotepath` escapes non-ASCII, and unescaping
    it here would be a second, divergent implementation of git's own quoting), a
    rename/copy arrow (`XY orig -> new`, where BOTH sides matter and the entry is
    not one path), and any line too short to carry the two-column status plus a
    path. Accepts only the plain `XY <path>` form."""
    table: Dict[str, str] = {os.path.normcase(os.path.normpath(t)): "" for t in targets}
    for line in out.splitlines():
        if not line.strip():
            continue
        if len(line) < 4:
            return None
        rel = line[3:]
        if rel.startswith('"') or " -> " in rel:
            return None
        abs_path = os.path.normpath(os.path.join(root, rel))
        owner = None
        for t in targets:
            if _is_within(abs_path, t):
                # Longest match wins: a nested target must not be absorbed by its
                # own ancestor when both were named on the same command line.
                if owner is None or len(t) > len(owner):
                    owner = t
        if owner is None:
            return None
        key = os.path.normcase(os.path.normpath(owner))
        table[key] = (table[key] + "\n" + line) if table[key] else line
    return table


_STATUS_UNKNOWN = "?? (status unattributed; treated as uncommitted)"


def _attribute_porcelain_z(
    out: str, root: str, targets: List[str]
) -> Optional[Dict[str, str]]:
    """Split one batched `git status --porcelain -z` over many pathspecs into
    per-target status text. `-z` carries raw (never quoted) paths and puts a
    rename/copy's origin in its own NUL field, so every shape is attributable;
    None only when an entry owns no target, which the caller reads as "unknown",
    never "clean"."""
    table: Dict[str, str] = {os.path.normcase(os.path.normpath(t)): "" for t in targets}
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if not entry:
            continue
        if len(entry) < 4:
            return None
        paths = [entry[3:]]
        if entry[0] in "RC" or entry[1] in "RC":
            if i >= len(fields) or not fields[i]:
                return None
            paths.append(fields[i])
            i += 1
        owned = False
        for rel in paths:
            abs_path = os.path.normpath(os.path.join(root, rel))
            owner = None
            for t in targets:
                if _is_within(abs_path, t) and (owner is None or len(t) > len(owner)):
                    owner = t
            if owner is None:
                continue
            owned = True
            key = os.path.normcase(os.path.normpath(owner))
            line = entry[:3] + rel
            if line not in table[key].split("\n"):
                table[key] = (table[key] + "\n" + line) if table[key] else line
        if not owned:
            return None
    return table


def _rm_flush_touch(paths: List[str], session_id: str, root: Optional[str]) -> None:
    """C9 (2026-08-27, docs/plans/2026-08-27-a-pathspec-is-not-a-scope.md):
    best-effort recording of a plain TOUCH event for every ``paths`` entry
    THIS session's own allowed ``rm``/``git rm`` is about to remove.

    Closes the residue filed at ``state/bug-backlog/2026-08-27-git-rm-
    through-bash-leaves-no-touch-clai-d0a400871a9f.yaml``: `rm`/`git rm`
    run through Bash fired no Write/Edit hook, so the deleting session left
    no claim behind and its own legitimate deletion rendered
    `owner:orphan`. A plain TOUCH (never a delete-flavored verb -- none
    exists in this record's schema, see ``touch_record.VERB_TOUCH``/
    ``VERB_RELEASE``) is exactly what closes it: `compute_scope` Step 1
    (`session/scope.py`) already admits a touched-then-deleted path to
    `my_scope` with NO existence check, so a TOUCH recorded here is
    sufficient -- this function does not need to, and must not, invent a
    second verb or touch `compute_scope` itself.

    Deliberately does NOT record a delete for a path this session did NOT
    itself remove -- callers pass only targets THIS `rm`/`git rm` command
    resolved and is about to act on, never a peer's or an unrelated path.
    An unattributable staged deletion (no claim from anyone) is untouched
    by this function on purpose -- that is the signal C7's flip acts on,
    and widening it here would be exactly the forgiveness-rule widening
    this plan's Anti-scope forbids.

    Fails toward recording NOTHING, never toward raising: this sits on the
    `rm` hot path (``check_destructive_rm``'s own budget: one record-
    append, no spawn, no filesystem walk beyond what its caller already
    resolved), and a recording failure here must never turn an otherwise-
    ALLOWED `rm` into a denied one, nor add a spawn/directory-walk of its
    own -- ``session_id``/``root`` are the caller's own already-resolved
    values (``session_id`` is this check's own parameter; ``root`` is
    ``cur_repo``, the one `rev-parse --show-toplevel` this function's
    caller already spawned for its own purposes), not re-derived here.

    The append tail itself lives in ``session.touch_record.append_touch_
    claims``, shared with ``bash_guards.write_claim_record.record_write_
    claims`` (2026-08-30). What stays HERE is the half the two callers
    legitimately differ on: this one is handed ABSOLUTE targets an `rm`
    resolved and relpaths them; the write side receives them relative
    already. That appender carries the same never-raise posture, so the
    outer ``try`` is belt-and-braces for the import, not for the writes.

    Containment against ``root`` is load-bearing here, not tidy -- it is
    the write side's own gate (``write_claim_record.record_write_claims``,
    via that module's local ``_is_within`` twin, kept local rather than
    imported from here on purpose -- see that function's docstring), and
    this deletion-side twin had none until now. ``claim_index.commit_set``'s
    own NEGATIVE SPEC (PM ruling 2026-08-21) covers dirtiness only -- it
    says nothing about containment one way or the other. The containment
    consequence below is real, but it follows from `commit_set` simply
    having no containment check at all, not from a documented ruling there:
    an out-of-repo claim that slips past this function reaches
    ``safe_commit_offer``'s commit pathspec undetected regardless.
    That is the exact failure mode ``write_claim_record._SED_SCRIPT_RE``'s
    own note already measured: `git add -- <junk>` exits 128 and the real
    change is NOT committed, so one bad claim destroys the session's whole
    commit. Sighted for real in cross-repo memo ``2026-08-30-coordinator-content-repo-em-
    safe-commit-drops-subagent-written-paths.md``, which reported a bare
    ``holder.json`` in ``reconciliation.claimed_absent``, sourced from a
    pytest ``tmp_path`` outside the repo -- benign there only because an
    ABSENT out-of-repo path routes to ``deleted_paths`` and commits
    nothing; a PRESENT one is not benign. Skip before relpathing, not
    after: a skipped target is simply never handed to ``os.path.relpath``
    or the appender at all, which is also why the bare
    ``except ValueError: continue`` that used to wrap the relpath call was
    deleted rather than kept -- this gate rejects every input that call
    could raise on (cross-drive on Windows; POSIX's relpath has no drive
    concept to raise over), so that branch was unreachable dead code, not
    defense-in-depth.
    """
    if not paths or not session_id or not root:
        return
    try:
        from coordinator_core.session.touch_record import KIND_WRITE, append_touch_claims

        rels = []
        for tgt_abs in paths:
            if not _is_within(tgt_abs, root):
                # The `_is_within` gate above already
                # rejects any target `os.path.relpath` would raise `ValueError`
                # on (cross-drive on Windows; POSIX has no drive concept for
                # relpath to raise over), so a bare `except ValueError: continue`
                # around the relpath call below is unreachable from this call
                # site and was deleted rather than kept as belt-and-braces.
                continue
            rels.append(os.path.relpath(tgt_abs, root).replace(os.sep, "/"))
        # KIND_WRITE: a deletion is the most mutating thing on this record.
        append_touch_claims(rels, session_id, root, kind=KIND_WRITE)
    except Exception:
        return


#: A final component that matches everything in its directory.
_CONTENTS_GLOB_RE = re.compile(r"^(\*+|\.\*|\*\.\*|\.\[[!^]\.\]\*|\.\?\?\*|\.\.\?\*|\{\*,\.\*\}|\{\.\*,\*\})$")
_ROOT_SPELLING_RE = re.compile(r"^(/|[a-z]:/?|/[a-z]|/(mnt|cygdrive)/[a-z]|//[^/]+(/[^/]+)?)$", re.IGNORECASE)
_HOME_PREFIX_RE = re.compile(
    r"^(~(?=$|[/\\])|\$HOME\b|\$\{HOME(:?[?-][^}]*)?\}|\$env:(USERPROFILE|HOME)\b|\$\{env:(USERPROFILE|HOME)\}|%USERPROFILE%)",
    re.IGNORECASE,
)
_CD_VERBS = frozenset({"cd", "chdir", "pushd", "set-location", "sl", "push-location"})
#: Words that precede the real verb; their own flags are skipped with them.
_VERB_PREFIXES = frozenset(
    {"sudo", "command", "builtin", "time", "timeout", "exec", "nice", "nohup", "env", "busybox",
     "xargs", "doas", "setsid", "ionice", "stdbuf", "then", "do", "else", "if", "while", "{", "!"}
)
#: Flags of a prefix whose value is the next word (`sudo -n` takes none, `nice -n` does).
_PREFIX_VALUE_FLAGS = {
    "sudo": ("-u", "-g", "-h", "-p", "-C"),
    "doas": ("-u", "-C"),
    "env": ("-u", "-C"),
    "nice": ("-n",),
    "ionice": ("-c", "-n"),
    "stdbuf": ("-i", "-o", "-e"),
    "timeout": ("-s", "-k"),
    "xargs": ("-n", "-I", "-L", "-P", "-d", "-s", "-a", "-E"),
}
_POSIX_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_PS_HOSTS = frozenset({"powershell", "pwsh"})
_BRACE_GROUP_RE = re.compile(r"^(.*?)\{([^{}]*,[^{}]*)\}(.*)$", re.DOTALL)
_PS_VALUE_PARAMS = ("-exclude", "-include", "-filter", "-erroraction")
_PS_PATH_PARAMS = ("-path", "-literalpath", "-pspath", "-lp")
_PUSHD_VERBS = frozenset({"pushd", "push-location"})
_POPD_VERBS = frozenset({"popd", "pop-location"})
_HERE_STRING_BODY_RE = re.compile(r"@(['\"])\r?\n.*?\r?\n\1@", re.DOTALL)


def _quoted_segments(cmd: str, escapes: bool = True) -> List[List[str]]:
    """`cmd` as segments of dequoted words. Separators, comments and quotes are
    read quote-aware, so text inside a quoted argument never becomes a command.
    Backslashes stay literal (Windows paths) except before a quote or a space."""
    segments: List[List[str]] = [[]]
    word: Optional[str] = None
    quote = ""
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        prev = cmd[i - 1] if i else ""
        if quote:
            if c == quote:
                quote = ""
            elif escapes and quote == '"' and c == "\\" and nxt == '"' and prev != ":":
                word += nxt
                i += 1
            else:
                word += c
        elif c in "\"'":
            quote = c
            word = word or ""
        elif c == "\\" and nxt == " " and prev not in (":", " ", "") and cmd[i + 2 : i + 3] not in ("", "-"):
            word = (word or "") + " "
            i += 1
        elif c == "\\" and nxt and nxt in "\"';" and prev != ":":
            word = (word or "") + nxt
            i += 1
        elif c == "#" and word is None:
            while i + 1 < n and cmd[i + 1] != "\n":
                i += 1
        elif c in " \t\r\n;&|()":
            if word is not None:
                segments[-1].append(word)
                word = None
            if c in "\n;&|()":
                segments.append([c] if c in "()" else [])
        else:
            word = (word or "") + c
        i += 1
    if quote and escapes:
        return _quoted_segments(cmd, escapes=False)
    if word is not None:
        segments[-1].append(word)
    return segments


def _verb_and_args(words: List[str]) -> Tuple[str, List[str]]:
    """(lower-cased verb, its arguments), looking past wrappers and `cmd /c`."""
    i = 0
    wrapped = ""
    while i < len(words):
        w = words[i].lstrip("({`\\!").replace("`", "")
        name = w.replace("\\", "/").rsplit("/", 1)[-1].lower()
        name = name[:-4] if name.endswith(".exe") else name
        if not w or name in _VERB_PREFIXES:
            wrapped = name or "{"
        elif re.match(r"^[A-Za-z_]\w*=", w) or (
            wrapped and (w.startswith("-") or re.match(r"^\d+(\.\d+)?[smhd]?$", w))
        ):
            i += 1 if w in _PREFIX_VALUE_FLAGS.get(wrapped, ()) else 0
        elif name in ("cmd", "eval"):
            rest = words[i + 1 :]
            if name == "cmd":
                lead = 0
                while lead < len(rest) and re.match(r"^//?[a-bd-jl-z](:\w+)?$", rest[lead], re.IGNORECASE):
                    lead += 1
                if lead == len(rest) or not re.match(r"^//?[ck]$", rest[lead], re.IGNORECASE):
                    return name, rest
                rest = rest[lead + 1 :]
            if name == "eval" or (len(rest) == 1 and " " in rest[0]):
                rest = _quoted_segments(" ".join(rest))[0]
            return _verb_and_args(rest)
        else:
            return name, words[i + 1 :]
        i += 1
    return "", []


def _recursive_operands(verb: str, args: List[str]) -> List[str]:
    """The paths a recursive removal names; empty when it is not one."""
    recursive, operands, literal, skip, narrowed = False, [], False, False, False
    param = ""
    ps_style = verb != "rm"  # `rm` is also PowerShell's alias; `-fo` or `-Recurse` gives it away
    for tok in args:
        if skip:
            skip = False
            narrowed = narrowed or _narrows(param, tok)
        elif re.match(r"^\d*(>>?|<)", tok):
            skip = tok.endswith((">", "<"))
        elif not literal and tok == "--":
            literal = True
        elif not literal and verb in _CMD_SWITCH_VERBS and _CMD_SWITCH_RE.match(tok):
            recursive = recursive or "/s" in tok.lower()
        elif not literal and tok.startswith("-"):
            name, colon, value = tok.partition(":")
            name = name.lower()
            if value.lower() == "$false":
                continue
            if name == "-wi" or (len(name) > 2 and "-whatif".startswith(name)):
                return []  # a dry run removes nothing
            cluster = verb == "rm" and re.match(r"^-[rRfivdI]+$", tok)
            ps_style = ps_style or not (cluster or tok.startswith("--"))
            if _ps_recurse_flag([tok]) or tok == "--recursive" or (cluster and "r" in tok.lower()):
                recursive = True
            if colon and len(name) > 1 and any(p.startswith(name) for p in _PS_PATH_PARAMS):
                operands.extend(value.split(","))
                continue
            param = "" if cluster or len(name) <= 2 else next((p for p in _PS_VALUE_PARAMS if p.startswith(name)), "")
            if colon:
                narrowed = narrowed or _narrows(param, value)
            skip = bool(param) and not colon
        else:
            operands.append(tok)
    operands = [o for tok in operands for o in (tok.split(",") if ps_style else _brace_alternatives(tok))]
    if narrowed:
        # `-Include`/`-Filter` cut a contents glob down to the matching names.
        operands = [
            o for o in operands if not _CONTENTS_GLOB_RE.match(o.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])
        ]
    return operands if recursive else []


def _brace_alternatives(word: str) -> List[str]:
    """`a{b,c}` as its bash expansion; past 64 words the rest stay unexpanded."""
    done: List[str] = []
    todo = [word]
    while todo:
        cur = todo.pop(0)
        group = _BRACE_GROUP_RE.match(cur) if len(done) + len(todo) < 64 else None
        if group:
            todo[:0] = [group.group(1) + alt + group.group(3) for alt in group.group(2).split(",")]
        else:
            done.append(cur)
    return done


def _nested_command(verb: str, args: List[str]) -> Optional[str]:
    """The command text of `sh -c TEXT` or `pwsh -Command TEXT`, else None."""
    skip = False
    for i, tok in enumerate(args):
        if skip:
            skip = False
            continue
        if verb in _POSIX_SHELLS and re.match(r"^-[a-zA-Z]*c[a-zA-Z]*$", tok):
            return args[i + 1] if i + 1 < len(args) else None
        # `-o pipefail`, `-euo pipefail`, `+O extglob`: the next word is the option's name.
        skip = verb in _POSIX_SHELLS and bool(re.match(r"^[-+][a-zA-Z]*[oO]$", tok))
        if verb in _PS_HOSTS and len(tok) > 1 and "-command".startswith(tok.lower()):
            return " ".join(args[i + 1 :])
        if verb in _POSIX_SHELLS and not tok.startswith(("-", "+")):
            return None
    return None


def _narrows(param: str, value: str) -> bool:
    """True when `param` is a selecting filter whose `value` does not match everything."""
    return param in ("-include", "-filter") and not _CONTENTS_GLOB_RE.match(value.rstrip(","))


def _canonical(path: str, base: Optional[str] = None) -> Optional[str]:
    """One spelling per directory, from the string alone: forward slashes, `..`
    collapsed, drive spellings folded. None for a relative path with no base."""
    p = path.replace("\\", "/")
    if p[:4] in ("//?/", "//./"):
        p = p[4:]
    elif os.name != "nt" and path.startswith("//"):
        p = "/" + p.lstrip("/")  # POSIX reads `//tmp/x` as `/tmp/x`; only Windows has UNC shares
    drive = re.match(r"^/(?:mnt|cygdrive)/([a-zA-Z])(?=/|$)|^/([a-zA-Z])(?=$)", p)
    if not drive and os.name == "nt":
        drive = re.match(r"^/([a-zA-Z])(?=/)", p)
    if drive:
        p = drive.group(drive.lastindex) + ":/" + p[drive.end() :]
    if not re.match(r"^([a-zA-Z]:|/)", p):
        if base is None:
            return None
        p = base.rstrip("/") + "/" + p
    head = re.match(r"^(//[^/]+(/[^/]+)?|[a-zA-Z]:)?", p).group(0)
    tail = posixpath.normpath("/" + p[len(head) :].lstrip("/"))
    return head if tail == "/" and head.startswith("//") else head + tail


def _path_key(canonical: str) -> str:
    insensitive = sys.platform in ("win32", "darwin") or not canonical.startswith("/") or canonical.startswith("//")
    key = canonical.rstrip("/") or "/"
    return key.casefold() if insensitive else key


def _statable(canonical: str) -> bool:
    return os.name == "nt" or canonical.startswith("/")


def _spellings(canonical: str) -> set:
    """Comparison keys of a directory: as spelled, and with links resolved."""
    keys = {_path_key(canonical)}
    if _statable(canonical) and not canonical.startswith("//") and os.path.exists(canonical):
        keys.add(_path_key(_canonical(os.path.realpath(canonical))))
    return keys


def _keys_of(raw_paths) -> set:
    keys: set = set()
    for raw in raw_paths:
        canonical = _canonical(str(raw)) if raw else None
        if canonical:
            keys |= _spellings(canonical)
    return keys


def _home_paths() -> List[str]:
    found = [os.environ.get("HOME"), os.environ.get("USERPROFILE"), os.path.expanduser("~")]
    return [p for p in found if p and p != "~"]


def _settings_home_paths() -> List[str]:
    try:
        from coordinator_core import _settings_home

        return [str(_settings_home.settings_home())]
    except Exception:  # noqa: BLE001 -- losing this one must not lose the other protected directories
        return []


def _registered_repo_paths() -> List[str]:
    try:
        from coordinator_core import machine_resolver
        from coordinator_core.bash_guards._write_bump_applicability import _CONTAINER_REGISTRY_KEYS

        reg_dir = machine_resolver.registry_dir()
        keys: set = set()
        for fname in ("registry.local.toml", "registry.toml"):
            keys.update(machine_resolver.load_flat_registry_file(reg_dir / fname))
        return [
            v
            for k in keys
            if k.startswith("repos.") and k not in _CONTAINER_REGISTRY_KEYS
            for v in [machine_resolver.registry_get(k)]
            if v
        ]
    except Exception:  # noqa: BLE001 -- an unreadable registry loses only registered-repo ancestors
        return []


def _enclosing_repo(cwd: str) -> Optional[str]:
    cur = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _is_strict_ancestor(key: str, others: set) -> bool:
    prefix = key.rstrip("/") + "/"
    return any(o != key and o.startswith(prefix) for o in others)


def _is_scratch_or_temp(canonical: str) -> bool:
    """A scratch or temp folder, or anything the existing exemptions cover."""
    if _statable(canonical) and os.path.exists(os.path.join(canonical, ".git")):
        return _resolves_under_repo_scratch(canonical)
    if canonical.rsplit("/", 1)[-1].casefold() in _SCRATCH_DIR_NAMES:
        return True
    if _statable(canonical):
        import tempfile

        roots = [tempfile.gettempdir()]
        try:
            from coordinator_core import machine_resolver

            roots.append(machine_resolver.registry_get("paths.scratch_root"))
        except Exception:  # noqa: BLE001 -- an unreadable registry withholds only this exemption
            pass
        if _path_key(canonical) in _keys_of(roots):
            return True
    return _resolves_under_repo_scratch(canonical)


def _protected_reason(canonical: str, contents: bool, session_cwd: str, memo: Dict[str, set]) -> Optional[str]:
    """Why deleting `canonical` (or, with `contents`, everything in it) is refused."""
    if _ROOT_SPELLING_RE.match(canonical):
        return "empties a filesystem or drive root" if contents else "is a filesystem or drive root"
    keys = _spellings(canonical)
    for label, paths in (("the home directory", _home_paths), ("the coordinator settings home", _settings_home_paths)):
        if keys & _keys_of(paths()):
            return ("empties " if contents else "is ") + label
    if any(_is_strict_ancestor(k, _keys_of(_home_paths())) for k in keys):
        return ("empties a directory that contains " if contents else "contains ") + "the home directory"
    repos = memo.get("repos")
    if repos is None:
        repos = memo["repos"] = _keys_of([_enclosing_repo(session_cwd)] + _registered_repo_paths())
    if any(_is_strict_ancestor(k, repos) for k in keys):
        if _is_scratch_or_temp(canonical):
            return None
        return ("empties a directory that contains " if contents else "contains ") + "a repository"
    if contents and (keys & repos or (_statable(canonical) and os.path.exists(os.path.join(canonical, ".git")))):
        if not _is_scratch_or_temp(canonical):
            return "empties a repository root"
    return None


_FROM_SESSION = "session"


def _protected_rm_target(
    cmd: str, session_cwd: str, base: Optional[str] = _FROM_SESSION, depth: int = 0
) -> Optional[Tuple[str, str]]:
    """(operand as typed, reason) for the first recursive removal in `cmd` that
    names a protected directory or the contents of one, else None. Follows `cd`
    within the command and into `sh -c`/`pwsh -Command` text. `base` is the directory
    the command starts in; None when unknown, which leaves relative operands unjudged.
    No process start and no directory listing."""
    if base == _FROM_SESSION:
        base = _canonical(session_cwd)
    stack: List[Optional[str]] = []
    pushed: List[Optional[str]] = []
    memo: Dict[str, set] = {}
    for words in _quoted_segments(_HERE_STRING_BODY_RE.sub(" ", cmd)):
        if words[:1] == ["("]:
            stack.append(base)
            words = words[1:]
        elif words[:1] == [")"]:
            base = stack.pop() if stack else base
            words = words[1:]
        verb, args = _verb_and_args(words)
        # `env -C DIR` runs the rest elsewhere: its relative operands are not judged.
        here = None if "-C" in words[: len(words) - len(args)] or any(w.startswith("--chdir") for w in words) else base
        if verb in _POPD_VERBS:
            base = pushed.pop() if pushed else base
            continue
        if verb in _CD_VERBS:
            if verb in _PUSHD_VERBS:
                pushed.append(base)
            dest = [a for a in args if not (a.startswith("-") and len(a) > 1) and a.lower() != "/d"]
            if not args:
                dest = ["~"]
            raw = _HOME_PREFIX_RE.sub(lambda _m: (_home_paths() or ["~"])[0], dest[0]) if dest else "-"
            base = None if raw == "-" or re.search(r"[$%`*?]", raw) else _canonical(raw, base)
            continue
        if verb in _POSIX_SHELLS or verb in _PS_HOSTS:
            nested = _nested_command(verb, args) if depth < 4 else None
            found = _protected_rm_target(nested, session_cwd, here, depth + 1) if nested else None
            if found:
                return found
            continue
        if verb not in ("rm", "remove-item", "ri") and verb not in _CMD_SWITCH_VERBS:
            continue
        for operand in _recursive_operands(verb, args):
            shown = operand.rstrip("`")
            if shown.count("}") > shown.count("{"):
                shown = shown.rstrip("}")
            raw = _HOME_PREFIX_RE.sub(lambda _m: (_home_paths() or ["~"])[0], shown)
            if not raw or "$" in raw or "`" in raw or raw.startswith("~") or re.search(r"%\w+%", raw):
                continue
            parts = raw.replace("\\", "/").split("/")
            contents = False
            while parts and (_CONTENTS_GLOB_RE.match(parts[-1]) or (contents and not parts[-1] and len(parts) > 1)):
                contents = True
                parts.pop()
            while len(parts) > 1 and not parts[-1] and _CONTENTS_GLOB_RE.match(parts[-2]):
                contents = True
                del parts[-2:]
            target = "/".join(parts)
            if contents and not target:
                target = "/" if raw.startswith(("/", "\\")) else "."
            if re.search(r"[*?\[]", target.replace("//?/", "")):
                continue
            canonical = _canonical(target, here)
            if canonical is None:
                continue
            # A link without a trailing slash is unlinked, never followed.
            if not contents and not raw.endswith(("/", "\\")) and _statable(canonical) and os.path.islink(canonical):
                continue
            reason = _protected_reason(canonical, contents, session_cwd, memo)
            if reason:
                return operand, reason
    return None


#: A PowerShell parameter binds on any unambiguous prefix of its name, so
#: `-Recurse` also arrives as `-Recurs`, `-rec`, or `-r`. Among `Remove-Item`'s
#: parameters only `Recurse` begins with `r`, so any `-r...` prefix of it is
#: unambiguous and nothing else can claim those spellings.
_PS_RECURSE_NAME = "recurse"


#: Verbs that also take cmd.exe slash switches (`rd /s /q`).
_CMD_SWITCH_VERBS = frozenset({"rd", "rmdir", "del", "erase"})
_CMD_SWITCH_RE = re.compile(r"^(//?[sqfa](:\w*)?)+$", re.IGNORECASE)


def _ps_recurse_flag(tokens: List[str], cmd_switches: bool = False) -> Optional[str]:
    """The token that asked for recursion, or None if none did.

    Returned rather than a bool because the refusal names it: a caller told
    their delete was treated as recursive can see WHICH word did it, and a
    misparse then reads as a misparse instead of as policy. `cmd_switches`
    also reads `/s`; leave it False for verbs where `/s` can only be a path.
    """
    for tok in tokens:
        if cmd_switches and _CMD_SWITCH_RE.match(tok) and "/s" in tok.lower():
            return tok
        if not tok.startswith("-") or tok.startswith("--"):
            continue
        name = tok[1:].split(":", 1)[0].lower()
        if name and _PS_RECURSE_NAME.startswith(name):
            return tok
    return None
