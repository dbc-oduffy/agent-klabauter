"""Advises an EM main-session Bash write to a product code path, and feeds each such write to the XS lane budget verdict.

Advisory only: a recoverable write is never refused, so every deny the hand-write check
(`_em_write_budget.hand_write_deny`), the advised-lane check or the budget verdict yields is
rewritten to a context-only advisory carrying the same text. Subagent and inside-engine worker
payloads are never touched; session scratchpad, temp dir and `paths.scratch_root` are not product
paths. The same verdict the Edit/Write hook asks (`_em_write_budget.shell_write_budget`) counts a
heredoc, `tee`, `sed -i`, `cp` or interpreter-body write against the lane exactly as an Edit
would be. A literal `cat`/`tee` heredoc body is projected in memory; any other shape is "not
projectable". Each verdict is appended to `guard_advisory_counter` under `xs-lane-shell-write`.
No subprocess. Fail-open on a crash (DR-402).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.bash_guards._shell_write_projection import ShellWrite

_PREFILTER_TOKENS = (">", "tee", "<<", "-c", "sed", "cp", "mv")
_NOT_PROJECTABLE = "shell write not projectable"
_GUARD_NAME = "xs-lane-shell-write"


def _log(session_id: str, cwd: str) -> None:
    """One advisory-counter record; a failed write never reaches the caller."""
    try:
        from coordinator_core.guard_advisory_counter import record_advisory_fire

        record_advisory_fire(_GUARD_NAME, session_id, cwd or None)
    except Exception:  # noqa: BLE001 -- telemetry must never turn a guard into a crash
        return


def verdict(
    cmd: str, session_id: str, cwd: str, payload: Optional[Dict[str, Any]] = None, _hard: Optional[list] = None
) -> Optional[Dict[str, Any]]:
    """The first lane-verdict advisory envelope over the command's product write targets, or None;
    never a deny. Each target is evaluated and the first advisory is logged, exactly as `check`
    does; a caller that forwards the envelope (the cold host chain) reads it here. `_hard` is kept for
    caller compatibility and is never filled. Fail-open: None."""
    if not cmd or not (any(tok in cmd for tok in _PREFILTER_TOKENS) or _interpreter_body_write(cmd)):
        return None
    try:
        if is_steering_or_read_only(cmd):
            return None
        from coordinator_core.warp_live import listing_scope

        with listing_scope():
            return _check(cmd, session_id, cwd, payload or {})
    except Exception:  # noqa: BLE001 -- fail-open: the Edit/Write hook is the hard gate
        return None


def check(cmd: str, session_id: str, cwd: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    """Evaluate write targets at PreToolUse, log the first advisory and return None."""
    verdict(cmd, session_id, cwd, payload)
    return None


def _advisory(envelope: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """`envelope` with a deny verdict rewritten to a context-only advisory carrying the same text; any
    other envelope (an advisory already) passes through. No recoverable shell write is refused."""
    if not isinstance(envelope, dict):
        return envelope
    inner = envelope.get("hookSpecificOutput")
    body = inner if isinstance(inner, dict) else envelope
    if (body.get("permissionDecision") or body.get("decision")) != "deny":
        return envelope
    from coordinator_core._hook_envelope import context_only

    text = str(body.get("permissionDecisionReason") or body.get("reason") or "")
    return context_only("PreToolUse", text.replace(" Denied. ", " ", 1))


_INTERPRETER_RE = re.compile(
    r"(?:^|[\s;&|(`])(?:[^\s;&|()]*/)?(?:python[0-9.]*|py|node|nodejs|ruby|perl|php|bash|sh|zsh|deno|bun)(?=\s)"
)
_BODY_WRITE_RE = re.compile(
    r"open\s*\([^)]*,\s*(?:mode\s*=\s*)?['\"][rwxabt+]*[wax+][rwxabt+]*['\"]|write|append|unlink|rename|copy|shutil|File\.|\.dump|truncate|\bsed\s+-i"
)
_PY_BODY_WRITE_RE = re.compile(
    r"\bopen\s*\((?:[^()]|\([^()]*\))*?,\s*(?:mode\s*=\s*)?['\"][rwxabt+]*[wax+][rwxabt+]*['\"]"
    r"|\.(?:write|writelines|write_text|write_bytes|unlink|truncate|dump|touch|mkdir|rmdir|rename)\s*\("
    r"|\bos\.(?:remove|unlink|rename|replace|rmdir|removedirs|makedirs|mkdir|truncate|system|popen)\s*\("
    r"|\bos\.open\s*\(|\.open\s*\(\s*['\"][rwxabt+]*[wax+][rwxabt+]*['\"]|\bsubprocess\b"
    r"|\bshutil\b|\bsed\s+-i"
)
_GIT_GREP_PAGER_RE = re.compile(r"^(?:-O|--open-files-in-pager)")
_PYTHON_RE = re.compile(r"(?:[^\s;&|()]*/)?(?:python[0-9.]*|py)")
_BODY_FLAG_LETTERS = frozenset("ceECs")


def _body_write_marker(cmd: str, interpreter: str) -> bool:
    """The write marker of `interpreter`'s body in `cmd`: call-shaped for python (a bare word such as
    a `write_ok` key is data), the broad word list for every other interpreter."""
    pattern = _PY_BODY_WRITE_RE if _PYTHON_RE.fullmatch(interpreter) else _BODY_WRITE_RE
    return pattern.search(cmd) is not None


_HEREDOC_TAG_RE = re.compile(r"""<<-?[ \t]*(['"]?)(\w+)\1""")


def _skip_heredoc_bodies(cmd: str, at: int, tags: List[str], flags: List[bool]) -> int:
    """Mark each pending heredoc body as data (apostrophes in prose open no quote) and return the
    offset just past its terminator line; `tags` is consumed."""
    while tags:
        tag = tags.pop(0)
        while at < len(cmd):
            end = cmd.find("\n", at)
            end = len(cmd) if end < 0 else end
            line = cmd[at:end]
            for k in range(at, min(end + 1, len(cmd))):
                flags[k] = True
            at = end + 1
            if line.strip() == tag:
                break
    return at


def _quoted_offsets(cmd: str) -> Optional[List[bool]]:
    """Per-character flag: True where `cmd[i]` sits inside a single- or double-quoted span. None when
    a quote is left open, so the caller treats the whole text as unquoted rather than guess."""
    flags = [False] * len(cmd)
    quote = ""
    pending: List[str] = []
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if not quote and c == "\n" and pending:
            i = _skip_heredoc_bodies(cmd, i + 1, pending, flags)
            continue
        if not quote and cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            hm = _HEREDOC_TAG_RE.match(cmd, i)
            if hm:
                pending.append(hm.group(2))
        if quote:
            flags[i] = True
            if c == "\\" and quote == '"' and i + 1 < len(cmd):
                flags[i + 1] = True
                i += 1
            elif c == quote:
                quote = ""
        elif c == "\\":
            i += 1
        elif c in "'\"":
            quote = c
            flags[i] = True
        i += 1
    return None if quote else flags


def _interpreter_body_write(cmd: str) -> bool:
    """True when an interpreter is fed its program by stdin or heredoc (`-`, `-s`) or inline
    (`-c`, `-e`) and the text carries a write marker: such a body can write any path it names.
    An interpreter name inside a quoted argument of another command is data, never a body."""
    if not _BODY_WRITE_RE.search(cmd):
        return False
    quoted = _quoted_offsets(cmd)
    for m in _INTERPRETER_RE.finditer(cmd):
        name_at = m.start() + len(m.group(0)) - len(m.group(0).lstrip(" \t\n;&|(`"))
        if quoted is not None and quoted[name_at]:
            continue
        interpreter = m.group(0).lstrip(" \t\n;&|(`")
        for tok in cmd[m.end():].split(None, 6)[:6]:
            if tok == "-":
                if _body_write_marker(cmd, interpreter):
                    return True
                break
            if not tok.startswith("-"):
                break
            if tok == "--eval" or (not tok.startswith("--") and _BODY_FLAG_LETTERS.intersection(tok[1:])):
                if _body_write_marker(cmd[m.end():], interpreter):
                    return True
                break
    return False


_REDIRECT_TARGET_RE = re.compile(r"(?<![<>])(?:&>>?|\d*>\|?|\d*>>)\s*(?!&)([^\s;&|<>()]+)")
_TOKEN_REDIRECT_RE = re.compile(r"(?<![<>])(?:&>>?|\d*>>|\d*>\|?)(?!&)([^\s;&|<>()]*)")
_SEPARATOR_TOKEN_RE = re.compile(r"[;&|]+")
_SPAN_OPEN, _SPAN_CLOSE = "", ""
_SPAN_RE = re.compile(f"{_SPAN_OPEN}(\\d+){_SPAN_CLOSE}")

_STEERING_PROGRAMS = frozenset({"coordinator-invoke", "unimatrix-send"})
_READ_PROGRAMS = frozenset({"ls", "cat", "grep", "rg", "head", "tail", "wc", "cd", "pwd", "echo", "sleep"})
_SYSTEMCTL_QUERY_VERBS = frozenset(
    {"show", "status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files", "cat"}
)
_SYSTEMCTL_VALUE_FLAGS = frozenset({"-p", "--property", "-t", "--type", "-n", "--lines", "-o", "--output", "-H", "--host", "-M", "--machine", "--state", "-s", "--signal", "--job-mode"})
_GIT_READ_SUBCOMMANDS = frozenset({"show", "log", "diff", "status", "grep", "ls-files", "rev-parse", "blame", "cat-file", "ls-tree"})
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _shell_view(cmd: str, heredoc_bodies_are_data: bool = True) -> Optional[Tuple[List[str], List[str]]]:
    """`(tokens, spans)` for `cmd`: the shared tokenizer's tokens over `cmd` with every heredoc body
    dropped and every quoted span swapped for an opaque marker word, so a quoted `<` or `>` and a
    heredoc body are data and only an unquoted operator is left to read as a redirect. `spans` holds
    the original quoted text each marker stands for (`_restore`). None when the command does not
    tokenize (an unterminated quote, past the tokenizer ceiling)."""
    from coordinator_core.bash_guards._command_tokenizer import tokenize_full_command

    out: List[str] = []
    spans: List[str] = []
    pending: List[str] = []
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\n" and pending:
            out.append("\n")
            i += 1
            while pending and i < n:
                end = cmd.find("\n", i)
                end = n if end < 0 else end
                if cmd[i:end].strip() == pending[0]:
                    pending.pop(0)
                i = end + 1 if end < n else n
            continue
        if c == "\\" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            j = i + 1
            while j < n and cmd[j] != c:
                j += 2 if (c == '"' and cmd[j] == "\\") else 1
            if j >= n:
                return None
            spans.append(cmd[i:j + 1])
            out.append(f"{_SPAN_OPEN}{len(spans) - 1}{_SPAN_CLOSE}")
            i = j + 1
            continue
        if cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        m = _HEREDOC_RE.match(cmd, i) if c == "<" else None
        if m:
            if heredoc_bodies_are_data:
                pending.append(m.group(2))
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(c)
        i += 1
    from coordinator_core.bash_guards._write_bump_sink_shapes import _host_is_windows

    tokens = tokenize_full_command("".join(out), preserve_windows_backslashes=_host_is_windows())
    return None if tokens is None else (tokens, spans)


def _restore(word: str, spans: List[str]) -> str:
    """`word` with each quoted-span marker replaced by the original quoted text."""
    return _SPAN_RE.sub(lambda m: spans[int(m.group(1))], word)


def _segments(tokens: List[str], spans: List[str]) -> List[Tuple[List[str], List[str]]]:
    """One `(words, redirect_targets)` per simple command: the tokenizer's control-operator tokens
    split the segments, and an unquoted redirect operator token (or one glued to a word, as in
    `echo x>f`) moves its target out of the words. A duplication such as `2>&1` names no target."""
    out: List[Tuple[List[str], List[str]]] = []
    words: List[str] = []
    targets: List[str] = []
    k = 0
    while k <= len(tokens):
        tok = tokens[k] if k < len(tokens) else None
        if tok is None or _SEPARATOR_TOKEN_RE.fullmatch(tok):
            if words or targets:
                out.append((words, targets))
            words, targets = [], []
            k += 1
            continue
        matches = list(_TOKEN_REDIRECT_RE.finditer(tok))
        if not matches:
            words.append(_restore(tok, spans))
            k += 1
            continue
        for m in matches:
            target = m.group(1)
            if not target and m is matches[-1] and k + 1 < len(tokens) and not _SEPARATOR_TOKEN_RE.fullmatch(tokens[k + 1]):
                k += 1
                target = tokens[k]
            if target:
                targets.append(_restore(target, spans).strip("'\""))
        k += 1
    return out


def redirect_targets(cmd: str, heredoc_bodies_are_data: bool = False) -> List[str]:
    """Every file an unquoted redirect operator of `cmd` writes. A quoted `>` names none; a heredoc
    body is read as shell (an interpreter fed `bash -s <<EOF` can run it) unless
    `heredoc_bodies_are_data`. A command that does not tokenize falls back to the raw-text pattern,
    which over-reports."""
    view = _shell_view(cmd, heredoc_bodies_are_data)
    if view is None:
        return [m.group(1).strip("'\"") for m in _REDIRECT_TARGET_RE.finditer(cmd)]
    return [t for _, targets in _segments(*view) for t in targets]


def _program_admitted(raw: List[str]) -> bool:
    """One simple command: a steering program, a read-only program, a read-only git subcommand, or a
    `python -c` whose body carries no write marker."""
    idx = 0
    while idx < len(raw) and _ENV_ASSIGN_RE.match(raw[idx]):
        idx += 1
    if idx >= len(raw):
        return False
    prog = os.path.basename(raw[idx].strip("'\"").replace("\\", "/"))
    if prog.lower().endswith(".exe"):
        prog = prog[:-4]
    if prog in _STEERING_PROGRAMS or prog in _READ_PROGRAMS:
        return True
    rest = raw[idx + 1:]
    if re.fullmatch(r"python[0-9.]*|py", prog) and rest:
        head = os.path.basename(rest[0].strip("'\"").replace("\\", "/"))
        if head == "coordinator-invoke.py":
            return True
        if rest[0] == "-m" and len(rest) > 1 and rest[1] == "coordinator_core.invoke":
            return True
    if prog == "git":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in ("-C", "-c") else 1
        if k >= len(rest) or rest[k].strip("'\"") not in _GIT_READ_SUBCOMMANDS:
            return False
        if rest[k].strip("'\"") == "grep" and any(_GIT_GREP_PAGER_RE.match(w.strip("'\"")) for w in rest[k + 1:]):
            return False
        return True
    if prog == "systemctl":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in _SYSTEMCTL_VALUE_FLAGS else 1
        return k < len(rest) and rest[k].strip("'\"") in _SYSTEMCTL_QUERY_VERBS
    if re.fullmatch(r"python[0-9.]*|py", prog):
        for k, w in enumerate(rest):
            if w == "-c" and k + 1 < len(rest):
                return not _PY_BODY_WRITE_RE.search(rest[k + 1])
            if not w.startswith("-"):
                return False
    return False


def _inner_commands(text: str) -> Optional[List[str]]:
    """The command text of every `$(...)` and backtick substitution in `text`; None when one is
    unterminated."""
    out: List[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += (text[j] == "(") - (text[j] == ")")
                j += 1
            if depth:
                return None
            out.append(text[i + 2:j - 1])
            i = j
        elif text[i] == "`":
            j = text.find("`", i + 1)
            if j < 0:
                return None
            out.append(text[i + 1:j])
            i = j + 1
        else:
            i += 1
    return out


def _substitutions_read_only(tokens: List[str], spans: List[str]) -> bool:
    """True when every command substitution outside single quotes is itself a steering or read-only
    command (no redirect, no write). A single-quoted span is data and holds none."""
    text = _SPAN_RE.sub(
        lambda m: "''" if spans[int(m.group(1))].startswith("'") else spans[int(m.group(1))], " ".join(tokens)
    )
    if "$(" not in text and "`" not in text:
        return True
    inner = _inner_commands(text)
    return inner is not None and all(is_steering_or_read_only(c) for c in inner)


def is_steering_or_read_only(cmd: str) -> bool:
    """True when every simple command is a steering op (`coordinator-invoke`, `unimatrix-send`) or a
    read-only command (ls, cat, grep, git show/log/diff/status/grep, a `python -c` that only reads),
    with no redirect to a file; a command substitution counts only when it is itself such a command.
    Quoted text and heredoc bodies are data."""
    view = _shell_view(cmd)
    if view is None:
        return False
    tokens, spans = view
    if not _substitutions_read_only(tokens, spans):
        return False
    saw = False
    for words, targets in _segments(tokens, spans):
        if any(t != "/dev/null" for t in targets):
            return False
        if not words:
            continue
        if not _program_admitted(words):
            return False
        saw = True
    return saw


_PATH_TOKEN_SPLIT_RE = re.compile(r"[\s'\"()|;&=,{}]+")
_URL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


_NOT_A_PATH_CHAR_RE = re.compile(r"[<>+!]")
_STRING_LITERAL_RE = re.compile(r"""(['"])((?:\\.|(?!\1)[^\\\n])*)\1""")


_PY_WRITE_MODE_RE = re.compile(r"[wax+]")
_PY_OPEN_FUNCS = frozenset({"open", "io.open", "codecs.open"})
_PY_PATH_CTORS = frozenset({"Path", "PurePath", "pathlib.Path", "pathlib.PurePath"})
_PY_PATH_WRITE_METHODS = frozenset(
    {"write_text", "write_bytes", "touch", "unlink", "mkdir", "rmdir", "rename", "replace"}
)
_PY_DEST_FUNCS = frozenset(
    {"shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.copytree", "shutil.copymode", "shutil.move"}
)
_PY_TWO_PATH_FUNCS = frozenset({"os.rename", "os.replace"})
_PY_REMOVE_FUNCS = frozenset(
    {"os.remove", "os.unlink", "os.rmdir", "shutil.rmtree", "os.makedirs", "os.mkdir", "os.removedirs", "os.chmod"}
)
_PY_SPAWN_FUNCS = frozenset(
    {
        "os.system", "os.popen", "subprocess.run", "subprocess.call", "subprocess.check_call",
        "subprocess.check_output", "subprocess.Popen",
    }
)
_PY_SPAWN_MUTATORS = frozenset(
    {"cp", "mv", "rm", "mkdir", "rmdir", "touch", "tee", "install", "ln", "rsync", "dd", "truncate", "sed", "chmod",
     "sh", "bash", "zsh", "cmd", "powershell", "pwsh", "python", "python3", "perl", "node"}
)
_PY_SPAWN_CONTEXT_KWARGS = frozenset({"cwd", "env"})
_PY_TEMP_FUNCS = frozenset(
    {
        "tempfile.mkdtemp", "tempfile.mkstemp", "tempfile.mktemp", "tempfile.gettempdir",
        "tempfile.TemporaryDirectory", "tempfile.NamedTemporaryFile", "tempfile.TemporaryFile",
        "tempfile.SpooledTemporaryFile",
    }
)


_GIT_WORKTREE_WRITERS = frozenset(
    {"checkout", "restore", "apply", "rm", "mv", "clean", "reset", "stash", "merge", "pull", "rebase", "cherry-pick",
     "revert", "switch", "am", "checkout-index", "read-tree", "sparse-checkout", "worktree", "submodule",
     "clone", "init", "archive", "format-patch", "bundle", "bisect", "filter-branch", "difftool", "mergetool",
     "subtree", "unpack-file", "maintenance", "gc"}
)
_SHELL_META_RE = re.compile(r"[;&|<>`$(]|\n")


_HOLE = "\x00"


def _command_text(node: Any) -> Optional[str]:
    """A command-line expression as text, each non-constant piece a `_HOLE`; None when `node` is not a
    string, f-string or `+` chain."""
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else _HOLE for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _command_text(node.left), _command_text(node.right)
        return None if left is None else left + (right if right is not None else _HOLE)
    return None


def _is_read_git_text(text: Optional[str]) -> bool:
    """True when a spawned command-line string is one `git <subcommand>` whose subcommand leaves
    working-tree files alone and whose constant text carries no shell operator, so a path among its
    arguments is an input (git's own stores come from `GIT_*` variables or `--git-dir`)."""
    if not text or _SHELL_META_RE.search(text):
        return False
    words = [w for w in text.split() if not _ENV_ASSIGN_RE.match(w)]
    if not words or os.path.basename(words[0]) != "git":
        return False
    k = 1
    while k < len(words) and words[k].startswith("-"):
        k += 2 if words[k] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    if any(w.startswith("--output") or w == "--file" or w.startswith("--file=") for w in words):
        return False  # --output / `git config --file` name a file git writes
    return k < len(words) and _HOLE not in words[k] and words[k] not in _GIT_WORKTREE_WRITERS


def _dotted(node: Any) -> str:
    import ast

    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _py_write_literals(src: str, argv_sink: Optional[List[bool]] = None) -> Optional[List[str]]:
    """The string literals of Python source `src` that reach a file-mutating call (write-mode open, a
    Path write/touch/unlink/mkdir/rename/replace, shutil copy/move destination, os.rename/replace/remove,
    rmtree), following simple name bindings and `/` joins. A literal that is only data is omitted. None
    when `src` is not parseable Python, so the caller keeps the every-literal reading. `argv_sink`, when
    given, receives True once for each mutating call whose target derives from `sys.argv`: the positional
    arguments of the interpreter then name a write, not only an input."""
    import ast

    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return None
    bound: Dict[str, Tuple[str, bool]] = {}
    tainted: set = set()

    def from_argv(node: Any) -> bool:
        for c in ast.walk(node):
            if isinstance(c, ast.Name) and (c.id == "argv" or c.id in tainted):
                return True
            if isinstance(c, ast.Attribute) and c.attr == "argv":
                return True
        return False

    for _ in range(3):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and from_argv(node.value):
                for target in node.targets:
                    tainted.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and from_argv(node.iter):
                tainted.update(n.id for n in ast.walk(node.target) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None and from_argv(node.value):
                if isinstance(node.target, ast.Name):
                    tainted.add(node.target.id)

    temp_rooted: set = set()

    def is_temp_rooted(node: Any) -> bool:
        if from_argv(node):
            return False  # an argv-derived value stays judged even when a temp call sits somewhere inside it
        return any(
            (isinstance(c, ast.Call) and _dotted(c.func) in _PY_TEMP_FUNCS)
            or (isinstance(c, ast.Name) and c.id in temp_rooted)
            for c in ast.walk(node)
        )

    for _ in range(3):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and is_temp_rooted(node.value):
                for target in node.targets:
                    temp_rooted.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None and is_temp_rooted(node.value):
                if isinstance(node.target, ast.Name):
                    temp_rooted.add(node.target.id)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None and is_temp_rooted(item.context_expr):
                        temp_rooted.update(n.id for n in ast.walk(item.optional_vars) if isinstance(n, ast.Name))

    def path_of(node: Any) -> Optional[Tuple[str, bool]]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, False
        if isinstance(node, ast.Name):
            return bound.get(node.id)
        if isinstance(node, ast.Call):
            fn = _dotted(node.func)
            parts = [path_of(a) for a in node.args]
            if fn in _PY_PATH_CTORS and parts and all(parts):
                return "/".join(p[0] for p in parts if p), True
            if fn == "os.path.join" and parts and all(parts):
                return "/".join(p[0] for p in parts if p), False
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = path_of(node.left), path_of(node.right)
            if left and right and (left[1] or right[1]):
                return f"{left[0]}/{right[0]}", True
            if left and left[1] and right is None:
                suffix = dynamic_suffix(node.right)
                if suffix:
                    return f"{left[0]}/{suffix}", True
        return None

    def dynamic_suffix(node: Any) -> Optional[str]:
        """A `/` operand with a non-constant part as a path suffix, each unknown piece a `_`; None when
        the operand is not a string expression (a call, an attribute, an unbound name)."""
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "_" for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = dynamic_suffix(node.left), dynamic_suffix(node.right)
            return None if left is None or right is None else left + right
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id not in bound:
            return "_"
        return None

    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                value = path_of(node.value)
                if value:
                    bound[node.targets[0].id] = value

    out: List[str] = []

    def temp_based(node: Any) -> bool:
        """True when the leftmost component of the path expression is an OS-temp base."""
        if isinstance(node, ast.Name):
            return node.id in temp_rooted
        if isinstance(node, ast.Attribute):
            return temp_based(node.value)
        if isinstance(node, ast.BinOp):
            return temp_based(node.left)
        if isinstance(node, ast.JoinedStr):
            first = node.values[0] if node.values else None
            return isinstance(first, ast.FormattedValue) and temp_based(first.value)
        if isinstance(node, ast.Call):
            fn = _dotted(node.func)
            if fn in _PY_TEMP_FUNCS:
                return True
            return (fn in _PY_PATH_CTORS or fn == "os.path.join") and bool(node.args) and temp_based(node.args[0])
        return False

    def take(node: Any) -> None:
        under_temp = temp_based(node)
        if argv_sink is not None and not under_temp and from_argv(node):
            argv_sink.append(True)
        value = path_of(node)
        if value:
            out.append(value[0])
        elif under_temp or is_temp_rooted(node):
            return  # the literals are suffixes under an OS-temp base, not paths relative to the cwd
        else:
            out.extend(c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str))

    def write_mode(call: Any, pos: int) -> bool:
        mode = call.args[pos] if len(call.args) > pos else next((k.value for k in call.keywords if k.arg == "mode"), None)
        if mode is None:
            return False
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            return bool(_PY_WRITE_MODE_RE.search(mode.value))
        return True

    def arg(call: Any, pos: int, kw: str) -> Any:
        return call.args[pos] if len(call.args) > pos else next((k.value for k in call.keywords if k.arg == kw), None)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = _dotted(node.func)
        if fn in _PY_OPEN_FUNCS:
            if node.args and write_mode(node, 1):
                take(node.args[0])
        elif fn in _PY_DEST_FUNCS or fn in _PY_TWO_PATH_FUNCS:
            for pos, kw in ((1, "dst"),) if fn in _PY_DEST_FUNCS else ((0, "src"), (1, "dst")):
                target = arg(node, pos, kw)
                if target is not None:
                    take(target)
        elif fn in _PY_REMOVE_FUNCS:
            if node.args:
                take(node.args[0])
        elif fn in _PY_SPAWN_FUNCS:
            # A child command line carrying an argv value can write it, unless it is a list led by a program
            # outside the mutator set; `cwd=`/`env=` only place the child.
            cmd_args = list(node.args) + [k.value for k in node.keywords if k.arg not in _PY_SPAWN_CONTEXT_KWARGS]
            if argv_sink is not None and any(from_argv(a) for a in cmd_args):
                first = cmd_args[0] if cmd_args else None
                head = first.elts[0] if isinstance(first, (ast.List, ast.Tuple)) and first.elts else None
                prog = os.path.basename(head.value) if isinstance(head, ast.Constant) and isinstance(head.value, str) else None
                if prog is None and _is_read_git_text(_command_text(first)):
                    prog = "git"
                    fn = ""
                sub = first.elts[1] if isinstance(first, (ast.List, ast.Tuple)) and len(first.elts) > 1 else None
                git_writer = prog == "git" and isinstance(sub, ast.Constant) and sub.value in _GIT_WORKTREE_WRITERS
                if prog is None or prog in _PY_SPAWN_MUTATORS or git_writer or fn.startswith("os."):
                    argv_sink.append(True)
        elif isinstance(node.func, ast.Attribute):
            recv = path_of(node.func.value)
            method = node.func.attr
            if (
                argv_sink is not None
                and not (recv and recv[1])
                and (method in _PY_PATH_WRITE_METHODS or (method == "open" and write_mode(node, 0)))
                and from_argv(node.func.value)
                and not temp_based(node.func.value)
            ):
                argv_sink.append(True)
            if not (recv and recv[1]):
                continue
            if method in _PY_PATH_WRITE_METHODS or (method == "open" and write_mode(node, 0)):
                out.append(recv[0])
                if method in ("rename", "replace") and node.args:
                    take(node.args[0])
    return out


def _python_only(cmd: str) -> bool:
    """True when every interpreter named in `cmd` is python."""
    names = [m.group(0).lstrip(" \t\n;&|(`") for m in _INTERPRETER_RE.finditer(cmd)]
    return bool(names) and all(_PYTHON_RE.fullmatch(n) for n in names)


def _heredoc_bodies(cmd: str) -> Tuple[List[str], str]:
    """`(bodies, rest)`: every heredoc body of `cmd` and `cmd` with those bodies removed."""
    bodies: List[str] = []
    rest: List[str] = []
    lines = cmd.split("\n")
    i = 0
    pending: List[str] = []
    while i < len(lines):
        line = lines[i]
        if pending:
            tag, body = pending.pop(0), []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(lines[i])
                i += 1
            bodies.append("\n".join(body))
            continue
        rest.append(line)
        pending.extend(m.group(2) for m in _HEREDOC_TAG_RE.finditer(line))
        i += 1
    return bodies, "\n".join(rest)


def _body_string_literals(cmd: str) -> List[str]:
    """The string literals inside every quoted span of `cmd` (the inline `-c`/`-e` bodies); the whole command's
    tokens when it does not tokenize, so an unreadable command still over-reports rather than under-reports.
    A span that parses as Python (every interpreter is python) yields only the literals that reach a write call."""
    view = _shell_view(cmd)
    if view is None:
        return [t for t in _PATH_TOKEN_SPLIT_RE.split(cmd) if not _URL_TOKEN_RE.match(t.lstrip("<>&|"))]
    out: List[str] = []
    py = _python_only(cmd)
    for span in view[1]:
        body = span[1:-1]
        parsed = _py_write_literals(body) if py else None
        if parsed is not None:
            out.extend(parsed)
            continue
        out.extend(m.group(2) for m in _STRING_LITERAL_RE.finditer(body))
        out.extend(t for t in _PATH_TOKEN_SPLIT_RE.split(body) if t and "/" in t and not _URL_TOKEN_RE.match(t))
    return out


# A `coordinator-invoke <dotted.op>` steering op name; blanked from the scanned text so the op name is not read as a repo path.
_STEERING_OP_RE = re.compile(r"((?:^|[\s;&|(`])coordinator-invoke(?:\.py)?)[ \t]+[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)+")


def _unresolved(path: str) -> bool:
    """True when `path` carries a shell expansion (`$VAR`, `${VAR}`, `$(..)`, a backtick): its target is
    unknowable here, so it is never judged an in-repo write."""
    return "$" in path or "`" in path


# The interpreter's own positional arguments before a `<<` heredoc; stripped from the scanned text when the body only reads them (no argv-derived mutating call).
_PY_STDIN_ARGS_RE = re.compile(r"((?:^|[\s;&|(`])(?:[^\s;&|()]*/)?(?:python[0-9.]*|py)[ \t]+-)[ \t]+[^;&|<>\n]*?[ \t]*<<")


def _unprojectable_extras(cmd: str, cwd: str, root: str, found: List[Any]) -> List[Any]:
    """In-repo paths the command names but `shell_writes` did not classify as targets: every
    redirect target, and -- when a heredoc or here-string feeds something other than a literal
    `cat`/`tee` write -- every path-like token, since an interpreter body can write any of them.
    Each joins as a body-less target, so the verdict counts it as unmeasurable."""
    from coordinator_core.bash_guards.write_claim_record import _rel_if_inside

    if any(t.body is not None for t in found):
        return []
    tokens = redirect_targets(cmd)
    if "<<" in cmd:
        # invariant: a `scheme://` token (gs://, s3://, https://) names a remote object, never an in-repo file.
        text = cmd
        if _python_only(cmd):
            bodies, rest = _heredoc_bodies(cmd)
            argv_writes: List[bool] = []
            parsed = [_py_write_literals(b, argv_writes) for b in bodies]
            if bodies and all(p is not None for p in parsed):
                text = rest if argv_writes else _PY_STDIN_ARGS_RE.sub(r"\1 <<", rest)
                for p in parsed:
                    tokens.extend(p or [])
        text = _STEERING_OP_RE.sub(r"\1 ", text)
        tokens.extend(t for t in _PATH_TOKEN_SPLIT_RE.split(text) if not _URL_TOKEN_RE.match(t.lstrip("<>&|")))
    elif _interpreter_body_write(cmd):
        # An inline body names a file only through a string literal; a property access (`c.name`), a comparison
        # (`store.query<5`) and a positional argument to the interpreter (a script, a runner) are reads.
        tokens.extend(_body_string_literals(cmd))
    seen = {os.path.normpath(t.abs_path) for t in found}
    out: List[Any] = []
    for raw in tokens:
        tok = raw.strip("'\"").lstrip("<>&|")
        if not tok or tok.startswith("-") or _unresolved(tok) or ("/" not in tok and "." not in tok) or _NOT_A_PATH_CHAR_RE.search(tok):
            continue
        if "/" not in tok and f"{tok}(" in cmd:
            continue  # a dotted call such as `sys.stdout.write(`, not a file name
        absp = os.path.normpath(tok if os.path.isabs(tok) else os.path.join(cwd, tok))
        if absp in seen or _rel_if_inside(absp, root) is None:
            continue
        seen.add(absp)
        out.append(ShellWrite(absp, None, False))
    return out


def _py_div_suffix_literals(src: str) -> set:
    """The string constants of Python source `src` that only ever appear as the right operand of a `/`
    join (a path suffix), mapped nowhere else; empty when `src` does not parse."""
    import ast

    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    suffix: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
                suffix.add(node.right.value)
    return suffix


def _drop_division_suffix_targets(cmd: str, cwd: str, targets: List[Any]) -> List[Any]:
    """`targets` minus a cwd-relative path the shared payload scanner read from the `x` of `(root/'x')`:
    when every interpreter is python, that literal is a suffix of a `/` join, and the join's real target
    is judged by `_py_write_literals`. A target the resolver also names stays."""
    if not targets or not _python_only(cmd):
        return targets
    view = _shell_view(cmd)
    bodies = [s[1:-1] for s in view[1]] if view is not None else []
    bodies.extend(_heredoc_bodies(cmd)[0])
    suffixes: set = set()
    resolved: set = set()
    for body in bodies:
        suffixes |= _py_div_suffix_literals(body)
        resolved.update(_py_write_literals(body) or [])
    suffixes -= resolved
    if not suffixes:
        return targets
    misread = {os.path.normpath(os.path.join(cwd, s)) for s in suffixes}
    return [t for t in targets if os.path.normpath(t.abs_path) not in misread]


_OWED_RUN_SCAN = 200


def _ceremony_owed_paths(root: str, session_id: str) -> set:
    """Absolute paths this session's own handoff ceremony scaffolded and still owes a fill: the
    `commit_withheld.path` of a recent `apply`-phase handoff run record (settings-home
    `ceremony-runs/<run>/`) whose request names this session and repo, kept while the file still
    reads as the raw scaffold. Reads two small files per candidate run; an unreadable record owes
    nothing."""
    import json

    from coordinator_core.ops.session_ceremonies import _runs

    try:
        runs = sorted(os.scandir(_runs()), key=lambda e: e.stat().st_mtime, reverse=True)[:_OWED_RUN_SCAN]
    except OSError:
        return set()
    here = os.path.normcase(os.path.realpath(root))
    owed: set = set()
    for entry in runs:
        try:
            with open(os.path.join(entry.path, "request.json"), encoding="utf-8") as fh:
                request = json.load(fh)
            if (
                request.get("session_id") != session_id
                or request.get("ceremony") != "handoff"
                or request.get("phase") != "apply"
                or os.path.normcase(os.path.realpath(request.get("repo_root") or "")) != here
            ):
                continue
            with open(os.path.join(entry.path, "result.json"), encoding="utf-8") as fh:
                withheld = (json.load(fh).get("decision_object") or {}).get("commit_withheld") or {}
            rel = withheld.get("path")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(rel, str) or not rel:
            continue
        absp = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(root, rel))
        from coordinator_core.baton_assemble.apply import _unfilled_scaffold_reasons

        if _unfilled_scaffold_reasons(Path(root), absp):
            owed.add(absp)
    return owed


def _fills_owed_scaffold(
    cmd: str, targets: List[Any], real: set, redirected: set, root: str, owed: set, payload: Dict[str, Any], session_id: str
) -> bool:
    """True when the command writes an owed scaffold path and every other in-repo target it names is
    one `hand_write_deny` admits, or a mere mention: a path-like token inside prose that is not a
    whole quoted literal and is neither a classified write nor a redirect. A mixed command stays
    denied."""
    from coordinator_core.bash_guards.write_claim_record import _rel_if_inside
    from coordinator_core.hooks._em_write_budget import hand_write_deny

    hit = False
    for target in targets:
        path = target.abs_path
        if _rel_if_inside(path, root) is None:
            continue
        if path in owed:
            hit = True
            continue
        if hand_write_deny(payload, session_id, path) is None:
            continue
        if path in real or path in redirected:
            return False
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if re.search(r"""(['"])(?:%s|%s)\1""" % (re.escape(rel), re.escape(path.replace(os.sep, "/"))), cmd):
            return False
    return hit


def _is_state_record(abs_path: str, root: str) -> bool:
    """True when `abs_path` lies under the repo-root `state/` directory (a recoverable record write):
    never denied and never judged against the lane's HEAD range."""
    from coordinator_core.bash_guards.write_claim_record import _rel_if_inside

    rel = _rel_if_inside(os.path.normpath(abs_path), root)
    return rel is not None and rel.split("/", 1)[0] == "state" and "/" in rel


def _check(
    cmd: str, session_id: str, cwd: str, payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.bash_guards.write_claim_record import _rel_if_inside
    from coordinator_core.bash_guards.guard_em_post_fire_shell_write import (
        _is_git_stage_commit_only,
        _reverts_only_own_writes,
    )
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks._em_write_budget import (
        _is_unexpanded_or_run_log,
        advised_deny_envelope,
        hand_write_deny,
        is_coordination_artifact,
        shell_write_budget,
    )
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root
    from coordinator_core.session import xs_lane_budget as xlb
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    if is_non_em_worker_payload(payload) or not session_id:
        return
    if cwd and not payload.get("cwd"):
        payload = dict(payload, cwd=cwd)
    root = _repo_root(payload)
    if not root:
        return
    if _em_post_fire.is_publish_only(cmd) and _em_post_fire.has_terminal_prior_fires(root, session_id):
        return
    base = cwd or payload.get("cwd") or ""
    targets = _drop_division_suffix_targets(cmd, base, list(shell_writes(cmd, base, root)))
    real = {t.abs_path for t in targets}
    targets.extend(_unprojectable_extras(cmd, base, root, targets))
    redirected = {
        os.path.normpath(r if os.path.isabs(r) else os.path.join(base, r))
        for r in redirect_targets(cmd)
        if not _unresolved(r)
    }
    body_writes = _interpreter_body_write(cmd)
    in_repo_writes = [p for p in real | redirected if _rel_if_inside(p, root) is not None]
    if in_repo_writes and all(is_coordination_artifact(p) for p in in_repo_writes):
        body_writes = False
    plain_own_write = _is_git_stage_commit_only(cmd) or _reverts_only_own_writes(cmd, base, root, session_id)
    # A handoff scaffold is markdown, so a command naming no in-repo `.md` can fill none: skip the run scan.
    if not plain_own_write and any(
        t.abs_path.lower().endswith(".md") and _rel_if_inside(t.abs_path, root) is not None for t in targets
    ):
        owed = _ceremony_owed_paths(root, session_id)
        if owed and _fills_owed_scaffold(cmd, targets, real, redirected, root, owed, payload, session_id):
            _log(session_id, base)
            return None

    first: Optional[Dict[str, Any]] = None
    for target in targets:
        rel = _rel_if_inside(target.abs_path, root)
        if rel is None or _is_unexpanded_or_run_log(rel.replace("\\", "/").split("/")):
            continue
        if not body_writes and _is_state_record(target.abs_path, root):
            continue
        if (
            not plain_own_write
            and not is_coordination_artifact(target.abs_path)
            and (target.abs_path in real or target.abs_path in redirected or body_writes)
        ):
            hand_verdict = hand_write_deny(payload, session_id, target.abs_path)
            if hand_verdict is not None:
                if first is None:
                    _log(session_id, base)
                    first = _advisory(hand_verdict)
                continue
        envelope = advised_deny_envelope(
            root, session_id, (target.abs_path,), transcript_path=payload.get("transcript_path")
        )
        if envelope is None:
            projected = None
            if target.body is not None:
                projected = xlb.project_shell_write(target.abs_path, target.body, target.append)
            envelope = shell_write_budget(
                payload,
                session_id,
                target.abs_path,
                projected,
                None if projected is not None else _NOT_PROJECTABLE,
            )
        if envelope is not None and first is None:
            _log(session_id, base)
            first = _advisory(envelope)
    if not plain_own_write:
        from coordinator_core.hooks._em_write_budget import prose_edit_nag

        written = {os.path.normcase(os.path.normpath(p)): p for p in sorted(real | redirected)}
        for path in written.values():
            nag = prose_edit_nag(payload, session_id, path)
            if nag is not None and first is None:
                _log(session_id, base)
                first = nag
    return first
