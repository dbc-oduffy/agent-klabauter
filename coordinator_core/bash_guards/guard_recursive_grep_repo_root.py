"""coordinator_core.bash_guards.guard_recursive_grep_repo_root -- PreToolUse(Bash,
PowerShell) hard-deny for box-degrading recursive searches.

Denies root/large-tree grep storms and non-scoped rg/ripgrep/embedded
`claude -n` searches. Ignore-bypass flags are denied too, unless every target is a named
folder deep inside a repo (`_deep_small_targets`).
Scoped searches, git grep and stdin filtering remain available. A `git grep`
with no pathspec in a repo with a very large index gets advice, never a deny.
Stat-bounded: no tree walks, spawns no process. Never fails closed.
"""

from __future__ import annotations

import ntpath
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.session import record_homes
from coordinator_core import request_cwd

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 65

TRIPWIRE = "DENY-RECURSIVE-GREP-REPO-ROOT"
_GREPS = {"grep", "egrep", "fgrep", "ggrep"}
_WRAPPERS = {"command", "builtin", "exec", "sudo", "nohup", "time", "env", "nice", "setsid",
             "timeout", "{", "!", "then", "do", "else", "if", "while", "until"}
_SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell"}
_SHORT_ARG = set("efmABCdD")
_LONG_ARG = {"include", "exclude", "exclude-from", "exclude-dir", "file", "regexp", "max-count",
             "after-context", "before-context", "context", "label", "directories", "devices",
             "binary-files", "group-separator"}
_RG_SHORT_ARG = set("efgtTrmABCjEM")
_RG_LONG_ARG = {"regexp", "file", "glob", "iglob", "type", "type-not", "type-add", "type-clear",
                "max-count", "after-context", "before-context", "context", "context-separator",
                "threads", "encoding", "engine", "replace", "max-depth", "max-filesize",
                "ignore-file", "pre", "pre-glob", "sort", "sortr", "color", "colors",
                "max-columns", "path-separator", "hostname-bin", "hyperlink-format", "field-match-separator",
                "field-context-separator", "regex-size-limit", "dfa-size-limit"}
_XARGS_ARG = set("IniPLdEsaJ")
_MAX_DIR_TARGETS = 3
_LARGE_TREES = {"corpus", "node_modules", ".venv", "venv", "intermediate", "deriveddatacache",
                "saved", "binaries"}
_LARGE_SUFFIXES = ("appdata/local/coordinator", "appdata/local/temp", ".agent-coordinator-settings",
                   record_homes.home_rel("warp"), record_homes.home_rel("workstreams"), "tmp/coordinator", "temp/coordinator")
_BYPASS_LABEL = "ripgrep with ignore rules disabled"
_BYPASS_MAX_TARGETS = 2
_BYPASS_MIN_DEPTH = 3
_ESCAPED = set(" \t\"';&|()<>$`")
_ROOTISH = re.compile(r"^(?:\.{1,2}[\\/]+)*\.{1,2}[\\/]*$")
_DRIVE_ROOT = re.compile(r"^(?:[A-Za-z]:)?[\\/]*$|^/[A-Za-z]/?$")
_REDIR = re.compile(r"^(?:\d*>>?&?|&>>?|\d*<<?<?-?)$")
_REDIR_ATTACHED = re.compile(r"^(?:\d*[<>]|&>)")
_PREFILTER = re.compile(r"grep|rg|claude", re.IGNORECASE)


class _Literal(str):
    """A token whose first `<`, `>` or `&` was quoted or escaped: an argument, never a redirect."""


def _strip_heredocs(text: str) -> str:
    out: list[str] = []
    end: str | None = None
    for line in text.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        out.append(line)
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m and "<<<" not in line:
            end = m.group(1)
    return "\n".join(out)


def _segments(text: str) -> list[tuple[str, list[str]]]:
    """[(separator-before, tokens)] with quotes stripped; quoted separators stay in tokens."""
    segs: list[tuple[str, list[str]]] = []
    tokens: list[str] = []
    cur: list[str] = []
    in_tok = False
    literal = False
    quote = ""
    sep = ""
    i, n = 0, len(text)

    def end_tok() -> None:
        nonlocal in_tok, cur, literal
        if in_tok:
            tokens.append(_Literal("".join(cur)) if literal else "".join(cur))
        cur, in_tok, literal = [], False, False

    def add_literal(char: str) -> None:
        nonlocal literal
        if char in "<>&" and not any(x in "<>&" for x in cur):
            literal = True
        cur.append(char)

    def end_seg(new_sep: str) -> None:
        nonlocal tokens, sep
        end_tok()
        if tokens:
            segs.append((sep, tokens))
        tokens, sep = [], new_sep

    while i < n:
        c = text[i]
        if quote:
            if c == quote:
                quote = ""
            elif c == "\\" and quote == '"' and i + 1 < n and text[i + 1] in '"\\$`':
                i += 1
                add_literal(text[i])
            else:
                add_literal(c)
        elif c in "'\"":
            quote, in_tok = c, True
        elif c == "\\" and i + 1 < n and text[i + 1] in _ESCAPED:
            i += 1
            add_literal(text[i])
            in_tok = True
        elif c in " \t\r":
            end_tok()
        elif c == "\n" or c == ";" or c in "()`":
            end_seg("")
        elif c == "|":
            if text[i + 1:i + 2] == "|":
                i += 1
                end_seg("||")
            else:
                end_seg("|")
        elif c == "&":
            if text[i + 1:i + 2] == "&":
                i += 1
                end_seg("&&")
            elif cur and cur[-1] in "<>" and not literal or (not in_tok and i + 1 < n and text[i + 1] == ">"):
                cur.append(c)
                in_tok = True
            else:
                end_seg("&")
        else:
            if c in "<>" and literal:
                end_tok()
            cur.append(c)
            in_tok = True
        i += 1
    end_seg("")
    return segs


def _head(tokens: list[str]) -> tuple[str, list[str]]:
    """Command name (basename) and its argv after env assignments and wrapper words."""
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
        elif t in _WRAPPERS:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-") and len(tokens[i]) > 1:
                i += 1
            if t == "timeout" and i < len(tokens):
                i += 1
        else:
            break
    if i >= len(tokens):
        return "", []
    name = re.split(r"[\\/]", tokens[i])[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name, tokens[i + 1:]


def _drop_redirects(args: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for t in args:
        if skip:
            skip = False
        elif isinstance(t, _Literal):
            out.append(t)
        elif _REDIR.match(t):
            skip = True
        elif _REDIR_ATTACHED.match(t):
            continue
        else:
            out.append(t)
    return out


def _grep_parse(args: list[str], ripgrep: bool = False) -> tuple[bool, list[str]]:
    """Return recursion (ignore bypass for rg) and targets, excluding option values."""
    recursive = False
    pattern_given = False
    positionals: list[str] = []
    i = 0
    only_pos = False
    while i < len(args):
        t = args[i]
        i += 1
        if only_pos or t == "-" or not t.startswith("-"):
            positionals.append(t)
        elif t == "--":
            only_pos = True
        elif t.startswith("--"):
            name, eq, val = t[2:].partition("=")
            if (ripgrep and (name == "no-ignore" or name.startswith("no-ignore-"))
                    or not ripgrep and name in ("recursive", "dereference-recursive")):
                recursive = True
            if name in ("regexp", "file"):
                pattern_given = True
            if ripgrep and name == "files":
                pattern_given = True
            if name in (_RG_LONG_ARG if ripgrep else _LONG_ARG) and not eq:
                val = args[i] if i < len(args) else ""
                i += 1
            if not ripgrep and name == "directories" and val == "recurse":
                recursive = True
        else:
            j = 1
            while j < len(t):
                ch = t[j]
                if ch in ("u" if ripgrep else "rR"):
                    recursive = True
                elif ch in (_RG_SHORT_ARG if ripgrep else _SHORT_ARG):
                    val = t[j + 1:]
                    if not val:
                        val = args[i] if i < len(args) else ""
                        i += 1
                    if ch in "ef":
                        pattern_given = True
                    if not ripgrep and ch == "d" and val == "recurse":
                        recursive = True
                    break
                j += 1
    return recursive, (positionals if pattern_given else positionals[1:])


def _norm(path: str) -> str:
    p = path.replace("\\", "/")
    if os.name == "nt":
        m = re.match(r"^/([A-Za-z])(/.*)?$", p)
        if m:
            p = f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return p


def _holds_git(path: str) -> bool:
    return os.path.exists(os.path.join(path, ".git"))


def _classify_search_target(target: str, cwd: str | None) -> str:
    """Return repo_root, ancestor, drive_root, large or scoped without walking trees.

    Ancestors are identified relative to cwd's enclosing repo; unrelated sibling
    repositories are never enumerated. A .git file also identifies a worktree root.
    """
    if not target:
        return "scoped"
    normalized = target.replace("\\", "/")
    drive, tail = ntpath.splitdrive(target)
    if (normalized == "/" or re.fullmatch(r"/[A-Za-z]/?", normalized)
            or (drive and not tail.strip("/\\"))):
        return "drive_root"
    if target in ("~", "$HOME", "${HOME}"):
        return "large"
    if target in ("$PWD", "${PWD}") or "--show-toplevel" in target:
        target = "."
    elif "$" in target or "`" in target:
        return "scoped"
    normalized = _norm(os.path.expanduser(target))
    normalized = normalized.rstrip("/")
    if normalized.rsplit("/", 1)[-1] in ("*", ".*"):
        normalized = normalized.rsplit("/", 1)[0] if "/" in normalized else "."
    if normalized.rsplit("/", 1)[-1].lower() in _LARGE_TREES:
        return "large"
    try:
        path = Path(normalized or "/")
        if not path.is_absolute():
            if not cwd:
                return "scoped"
            path = Path(_norm(str(cwd))) / path
        path = path.resolve()
        if path == Path.home().resolve():
            return "large"
        if _holds_git(str(path)):
            return "repo_root"
        if cwd:
            current = Path(_norm(str(cwd))).resolve()
            for root in (current, *current.parents):
                if _holds_git(str(root)):
                    if path in root.parents:
                        return "ancestor"
                    break
    except (OSError, ValueError, RuntimeError):
        pass
    return "scoped"


def _root_target(target: str, cwd: str | None) -> bool:
    """True when grepping/finding from `target` is a repo-root / whole-tree walk."""
    if target == "":
        return False
    if _ROOTISH.match(target) or _DRIVE_ROOT.match(target):
        return True
    if target in ("~", "$HOME", "${HOME}", "$PWD", "${PWD}") or "--show-toplevel" in target:
        return True
    if "$" in target or "`" in target:
        return False
    p = _norm(target)
    if p == "~" or p.startswith("~/"):
        p = os.path.expanduser(p)
    base = p.rsplit("/", 1)[-1]
    if base in ("*", ".*"):
        parent = p[: len(p) - len(base)].rstrip("/") or ("/" if p.startswith("/") else ".")
        if parent in (".", ""):
            return _resolve_holds_git(".", cwd)
        return _root_target(parent, cwd)
    return _resolve_holds_git(p, cwd)


def _resolve_holds_git(p: str, cwd: str | None) -> bool:
    try:
        if not os.path.isabs(p):
            if not cwd:
                return False
            p = os.path.join(_norm(cwd), p)
        return _holds_git(p)
    except (OSError, ValueError):
        return False


_RECORD_HOME_SUFFIXES = (record_homes.home_rel("warp"), record_homes.home_rel("workstreams"))


def _large_name(target: str, ignore_aware: bool = False) -> bool:
    """Known-large tree by name. `ignore_aware` (ripgrep) exempts the record homes, which an explicit rg subpath scopes."""
    if "$" in target or "`" in target:
        return False
    p = _norm(target).rstrip("/").lower()
    suffixes = tuple(s for s in _LARGE_SUFFIXES if not (ignore_aware and s in _RECORD_HOME_SUFFIXES))
    return p.rsplit("/", 1)[-1] in _LARGE_TREES or p == "/tmp" or any(
        p == s or p.endswith("/" + s) for s in suffixes)


def _dir_target(target: str, cwd: str | None) -> bool:
    """True when `target` is an existing directory (one stat)."""
    if not target or "$" in target or "`" in target or any(c in target for c in "*?["):
        return False
    try:
        p = _norm(target)
        if p == "~" or p.startswith("~/"):
            p = os.path.expanduser(p)
        if not os.path.isabs(p):
            if not cwd:
                return False
            p = os.path.join(_norm(cwd), p)
        return os.path.isdir(p)
    except (OSError, ValueError):
        return False


def _storm_label(targets: list[str], cwd: str | None, ignore_aware: bool = False) -> str | None:
    """Deny label for a recursive grep whose target set is large without naming a root."""
    if any(_large_name(t, ignore_aware) for t in targets):
        return "recursive grep over a known-large tree"
    if sum(1 for t in targets if _dir_target(t, cwd)) >= _MAX_DIR_TARGETS:
        return f"recursive grep over {_MAX_DIR_TARGETS}+ directories at once"
    return None


def _deep_small_targets(args: list[str], targets: list[str], cwd: str | None) -> bool:
    """True when an ignore-bypassing rg names one or two existing paths, each scoped, at least
    `_BYPASS_MIN_DEPTH` levels below its repo root with links resolved, and none in a large tree or `.git`.
    Stats only. A variable, a glob or `--follow` is not judged: False."""
    if not 1 <= len(targets) <= _BYPASS_MAX_TARGETS:
        return False
    if any(a == "--follow" or re.match(r"^-[A-Za-z.]*L", a) for a in args):
        return False
    for target in targets:
        if any(ch in target for ch in "$`*?[{%") or _classify_search_target(target, cwd) != "scoped":
            return False
        named = _resolve_path(target, cwd)
        try:
            path = Path(named).resolve(strict=True) if named else None
        except (OSError, ValueError, RuntimeError):
            path = None
        if path is None:
            return False
        parts = {p.lower() for p in (*Path(named).parts, *path.parts)}
        if parts & (_LARGE_TREES | {".git"}):
            return False
        root = next((p for p in path.parents if _holds_git(str(p))), None)
        if root is None or len(path.relative_to(root).parts) < _BYPASS_MIN_DEPTH:
            return False
    return True


def _shallow_find(args: list[str]) -> bool:
    for i, t in enumerate(args[:-1]):
        if t == "-maxdepth" and args[i + 1].isdigit():
            return int(args[i + 1]) <= 2
    return False


def _find_roots(args: list[str]) -> list[str]:
    roots: list[str] = []
    for t in args:
        if t in ("-H", "-L", "-P", "-E", "-X", "-x", "-d", "-s"):
            continue
        if t.startswith(("-", "!", ",")):
            break
        roots.append(t)
    return roots or ["."]


def _walks_root(args: list[str], cwd: str | None) -> bool:
    return not _shallow_find(args) and any(_root_target(r, cwd) for r in _find_roots(args))


def _check_argv(name: str, args: list[str], cwd: str | None, prev: tuple[str, str, list[str]],
                depth: int) -> str | tuple[str, str] | None:
    """Deny label for one command, or None. `prev` = (separator, name, args) of the prior segment."""
    if name in {"rg", "ripgrep"} or name == "claude" and "-n" in args:
        rg_args = _drop_redirects(args)
        bypass, targets = _grep_parse(rg_args, ripgrep=True)
        if bypass:
            return None if _deep_small_targets(rg_args, targets, cwd) else _BYPASS_LABEL
        if not targets and prev[0] == "|" and "--files" not in args:
            return None
        if any(_classify_search_target(t, cwd) != "scoped" for t in targets or ["."]):
            return "ripgrep over a non-scoped search target"
        return _storm_label(targets, cwd, ignore_aware=True)
    if name in _GREPS:
        recursive, targets = _grep_parse(_drop_redirects(args))
        if recursive and (not targets or any(_root_target(t, cwd) for t in targets)):
            return "recursive grep over a repo root"
        if recursive:
            return _storm_label(targets, cwd)
        return None
    if name == "find":
        for k, t in enumerate(args):
            if t in ("-exec", "-execdir", "-ok", "-okdir") and k + 1 < len(args):
                inner = re.split(r"[\\/]", args[k + 1])[-1].lower().removesuffix(".exe")
                if inner in _GREPS and _walks_root(args, cwd):
                    return "find over a repo root running grep on every file"
        return None
    if name == "xargs":
        rest = _xargs_command(args)
        inner_name, inner_args = _head(rest)
        if inner_name in _GREPS:
            if prev[0] == "|" and prev[1] == "find" and _walks_root(prev[2], cwd):
                return "find over a repo root piped into xargs grep"
            return _check_argv(inner_name, inner_args, cwd, ("", "", []), depth)
        return None
    if name in _SHELLS and depth < 3:
        for k, t in enumerate(args[:-1]):
            if re.match(r"^-[A-Za-z]*c$", t) or t.lower() in ("-command", "-c"):
                return _check_text(args[k + 1], cwd, depth + 1)
        return None
    if name == "eval" and depth < 3:
        return _check_text(" ".join(args), cwd, depth + 1)
    return None


def _xargs_command(args: list[str]) -> list[str]:
    i = 0
    while i < len(args) and args[i].startswith("-") and len(args[i]) > 1:
        t = args[i]
        i += 1
        if t[1] in _XARGS_ARG and len(t) == 2:
            i += 1
    return args[i:]


def _check_text(command: str, cwd: str | None, depth: int = 0) -> tuple[str, str] | None:
    """(deny label, the segment that tripped it) for the first offending segment, or None."""
    prev: tuple[str, str, list[str]] = ("", "", [])
    for sep, tokens in _segments(_strip_heredocs(command)):
        name, args = _head(tokens)
        if not name:
            continue
        hit = _check_argv(name, args, cwd, (sep, prev[1], prev[2]) if sep == "|" else ("", "", []), depth)
        if hit:
            if isinstance(hit, tuple):
                return hit
            segment = " ".join(tokens)
            if hit == "find over a repo root piped into xargs grep" and prev[1]:
                segment = " ".join([prev[1], *prev[2]]) + " | " + segment
            return hit, segment
        prev = (sep, name, _drop_redirects(args))
    return None


_LARGE_INDEX_BYTES = 25 * 1024 * 1024
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                   "--super-prefix", "--attr-source"}
_GIT_GREP_SHORT_ARG = set("efABCmO")
_GIT_GREP_LONG_ARG = {"max-depth", "max-count", "threads", "context", "after-context",
                      "before-context"}
_CD_SUBSHELL = re.compile(r"(?<![^\s;&|$=])\(\s*(?:cd|pushd)\s(?:(?!grep)[^()])*\)")
_ADVICE = ("`git grep` with no path reads every tracked file under its directory, which is slow in a repo this large. "
           "Use project-rag for symbols and concepts, "
           "or `git grep <pattern> -- <paths>` for literal text.")


def _resolve_path(path: str, cwd: str | None) -> str | None:
    """Absolute form of a literal path, or None when it cannot be known without running a shell."""
    if not path or "$" in path or "`" in path:
        return None
    p = _norm(path)
    if p == "~" or p.startswith("~/"):
        p = os.path.expanduser(p)
    if not os.path.isabs(p):
        if not cwd:
            return None
        p = os.path.join(_norm(cwd), p)
    return os.path.normpath(p)


def _index_size(directory: str, git_dir: str | None) -> int:
    """Bytes in the index of the repo holding `directory`; 0 when there is none to read."""
    try:
        if git_dir:
            return os.path.getsize(os.path.join(git_dir, "index"))
        if not os.path.isdir(directory):
            return 0
        while True:
            dot = os.path.join(directory, ".git")
            if os.path.isdir(dot):
                return os.path.getsize(os.path.join(dot, "index"))
            if os.path.isfile(dot):
                with open(dot, encoding="utf-8") as handle:
                    line = handle.readline(4096).strip()
                if not line.startswith("gitdir:"):
                    return 0
                return os.path.getsize(os.path.join(directory, _norm(line[7:].strip()), "index"))
            parent = os.path.dirname(directory)
            if parent == directory:
                return 0
            directory = parent
    except (OSError, ValueError):
        return 0


def _git_grep_positionals(args: list[str]) -> list[str] | None:
    """Possible revisions or paths after the pattern; None on a `--` pathspec, a pathspec file or no pattern."""
    before: list[str] = []
    after: list[str] = []
    pattern_given = False
    dashed = False
    i = 0
    while i < len(args):
        t = args[i]
        i += 1
        if dashed:
            after.append(t)
        elif t == "--":
            dashed = True
        elif t == "-" or not t.startswith("-"):
            before.append(t)
        elif t.startswith("--"):
            name, eq, _ = t[2:].partition("=")
            if name == "pathspec-from-file":
                return None
            if name in _GIT_GREP_LONG_ARG and not eq:
                i += 1
        else:
            for j in range(1, len(t)):
                if t[j] in _GIT_GREP_SHORT_ARG:
                    pattern_given = pattern_given or t[j] in "ef"
                    if j + 1 == len(t) and t[j] != "O":
                        i += 1
                    break
    if not pattern_given:
        if before:
            before = before[1:]
        elif after:
            after = after[1:]
        else:
            return None
    return None if after else before


def _unscoped_large_git_grep(args: list[str], cwd: str | None) -> bool:
    """True for a `git [global options] grep` with no pathspec in a repo with a very large index."""
    run, git_dir, i = cwd, None, 0
    while i < len(args) and args[i].startswith("-"):
        name, eq, val = args[i].partition("=")
        i += 1
        if name in _GIT_VALUE_OPTS:
            if not eq:
                val = args[i] if i < len(args) else ""
                i += 1
            if name == "-C":
                run = _resolve_path(val, run)
            elif name == "--git-dir":
                git_dir = val
    if i >= len(args) or args[i] != "grep":
        return False
    revs = _git_grep_positionals(args[i + 1:])
    if revs is None:
        return False
    directory = _resolve_path(run or "", None)
    if directory is None:
        return False
    for rev in revs:
        if (any(c in rev for c in "*?[$`") or rev.startswith(":") or ":" in rev.rstrip(":")
                or os.path.exists(os.path.join(directory, _norm(rev)))):
            return False
    if git_dir is not None:
        git_dir = _resolve_path(git_dir, directory)
        if git_dir is None:
            return False
    return _index_size(directory, git_dir) > _LARGE_INDEX_BYTES


def _wants_git_grep_advice(command: str, cwd: str | None, depth: int = 0) -> bool:
    """True when any command in `command`, shell bodies included, earns the large-repo advice."""
    text = re.sub(r"(?<=[ \t])[\\`]\r?\n", " ", _strip_heredocs(command))
    text = _CD_SUBSHELL.sub(" ", text)  # its `cd` does not outlive the subshell
    for _, tokens in _segments(text):
        if len(tokens) > 2 and tokens[0].startswith("$") and tokens[1] == "=":
            tokens = tokens[2:]
        name, args = _head(tokens)
        args = _drop_redirects(args)
        if name in ("cd", "chdir", "sl", "set-location", "pushd", "push-location"):
            dirs = [a for a in args if not a.startswith("-")]
            cwd = _resolve_path(dirs[0], cwd) if dirs else None if args else os.path.expanduser("~")
        elif name == "git":
            if _unscoped_large_git_grep(args, cwd):
                return True
        elif name in _SHELLS and depth < 3:
            for k, t in enumerate(args[:-1]):
                if re.match(r"^-[A-Za-z]*c$", t) or t.lower() == "-command":
                    body = " ".join(args[k + 1:]) if name in ("pwsh", "powershell") else args[k + 1]
                    if _wants_git_grep_advice(body, cwd, depth + 1):
                        return True
                    break
        elif name == "eval" and depth < 3:
            if _wants_git_grep_advice(" ".join(args), cwd, depth + 1):
                return True
    return False


def _advice_record() -> Any:
    """Advisory record carrying `_ADVICE` verbatim. Imports lazily: hot-path budget."""
    from coordinator_core.bash_guards._rewrite_support import _advisory_record
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    return _advisory_record(
        "guard-recursive-grep-repo-root",
        _ADVICE,
        (AdaptableOffer(template="git grep <pattern> -- <paths>", what_to_adapt="the pattern and the paths"),),
        em_text=_ADVICE,
    )


def _deny_reason(label: str, command: str) -> str:
    snippet = " ".join(command.split())[:140]
    deeper = (f"for ignored files, name a folder at least {_BYPASS_MIN_DEPTH} levels below the repo root, or `ls -R <folder>`; "
              if label == _BYPASS_LABEL else "")
    return (
        f"[guard] {TRIPWIRE}: {label} is denied. Command: {snippet}\n"
        f"Use instead: {deeper}`git grep <pattern> -- <pathspec>`, `rg <pattern> <subpath>`, or `symbol` lookup. "
        f"Tripwire: {TRIPWIRE}."
    )


def _deny_record(label: str, command: str) -> Any:
    """Deny record whose EM render is the production deny text byte for byte. Imports lazily: hot-path budget."""
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        EscalationRoute,
    )

    text = _deny_reason(label, command)
    return AlternativeRecord(
        verdict_kind="deny",
        summary=text.split("\n", 1)[0],
        em_text=text,
        members=(
            AdaptableOffer(
                template="rg <pattern> <subpath>",
                what_to_adapt="the pattern and the subpath",
            ),
            EscalationRoute(
                report_what="the search you need that a scoped tool cannot run",
                authorize_what="a recursive search over a repo root or a large tree",
            ),
        ),
        guard_name="guard-recursive-grep-repo-root",
    )


def check(payload: Dict[str, Any]) -> Optional[Any]:
    """A deny record for a grep storm; else an advisory record for an unscoped `git grep`
    in a very large repo; else None. Fails open on anything unparseable."""
    try:
        if (payload.get("tool_name") or "") not in MATCHERS:
            return None
        tool_input = payload.get("tool_input") or {}
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str) or not _PREFILTER.search(command):
            return None
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd else request_cwd.current()
        hit = _check_text(command, cwd)
        if not hit:
            return _advice_record() if _wants_git_grep_advice(command, cwd) else None
        return _deny_record(hit[0], hit[1])
    except Exception:  # noqa: BLE001 -- a guard that cannot parse allows
        return None
