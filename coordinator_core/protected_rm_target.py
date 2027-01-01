"""Which protected directory a recursive delete names, read from the command text. Stdlib only.

Two judges share the walker `protected_target`: the engine's guard (`bash_guards/destructive_rm_support.py`)
and `native_refusal`, the verdict for a call no guard answered (chain import failure, held or overdue guard
workers). `native_refusal` has a C twin, `door_core.c :: door_native_guard_rows` rows `destructive-rm` and
`runaway-find`.

Claims DR-402's exclusion: deleting a drive root, home, the settings home or a repository is an
unrecoverable loss, so these targets are refused without the engine. The refusal is a verdict on the named
target, never on the missing answer; every other recursive delete stays allowed with the not-evaluated note.

Invariant: `native_refusal` refuses nothing the engine's guard allows; when in doubt it answers None.
trap: runs exactly when engine imports are broken, so no refusal of a target on this box may need an engine import.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import sys
import time
from types import ModuleType
from typing import Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

#: A final component that matches everything in its directory.
_CONTENTS_GLOB_RE = re.compile(r"^(\*+|\.\*|\*\.\*|\.\[[!^]\.\]\*|\.\?\?\*|\.\.\?\*|\{\*,\.\*\}|\{\.\*,\*\})$")
#: The `/Volumes` forms are the drives of a Mac, read the same on every box.
_ROOT_SPELLING_RE = re.compile(
    r"^(/|[a-z]:/?|/[a-z]|/(mnt|cygdrive)/[a-z]|//[^/]+(/[^/]+)?|/volumes(/[^/]+)?|/system/volumes/data)$", re.IGNORECASE)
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
_BRACE_GROUP_RE = re.compile(
    r"(?<!\$)\{([^{}]*,[^{}]*|(?:[A-Za-z]\.\.[A-Za-z]|-?[0-9]+\.\.-?[0-9]+)(?:\.\.-?[0-9]+)?)\}"
)
_TOO_MANY = "\x00!"
_PS_VALUE_PARAMS = ("-exclude", "-include", "-filter", "-erroraction")
_PS_PATH_PARAMS = ("-path", "-literalpath", "-pspath", "-lp")
_PUSHD_VERBS = frozenset({"pushd", "push-location"})
_POPD_VERBS = frozenset({"popd", "pop-location"})
_HERE_STRING_BODY_RE = re.compile(r"@(['\"])\r?\n.*?\r?\n\1@", re.DOTALL)
_PS_PIPE_BLOCK = re.compile(
    r"\s*(?:[\w.]+\\)?(?:foreach(?:-object)?|%|where(?:-object)?|\?)\s*(?:-process\s*)?", re.I,
)


# Mark literal shell characters until the consuming verb is known. PowerShell
# expands even a quoted -Path, whereas -LiteralPath does no matching.
_QUOTED_META = {"*": "\x00s", "?": "\x00q", "[": "\x00b", "{": "\x00c"}
_QUOTED_REF = "\x00v"
_GLOB = re.compile(r"[*?\[]")


def _quote_pattern(value: str) -> str:
    for char, mark in _QUOTED_META.items():
        value = value.replace(char, mark)
    return value


def _plain(value: str) -> str:
    if "\x00" in value:
        for char, mark in _QUOTED_META.items():
            value = value.replace(mark, char)
        value = value.replace(_QUOTED_REF, "")
    return value


class _WildcardScan:
    """One budget shared by all operands, including those inside a shell command."""

    def __init__(self):
        self.entries = 4096
        self.matches = 64
        self.scans = 64
        self.roots = None

    def _free(self, parent: str, physical: str, drive: str) -> bool:
        """No enumeration for disposable children, unless there is protected storage below."""
        key = _path_key(physical)
        registered = self.roots.by_name
        temps = _key_set([os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP")])
        if os.name != "nt":
            temps.add("/tmp")
        disposable = registered.scratch | self.roots.build | temps
        in_repo_scratch = key.endswith("/scratch") and os.path.exists(posixpath.dirname(physical) + "/.git")
        if not in_repo_scratch and not any(_under(key, p) for p in disposable if not _ROOT_SPELLING_RE.match(p)):
            return False
        if ".git" in key.split("/") or self.roots.scratch is None:
            return False
        if (not in_repo_scratch and not any(_under(key, p) for p in registered.scratch)
                and _enclosing_repo(physical)):
            return False
        # A settings or protected tree can itself be in tmp, including through a link.
        sets = self.roots._with_real_paths(drive)
        protected = (sets.trees | sets.whole | sets.listed | sets.kept | sets.repos | sets.stores
                     | _settings_names() | _key_set(_home_paths()))
        for place in {key, _path_key(parent)}:
            if place in sets.durable | sets.listed_deep or any(_under(place, p) for p in sets.trees):
                return False
            if _is_strict_ancestor(place, protected):
                return False
        return True

    def expand(self, target: str, base: Optional[str], ps: bool, allow_free: bool) -> Optional[List[str]]:
        """Expand one component. A fixed suffix needs a lookup, never a second directory walk."""
        import fnmatch

        head = target[:4] if target.startswith(("//?/", "//./")) else ""
        parts = target[len(head):].split("/")
        slots = [i for i, name in enumerate(parts) if _GLOB.search(name)]
        if len(slots) != 1 or len(target) > _MAX_PATH or self.scans <= 0:
            return None
        self.scans -= 1
        at = slots[0]
        path = "/".join(parts[:at])
        if at:
            path += "/"
        parent = _canonical(_plain(head + path) or ".", base)
        if parent is None or not _askable(parent):
            return None
        if self.roots is None:
            self.roots = StorageRoots()
        if _drive(parent, self.roots.mounts) is None:
            return None
        suffix = _plain("/".join(parts[at + 1:]))
        mask = parts[at].replace("\x00s", "[*]").replace("\x00q", "[?]").replace("\x00b", "[[]")
        mask = _plain(mask)
        fold = ps or _folds(parent)
        if fold:
            mask = mask.casefold()
        if not ps:
            mask = mask.replace("[^", "[!")
        selected = []
        try:
            physical = _canonical(os.path.realpath(parent))
            drive = _drive(physical, self.roots.mounts) if physical else None
            if not drive:
                return None
            if not suffix and allow_free and self._free(parent, physical, drive):
                return []
            with os.scandir(parent) as names:
                for entry in names:
                    self.entries -= 1
                    if self.entries < 0:
                        return None
                    name = entry.name
                    if not ps and name.startswith(".") and not mask.startswith("."):
                        continue
                    if not fnmatch.fnmatchcase(name.casefold() if fold else name, mask):
                        continue
                    if suffix:
                        if not entry.is_dir():
                            continue
                        try:
                            os.lstat(os.path.join(entry.path, suffix))
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                    self.matches -= 1
                    if self.matches < 0:
                        return None
                    # A link in the parent is followed, a link being removed is not.
                    selected.append(_canonical(posixpath.join(physical, name, suffix)))
        except (FileNotFoundError, NotADirectoryError):
            return []
        except (OSError, ValueError, re.error):
            return None
        return selected


def _quoted_segments(
    cmd: str, escapes: bool = True, separators: Optional[List[Tuple[str, int]]] = None,
    mark_patterns: bool = False,
) -> List[List[str]]:
    """`cmd` as segments of dequoted words. Separators, comments and quotes are
    read quote-aware, so text inside a quoted argument never becomes a command.
    Backslashes stay literal (Windows paths) except before a quote or a space."""
    segments: List[List[str]] = [[]]
    if separators is not None:
        separators[:] = [("", 0)]
    word: Optional[str] = None
    quote = ""
    parameter = False
    blocks: List[bool] = []
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        prev = cmd[i - 1] if i else ""
        if quote:
            if c == quote:
                quote = ""
                parameter = False
            elif mark_patterns and c == "{" and prev == "$":
                parameter = True
                word += c
            elif parameter and c == "}":
                parameter = False
                word += c
            elif separators is not None and quote == "'" and c == "$":
                word += "\x00$"  # a literal dollar, restored when a shell reads this word as a command
            elif mark_patterns and c in _QUOTED_META and not (parameter and c == "?"):
                word += _QUOTED_META[c]
            elif mark_patterns and separators is not None and c == "$" and (nxt.isalpha() or nxt in ("_", "{")):
                word += _QUOTED_REF + c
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
        elif c in "{}" and separators is not None:
            # Only an unquoted pipeline block changes the binding of $_.
            # Balance other braces inside it, including those in ${name}.
            sep, start = separators[-1]
            if c == "{":
                boundary = sep == "|" and _PS_PIPE_BLOCK.fullmatch(cmd, start, i) is not None
                if boundary or blocks:
                    blocks.append(boundary)
            else:
                boundary = blocks and blocks.pop()
            if boundary:
                if word is not None:
                    segments[-1].append(word)
                    word = None
                segments.append([])
                separators.append((c, i + 1))
            else:
                word = (word or "") + c
        elif c == "\n" and separators is not None and separators[-1][0] == "|" and not segments[-1] and word is None:
            pass
        elif c in " \t\r\n;&|()":
            if word is not None:
                segments[-1].append(word)
                word = None
            if c in "\n;&|()":
                segments.append([c] if c in "()" else [])
                if separators is not None:
                    separators.append((c * 2 if prev == c and c in "|&" else c, i + 1))
        else:
            word = (word or "") + c
        i += 1
    if quote and escapes:
        return _quoted_segments(cmd, escapes=False, separators=separators, mark_patterns=mark_patterns)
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


def _brace_items(body: str) -> List[str]:
    if "," in body:
        return body.split(",", 64)
    first, last, *stride = body.split("..")
    if max(map(len, (first, last, *stride))) > 18:
        return []
    number = not first[0].isalpha()
    a, b = map(int if number else ord, (first, last))
    direction = 1 if b >= a else -1
    step = abs(int(stride[0])) if stride else 1
    choices = range(a, b + direction, (step or 1) * direction)
    if len(choices) > 64:
        return []
    if not number:
        return [chr(i) for i in choices]
    padded = re.match("-?0[0-9]", first) or re.match("-?0[0-9]", last)
    width = max(len(first), len(last)) if padded else 0
    return [str(i).zfill(width) for i in choices]


def _brace_alternatives(word: str) -> List[str]:
    """Expand Bash lists and ranges before filename matching, up to 64 alternatives."""
    if "{" not in word:
        return [word]
    done: List[str] = []
    todo = [word]
    remaining = 64
    while todo:
        cur = todo.pop(0)
        group = _BRACE_GROUP_RE.search(cur)
        if group:
            remaining -= 1
            items = _brace_items(group[1])
            if remaining < 0 or not items or len(done) + len(todo) + len(items) > 64:
                return [_TOO_MANY]
            todo[:0] = [cur[:group.start()] + item + cur[group.end():] for item in items]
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


def _folds(canonical: str) -> bool:
    """Upper and lower case name the same folder there."""
    return sys.platform in ("win32", "darwin") or not canonical.startswith("/") or canonical.startswith("//")


def _path_key(canonical: str) -> str:
    key = canonical.rstrip("/") or "/"
    return key.casefold() if _folds(canonical) else key


def _statable(canonical: str) -> bool:
    return os.name == "nt" or canonical.startswith("/")


def _home_paths() -> List[str]:
    found = [os.environ.get("HOME"), os.environ.get("USERPROFILE"), os.path.expanduser("~")]
    return [p for p in found if p and p != "~"]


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


FROM_SESSION = "session"
#: No directory name is longer; a chain of `cd` past it leaves the directory unknown.
_MAX_PATH = 2040

_RM_CMD_RE = re.compile(
    r"^\s*((sudo|command|time|exec|nice|nohup)\s+|env\s+(\S+=\S*\s+)*|"
    r"[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(/\S*/)?rm(\s|$)"
)
_RM_WRAPPER_WORDS = {
    "sudo", "command", "time", "exec", "nice", "nohup", "env",
    "ionice", "timeout", "stdbuf", "which", "type",
}


def _rm_is_rm_segment(seg: str) -> bool:
    prev = None
    s = seg
    while s != prev:
        prev = s
        s = s.lstrip()
        if s.startswith("$("):
            s = s[2:]
        elif s.startswith(("(", "{", "!", "`", "\\")):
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


def _heads_a_shell(words: List[str]) -> bool:
    """The segment starts with the shell itself, after `env` and assignments at most."""
    for w in words:
        name = re.sub(r"\.exe$", "", w.replace("\\", "/").rsplit("/", 1)[-1], flags=re.IGNORECASE)
        if name in _POSIX_SHELLS:
            return True
        if name != "env" and w not in ("-i", "--ignore-environment") and not re.match(r"[A-Za-z_]\w*=", w):
            return False
    return False


UNVERIFIED = "cannot verify the target"
WRITE_OUT = "BLOCKED: cannot verify the recursive delete target. Please write the path out."


def _beside(name: str) -> ModuleType:
    """The module `name` from the file beside this one, for when the engine cannot be imported. It may import only the
    standard library and, at its top, this module; raises when the file cannot be loaded either."""
    import importlib.util

    here = "coordinator_core.protected_rm_target"
    before = sys.modules.get(here)
    borrowed = getattr(before, "__dict__", None) is not globals()
    if borrowed:
        # trap: the file imports this module by its package name, which does not resolve here or is another tree's.
        sys.modules[here] = ModuleType(here)
        sys.modules[here].__dict__.update(globals())
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
        spec = importlib.util.spec_from_file_location("_%s_by_file" % name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if borrowed:
            sys.modules.pop(here, None)
            if before is not None:
                sys.modules[here] = before


class _NoBindings:
    """Stands in for `_rm_indirect.Bindings` where that file cannot be loaded: the home folder is known, any other
    variable or piped name is one that cannot be verified, and an operand written out is judged as ever.
    `lost`: a `cd` went where no one can tell, so a relative operand behind it cannot be verified either."""

    unknown = lost = False

    def remember(self, *_segment: object) -> None:
        pass

    def expand(self, word: str, ps: bool = False) -> List[str]:
        word = word.replace(_QUOTED_REF, "")
        if "$" not in _HOME_PREFIX_RE.sub("", word):
            return [word]
        self.lost = True
        return [_TOO_MANY]

    def source(self, _words: List[str], _ps: bool) -> List[str]:
        self.unknown = True
        return []

    def paths(self, word: str, ps: bool) -> List[str]:
        """`word` when only the home folder is in it. A quoted dollar is no variable and names no path to judge."""
        if "$" not in word.replace("\x00$", ""):
            return []
        found = self.expand(word, ps)
        self.unknown = self.unknown or found == [_TOO_MANY]
        return [] if found == [_TOO_MANY] else found


def _bindings(env: Optional[Mapping[str, str]]):
    """What the variables of a command hold: `_rm_indirect.Bindings`, or its stand-in."""
    try:
        try:
            from coordinator_core._rm_indirect import Bindings
        except Exception:  # noqa: BLE001 -- a half-written engine can raise anything
            Bindings = _beside("_rm_indirect").Bindings
        return Bindings(env)
    except Exception:  # noqa: BLE001 -- the verdict on the operands written out still follows
        return _NoBindings()


def protected_target(
    cmd: str, session_cwd: str, judge: Callable[..., Optional[str]], base: Optional[str] = FROM_SESSION, depth: int = 0,
    askable: Callable[[str], bool] = _statable, texts: Tuple[str, ...] = (), finds: bool = False,
    lifted: Optional[Callable[..., Optional[str]]] = None,
    indirect: Optional[List[Tuple[str, str, bool]]] = None, env: Optional[Mapping[str, str]] = None,
    patterns: Optional[_WildcardScan] = None,
) -> Optional[Tuple[str, str]]:
    """(operand as typed, reason) for the first recursive removal in `cmd` that
    names a protected directory or the contents of one, else None. Follows `cd`
    within the command and into `sh -c`/`pwsh -Command` text. `base` is the directory
    the command starts in; None when unknown, which leaves relative operands unjudged.
    No process start. A selective wildcard reads one directory within the shared budget. `judge(canonical, contents, texts)` gives the reason or None;
    `texts` are the command and the `sh -c` texts around this removal that the guard reads as commands too.
    `askable` says whether a path may be looked up on disk. With `finds` it judges the start folders of every
    `find` that deletes, as `rm -rf` of what is in them, and no other removal; `lifted` replaces `_find_reason`."""
    texts = texts or (cmd,)
    # The engine revisits an unwrapped shell body without a base. Its relative
    # paths have already been judged from the outer command's directory.
    recheck = base is None and depth == 0
    if base == FROM_SESSION:
        base = _canonical(session_cwd)
    stack: List[Optional[str]] = []
    pushed: List[Optional[str]] = []
    scope = None
    if indirect is not None and ("$" in cmd or "|" in cmd):
        scope = _bindings(env)
    separators: List[Tuple[str, int]] = []
    body = _HERE_STRING_BODY_RE.sub(" ", cmd)
    if patterns is None and indirect is not None:
        patterns = _WildcardScan()
    segments = _quoted_segments(body, separators=separators if scope else None, mark_patterns=not finds)
    for at, words in enumerate(segments):
        closed = False  # behind `case x)` the guard sees no shell at the head
        if words[:1] == ["("]:
            stack.append(base)
            words = words[1:]
        elif words[:1] == [")"]:
            base = stack.pop() if stack else base
            words = words[1:]
            closed = True
        if scope:
            separator, offset = separators[at]
            scope.remember(words, segments, at, separator, body, offset)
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
            if scope and dest and "$" in dest[0]:
                choices = scope.expand(dest[0], verb in ("set-location", "sl", "push-location"))
                dest = choices if len(choices) == 1 and "\x00" not in choices[0] else []
            raw = _HOME_PREFIX_RE.sub(lambda _m: (_home_paths() or ["~"])[0], _plain(dest[0])) if dest else "-"
            base = None if raw == "-" or re.search(r"[$%`*?]", raw) else _canonical(raw, base)
            base = base if base and len(base) < _MAX_PATH else None
            continue
        if verb in _POSIX_SHELLS or verb in _PS_HOSTS:
            nested = _nested_command(verb, args) if depth < 4 else None
            if nested:
                nested = _plain(nested).replace("\x00$", "$")
            found = protected_target(
                nested, session_cwd, judge, here, depth + 1, askable,
                texts + (nested,) if not closed and _heads_a_shell(words) else texts, finds, lifted,
                indirect, env, patterns,
            ) if nested else None
            if found:
                return found
            continue
        narrowed = follows = False
        if finds:
            operands, narrowed, follows = _find_starts(args, segments[at + 1 :]) if verb == "find" else ([], False, False)
        elif verb in ("rm", "remove-item", "ri") or verb in _CMD_SWITCH_VERBS:
            operands = _recursive_operands(verb, args)
        else:
            continue
        ps = verb != "rm" or any(a.lower().startswith("-rec") for a in args)
        original = set(args) if not ps and any("{" in arg for arg in args) else None
        targets = [(o, o, original is not None and o not in original) for o in operands]
        if scope:
            via_pipe = separator == "|" and (
                (ps and not operands) or "xargs" in words[:len(words) - len(args)]
            )
            feed = []
            if via_pipe and _recursive_operands(verb, [*args, "."]):
                feed = scope.source(segments[at - 1], ps)
            targets = []
            for word in operands:
                # Direct command substitutions already have a dedicated guard.
                substitution = "$(" in word or (word == "$" and at + 1 < len(segments) and segments[at + 1][:1] == ["("])
                if "$" in word and not substitution:
                    targets.extend((word, path, True) for path in scope.paths(word, ps))
                else:
                    targets.append((word, word, original is not None and word not in original))
            for word in feed:
                for item in ([word] if ps else _brace_alternatives(word)):
                    targets.extend((word, path, True) for path in scope.paths(item, ps))
        literal = ps and any(arg.lower().partition(":")[0] in ("-literalpath", "-lp", "-pspath") for arg in args)
        for operand, value, resolved in targets:
            if value == _TOO_MANY and patterns is not None:
                return "", UNVERIFIED
            if finds and _FIND_ROOT_RE.fullmatch(operand):
                return operand, _FIND_ROOT
            operand = _plain(operand)
            shown = (_plain(value) if ps else value).rstrip("`")
            if literal:
                shown = _quote_pattern(shown)
            if shown.count("}") > _plain(shown).count("{"):
                shown = shown.rstrip("}")
            raw = _HOME_PREFIX_RE.sub(lambda _m: (_home_paths() or ["~"])[0], shown)
            if not raw or "$" in raw or "`" in raw or raw.startswith("~") or re.search(r"%\w+%", raw):
                continue
            parts = raw.replace("\\", "/").split("/")
            # Keep the established whole-folder check, including quoted Windows forms.
            if not literal and not ps and "\x00" in raw:
                parts = [_plain(part) if _CONTENTS_GLOB_RE.match(_plain(part)) else part for part in parts]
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
            if _GLOB.search(target.removeprefix("//?/")):
                if patterns is None or (recheck and here is None and _canonical(target) is None):
                    continue
                matches = patterns.expand(target, here, ps, not contents and not raw.endswith(("/", "\\")))
                if matches is None:
                    return operand, UNVERIFIED
                resolved = True
            else:
                canonical = _canonical(_plain(target), here)
                if canonical is None:
                    if scope and (resolved or isinstance(scope, _NoBindings) and scope.lost):
                        scope.unknown = True
                    continue
                matches = [canonical]
            for canonical in matches:
                if resolved and indirect is not None:
                    indirect.append((operand, canonical, contents))
                # A resolved operand has already been read by the same walker in the engine.
                reason = judge(canonical, contents or finds, () if resolved else texts)
                if finds:
                    reason = (lifted or _find_reason)(reason, canonical, narrowed, lambda parent: judge(parent, True, texts))
                # A link without a trailing slash is unlinked, never followed.
                if (
                    reason and reason not in _LINK_COUNTS and not contents and not follows and not raw.endswith(("/", "\\"))
                    and askable(canonical) and os.path.islink(canonical)
                ):
                    continue
                if reason:
                    return operand, reason
    if scope and scope.unknown:
        return "", UNVERIFIED
    return None


#: Every session finds its settings, and a Mac its start volume, through these names, link or not.
_LINK_COUNTS = frozenset({
    "is the coordinator settings home", "is a filesystem or drive root",
    "empties the coordinator settings home", "empties a filesystem or drive root",
})
_SCRATCH_NAMES = frozenset({"scratch", "temp", "tmp"})
_MAX_COMMAND = 65536


#: The word gate of `_dc_rm.py :: check_destructive_rm`: `rm` as spelled, the PowerShell verbs in any case.
_DELETE_WORD_RE = re.compile(r"\brm\b|(?i:\b(?:remove-item|ri|rd|rmdir|del|erase)\b)", re.ASCII)
_HEREDOC_RE = re.compile(r"<<(-?)('[^']*'|\"[^\"]*\"|[A-Za-z0-9_.+-]+)")


def _as_judged(cmd: str) -> str:
    """`cmd` as the engine judges it: continued lines joined, heredoc bodies gone. Twin of
    `_dc_shell_text.py :: _strip_heredoc_bodies`: a heredoc that never closes removes nothing."""
    cmd = cmd.replace("\r\n", "\n").replace("\\\n", " ")
    kept: List[str] = []
    tag: Optional[str] = None
    tabs = False
    for line in cmd.split("\n"):
        if tag is not None:
            if (line.lstrip("\t") if tabs else line) == tag:
                tag = None
            continue
        kept.append(line)
        intro = _HEREDOC_RE.search(line)
        if intro:
            tabs, tag = bool(intro.group(1)), intro.group(2)
            if tag[0] in "'\"":
                tag = tag[1:-1]
    return cmd if tag is not None else "\n".join(kept)


def _askable(canonical: str) -> bool:
    """False for a path whose lookup could wait on a network or unknown drive. The drive type is
    answered locally, also for a mapped letter whose server is gone."""
    if canonical.startswith("//"):
        return False
    if os.name != "nt":
        return canonical.startswith("/")
    import ctypes

    root = canonical[:2] + "\\" if canonical[1:2] == ":" else None
    return ctypes.windll.kernel32.GetDriveTypeW(root) in (2, 3, 5, 6)  # removable, fixed, CD, RAM disk


def _under(key: str, root: str) -> bool:
    return key == root or key.startswith(root.rstrip("/") + "/")


def _key_set(paths: List[Optional[str]]) -> set:
    found = (_canonical(p) for p in paths if p)
    return {_path_key(c) for c in found if c}


def _maybe_scratch(canonical: str, key: str, temps: set) -> bool:
    """Any scratch/temp component, or the OS temp dir: wider than the engine's exemption on purpose."""
    if not _SCRATCH_NAMES.isdisjoint(canonical.casefold().split("/")):
        return True
    return any(_under(key, t) for t in temps)


def _settings_paths() -> List[Optional[str]]:
    base = os.environ.get("CLAUDE_HOME") or os.environ.get("USERPROFILE") or os.environ.get("HOME")
    named = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if not base:
        return [named]
    # The rule of `_settings_home.settings_home`: the older folder name counts until the new one exists.
    new, old = (base.rstrip("/\\") + name for name in ("/.agent-coordinator-settings", "/.coordinator-claude-settings"))
    has_new = _askable(_canonical(base) or "//") and os.path.exists(new)
    if named:
        return [new if has_new and _key_set([named]) == _key_set([old]) else named]
    return [old if not has_new and _askable(_canonical(base) or "//") and os.path.exists(old) else new]


def _settings_names() -> set:
    """The keys of the settings home under each name it goes by, whether or not the folder is there."""
    names = [os.environ.get("COORDINATOR_SETTINGS_HOME")]
    for base in filter(None, map(os.environ.get, ("CLAUDE_HOME", "USERPROFILE", "HOME"))):
        names += [base.rstrip("/\\") + name for name in ("/.agent-coordinator-settings", "/.coordinator-claude-settings")]
    return _key_set(names)


def settings_reason(canonical: str, contents: bool, names: set) -> Optional[str]:
    """Why a delete of the settings home or of a folder directly in it is refused, else None."""
    key = _path_key(canonical)
    if key in names:
        return "empties the coordinator settings home" if contents else "is the coordinator settings home"
    if key.rpartition("/")[0] not in names:
        return None
    if contents:
        return "empties a folder directly inside the coordinator settings home"
    try:
        mode = os.lstat(canonical).st_mode if _askable(canonical) else stat.S_IFDIR
    except (OSError, ValueError):
        mode = stat.S_IFDIR
    if not (stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
        return None
    return "is a folder directly inside the coordinator settings home"


_PS_VERBS = frozenset({"remove-item", "ri", "rd", "del", "erase", "rmdir"})
_LEADING_ASSIGN_RE = re.compile(
    r"""\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=("[^"$`]*"|'[^']*'|[^\s;&|"'$`]*)\s*(?:&&|;)""")
_LEADING_CD_RE = re.compile(r"""\s*cd\s+("[^"]*"|'[^']*'|[^\s"']+)\s*(?:&&|;)""")
#: Command text the guard's PowerShell parser certainly reads: plain commands, `$x = word`, `;` `&&` `||` `|`.
#: One construct it cannot parse, anywhere, and it sees no removal at all.
_PS_HEAD_RE = re.compile(r"[A-Za-z_./\\~][A-Za-z0-9_./\\:~=%+\-\x80-\U0010ffff]*")
_PS_WORD_RE = re.compile(
    r"""(?:"[^"`$]*"|'[^']*'|\$[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_:])|[A-Za-z0-9_./\\:~=%+\-\x80-\U0010ffff])+""")
_PS_DASH_RE = re.compile(r"-[A-Za-z0-9_]")
_PS_VAR_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
#: Control characters, and the spaces, dashes and quotes beyond ASCII that PowerShell reads as syntax.
_PS_ODD_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x80-\xbf\u2000-\u203f]")
_PS_KEYWORDS = frozenset(
    "begin break catch class configuration continue data define do dynamicparam else elseif end enum exit filter "
    "finally for foreach from function hidden if in inlinescript parallel param process return sequence static "
    "switch throw trap try until using var while workflow".split())


def _ps_simple(cmd: str) -> bool:
    if _PS_ODD_RE.search(cmd):
        return False
    i, words, joined, assign = 0, 0, False, False
    while True:
        while cmd[i : i + 1] == " ":
            i += 1
        c = cmd[i : i + 1]
        if c in ("", ";", "\n"):
            if (joined and not words) or (assign and words != 3):
                return False
            if not c:
                return True
            i, words, joined, assign = i + 1, 0, False, False
        elif c in "&|":
            double = cmd[i + 1 : i + 2] == c
            if not words or assign or (c == "&" and not double):
                return False
            i, words, joined = i + 1 + double, 0, True
        else:
            var = None if words or joined else _PS_VAR_RE.match(cmd, i)
            m = var or (_PS_WORD_RE if words else _PS_HEAD_RE).match(cmd, i)
            if not m or cmd[m.end() : m.end() + 1] not in ("", " ", "\n", ";", "&", "|"):
                return False
            word = m.group()
            if var:
                assign = True
            elif not words and word.lower() in _PS_KEYWORDS:
                return False
            elif words and c == "-" and not _PS_DASH_RE.match(word):
                return False
            if assign and words == 1 and word != "=":
                return False
            i, words = m.end(), words + 1


def _separated(text: str) -> str:
    """Twin of `_command_tokenizer.py :: split_unquoted_newlines` for text with no `\\`+newline left."""
    out: List[str] = []
    quote, i = "", 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'" and i + 1 < len(text):
            out.append(text[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        out.append(";" if c == "\n" and not quote else c)
        i += 1
    return "".join(out)


def _guard_path(word: str, base: Optional[str]) -> Optional[str]:
    """`word` as `os.path.join(base, word)` names it to the guard: `/d/x` is no drive on Windows. None for a
    word the guard skips, or a relative one when `base` is None."""
    if os.name == "nt":
        word = word.replace("\\", "/")
        if word.startswith("//"):
            return None
        if re.match(r"[A-Za-z]:", word):
            if word[2:3] != "/":
                return None
            head, tail = word[:2], word[2:]
        elif base is None:
            return None
        else:
            head, tail = base[:2], word if word.startswith("/") else base[2:] + "/" + word
    elif "\\" in word or (base is None and not word.startswith("/")):
        return None
    else:
        head, tail = "", word if word.startswith("/") else base + "/" + word
    return _path_key(head + posixpath.normpath("/" + tail.lstrip("/")))


def _guard_reads(cmd: str, session_cwd: str) -> set:
    """The keys of every path the guard's repository-root leg (`_dc_rm.py :: check_destructive_rm`, the loop
    over `_rm_segments`) reads as a removal target in `cmd`. A path it does not read there it allows, whatever
    a shell would do: `then rm -rf X`, `xargs rm -rf X`, `/d/X`, a second `cd`."""
    base = session_cwd.replace("\\", "/") if os.name == "nt" else session_cwd
    if not re.match(r"[A-Za-z]:/" if os.name == "nt" else r"/", base):
        return set()
    at = 0
    while True:
        assign = _LEADING_ASSIGN_RE.match(cmd, at)
        if not assign:
            break
        at = assign.end()
    cd = _LEADING_CD_RE.match(cmd, at)
    raw = cd.group(1).strip("'\"") if cd else ""
    if "$" in raw:
        base = None  # the guard may know the variable: read no relative word
    elif raw and not re.search(r"[*?`]", raw):
        base = _guard_path(raw, base)
    text = _separated(cmd)
    simple = _ps_simple(cmd)
    found = set()
    for seg in re.split(r"[;&|]+", text):
        bare = seg.replace("'", "").replace('"', "")
        words = bare.split()
        if not words or re.search(r"(?<!\.)\bgit\s", bare, re.ASCII):
            continue
        if _rm_is_rm_segment(seg):
            words = re.sub(r".*(^|\s)rm(\s|$)", " ", bare, count=1).split()
        elif simple and words[0].lower() in _PS_VERBS:
            words = words[1:]
        else:
            continue
        for word in words:
            if word.startswith("-"):
                continue
            typed = word
            if "$" in word:
                home = os.environ.get("HOME")
                word = re.sub(r"\$(?:HOME\b|\{HOME\})", lambda _m: home, word) if home else word
            if re.search(r"[$*?\[]", word):
                continue
            for end in ")}":
                word = word[:-1] if word.endswith(end) else word
                typed = typed[:-1] if typed.endswith(end) else typed
            if typed.startswith("~"):
                word = os.path.expanduser(typed) if typed[1:2] in ("", "/", "\\") else ""
            key = _guard_path(word, base) if word else None
            if key:
                found.add(key)
    return found


def _is_repo_root(canonical: str) -> bool:
    """One lookup of `<canonical>/.git`; only when it is there, whether git could read it. A stale pointer
    file or an empty folder is no repository to the engine's guard either."""
    if not _askable(canonical):
        return False
    git = canonical.rstrip("/") + "/.git"
    try:
        mode = os.lstat(git).st_mode
        if stat.S_ISDIR(mode):
            return os.path.lexists(git + "/HEAD") and os.path.lexists(git + "/objects")
        if not stat.S_ISREG(mode):
            return False
        with open(git, "rb") as f:
            text = f.read(_POINTER_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError):
        return False
    if not text.startswith("gitdir: "):
        return False
    store = _canonical(text[8:].split("\n")[0].rstrip("\r"), canonical)
    return bool(store) and _askable(store) and os.path.lexists(store.rstrip("/") + "/HEAD")


_POINTER_BYTES = 1500
_REGISTRY_BYTES = 1 << 20
_ROOT_LINE_RE = re.compile(
    rb"^[ \t]*[\"']?(?:(?P<kind>(?:paths\.)?(?:scratch|build|durable|tools)_root|repos\.[\w.-]+)"
    rb"|(?P<list>paths\.protected_roots)|stores\.(?P<store>[\w.-]+?)\.(?P<field>path|rebuildable))[\"']?"
    rb"[ \t]*=[ \t]*(?:(?P<open>\[)|(?P<quote>[\"'])(?P<value>.*?)(?P=quote)|(?P<bare>true|false)\b)", re.MULTILINE)
_LIST_PART_RE = re.compile(rb"[\s,]+|#[^\n]*|\"(?P<double>[^\"\n]*)\"|'(?P<single>[^'\n]*)'")
_ABSOLUTE_RE = re.compile(r"[/\\]|[A-Za-z]:[/\\]")


_NAME = rb"(?:[\w-]+|\"[^\"\n]*\"|'[^'\n]*')"
_NAME_RE = rb"(?P<name>" + _NAME + rb"(?:[ \t]*\.[ \t]*" + _NAME + rb")*)[ \t]*"
_HEADING_RE = re.compile(rb"[ \t]*\[[ \t]*" + _NAME_RE + rb"\]")
_KEY_RE = re.compile(rb"[ \t]*" + _NAME_RE + rb"=")
_NO_BRACKET_RE = re.compile(rb"\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*'|#.*")


def _full_names(text: bytes) -> bytes:
    """`text` with every key under the full name `machine_resolver.load_flat_registry_file` gives it. Below a heading in
    double brackets, or one that cannot be read, no key names a root. A line in a list that goes over several lines
    is no heading and has no key."""
    lines, table, depth = text.split(b"\n"), b"", 0
    for i, line in enumerate(lines):
        if not depth and line.lstrip(b" \t").startswith(b"["):
            heading = _HEADING_RE.match(line)
            table = re.sub(rb"[\"' \t]", b"", heading["name"]) + b"." if heading else b"?."
            continue
        key = None if depth else _KEY_RE.match(line)
        if key:
            lines[i] = table + re.sub(rb"[\"' \t]", b"", key["name"]) + line[key.end() - 1:]
        if depth or b"[" in line:
            bare = _NO_BRACKET_RE.sub(b"", line)
            depth = max(0, depth + bare.count(b"[") - bare.count(b"]"))
    return b"\n".join(lines)


#: In every reason `StorageRoots.reason` gives; `_find_reason` knows them by it.
_STORAGE = "registered storage root"


def _scratch_roots() -> Optional[set]:
    """Every `paths.scratch_root` of the registry; the engine exempts what lies below. None: in doubt, allow."""
    return StorageRoots().scratch


def _list_values(text: bytes, at: int) -> List[bytes]:
    """The strings of the TOML list whose `[` ends at `at`; of one that does not end, those before the break."""
    found: List[bytes] = []
    part = _LIST_PART_RE.match(text, at)
    while part:
        value = part["double"] if part["double"] is not None else part["single"]
        found += [] if value is None else [value]
        part = _LIST_PART_RE.match(text, part.end())
    return found


def _named(value: str) -> set:
    return _key_set([value]) if _ABSOLUTE_RE.match(value) and "$" not in value else set()


def _registry_texts() -> Tuple[List[bytes], bool]:
    """The machine registry's files in the order they count, and whether one is there that cannot be read."""
    folder = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    if not folder:
        home = _settings_paths()[0]
        if not home:
            return [], False
        folder = home.rstrip("/\\") + "/machine-local"
    if not _askable(_canonical(folder) or "//"):
        return [], True
    texts, unread = [], False
    for name in ("registry.toml", "registry.local.toml", "paths.toml", "paths.local.toml"):
        try:
            with open(folder + "/" + name, "rb") as f:
                text = f.read(_REGISTRY_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError:
            unread = True
            continue
        if len(text) > _REGISTRY_BYTES:
            unread = True
        else:
            texts.append(text)
    return texts, unread


_MOUNTINFO = "/proc/self/mountinfo"


class _Mount(NamedTuple):
    point: str
    device: str
    root: str  # the folder of the filesystem that is mounted there
    kind: str


def _unescape_mount(field: str) -> str:
    """mountinfo writes a space in a mountpoint as the octal escape 040; decode those."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mounts() -> List[_Mount]:
    """Every mount, on Linux."""
    try:
        with open(_MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
            rows = [line.rstrip("\n").partition(" - ") for line in f]
    except (OSError, ValueError):
        return []
    found = []
    for left, _dash, right in rows:
        _id, _parent, device, root, point = left.split(" ")[:5]
        found.append(_Mount(_unescape_mount(point), device, _unescape_mount(root), right.split(" ")[0]))
    return found


def _mount_of(path: str, mounts: List[_Mount]) -> Optional[_Mount]:
    best = None
    for mount in mounts:
        # trap: of two mounts on one mountpoint the later row is the visible one.
        if _under(path, mount.point) and (best is None or len(mount.point) >= len(best.point)):
            best = mount
    return best


def _mount_aliases(canonical: str, mounts: Optional[List[_Mount]] = None) -> List[str]:
    """The other names of the directory `canonical`, where its filesystem is mounted more than once (Linux).
    A name counts only when both lead to the same directory: another mount may lie on top of it."""
    mounts = _mounts() if mounts is None else mounts
    try:
        here = os.path.realpath(canonical)
        mount = _mount_of(here, mounts)
        if mount is None or sum(m.device == mount.device for m in mounts) < 2:
            return []
        at = os.stat(here)
    except (OSError, ValueError):
        return []
    inside = mount.root.rstrip("/") + here.rstrip("/")[len(mount.point.rstrip("/")):]
    found: List[str] = []
    for other in mounts:
        root = other.root.rstrip("/")
        if other.device != mount.device or not (inside + "/").startswith(root + "/"):
            continue
        name = other.point.rstrip("/") + inside[len(root):] or "/"
        try:
            if name != here and name not in found and os.path.samestat(at, os.stat(name)):
                found.append(name)
        except OSError:
            continue
    return found


def _drive(path: str, mounts: List[_Mount]) -> Optional[str]:
    """What tells the drive of `path` from others, without a lookup on it; None for a network or unknown one."""
    if not _askable(path):
        return None
    if os.name == "nt":
        return path[:2].lower()
    if not sys.platform.startswith("linux"):
        return "/".join(path.split("/")[:3]) if path.startswith("/Volumes/") else "/"
    mount = _mount_of(path, mounts)
    if mount is None or mount.kind.startswith(("nfs", "cifs", "smb", "fuse.", "9p", "autofs", "ceph")):
        return None
    return mount.device


def _holds_something(canonical: str) -> bool:
    """`canonical` is a folder that is not empty; one that cannot be listed counts as not empty."""
    try:
        with os.scandir(canonical) as entries:
            return next(entries, None) is not None
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


_CLAUDE_WHOLE = ("file-history", "tasks", "jobs", "sessions", "skills", "plans", "agents", "commands")
_SETTINGS_OPEN = ("cache", "logs", "scratch")  # throwaway folders of the settings home
_BUILTIN = "protected session storage"


class _Sets(NamedTuple):
    """The built-in and registered roots as comparison keys."""

    trees: set  # protect every descendant
    whole: set  # protect the directory and a wildcard over it, not a named child
    free: set  # within a tree, but not protected
    listed: set  # paths.protected_roots
    listed_deep: set  # those written with a trailing /*
    scratch: set
    kept: set  # paths.durable_root, build_root, scratch_root
    repos: set
    stores: set  # stores.*.path that are not rebuildable
    durable: set  # paths.tools_root is held the same way
    rebuildable: set


class StorageRoots:
    """The storage roots the machine registry names, read line by line, not as TOML, all files before anything is
    judged. The rules are pinned by `warm/tests/storage_root_forms.py`, which the launcher shares."""

    def __init__(self) -> None:
        self.by_name = _Sets(*(set() for _field in _Sets._fields))
        homes = {home.rstrip("/\\") for home in _home_paths()}
        settings = [path for path in _settings_paths() if path]
        self.by_name.trees.update(_key_set(settings))
        self.by_name.free.update(_key_set([f"{path}/{name}" for path in settings for name in _SETTINGS_OPEN]))
        self.by_name.trees.update(_key_set([f"{h}/{name}" for h in homes for name in (".ssh", ".claude/projects")]))
        self.by_name.whole.update(_key_set([f"{h}/.claude/{name}" for h in homes for name in _CLAUDE_WHOLE]))
        self.build: set = set()
        self._by_drive: Dict[str, _Sets] = {}
        self._no_link: set = set()
        self.mounts = _mounts() if sys.platform.startswith("linux") else []
        stores: Dict[bytes, set] = {}
        tools: set = set()
        rebuildable: Dict[bytes, bool] = {}
        texts, unread = _registry_texts()
        for text in map(_full_names, texts):
            for line in _ROOT_LINE_RE.finditer(text):
                raw = line["value"] or b""
                value = raw.decode("utf-8", "replace")
                if line["list"]:
                    for entry in _list_values(text, line.end()) if line["open"] else [raw]:
                        self._list(entry.decode("utf-8", "replace"))
                elif line["store"] and line["field"] == b"path":
                    stores.setdefault(line["store"], set()).update(_named(value))
                elif line["store"]:
                    rebuildable[line["store"]] = (line["bare"] or raw) == b"true"
                elif line["kind"].startswith(b"repos."):
                    self.by_name.repos.update(_named(value))
                elif line["kind"].endswith(b"durable_root"):
                    self.by_name.durable.update(_named(value))
                elif line["kind"].endswith(b"tools_root"):
                    tools.update(_named(value))
                else:
                    self.by_name.kept.update(_named(value))
                    if line["kind"].endswith(b"scratch_root"):
                        self.by_name.scratch.update(_key_set([value]))
                    else:
                        self.build.update(_named(value))
        if not self.by_name.durable:
            self.by_name.durable.update(_key_set([home.rstrip("/\\") + "/durable" for home in _home_paths()[:1]]))
        self.by_name.durable.update(tools)
        self.by_name.kept.update(self.by_name.durable)
        for name, keys in stores.items():
            (self.by_name.rebuildable if rebuildable.get(name) else self.by_name.stores).update(keys)
        #: None when a registry file is there and cannot be read.
        self.scratch: Optional[set] = None if unread else self.by_name.scratch

    def _list(self, entry: str) -> None:
        deep = entry.endswith(("/*", "\\*"))
        folder = entry[:-2] if deep else entry
        if folder and "*" not in folder and "?" not in folder:
            self.by_name.listed.update(_named(folder))
            if deep:
                self.by_name.listed_deep.update(_named(folder))

    def _real_key(self, key: str) -> set:
        """The comparison key of what `key` leads to. A folder many roots lie in is looked up once."""
        if os.name != "nt":
            at = 0
            while at < len(key):
                at = key.find("/", at + 1) % (len(key) + 1)
                part = key[:at]
                if part not in self._no_link:
                    if os.path.islink(part):
                        break
                    self._no_link.add(part)
            else:
                return {key}
        return _key_set([os.path.realpath(key)])

    def _with_real_paths(self, drive: str) -> _Sets:
        """The roots, those on `drive` under their real path too: one that is a link names what it leads to."""
        if drive not in self._by_drive:
            real: Dict[str, set] = {}
            for key in set().union(*self.by_name):
                if _drive(key, self.mounts) == drive:
                    try:
                        real[key] = self._real_key(key)
                    except (OSError, ValueError):
                        continue
            self._by_drive[drive] = _Sets(*(keys.union(*(real.get(key, ()) for key in keys)) for keys in self.by_name))
        return self._by_drive[drive]

    def reason(self, canonical: str, contents: bool, repos: bool = True) -> Optional[str]:
        """Why a recursive delete of `canonical` would lose a registered storage root, under its name or behind the
        links in it. The caller lets a link that goes alone go. Without `repos` a repository is no root."""
        names = [canonical]
        if _askable(canonical):
            try:
                names.append(_canonical(os.path.realpath(canonical)) or canonical)
            except (OSError, ValueError):
                pass
        drive = _drive(names[-1], self.mounts)
        for sets in (lambda: self.by_name, lambda: self._with_real_paths(drive) if drive else self.by_name):
            for name in dict.fromkeys(names):
                found = self._judge(name, contents, sets() if repos else sets()._replace(repos=set()))
                if found:
                    return found
        return None

    def _judge(self, canonical: str, contents: bool, sets: _Sets) -> Optional[str]:
        key = _path_key(canonical)
        # These roots exist independently of the machine registry and its scratch exemptions.
        if key in sets.whole or (
            any(_under(key, root) for root in sets.trees) and not any(_under(key, root) for root in sets.free)
        ):
            return ("empties " if contents else "is part of ") + _BUILTIN
        if _is_strict_ancestor(key, sets.trees) or _is_strict_ancestor(key, sets.whole):
            return ("empties a directory that contains " if contents else "contains ") + _BUILTIN
        found = self._loses(canonical, key, contents, sets.listed, sets.listed_deep, sets.rebuildable)
        if found or any(key != root and _under(key, root) for root in sets.scratch):
            return found
        return self._loses(canonical, key, contents, sets.kept | sets.repos | sets.stores, sets.durable, sets.rebuildable)

    def _loses(self, canonical: str, key: str, contents: bool, roots: set, deep: set, free: set) -> Optional[str]:
        does = "empties " if contents else "is "
        # A root is looked up only when it lies in what is to be deleted.
        inside = {root for root in roots if _under(root, key)}
        if key in inside and self._stands(key):
            return does + "a registered storage root"
        if any(self._stands(root) for root in inside - {key}):
            return ("empties a directory that contains " if contents else "contains ") + "a registered storage root"
        if key.rpartition("/")[0] in deep and key not in free and _askable(canonical) and _holds_something(canonical):
            return does + "a folder directly in a registered storage root"
        return None

    def _stands(self, root: str) -> bool:
        """A folder stands at `root`. One that cannot be looked up, or only over a network, counts as standing."""
        if _drive(root, self.mounts) is None:
            return True
        try:
            return stat.S_ISDIR(os.stat(root).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except (OSError, ValueError):
            return True


def _in_git_store(canonical: str) -> bool:
    """`canonical` is a repository's `.git` or a directory in it. The engine lets single files in it go (locks,
    markers, caches), so a target that is no directory is left to the engine."""
    for found in re.finditer(r"/\.git(?=/|$)", canonical, re.ASCII | (re.IGNORECASE if _folds(canonical) else 0)):
        parent = canonical[: found.start()]
        if _is_repo_root(parent + "/" if not parent or parent.endswith(":") else parent):
            return found.end() == len(canonical) or os.path.isdir(canonical)
    return False


def _real_id(canonical: str) -> Optional[Tuple[int, int]]:
    """What the directory `canonical` is on disk; None when a link stands in the path, or nothing is there."""
    try:
        if not _askable(canonical) or os.path.realpath(canonical) != canonical:
            return None
        st = os.stat(canonical)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None


def _places(around: set, settings: set) -> Dict[Tuple[int, int], str]:
    """By identity: the homes and the held repository with every folder above them, and the settings homes."""
    found: Dict[Tuple[int, int], str] = {}
    for start in sorted(around | settings):
        at = _real_id(start)
        if not at:
            continue
        found.setdefault(at, start)
        above = os.path.dirname(start) if start in around else start
        while above != start:
            start, above = above, os.path.dirname(above)
            at = _real_id(start)
            if at:
                found.setdefault(at, start)
    return found


def _other_name(canonical: str, places: Dict[Tuple[int, int], str], settings: set) -> Optional[str]:
    """The name a protected folder is known by when `canonical` reaches it through a second mount of its drive."""
    at = _real_id(canonical)
    if not at:
        return None
    name = places.get(at)
    if name is None:
        up, last = os.path.split(canonical)
        above = places.get(_real_id(up) or (-1, -1))
        name = above.rstrip("/") + "/" + last if above in settings else None
    return name if name != canonical else None


def _native_judge(session_cwd: str, finds: bool = False) -> Callable[[str, bool, Tuple[str, ...]], Optional[str]]:
    """The judge of `protected_target` where no engine answers."""
    homes, settings = _key_set(_home_paths()), _settings_names()
    temps = _key_set([os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP")])
    held = _key_set([_enclosing_repo(session_cwd) if _askable(_canonical(session_cwd) or "//") else None])
    read: Dict[str, set] = {}
    registered: List[StorageRoots] = []
    places: List[Dict[Tuple[int, int], str]] = []
    walks: list = []

    def untracked(canonical: str) -> Optional[str]:
        """A file of the record folder `canonical` that git does not track; no process start. None too where the
        engine's search cannot be loaded: that never costs the verdict on another target of the command."""
        try:
            from coordinator_core.bash_guards import _rm_untracked

            folder = _rm_untracked.record_folder(canonical)
            if folder is None:
                return None
            walks[:] = walks or [_rm_untracked.Untracked(ask_git=False)]
            return walks[0].first(folder.root, folder.rel, records=True).found
        except Exception:  # noqa: BLE001 -- a half-written engine can raise anything
            return None

    def guard_reads(key: str, texts: Tuple[str, ...]) -> bool:
        for text in texts:
            if text not in read:
                read[text] = _guard_reads(_as_judged(text), session_cwd)
        return any(key in read[text] for text in texts)

    def roots() -> StorageRoots:
        if not registered:
            registered.append(StorageRoots())
        return registered[0]

    def judge(canonical: str, contents: bool, texts: Tuple[str, ...]) -> Optional[str]:
        reason = by_name(canonical, contents, texts)
        if reason or not sys.platform.startswith("linux"):
            return reason
        if not places:
            places.append(_places(homes | held, settings))
        name = _other_name(canonical, places[0], settings)
        for other in [] if not contents and os.path.islink(canonical) else _mount_aliases(canonical, roots().mounts):
            thrown = any(_maybe_scratch(n, _path_key(n), temps) for n in (canonical, other))
            in_storage = roots().reason(other, contents, repos=not thrown)
            if in_storage:
                return in_storage
        return by_name(name, contents, texts) if name else None

    def by_name(canonical: str, contents: bool, texts: Tuple[str, ...]) -> Optional[str]:
        if _ROOT_SPELLING_RE.match(canonical):
            return "empties a filesystem or drive root" if contents else "is a filesystem or drive root"
        key, does, holds = _path_key(canonical), "empties " if contents else "is ", "contains "
        if key in homes:
            return does + "the home directory"
        in_settings = settings_reason(canonical, contents, settings)
        if in_settings:
            return in_settings
        if contents:
            holds = "empties a directory that contains "
        if _is_strict_ancestor(key, homes):
            return holds + "the home directory"
        thrown = _maybe_scratch(canonical, key, temps)
        in_storage = roots().reason(canonical, contents, repos=not thrown)
        if in_storage or thrown:
            return in_storage
        holds_repo = _is_strict_ancestor(key, held)
        store = not finds and _in_git_store(canonical)
        whole = not (holds_repo or store) and (contents or not texts or guard_reads(key, texts)) and _is_repo_root(canonical)
        found = None if finds or holds_repo or store or whole or not _askable(canonical) else untracked(canonical)
        if not (holds_repo or store or whole or found):
            return None
        scratch = roots().scratch
        if scratch is None or any(_under(key, root) for root in scratch):
            return None
        if holds_repo:
            return holds + "a repository"
        if store:
            return _GIT_STORE
        if found:
            return _RECORDS + found
        if contents:
            return "empties a repository root"
        return _REPO_ROOT

    return judge


def _remote_refusal(cmd: str) -> Optional[str]:
    """`remote_rm_target.remote_refusal`; None when neither the engine nor the file beside this one gives it."""
    try:
        try:
            from coordinator_core.remote_rm_target import remote_refusal
        except Exception:  # noqa: BLE001 -- a half-written engine can raise anything
            remote_refusal = _beside("remote_rm_target").remote_refusal
        return remote_refusal(cmd)
    except Exception:  # noqa: BLE001 -- the verdict on this box's targets still follows
        return None


def refusal(cmd: str, session_cwd: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The refusal text for a recursive delete in `cmd` that names a protected directory, else None."""
    if len(cmd) > _MAX_COMMAND:
        return None
    remote = _remote_refusal(cmd)
    if remote:
        return remote
    cmd = _as_judged(cmd)
    if not _DELETE_WORD_RE.search(cmd):
        return None
    found = protected_target(cmd, session_cwd, _native_judge(session_cwd), askable=_askable, indirect=[], env=env)
    if not found:
        return None
    if found[1] == UNVERIFIED:
        return WRITE_OUT
    if found[1] == _GIT_STORE:
        return "BLOCKED: '%s' %s. Deleting it destroys history that nothing recovers." % found
    if found[1].startswith(_RECORDS):
        return RECORDS_REFUSAL % (found[0], found[1][len(_RECORDS):])
    if found[1] == _REPO_ROOT:
        return "BLOCKED: '%s' is the ROOT of a git repository. Delete a named folder inside it instead." % found[0]
    return "BLOCKED: recursive delete of '%s' %s. Delete a named folder inside it instead." % found


_REPO_ROOT = "is the ROOT of a git repository"
_RECORDS = "is a record folder with an untracked file: "
RECORDS_REFUSAL = ("BLOCKED: '%s' is a record folder, and git does not track '%s' in it, so nothing can restore that file. "
                   "There may be more. Delete a named file or run folder inside it instead.")
_GIT_STORE = "is part of a repository's .git"


#: The starts the engine's `block-whole-filesystem-scan` refuses, wherever they stand.
_FIND_ROOT_RE = re.compile(r"//?|/[A-Za-z]/?|[A-Za-z]:[/\\]*|(?:~|\$HOME|\$\{HOME\})/?")
_FIND_ROOT = "is a whole drive or the home directory"
_FIND_FLAG_RE = re.compile(r"-(?:[HLPEXdsx]+|O.*)")
_FIND_NARROWS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex"})
_FIND_EXECS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_REMOVES = frozenset({"rm", "rmdir", "unlink"})
_FIND_GROUPS = 8
#: What an alternative of a `find` has tested so far; only together do the last two narrow it, to empty folders.
_NARROWED, _EMPTY, _FOLDER = 1, 2, 4


def _narrow(tested: int) -> bool:
    return bool(tested & _NARROWED) or tested & (_EMPTY | _FOLDER) == _EMPTY | _FOLDER


def _removes(words: List[str], depth: int = 0) -> bool:
    """True when `words` run a remover, themselves or in `sh -c` text."""
    verb, args = _verb_and_args(words[1:] if words[:1] == [")"] else words)
    if verb in _FIND_REMOVES:
        return True
    nested = _nested_command(verb, args) if depth < 4 and verb in _POSIX_SHELLS else None
    return bool(nested) and any(_removes(inner, depth + 1) for inner in _quoted_segments(nested))


def _find_starts(args: List[str], later: List[List[str]]) -> Tuple[List[str], bool, bool]:
    """(the start folders of a `find` that deletes, else none; whether a name, path or regex test, or one for empty
    folders, narrows every delete; whether it follows a start that is a link). `later` holds the segments behind it: an escaped bracket splits the
    `find` itself, and `| xargs rm` deletes what it prints."""
    args, at = list(args), 0
    while args and args[-1] == "\\" and at < len(later) and later[at][:1] in (["("], [")"]):
        args[-1:] = later[at]
        at += 1
    i, follows = 0, False
    while i < len(args) and (args[i] == "-D" or _FIND_FLAG_RE.fullmatch(args[i])):
        follows = args[i] in ("-H", "-L") or (follows and args[i] != "-P")
        i += 2 if args[i] == "-D" else 1
    starts = []
    while i < len(args) and not args[i].startswith("-") and args[i] not in ("!", "\\!", "("):
        if not re.match(r"\d*[<>]", args[i]):
            starts.append(args[i])
        i += 1
    # Per group: tested on entry; tested so far; every alternative so far narrowed; the group is negated.
    groups, negated = [[0, 0, True, False]], False
    deletes: List[bool] = []
    prints: List[bool] = []
    while i < len(args):
        word, group = args[i], groups[-1]
        i += 1
        if word in ("!", "\\!", "-not"):
            negated = not negated
            continue
        if word == "(":
            if len(groups) == _FIND_GROUPS:
                return [], False, False
            groups.append([group[1], group[1], True, negated])
        elif word == ")" and len(groups) > 1:
            groups.pop()
            if _narrow(group[1]) and group[2] and not group[3]:
                groups[-1][1] |= _NARROWED
        elif word in ("-o", "-or", ","):
            group[2] = group[2] and _narrow(group[1])
            group[1] = group[0]
        elif word in _FIND_NARROWS:
            value = args[i] if i < len(args) else ""
            i += 1
            if not negated and any(c.isascii() and c.isalnum() or c == "_" or ord(c) > 127 for c in value):
                group[1] |= _NARROWED
        elif word == "-type":
            if not negated and args[i : i + 1] == ["d"]:
                group[1] |= _FOLDER
            i += 1
        elif word == "-empty":
            group[1] |= 0 if negated else _EMPTY
        elif word in _FIND_EXECS:
            ran = i
            while i < len(args) and args[i] not in (";", "+"):
                i += 1
            if _removes(args[ran:i]):
                deletes.append(_narrow(group[1]))
        elif word == "-delete":
            deletes.append(_narrow(group[1]))
        elif word in ("-print", "-print0"):
            prints.append(_narrow(group[1]))
        elif word == "-files0-from":
            return [], False, False
        negated = False
    behind = next((words for words in later[at:] if words not in ([], [")"])), [])
    if any(word.rsplit("/", 1)[-1] == "xargs" for word in behind) and _removes(behind):
        deletes += prints or [_narrow(groups[0][1]) and groups[0][2]]
    return (starts or ["."]) if deletes else [], all(deletes), follows


def _find_reason(reason: Optional[str], canonical: str, narrowed: bool, judge: Callable[[str], Optional[str]]) -> Optional[str]:
    """Why a deleting `find` may not start at `canonical`: the reason `rm -rf` of what is in it gets, or that it is
    a repository's `.git`. A narrowing test lifts all but a drive, the home and the settings home."""
    if not reason and (canonical[-5:].lower() if _folds(canonical) else canonical[-5:]) == "/.git":
        parent = canonical[:-5]
        above = judge(parent + "/" if parent in ("",) or parent.endswith(":") else parent)
        reason = "is the .git of a repository" if above and ("repository" in above or _STORAGE in above) else None
    if narrowed and reason and any(words in reason for words in ("repository", "a folder directly inside", _STORAGE, _BUILTIN)):
        return None
    return reason


def find_target(cmd: str, session_cwd: str, judge: Callable[..., Optional[str]],
                askable: Callable[[str], bool] = _statable) -> Optional[str]:
    """The refusal text for a deleting `find` in `cmd` whose start `judge` protects, else None."""
    if len(cmd) > _MAX_COMMAND or "find" not in cmd.lower():
        return None
    found = protected_target(_as_judged(cmd), session_cwd, judge, askable=askable, finds=True)
    if not found:
        return None
    return ("BLOCKED by runaway-find: this `find` deletes, and its start '%s' %s. Start it at a named folder inside instead%s."
            % (found[0][:300], found[1], ", or narrow it with -name" if "repository" in found[1] or _STORAGE in found[1] else ""))


def find_refusal(cmd: str, session_cwd: str = "") -> Optional[str]:
    """`find_target` under the judge used where no engine answers."""
    return find_target(cmd, session_cwd, _native_judge(session_cwd, finds=True), _askable)


def native_refusal(payload: object) -> Optional[str]:
    """`refusal`, then `find_refusal`, for a PreToolUse Bash/PowerShell payload, each under its own override
    (`COORDINATOR_ALLOW_RM`, `COORDINATOR_ALLOW_FIND_ROOT`); None for anything else and on any error."""
    try:
        if not isinstance(payload, dict) or payload.get("tool_name", "Bash") not in ("Bash", "PowerShell"):
            return None
        if payload.get("hook_event_name") not in (None, "", "PreToolUse"):
            return None
        tool_input, env = payload.get("tool_input"), payload.get("env")
        env = env if isinstance(env, dict) else os.environ
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str):
            return None
        cwd = payload.get("cwd")
        folder = cwd if isinstance(cwd, str) else ""
        check_find = env.get("COORDINATOR_ALLOW_FIND_ROOT") != "1"
        # Preserve the launcher's runaway-find answer for a find feeding xargs.
        piped_find = check_find and "|" in command and "find" in command.lower()
        if piped_find:
            found = find_refusal(command, folder)
            if found:
                return found
        found = None if env.get("COORDINATOR_ALLOW_RM") == "1" else refusal(command, folder, env)
        return found or (find_refusal(command, folder) if check_find and not piped_find else None)
    except Exception:  # noqa: BLE001 -- no verdict: the caller keeps its not-evaluated note
        return None


_HISTORY = "holds the history of a git repository"
#: `_holds_repository` stops there; the seconds are for all looks of one command.
_LOOK_ENTRIES, _LOOK_SECONDS = 4000, 0.05
#: The caches `_dc_rm._REGENERABLE_CACHE_DIRS` lets go.
_TOOL_CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def _is_git_dir(folder: str) -> bool:
    return all(os.path.lexists(folder.rstrip("/") + name) for name in ("/HEAD", "/objects", "/refs"))


def _holds_repository(folder: str, until: float) -> bool:
    """A repository lies directly in `folder`. Twin of `_rm_repo_lookup.held_repositories`."""
    try:
        with os.scandir(folder) as entries:
            for seen, entry in enumerate(entries):
                if seen >= _LOOK_ENTRIES or time.monotonic() > until:
                    return False
                if entry.is_dir(follow_symlinks=False) and (
                    os.path.isfile(entry.path + "/.git") or os.path.lexists(entry.path + "/.git/HEAD") or _is_git_dir(entry.path)
                ):
                    return True
    except (OSError, ValueError):
        pass
    return False


def repository_target(cmd: str, session_cwd: str) -> Optional[Tuple[str, bool]]:
    """(target as typed, whether a history goes with it) for the first target of a recursive delete in `cmd` that is
    there and lies in a git repository or a bare one, or holds one directly and is not below the build root, else None.
    A link that goes alone, a tool cache and anything in or below a scratch or temp folder never count, nor does what
    cannot be read from the text or looked up. Looks at `.git` once per folder; no process start."""
    if len(cmd) > _MAX_COMMAND:
        return None
    cmd = _as_judged(cmd)
    if not _DELETE_WORD_RE.search(cmd):
        return None
    free: List[Optional[set]] = []
    without: set = set()
    built_roots: List[set] = []
    until: List[float] = []

    def real_of(path: str) -> Optional[str]:
        try:
            real = _canonical(os.path.realpath(path)) if _askable(path) else None
            return real if real and _askable(real) and os.path.lexists(real) else None
        except (OSError, ValueError):
            return None

    def free_roots() -> Optional[set]:
        if not free:
            scratch = StorageRoots().scratch
            named = _key_set([os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP")]) | (scratch or set())
            free.append(None if scratch is None else named | _key_set([real_of(root) for root in named]))
        return free[0]

    def builds() -> set:
        if not built_roots:
            named = StorageRoots().build
            built_roots.append(named | _key_set([real_of(root) for root in named]))
        return built_roots[0]

    def judge(canonical: str, _contents: bool, _texts: Tuple[str, ...]) -> Optional[str]:
        real = real_of(canonical)
        roots = free_roots() if real else None
        if real is None or roots is None or _maybe_scratch(real, _path_key(real), roots):
            return None
        if real.rsplit("/", 1)[-1] in _TOOL_CACHES and os.path.isdir(real):
            return None
        folder = real
        while folder not in without:
            if os.path.lexists(folder.rstrip("/") + "/.git"):
                return "lies in a git repository"
            if _is_git_dir(folder):
                return _HISTORY
            without.add(folder)
            folder = os.path.dirname(folder)
        built = any(key != root and _under(key, root) for key in [_path_key(real)] for root in builds())
        if not until:
            until.append(time.monotonic() + _LOOK_SECONDS)
        return _HISTORY if not built and _holds_repository(real, until[0]) else None

    found = protected_target(cmd, session_cwd, judge, askable=_askable)
    return (found[0], found[1] == _HISTORY) if found else None
