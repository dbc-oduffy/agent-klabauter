"""Session-stamped spawn ledger: one JSON row per detached pid, plus the detach-shape classifier.

Layout: settings_home()/spawn-ledger/<session_id>/<pid>.json. A row answers "did this session launch
this pid at this create time". Every reader and writer is fail-soft; only `ledger_root` raises.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, List, Literal, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.bash_guards._command_tokenizer import (
    _peel_command_position,
    normalize_executable_basename,
    tokenize_full_command,
)

LEDGER_RELPATH = "spawn-ledger"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"

# session_id becomes a directory name: no separator, dot or drive colon may pass.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

DetachShape = Literal["none", "recordable", "opaque"]

# Cheap prefilter: text with none of these cannot carry a detach shape.
_DETACH_WORD_RE = re.compile(r"&|nohup|setsid|disown|start-process|\bsaps\b", re.IGNORECASE)
_START_PROCESS_NAMES = frozenset({"start-process", "saps"})
_DETACH_WRAPPERS = frozenset({"nohup", "setsid"})
_PS_DETACH_WORD_RE = re.compile(r"&|nohup|setsid|disown|start|\bsaps\b|\bsajb\b|-asjob\b", re.IGNORECASE)
_PS_JOB_NAMES = frozenset({"start-job", "sajb", "start-threadjob"})
_PS_ASSIGN_RE = re.compile(r"^\$[A-Za-z_][\w:.]*\+?=")
_SHELLS_WITH_C = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_C_FLAG_RE = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")
_START_PROCESS_PATH_FLAGS = frozenset({"-filepath", "-path"})


class SpawnLedgerUnavailable(RuntimeError):
    """The ledger root cannot be resolved; the message names the settings-home key."""


@dataclass(frozen=True)
class LedgerRow:
    """One detached pid. `create_time` is psutil's float epoch seconds, compared by equality."""

    pid: int
    create_time: float
    session_id: str
    agent_id: str
    argv: List[str]


def valid_session_id(session_id: object) -> bool:
    return isinstance(session_id, str) and _SESSION_ID_RE.fullmatch(session_id) is not None


def ledger_root() -> Path:
    """settings_home()/spawn-ledger; raises SpawnLedgerUnavailable naming the key when unresolvable."""
    try:
        return settings_home() / LEDGER_RELPATH
    except (ValueError, OSError) as exc:
        raise SpawnLedgerUnavailable(
            f"spawn ledger root unresolved: set {SETTINGS_HOME_KEY} to an absolute path ({exc})"
        ) from exc


def _row_path(session_id: str, pid: int) -> Path:
    return ledger_root() / session_id / f"{int(pid)}.json"


def _load(path: Path) -> Optional[LedgerRow]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return LedgerRow(
            pid=int(d["pid"]),
            create_time=float(d["create_time"]),
            session_id=str(d["session_id"]),
            agent_id=str(d.get("agent_id", "")),
            argv=[str(a) for a in d.get("argv", [])],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _reap(session_dir: Path) -> None:
    """Delete rows of `session_dir` whose pid is dead or reused: one listing, no process spawn."""
    try:
        import psutil
    except ImportError:
        return
    try:
        entries = list(os.scandir(session_dir))
    except OSError:
        return
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        row = _load(Path(entry.path))
        stale = row is None
        if row is not None:
            try:
                stale = psutil.Process(row.pid).create_time() != row.create_time
            except psutil.NoSuchProcess:
                stale = True
            except (psutil.Error, OSError):
                stale = False
        if stale:
            try:
                os.unlink(entry.path)
            except OSError:
                pass


def write_row(row: LedgerRow) -> bool:
    """Atomically persist `row`, then reap its session's dead rows. False when refused or on I/O error."""
    if not valid_session_id(row.session_id) or not isinstance(row.pid, int) or row.pid <= 0:
        return False
    try:
        path = _row_path(row.session_id, row.pid)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps(asdict(row)).encode("utf-8"))
        _reap(path.parent)
    except (SpawnLedgerUnavailable, OSError):
        return False
    return True


def read_row(session_id: str, pid: int) -> Optional[LedgerRow]:
    if not valid_session_id(session_id):
        return None
    try:
        return _load(_row_path(session_id, pid))
    except SpawnLedgerUnavailable:
        return None


def find_row(pid: int) -> Optional[LedgerRow]:
    """The row for `pid` in any session; names a foreign-session refusal. Never an admission source."""
    try:
        sessions = sorted(os.scandir(ledger_root()), key=lambda e: e.name)
    except (SpawnLedgerUnavailable, OSError):
        return None
    for entry in sessions:
        row = _load(Path(entry.path) / f"{int(pid)}.json")
        if row is not None:
            return row
    return None


def delete_row(session_id: str, pid: int) -> None:
    if not valid_session_id(session_id):
        return
    try:
        _row_path(session_id, pid).unlink(missing_ok=True)
    except (SpawnLedgerUnavailable, OSError):
        pass


def _non_literal(token: str) -> bool:
    return "$" in token or "`" in token


_CAPTURE_ASSIGN_RE = re.compile(r"^\$?[A-Za-z_][A-Za-z0-9_]*=(\$?\()")


def _unwrap_capture(stage: List[str]) -> List[str]:
    """trap: strips only an output-capture wrap (`$out = `, `out=$(`, `$(`, the `&` call operator) from a
    stage head so the command it wraps is classified; a bare `$VAR` head or `eval` stays and is opaque."""
    tokens = list(stage)
    while tokens:
        head = tokens[0]
        capture = _CAPTURE_ASSIGN_RE.match(head)
        if head == "&" or head == "$(":
            tokens = tokens[1:]
        elif head.startswith("$(") and len(head) > 2:
            tokens = [head[2:]] + tokens[1:]
        elif capture:
            tokens = [head[capture.end() :]] + tokens[1:]
        elif re.fullmatch(r"\$[A-Za-z_][A-Za-z0-9_]*", head) and len(tokens) > 1 and tokens[1] == "=":
            tokens = tokens[2:]
        else:
            break
        if tokens and tokens[0] == "":
            tokens = tokens[1:]
    return tokens


def _head_substitution_is_the_command(stage: List[str]) -> bool:
    """True when a leading `$(...)` closes before the stage ends, so its output is the command that runs."""
    if not stage or not stage[0].startswith("$("):
        return False
    depth = 0
    for i, tok in enumerate(stage):
        depth += tok.count("(") - tok.count(")")
        if depth <= 0:
            return i < len(stage) - 1
    return False


def _stage_is_opaque(stage: List[str]) -> bool:
    """True when the detached stage's command cannot be named from the text alone."""
    if _head_substitution_is_the_command(stage):
        return True
    peeled, _conf = _peel_command_position(_unwrap_capture(stage))
    if not peeled:
        return True
    head = peeled[0]
    base = normalize_executable_basename(head)
    if _non_literal(head) or base == "eval":
        return True
    if base in _START_PROCESS_NAMES:
        return _start_process_is_opaque(peeled[1:])
    if base in _SHELLS_WITH_C:
        return _shell_c_is_opaque(peeled[1:])
    return False


def _start_process_is_opaque(args: List[str]) -> bool:
    for i, tok in enumerate(args):
        if tok.lower() in _START_PROCESS_PATH_FLAGS:
            return i + 1 >= len(args) or _non_literal(args[i + 1])
    first = next((t for t in args if not t.startswith("-")), None)
    return first is None or _non_literal(first)


def _shell_c_is_opaque(args: List[str]) -> bool:
    for i, tok in enumerate(args):
        if tok != "-" and tok.startswith("-") and not tok.startswith("--") and _C_FLAG_RE.match(tok):
            if i + 1 >= len(args) or _non_literal(args[i + 1]):
                return True
            return detach_shape_of_payload_is_opaque(args[i + 1])
    return False


def detach_shape_of_payload_is_opaque(payload: str) -> bool:
    """Whether a literal `-c` body itself launches through an opaque head (eval, $VAR)."""
    tokens = tokenize_full_command(payload)
    if tokens is None:
        return True
    return any(_stage_is_opaque(seg) for seg in _split_stages(tokens))


def _split_stages(tokens: List[str]) -> List[List[str]]:
    return [stage for stage, _sep in _stages_with_separator(tokens)]


# trap: `_command_tokenizer` owns \ue010-\ue012; a shared mark turns a quoted brace into a separator.
_PS_CALL = "\ue020"
_PS_MASK_BRACES = str.maketrans("{}", "\ue021\ue022")
_PS_UNMASK_BRACES = str.maketrans("\ue021\ue022", "{}")
_PS_LEXEME_RE = re.compile(
    r"""(?P<skip>`\r?\n|<\#.*?\#>|\#[^\n]*|[ \t\r]+)
    |(?P<string>'[^']*(?:''[^']*)*'|"[^"`]*(?:(?:`.|"")[^"`]*)*")
    |(?P<word>(?:`.|[^\s'"`;|&(){}=\#])(?:`.|[^\s'"`;|&(){}=])*)
    |(?P<punct>.)""",
    re.VERBOSE | re.DOTALL,
)
_PS_CONDITION_KEYWORDS = frozenset({"if", "elseif", "while", "for", "foreach", "switch"})
_PS_BLOCK_KEYWORDS = frozenset({"else", "try", "catch", "finally"})
_PS_KEYWORDS = _PS_CONDITION_KEYWORDS | _PS_BLOCK_KEYWORDS | {"param", "return"}
_PS_STATEMENT_STARTS = frozenset({"", "\n", ";", "{", "(", "=", "}stmt"})
_PS_CALL_AFTER = _PS_STATEMENT_STARTS | {"|", "return", "cond)", "param)"}
_PS_OPERAND_RE = re.compile(r"[ \t]*[^ \t\r\n;|&)}]")


def _mark_ps_call_operators(command: str) -> str:
    """trap: runs on raw text because tokenizing drops quoting. Marks each PowerShell call operator as
    `_PS_CALL` and masks quoted braces, so later brace counting sees block braces only."""
    out: List[str] = []
    prev = ""
    parens: List[str] = []
    blocks: List[bool] = []
    for match in _PS_LEXEME_RE.finditer(command):
        kind, text = match.lastgroup, match.group()
        if kind == "skip" and text.startswith("`"):
            text = " "  # trap: the tokenizer reads a line continuation as a statement end
        elif kind == "string":
            text, prev = text.translate(_PS_MASK_BRACES), "string"
        elif kind == "word":
            word = text.lower()
            prev = word if prev in _PS_STATEMENT_STARTS and word in _PS_KEYWORDS else "word"
        elif kind == "punct":
            if text == "{":
                blocks.append(prev == "cond)" or prev in _PS_BLOCK_KEYWORDS)
                prev = text
            elif text == "}":
                prev = "}stmt" if blocks and blocks.pop() else text
            elif text == "(":
                parens.append(prev)
                prev = text
            elif text == ")":
                owner = parens.pop() if parens else ""
                prev = "cond)" if owner in _PS_CONDITION_KEYWORDS else "param)" if owner == "param" else text
            elif text == "&":
                doubled = "&" in (command[match.start() - 1 : match.start()], command[match.end() : match.end() + 1])
                if not doubled and prev in _PS_CALL_AFTER and _PS_OPERAND_RE.match(command, match.end()):
                    # trap: `& (expr)` runs a computed command, so it is given a non-literal head.
                    computed = command[match.end() :].lstrip(" \t").startswith("(")
                    text = f" {_PS_CALL} $_ " if computed else f" {_PS_CALL} "
                elif command[match.start() - 1 : match.start()] == ">":
                    text = ""  # trap: the tokenizer splits `2>&1` and `*>&1` at their `&`
                prev = "&"
            elif not (text == "\n" and prev in _PS_BLOCK_KEYWORDS | {"cond)"}):
                prev = text
        out.append(text)
    return "".join(out)


def _stages_with_separator(tokens: List[str], powershell: bool = False) -> List[tuple]:
    """(stage tokens, the separator token that ends it or '') in order. `powershell` expects
    `_mark_ps_call_operators` input: a marked call operator inside a stage ends it with separator ''."""
    out: List[tuple] = []
    cur: List[str] = []
    call_stages: List[int] = []
    closed = 0  # net `}` since the last `;` or call-operator split
    for i, tok in enumerate(tokens):
        if powershell and tok == _PS_CALL:
            if not cur or cur[-1].endswith(("=", "(")):
                cur.append("&")
            else:
                # trap: the stage still ends here, so a launch word after the call operator stays at a stage head.
                call_stages.append(len(out))
                out.append((cur, ""))
                cur = []
                closed = 0
            continue
        if not powershell and tok == "&" and i + 1 < len(tokens) and (not cur or cur[-1].endswith(("=", "("))):
            cur.append(tok)
            continue
        if re.fullmatch(r"[;&|]+", tok):
            if powershell and "&" in tok.replace("&&", ""):
                tok = "&"  # trap: a newline or `;` after a trailing `&` arrives joined to it
            if tok == "&" and closed > 0:
                # trap: a `&` after a closing brace backgrounds the whole block, its opener included.
                for j in call_stages:
                    out[j] = (out[j][0], "&")
            if ";" in tok:
                closed = 0
            if cur:
                out.append((cur, tok))
                cur = []
            continue
        closed += tok.count("}") - tok.count("{")
        cur.append(tok)
    if cur:
        out.append((cur, ""))
    return out


def _ps_command(stage: List[str]) -> List[str]:
    """`stage` without its leading PowerShell grouping, call operator and assignment tokens."""
    tokens = list(stage)
    while tokens:
        head = tokens[0]
        assign = _PS_ASSIGN_RE.match(head)
        if head[:1] in ("(", "{"):
            rest = head[1:]
        elif assign:
            rest = head[assign.end() :]
        elif head in ("&", ""):
            rest = ""
        elif head.startswith("$") and tokens[1:2] == ["="]:
            tokens = tokens[2:]
            continue
        else:
            break
        tokens = ([rest] if rest else []) + tokens[1:]
    return tokens or list(stage)


def _ps_job_tokens(stages: List[tuple], index: int, start: int) -> List[str]:
    """The job cmdlet's arguments from `stages[index][0][start]` to the end of its script block."""
    out: List[str] = []
    depth, opened = 0, False
    for n in range(index, len(stages)):
        for tok in stages[n][0][start if n == index else 0 :]:
            out.append(tok)
            opened = opened or "{" in tok
            depth += tok.count("{") - tok.count("}")
            if opened and depth <= 0:
                return out
        if not opened:
            break
    return out


def _ps_launches(stages: List[tuple]) -> List[bool]:
    """PowerShell detaches that `&` does not mark (a job cmdlet, `-AsJob`, `Start-Process` or `nohup`
    inside a block or behind an assignment), one entry each: True when its command is opaque."""
    found: List[bool] = []
    for index, (stage, _sep) in enumerate(stages):
        starts = [0] + [i + 1 for i, tok in enumerate(stage) if tok.endswith(("{", "("))]
        for start in starts:
            command = _ps_command(stage[start:]) if start < len(stage) else []
            if not command:
                continue
            base = normalize_executable_basename(command[0])
            if base == "cmd" and len(command) > 2 and command[1].lower() in ("/c", "/k"):
                # trap: cmd's `start` takes an empty window title and spells its wait flag `/wait`.
                command = [t for t in command[2:] if t]
                if not command or any(t.lower() == "/wait" for t in command):
                    continue
                base = command[0].lower()
            if base in _PS_JOB_NAMES:
                found.append(any(_non_literal(t) for t in _ps_job_tokens(stages, index, start)))
            # trap: the `start` alias is the bare word; `start.cmd` or `.\start` is a program of its own.
            elif command[0].lower() == "start" or base in _START_PROCESS_NAMES:
                args = [t for t in command[1:] if not t.startswith("/")]
                if not any(t.lower() == "-wait" for t in args):
                    found.append(_start_process_is_opaque(args))
            elif base in _DETACH_WRAPPERS:
                found.append(_stage_is_opaque(command))
        for i, tok in enumerate(stage):
            if tok.lower() == "-asjob":
                # trap: `-AsJob` may follow the script block it runs, so the arguments before it count too.
                begin = max(s for s in starts if s <= i)
                tokens = _ps_command(stage[begin:i]) + _ps_job_tokens(stages, index, i)
                found.append(any(_non_literal(t) for t in tokens))
    return found


def _is_detaching_stage(stage: List[str], sep: str) -> bool:
    if sep == "&":
        return True
    peeled, _conf = _peel_command_position(stage)
    if peeled and normalize_executable_basename(peeled[0]) in _START_PROCESS_NAMES:
        return True
    prefix = stage[: len(stage) - len(peeled)]
    return any(normalize_executable_basename(t) in _DETACH_WRAPPERS for t in prefix)


_HEREDOC_TAG_RE = re.compile(r"""(-?)[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([A-Za-z0-9_.-]+))""")
_UNTOKENIZABLE_DETACH_RE = re.compile(
    r"(?:^|[;&|(\n])[ \t]*(?:nohup|setsid|disown|start-process|saps)\b|(?<![&>])&[ \t]*$",
    re.IGNORECASE,
)


_PS_HERE_STRING_RE = re.compile(r"""@(['"])[ \t]*\r?\n(.*?)\r?\n\1@""", re.DOTALL)


def _strip_here_string_bodies(command: str) -> str:
    """trap: a PowerShell here-string (`@'..'@`, `@".."@`) body is data, never a stage; replaced by an empty
    literal so its quotes and words cannot reach the tokenizer. A `@"` body holding `$(` expands and stays whole."""
    def _empty(m: "re.Match[str]") -> str:
        if m.group(1) == '"' and "$(" in m.group(2):
            return m.group(0)
        return f"{m.group(1)}{m.group(1)}"

    return _PS_HERE_STRING_RE.sub(_empty, command)


def _strip_heredoc_bodies(command: str) -> str:
    """trap: drops the body lines of every `<<TAG` heredoc (text is data, never a stage), keeping the operator
    line; an unterminated heredoc, and an unquoted-tag body holding a command substitution, stay whole."""
    out: List[str] = []
    pending: List[tuple] = []
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(command[i : i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
            out.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
        elif command.startswith("<<", i) and not command.startswith("<<<", i):
            match = _HEREDOC_TAG_RE.match(command, i + 2)
            if match:
                tag = match.group(2) or match.group(3) or match.group(4) or ""
                pending.append((tag, bool(match.group(1)), match.group(4) is not None))
                out.append(command[i : match.end()])
                i = match.end()
                continue
        elif c == "\n" and pending:
            out.append(c)
            i += 1
            for tag, strip_tabs, expands in pending:
                end = _heredoc_end(command, i, tag, strip_tabs)
                if end is None:
                    return command
                body = command[i:end]
                if expands and ("$(" in body or "`" in body):
                    out.append(body)
                i = end
            pending = []
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _heredoc_end(command: str, start: int, tag: str, strip_tabs: bool) -> Optional[int]:
    """Index just past the terminator line of a heredoc whose body starts at `start`, or None."""
    pos = start
    while pos <= len(command):
        nl = command.find("\n", pos)
        line = command[pos : nl if nl != -1 else len(command)]
        if (line.lstrip("\t") if strip_tabs else line) == tag:
            return nl + 1 if nl != -1 else len(command)
        if nl == -1:
            return None
        pos = nl + 1
    return None


def command_stages(command: str, powershell: bool = False) -> Optional[List[tuple]]:
    """(stage tokens, ending separator) of `command` in order; None when it cannot be tokenized."""
    tokens = tokenize_full_command(_mark_ps_call_operators(command) if powershell else command)
    if tokens is None:
        return None
    stages = _stages_with_separator(tokens, powershell)
    if powershell:
        stages = [([t.translate(_PS_UNMASK_BRACES) for t in stage], sep) for stage, sep in stages]
    return stages


def detach_shape(command: str, run_in_background: bool = False, powershell: bool = False) -> DetachShape:
    """Classify `command`: "none" (nothing detaches), "recordable" (a literal detached stage whose argv
    the recorder can corroborate), or "opaque" (a detached stage headed by eval, a $VAR/$(...) expansion,
    or a `-c` body that is not literal). `run_in_background` marks the whole command as the detached stage.
    `powershell` reads `&` by PowerShell's call-operator grammar, backgrounds the whole pipeline chain a
    trailing `&` ends, and counts job cmdlets and `start`; unset keeps the Bash reading.
    Heredoc bodies and quoted text are data, never stages; a command that cannot be tokenized is opaque
    only when a detach wrapper heads a command position or the command ends in a bare `&`."""
    if not isinstance(command, str):
        return "none"
    command = _strip_heredoc_bodies(_strip_here_string_bodies(command))
    words = _PS_DETACH_WORD_RE if powershell else _DETACH_WORD_RE
    if not run_in_background and words.search(command) is None:
        return "none"
    stages = command_stages(command, powershell)
    if stages is None:
        if run_in_background or _UNTOKENIZABLE_DETACH_RE.search(command):
            return "opaque"
        return "none"
    launches: List[bool] = []
    chained: set = set()
    if powershell:
        launches = _ps_launches(stages)
        for i, (_stage, sep) in enumerate(stages):
            j = i - 1
            while sep == "&" and j >= 0 and stages[j][1] in ("|", "||", "&&"):
                chained.add(j)
                j -= 1
        stages = [(_ps_command(stage), sep) for stage, sep in stages]
    detached: List[List[str]] = []
    for i, (stage, sep) in enumerate(stages):
        head_base = normalize_executable_basename(stage[0])
        if head_base == "disown":
            if i > 0:
                detached.append(stages[i - 1][0])
            continue
        if run_in_background or i in chained or _is_detaching_stage(stage, sep):
            detached.append(stage)
    if not detached and not launches:
        return "none"
    return "opaque" if any(launches) or any(_stage_is_opaque(s) for s in detached) else "recordable"
