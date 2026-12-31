"""coordinator_core.bash_guards.block_kill_by_port_or_tree -- PreToolUse(Bash,
PowerShell) deny: no kill chosen by port, name or process tree.

A kill selected by listening port, by process name, or by `taskkill /T` (which
walks ParentProcessId; stale or reused parent pids reach foreign trees) can end
a job the session never spawned. Denied, per statement (`;`, `&&`, `||`, `|`,
`&`, newline, `$(...)`, and `-c`/`-Command`/`eval`/`cmd /c` bodies are parsed
too):
  - `taskkill` with /T.
  - `taskkill /IM|/FI`, `pkill`, `killall`, `fuser -k`, `Stop-Process -Name`.
  - `kill`, `taskkill /PID` or `Stop-Process -Id` fed by a port or name lookup
    (netstat, Get-NetTCPConnection, lsof, pgrep, pidof, tasklist, Get-Process
    other than `-Id`, Win32_Process, psutil.process_iter): the lookup sits on
    the kill's line, or the kill's pid variable derives from one. In a Python
    script the same holds by name taint (assignment, loop, function return);
    a lookup that only feeds a print, and a stop through the owned runner
    route, is allowed.
The live Group EM's own session is exempt (`_gem_standing_kill.gem_standing`).
Allowed: `kill $!`, `Stop-Process -Id $proc.Id` from Start-Process,
`taskkill /PID <pid>` without /T.

A statement that runs a .sh/.ps1/.py file written within `_SCRIPT_WINDOW_S` has
that one file read and held to the same patterns. Heredoc bodies are scanned
only when fed to a shell, interpreter or script file. A script run with `--help`, or a .py run
with `--step X` whose function and callees hold no kill, is not denied for a kill it cannot reach.

In-process, no spawn: `_PREFILTER` returns at once on text naming no kill verb
and no script, before any file read.
"""

from __future__ import annotations

import ast
import functools
import os
import re
import time
from typing import Any, Callable, Dict

from coordinator_core.bash_guards._gem_standing_kill import gem_standing
from coordinator_core.bash_guards._rewrite_support import _override
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core import request_cwd

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 43

GUARD_NAME = "deny-kill-by-port-or-tree"
ANCHOR = "DENY-KILL-BY-PORT-OR-TREE"
OVERRIDE_ENV = "COORDINATOR_ALLOW_KILL_BY_PORT_OR_TREE"

#: Lowercase substrings a command must contain for this guard to possibly fire;
#: the crash-path trigger table reads them.
COMMAND_WORDS = ("kill", "stop-process", "spps", "fuser", ".sh", ".bash", ".ps1", ".py")

_SCRIPT_WINDOW_S = 12 * 3600
_SCRIPT_MAX_BYTES = 262144

_PREFILTER = re.compile(r"kill|stop-process|spps|fuser|\.(?:sh|bash|ps1|py)\b", re.I)
_HEREDOC = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_BODY_RUNS = re.compile(
    # The interpreter must stand as a word, not a file extension: "-- guard.py <<EOF" feeds git, not python.
    r">>?\s*\S*\.(?:sh|bash|ps1|py)\b|(?<![\w./\\-])(?:bash|sh|zsh|pwsh|powershell|python3?|py|tee)\b", re.I)
# Trap: `-c` opens an inline body only after an interpreter; `rg -c "a|Stop-Process"` is a count
# flag, and eating its quote would split the pattern into kill statements.
_EXEC_BODY = re.compile(
    r"(?:(?<![\w.-])(?:bash|sh|zsh|dash|pwsh|powershell|python3?|py)(?:\.exe)?\b[^;|&\n]*?\s-(?:c|command)"
    r"|\beval|\bcmd(?:\.exe)?\s+/[ck])\s+[\"']?", re.I)
_PS_BLOCK_COMMENT = re.compile(r"<#.*?#>", re.S)
_COMMENT_LINE = re.compile(r"^[ \t]*#.*$", re.M)
_SPLIT = re.compile(r"\r?\n|;|&&|\|\||\||&|\$\(|[(){}`]")
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAP = {"sudo", "env", "nohup", "time", "command", "exec", "xargs", "timeout", "nice", "call",
         "start", "then", "do", "else", "if", "while", "until", "!", "setsid"}
_XARGS_VAL = {"-n", "-I", "-P", "-L", "-d", "-E", "-s", "-a"}
_TREE_ARGS = {"/t", "//t", "-t"}
_NAME_ARGS = {"/im", "//im", "-im", "/fi", "//fi", "-fi"}
_PS_NAME = re.compile(r"^-n(?:a(?:m(?:e)?)?)?$", re.I)
_SCRIPT_EXT = {"bash": (".sh", ".bash"), "sh": (".sh", ".bash"), "zsh": (".sh", ".bash"),
               "dash": (".sh", ".bash"), "source": (".sh", ".bash"), ".": (".sh", ".bash", ".ps1"),
               "pwsh": (".ps1",), "powershell": (".ps1",), "python": (".py",), "python3": (".py",),
               "py": (".py",)}
_INTERP_VALUE_FLAGS = {"-W", "-X", "-o", "-O", "--rcfile", "--init-file"}
_SOURCE = re.compile(
    r"\bnetstat\b|\bGet-Net(?:TCP|UDP)Connection\b|\bOwningProcess\b|\blsof\b|\bpgrep\b|\bpidof\b"
    r"|\btasklist\b|\bGet-Process\b(?!\s+-(?:Id|InputObject)\b)|\bgps\b|\bWin32_Process\b|\bwmic\b"
    r"|\bprocess_iter\b|\bnet_connections\b|\.connections\s*\(", re.I)
_PY_SINK = re.compile(r"\bos\.kill(?:pg)?\s*\(|\.(?:kill|terminate)\s*\(\s*\)|\btaskkill\b|Stop-Process", re.I)
_PY_NAMED = re.compile(r"\b(?:pkill|killall)\b|Stop-Process\s+(?:\S+\s+)*?-n(?:ame)?\b", re.I)
_PY_ARG_BOUND = r"(?:^|[\s\"',\[(])"
_PY_TREE = re.compile(_PY_ARG_BOUND + r"[/-]{1,2}t(?=$|[\s\"',\])])", re.I)
_PY_OWN_PID = re.compile(r"[/-]{1,2}pid[\"',\s]+(?:str\(\s*)?[A-Za-z_]\w*\.pid\b", re.I)
_PY_NAME = re.compile(_PY_ARG_BOUND + r"[/-]{1,2}(?:im|fi)(?=$|[\s\"',\])])", re.I)

_QUOTED = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"")
_QUOTED_SEP = re.compile(r";|&&|\|\||\||&|[(){}`]")
_TAINT_SPLIT = re.compile(r"\r?\n|;|&&|\|\|")
# bash NAME=..., PowerShell $name = / += ... ; group 3 is the right-hand side.
_ASSIGN = re.compile(
    r"(?:(?:^|[\s{(])(?:export\s+|local\s+|readonly\s+)?([A-Za-z_]\w*)=(?!=)"
    r"|\$([A-Za-z_]\w*)\s*[+-]?=(?!=))(.*)", re.I)
# A PowerShell foreach-in loop header and a bash for-in loop header: group 1/3 the loop var, 2/4 its source.
_LOOP = re.compile(r"\bforeach\s*\(\s*\$(\w+)\s+in\s+(.*)|\bfor\s+(\w+)\s+in\s+(.*)", re.I)
_VAR_REF = re.compile(r"\$\{?([A-Za-z_]\w*)")

_TREE_LABEL = "taskkill /T (kills a process tree through ParentProcessId)"
_NAME_LABEL = "a kill that selects processes by name"


_CAPTURE = re.compile(r"\b[A-Za-z_]\w*=(?:\$\([^()]*\)|`[^`]*`)")


def _strip_heredocs(text: str, keep_bodies: bool = True) -> str:
    out: list[str] = []
    end: str | None = None
    keep = False
    for line in text.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            elif keep:
                out.append(line)
            continue
        out.append(line)
        m = _HEREDOC.search(line)
        if m and "<<<" not in line:
            end, keep = m.group(1), keep_bodies and bool(_BODY_RUNS.search(line))
    return "\n".join(out)


def _head(tokens: list[str]) -> tuple[str, str, list[str]]:
    """(command basename, raw command token, argv) after env assignments and wrapper words."""
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if _ENV.match(t):
            i += 1
        elif t in _WRAP:
            i += 1
            if t == "xargs":
                while i < n and tokens[i].startswith("-"):
                    i += 2 if tokens[i] in _XARGS_VAL else 1
            else:
                while i < n and tokens[i].startswith("-") and len(tokens[i]) > 1:
                    i += 1
                if t == "timeout" and i < n:
                    i += 1
        else:
            break
    if i >= n:
        return "", "", []
    name = re.split(r"[\\/]", tokens[i])[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name, tokens[i], tokens[i + 1:]


def _classify(name: str, args: list[str]) -> str | None:
    """A deny label, "plain" for a kill that needs a pid-provenance check, or None."""
    low = [a.lower() for a in args]
    if name == "taskkill":
        if any(a in _TREE_ARGS for a in low):
            return _TREE_LABEL
        if any(a in _NAME_ARGS for a in low):
            return "taskkill selecting by image name or filter"
        return "plain"
    if name in ("pkill", "killall"):
        return f"{name}, which selects processes by name"
    if name == "fuser" and any(re.match(r"^-[a-z]*k", a) for a in low):
        return "fuser -k, which kills whatever holds a port or file"
    if name in ("stop-process", "spps"):
        if any(_PS_NAME.match(a) for a in args):
            return "Stop-Process -Name, which kills every process of that name"
        return "plain"
    if name == "kill":
        return "plain"
    return None


def _script_arg(name: str, raw: str, args: list[str]) -> tuple[str, list[str]] | None:
    """(script path, the script's own argv) for a statement that runs a script file."""
    exts = (".sh", ".bash", ".ps1", ".py")
    if name not in _SCRIPT_EXT:
        return (raw, args) if raw.lower().endswith(exts) and not raw.startswith("-") else None
    if name in ("python", "python3", "py") and any(a in ("-m", "-c") for a in args):
        return None
    if name in ("pwsh", "powershell"):
        for i, a in enumerate(args):
            if not a.startswith("-") and a.lower().endswith(_SCRIPT_EXT[name]):
                return a, args[i + 1:]
        return None
    # Trap: past the first positional every word is the script's own argv (a JSON note naming
    # dispatch.py is data, not a script run).
    skip = False
    for i, a in enumerate(args):
        if skip:
            skip = False
        elif a in _INTERP_VALUE_FLAGS:
            skip = True
        elif not a.startswith("-"):
            return (a, args[i + 1:]) if a.lower().endswith(_SCRIPT_EXT[name]) else None
    return None


def _mask_quoted_separators(text: str) -> str:
    """Blank statement separators inside quoted spans: `rg "a|Stop-Process"` is one statement.

    An assignment's quoted value (`F="a.py b.py"`) is also glued into one token, so its words are
    never read as the command the statement runs.
    """
    def one(m: re.Match) -> str:
        span = _QUOTED_SEP.sub(" ", m.group(0))
        if m.start() and text[m.start() - 1] == "=":
            span = re.sub(r"\s", "\x00", span)  # NUL: str.split() treats \x1c-\x1f as whitespace
        return span
    return _QUOTED.sub(one, text)


def _tainted_vars(text: str) -> set[str]:
    """Variables whose value derives from a port or name lookup, to a fixpoint.

    Trap: taint follows assignment and loop binding, never a function call. A pid list returned by a
    function whose body walks the process table (leg-drive's birth-gated Get-SpawnTreeIds) is not
    tainted; that walk is judged at its own kill sites, not by file-wide co-occurrence.
    """
    pairs: list[tuple[str, str]] = []
    for chunk in _TAINT_SPLIT.split(text):
        for m in _ASSIGN.finditer(chunk):
            pairs.append(((m.group(1) or m.group(2)).lower(), m.group(3)))
        for m in _LOOP.finditer(chunk):
            pairs.append(((m.group(1) or m.group(3)).lower(), m.group(2) or m.group(4)))
    tainted: set[str] = set()
    changed = True
    while changed:
        changed = False
        for var, rhs in pairs:
            if var in tainted:
                continue
            if _SOURCE.search(rhs) or {v.lower() for v in _VAR_REF.findall(rhs)} & tainted:
                tainted.add(var)
                changed = True
    return tainted


def _scan_shell(text: str) -> tuple[str | None, list[tuple[str, list[str]]]]:
    """(deny label, scripts the statements run) for shell or PowerShell text.

    A plain kill (`kill`, `taskkill /PID`, `Stop-Process -Id`) is denied only when a lookup feeds
    it: a port or name lookup on the kill's own line, or a pid variable derived from one. A lookup
    elsewhere in the same script, read for evidence or a birth-gated walk, does not deny it.
    """
    # Comments go before the split: it breaks on ( ) and ;, so a "# ... (taskkill /T)" line would
    # otherwise yield a bare "taskkill /T" statement.
    def prep(src: str) -> str:
        src = _COMMENT_LINE.sub("", _PS_BLOCK_COMMENT.sub("", src))
        return _mask_quoted_separators(_EXEC_BODY.sub(" ; ", src))

    # trap: a kept heredoc body is inline script text; a path it names (Path('x.py')) is data, so
    # scripts are collected only from lines that survive with every heredoc body removed.
    script_lines = set(prep(_strip_heredocs(text, keep_bodies=False)).split("\n"))
    text = prep(_strip_heredocs(text))
    tainted: set[str] | None = None
    scripts: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        for stmt in _SPLIT.split(line):
            tokens = [t.strip("\"'") for t in stmt.split()]
            tokens = [t for t in tokens if t]
            if not tokens or tokens[0].startswith("#"):
                continue
            name, raw, args = _head(tokens)
            if not name:
                continue
            verdict = _classify(name, args)
            if verdict == "plain":
                # invariant: a lookup captured into a variable feeds a kill only through taint.
                m = _SOURCE.search(_CAPTURE.sub(" ", line))
                if m:
                    return f"a kill whose pid comes from a port or name lookup ({m.group(0).strip()})", scripts
                if tainted is None:
                    tainted = _tainted_vars(text)
                fed = sorted({v.lower() for v in _VAR_REF.findall(" ".join(args))} & tainted)
                if fed:
                    return f"a kill whose pid comes from a port or name lookup (via ${fed[0]})", scripts
            elif verdict:
                return verdict, scripts
            script = _script_arg(name, raw, args) if line in script_lines else None
            if script:
                scripts.append(script)
    return None, scripts


#: Owned-runner stop route: never kill sinks. The Job calls count only on a name bound from a Job maker.
_OWNED_STOP_CALLS = frozenset({"run_contained", "run_contained_with_receipt", "spawn_in_capped_job"})
_OWNED_JOB_STOPS = frozenset({"TerminateJobObject", "CloseHandle"})
_OWNED_JOB_MAKERS = frozenset({"CreateJobObjectW", "create_capped_job"})
_PY_KILL_STRING = re.compile(r"taskkill|stop-process", re.I)
_PY_ACCUMULATE = frozenset({"append", "extend", "add", "insert", "update", "appendleft", "setdefault"})


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _target_keys(node: ast.AST) -> set[str]:
    """Names a binding target taints: a name, a dotted attribute, or the container of a subscript."""
    if isinstance(node, (ast.Tuple, ast.List)):
        return set().union(*(_target_keys(e) for e in node.elts)) if node.elts else set()
    if isinstance(node, ast.Starred):
        return _target_keys(node.value)
    if isinstance(node, ast.Subscript):
        return _target_keys(node.value)
    key = _dotted(node)
    return {key} if key else set()


def _call_name(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _marked_params(a: ast.arguments, call: ast.Call, looked_up: Callable[[ast.AST], bool], skip: int) -> set[str]:
    """Parameters a looked-up argument of `call` can bind to; `skip` counts leading ones filled by the receiver."""
    positional = [p.arg for p in [*a.posonlyargs, *a.args]]
    named = {p.arg for p in [*a.args, *a.kwonlyargs]}
    rest = {a.vararg.arg} if a.vararg else set()
    extra = {a.kwarg.arg} if a.kwarg else set()
    out: set[str] = set()
    star: int | None = None
    for i, arg in enumerate(call.args):
        if star is None and isinstance(arg, ast.Starred):
            star = i
        if not looked_up(arg):
            continue
        if star is not None:
            out |= set(positional[star + skip:]) | rest
        elif i + skip < len(positional):
            out.add(positional[i + skip])
        else:
            out |= rest
    for k in call.keywords:
        if not looked_up(k.value):
            continue
        if k.arg is None:
            out |= set(positional) | named | extra
        else:
            out |= {k.arg} if k.arg in named else extra
    return out


def _argument_for(a: ast.arguments, call: ast.Call, name: str) -> ast.AST | None:
    """The argument `call` binds to parameter `name`; None when omitted or hidden behind a star."""
    positional = [p.arg for p in [*a.posonlyargs, *a.args]]
    if name in positional:
        i = positional.index(name)
        if i < len(call.args):
            return None if any(isinstance(x, ast.Starred) for x in call.args[:i + 1]) else call.args[i]
    if any(p.arg == name for p in [*a.args, *a.kwonlyargs]):
        return next((k.value for k in call.keywords if k.arg == name), None)
    return None


def _is_kill_site(node: ast.AST) -> bool:
    """A node `_python_taint_verdict` may judge: `.kill(...)`, `.killpg(...)`, `.terminate(...)` or a string naming a kill command."""
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Attribute) and node.func.attr in ("kill", "killpg", "terminate")
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(_PY_KILL_STRING.search(node.value))


def _names_a_lookup(node: ast.AST) -> bool:
    """True when a name or literal of `node` itself matches `_SOURCE`: without one in it, no expression's source text can."""
    if isinstance(node, ast.Attribute) and node.attr.lower().endswith("connections"):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes)) and bool(
            _SOURCE.search(str(node.value)) or _SOURCE.search(repr(node.value)))
    return any(isinstance(value, str) and _SOURCE.search(value) for _, value in ast.iter_fields(node))


def _python_taint_verdict(tree: ast.AST) -> str | None:
    """Deny label when a port, name or process-table lookup flows into a kill sink, else None.

    Taint follows assignment, loop and comprehension binding, attribute and subscript reads, a
    user function's return (so `os.kill(pids()[0], 9)` still denies) and an argument into the local
    function parameter it binds to. A lookup that only feeds a print, and a stop through the owned
    runner route (`_OWNED_STOP_CALLS`), is not target selection. A parameter is the script's own
    Popen handle only when every visible call site passes one.
    """
    nodes = list(ast.walk(tree))
    if not any(_is_kill_site(n) for n in nodes):
        return None
    lookups = [n for n in nodes if _names_a_lookup(n)]
    if not lookups:
        return None
    parents: dict[int, ast.AST] = {}
    for n in nodes:
        for c in ast.iter_child_nodes(n):
            parents[id(c)] = n
    # Only a node on the way up from a lookup can hold one in its text; unparsing every node took over a second.
    may_name: set[int] = set()
    for n in lookups:
        up: ast.AST | None = n
        while up is not None and id(up) not in may_name:
            may_name.add(id(up))
            up = parents.get(id(up))
    funcs: dict[str, ast.AST] = {}
    defs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for n in nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[n.name] = n
            defs.setdefault(n.name, []).append(n)
        elif isinstance(n, ast.Assign) and isinstance(n.value, ast.Lambda):
            for t in n.targets:
                for key in _target_keys(t):
                    funcs[key.rsplit(".", 1)[-1]] = n.value
    owned_jobs: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) \
                and _call_name(n.value) in _OWNED_JOB_MAKERS:
            for t in n.targets:
                owned_jobs |= _target_keys(t)

    tainted: set[str] = set()
    tainted_funcs: set[str] = set()
    unparsed: dict[int, str] = {}

    def text_of(node: ast.AST) -> str:
        key = id(node)
        if key not in unparsed:
            unparsed[key] = ast.unparse(node)
        return unparsed[key]

    def refs(node: ast.AST) -> set[str]:
        out: set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, (ast.Name, ast.Attribute)):
                key = _dotted(sub)
                if key:
                    out.add(key)
        return out

    def is_tainted(node: ast.AST | None) -> bool:
        if node is None:
            return False
        if id(node) in may_name and _SOURCE.search(text_of(node)):
            return True
        if tainted and refs(node) & tainted:
            return True
        return bool(tainted_funcs) and any(
            isinstance(s, ast.Call) and _call_name(s) in tainted_funcs for s in ast.walk(node))

    def taint(keys: set[str]) -> bool:
        new = keys - tainted
        tainted.update(new)
        return bool(new)

    def in_class(fn: ast.AST) -> bool:
        cur = parents.get(id(fn))
        while cur is not None and not isinstance(cur, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = parents.get(id(cur))
        return isinstance(cur, ast.ClassDef)

    def call_params(call: ast.Call) -> set[str]:
        """Parameter names, over every local def of the callee's name, that a looked-up argument reaches."""
        out: set[str] = set()
        for fn in defs.get(_call_name(call) or "", []):
            a = fn.args
            # A decorator may reorder arguments, so no binding can be told.
            if any(_dotted(d) not in ("staticmethod", "classmethod") for d in fn.decorator_list):
                if any(is_tainted(x) for x in [*call.args, *(k.value for k in call.keywords)]):
                    out |= {p.arg for p in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg] if p}
                continue
            out |= _marked_params(a, call, is_tainted, 0)
            if isinstance(call.func, ast.Attribute) and in_class(fn):
                out |= _marked_params(a, call, is_tainted, 1)
        return out

    changed = True
    while changed:
        changed = False
        for n in nodes:
            if isinstance(n, ast.Assign) and is_tainted(n.value):
                for t in n.targets:
                    changed |= taint(_target_keys(t))
            elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)) and is_tainted(n.value):
                changed |= taint(_target_keys(n.target))
            elif isinstance(n, ast.AugAssign) and is_tainted(n.value):
                changed |= taint(_target_keys(n.target))
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and is_tainted(n.iter):
                changed |= taint(_target_keys(n.target))
            elif isinstance(n, ast.withitem) and n.optional_vars is not None and is_tainted(n.context_expr):
                changed |= taint(_target_keys(n.optional_vars))
            elif isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in _PY_ACCUMULATE \
                        and any(is_tainted(a) for a in [*n.args, *(k.value for k in n.keywords)]):
                    changed |= taint(_target_keys(f.value))
                changed |= taint(call_params(n))
        for name, fn in funcs.items():
            if name in tainted_funcs:
                continue
            if isinstance(fn, ast.Lambda):
                hit = is_tainted(fn.body)
            else:
                returns = any((isinstance(s, ast.Return) and s.value is not None)
                              or isinstance(s, (ast.Yield, ast.YieldFrom)) for s in ast.walk(fn))
                hit = returns and any(is_tainted(s) for s in ast.walk(fn) if isinstance(s, ast.expr))
            if hit:
                tainted_funcs.add(name)
                changed = True

    def owned_stop(call: ast.Call) -> bool:
        name = _call_name(call)
        if name in _OWNED_STOP_CALLS:
            return True
        return name in _OWNED_JOB_STOPS and bool(call.args) and _dotted(call.args[0]) in owned_jobs

    def sink_args(call: ast.Call) -> list[ast.AST]:
        f = call.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os" \
                and f.attr in ("kill", "killpg"):
            return [call.args[0]] if call.args else [call]
        if isinstance(f, ast.Attribute) and f.attr in ("kill", "terminate") and not call.args:
            return [f.value]
        return []

    def label(node: ast.AST) -> str:
        src = _SOURCE.search(text_of(node))
        if src is None:
            wanted = refs(node) & tainted
            for n in nodes:
                value = getattr(n, "value", None)
                targets = [*getattr(n, "targets", []), getattr(n, "target", None)]
                if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and value is not None \
                        and any(t is not None and _target_keys(t) & wanted for t in targets):
                    src = _SOURCE.search(text_of(value))
                    if src:
                        break
        src = src or _SOURCE.search(text_of(tree))
        word = src.group(0).strip() if src else "lookup"
        return f"a kill whose pid comes from a port or name lookup ({word})"

    scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)
    bindings_cache: dict[int, dict[str, list[bool]]] = {}
    handle_params: set[tuple[int, str]] = set()

    def scope_of(node: ast.AST) -> ast.AST:
        cur = parents.get(id(node))
        while cur is not None and not isinstance(cur, scope_types):
            cur = parents.get(id(cur))
        return cur if cur is not None else tree

    def bindings(scope: ast.AST) -> dict[str, list[bool]]:
        """Per bound key in `scope` (nested defs excluded): True for each binding that is a Popen call."""
        got = bindings_cache.get(id(scope))
        if got is not None:
            return got
        out: dict[str, list[bool]] = {}
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = scope.args
            for p in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
                if p is not None:
                    out.setdefault(p.arg, []).append((id(scope), p.arg) in handle_params)
        todo = list(ast.iter_child_nodes(scope))
        while todo:
            n = todo.pop()
            if isinstance(n, scope_types):
                continue
            todo.extend(ast.iter_child_nodes(n))
            if isinstance(n, ast.Assign):
                popen = isinstance(n.value, ast.Call) and _call_name(n.value) == "Popen"
                for t in n.targets:
                    for key in _target_keys(t):
                        out.setdefault(key, []).append(popen and isinstance(t, (ast.Name, ast.Attribute)))
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                val = n.value if isinstance(n, ast.AnnAssign) else None
                popen = isinstance(val, ast.Call) and _call_name(val) == "Popen"
                for key in _target_keys(n.target):
                    out.setdefault(key, []).append(popen)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                for key in _target_keys(n.target):
                    out.setdefault(key, []).append(False)
            elif isinstance(n, ast.withitem) and n.optional_vars is not None:
                popen = isinstance(n.context_expr, ast.Call) and _call_name(n.context_expr) == "Popen"
                for key in _target_keys(n.optional_vars):
                    out.setdefault(key, []).append(popen)
        bindings_cache[id(scope)] = out
        return out

    def popen_bound(key: str, at: ast.AST) -> bool:
        """True when `key` is bound only from Popen calls in the scope of `at`, or file-wide for a dotted key."""
        local = bindings(scope_of(at)).get(key)
        if local:
            return all(local)
        if "." not in key:
            return False
        seen: list[bool] = []
        for s in [tree, *(n for n in nodes if isinstance(n, scope_types))]:
            seen.extend(bindings(s).get(key, []))
        return bool(seen) and all(seen)

    def own_handle(arg: ast.AST, at: ast.AST) -> bool:
        """The kill target is a Popen-bound handle or its .pid (through str()/int()), with no lookup in it."""
        while isinstance(arg, ast.Call) and _call_name(arg) in ("str", "int") and len(arg.args) == 1:
            arg = arg.args[0]
        if _SOURCE.search(text_of(arg)):
            return False
        if isinstance(arg, ast.Attribute) and arg.attr == "pid":
            arg = arg.value
        key = _dotted(arg)
        return key is not None and popen_bound(key, at)

    def own_taskkill(site: ast.AST) -> bool:
        """A taskkill call whose every .pid operand is a Popen-bound handle's and that holds no lookup."""
        if _SOURCE.search(text_of(site)):
            return False
        pids = [s for s in ast.walk(site) if isinstance(s, ast.Attribute) and s.attr == "pid"]
        return bool(pids) and all(own_handle(p, site) for p in pids)

    def prove_handle_params() -> None:
        """Fill `handle_params`: parameters that every visible call site binds to a Popen-bound handle."""
        sites: dict[str, list[ast.Call]] = {}
        callees: set[int] = set()
        modules: set[str] = set()
        for n in nodes:
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                sites.setdefault(n.func.id, []).append(n)
                callees.add(id(n.func))
            elif isinstance(n, ast.Import):
                modules.update((i.asname or i.name).split(".")[0] for i in n.names)
        # Any other mention of a name may hand the function to a caller this walk cannot see.
        as_value: set[str] = set()
        for n in nodes:
            if isinstance(n, ast.Name) and id(n) not in callees:
                as_value.add(n.id)
            elif isinstance(n, ast.Attribute) and (_dotted(n) or "").split(".")[0] not in modules:
                as_value.add(n.attr)

        def outside(site: ast.AST, fn: ast.AST) -> bool:
            cur: ast.AST | None = site
            while cur is not None and cur is not fn:
                cur = parents.get(id(cur))
            return cur is None

        candidates: dict[tuple[int, str], tuple[ast.arguments, list[ast.Call]]] = {}
        for name, group in defs.items():
            fn, calls = group[0], sites.get(name, [])
            if len(group) > 1 or name in as_value or fn.decorator_list or in_class(fn) \
                    or not any(outside(c, fn) for c in calls):
                continue
            rebound = {x for s in ast.walk(fn) if isinstance(s, ast.Nonlocal) for x in s.names}
            rebound |= {s.name for s in ast.walk(fn) if isinstance(s, (ast.MatchAs, ast.MatchStar)) and s.name}
            rebound |= {s.rest for s in ast.walk(fn) if isinstance(s, ast.MatchMapping) and s.rest}
            for p in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
                if p.arg not in rebound:
                    candidates[(id(fn), p.arg)] = (fn.args, calls)

        def passes(key: tuple[int, str], call: ast.Call) -> bool:
            arg = _argument_for(candidates[key][0], call, key[1])
            name = None if arg is None else _dotted(arg)
            return name is not None and popen_bound(name, call)

        def assume(keys: set[tuple[int, str]]) -> None:
            handle_params.clear()
            handle_params.update(keys)
            bindings_cache.clear()

        live = set(candidates)
        while True:
            assume(live)
            kept = {k for k in live if all(passes(k, c) for c in candidates[k][1])}
            if kept == live:
                # A cycle of functions passing a parameter round proves nothing without a real handle.
                grounded: set[tuple[int, str]] = set()
                while True:
                    assume(grounded)
                    more = {k for k in live if any(passes(k, c) for c in candidates[k][1])}
                    if more <= grounded:
                        break
                    grounded = grounded | more
                if grounded == live:
                    break
                kept = grounded
            live = kept
        assume(live)

    prove_handle_params()
    for n in nodes:
        if isinstance(n, ast.Call) and not owned_stop(n):
            for arg in sink_args(n):
                if is_tainted(arg) and not own_handle(arg, n):
                    return label(arg)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and _PY_KILL_STRING.search(n.value):
            site: ast.AST | None = parents.get(id(n))
            while site is not None and not isinstance(
                    site, (ast.Call, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Return, ast.Expr)):
                if isinstance(site, ast.stmt):
                    site = None
                    break
                site = parents.get(id(site))
            if isinstance(site, ast.Call) and owned_stop(site):
                continue
            if site is not None and not isinstance(site, ast.Call):
                site = getattr(site, "value", None)
            if site is not None and is_tainted(site) and not own_taskkill(site):
                return label(site)
    return None


def _parses(text: str) -> bool:
    try:
        ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return True


@functools.lru_cache(maxsize=16)
def _scan_python(text: str) -> str | None:
    for m in re.finditer(r"taskkill", text, re.I):
        rest = text[m.end():m.end() + 300].split("\n", 1)[0]
        # Trap: `/T /PID <child>.pid` reaps the script's own Popen; the taint walk below decides it
        # by where the pid comes from. Text that does not parse keeps the conservative file-wide rule.
        if _PY_TREE.search(rest) and not (_PY_OWN_PID.search(rest) and _parses(text)):
            return _TREE_LABEL
        if _PY_NAME.search(rest):
            return "taskkill selecting by image name or filter"
    m = _PY_NAMED.search(text)
    if m:
        return _NAME_LABEL
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        if _PY_SINK.search(text):
            src = _SOURCE.search(text)
            if src:
                return f"a kill whose pid comes from a port or name lookup ({src.group(0).strip()})"
        return None
    try:
        return _python_taint_verdict(tree)
    except RecursionError:
        src = _SOURCE.search(text)
        if src and _PY_SINK.search(text):
            return f"a kill whose pid comes from a port or name lookup ({src.group(0).strip()})"
        return None


def _norm(path: str) -> str:
    p = path.replace("\\", "/")
    if os.name == "nt":
        m = re.match(r"^/([A-Za-z])(/.*)?$", p)
        if m:
            p = f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return p


def _read_recent(path: str, cwd: str) -> str | None:
    """File text when `path` is a small regular file written within the session window."""
    if "$" in path or "`" in path or any(c in path for c in "*?["):
        return None
    try:
        p = _norm(path)
        if p == "~" or p.startswith("~/"):
            p = os.path.expanduser(p)
        if not os.path.isabs(p):
            p = os.path.join(_norm(cwd), p)
        st = os.stat(p)
        if st.st_size > _SCRIPT_MAX_BYTES or time.time() - st.st_mtime > _SCRIPT_WINDOW_S:
            return None
        with open(p, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


_HELP_ARGS = {"-h", "--help", "-?", "/?"}
_STEP_FLAG = re.compile(r"^--?(?:step|command|cmd|action|stage)(?:=(.+))?$", re.I)


def _step_name(argv: list[str]) -> str | None:
    for i, a in enumerate(argv):
        m = _STEP_FLAG.match(a)
        if m:
            if m.group(1):
                return m.group(1)
            return argv[i + 1] if i + 1 < len(argv) else None
    return None


def _step_scope(body: str, step: str) -> str | None:
    """Source a `--step` run reaches (module level, step function, callees); None scans the whole file."""
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        return None
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    want = re.sub(r"\W+", "_", step).strip("_").lower()
    roots = [n for n in funcs if want and want in n.lower() and n.lower() != "main"]
    if not roots:
        return None
    reached: set[str] = set()
    todo = list(roots)
    while todo:
        fn = todo.pop()
        if fn in reached:
            continue
        reached.add(fn)
        for node in ast.walk(funcs[fn]):
            if isinstance(node, ast.Name) and node.id in funcs:
                todo.append(node.id)
            elif isinstance(node, ast.Attribute) and node.attr in funcs:
                todo.append(node.attr)
    parts = [ast.get_source_segment(body, funcs[n]) or "" for n in sorted(reached)]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        parts.append(ast.get_source_segment(body, node) or "")
    return "\n".join(parts)


def _scan_script(path: str, body: str, argv: list[str]) -> str | None:
    """Deny label for a script run, judged on the argv that reaches its kill path."""
    if any(a in _HELP_ARGS for a in argv):
        return None
    if not path.lower().endswith(".py"):
        return _scan_shell(body)[0]
    step = _step_name(argv)
    scoped = _step_scope(body, step) if step else None
    return _scan_python(body if scoped is None else scoped)


def _decide(command: str, cwd: str) -> tuple[str, str] | None:
    """(label, where) for a denied command, or None. `where` names the script when the hit is in one."""
    label, scripts = _scan_shell(command)
    if label:
        return label, ""
    for path, argv in scripts[:4]:
        body = _read_recent(path, cwd)
        if body is None:
            continue
        hit = _scan_script(path, body, argv)
        if hit:
            return hit, re.split(r"[\\/]", path)[-1]
    return None


def _deny_record(label: str, where: str) -> Any:
    from coordinator_core.bash_guards._rewrite_support import _deny_record as _build
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    place = f" in script {where}" if where else ""
    offer = "coordinator-invoke proc.stop_own_child '{\"pid\":<pid>}'"
    text = (
        f"BLOCKED: {label}{place} can reach other sessions' jobs. {ANCHOR}. "
        f"Instead: `{offer}` (your own process tree)."
    )
    return _build(
        GUARD_NAME,
        text,
        em_text=text,
        members=(
            AdaptableOffer(
                template=offer,
                what_to_adapt="<pid>, a pid recorded at spawn (`$!`, `Start-Process -PassThru`, Popen `.pid`)",
            ),
        ),
        override_env=OVERRIDE_ENV,
    )


def check(payload: Dict[str, Any]) -> Any:
    """The chain verdict for one PreToolUse payload: a deny record, or None to allow."""
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not _PREFILTER.search(command):
        return None
    if _override(OVERRIDE_ENV, payload=payload):
        return None
    cwd = payload.get("cwd")
    hit = _decide(command, cwd if isinstance(cwd, str) and cwd else request_cwd.current())
    if not hit:
        return None
    if gem_standing(payload):
        return None
    return _deny_record(*hit)
