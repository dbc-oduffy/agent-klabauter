"""Denies an EM main-session Bash write to a product code path, and feeds each such write to the XS lane budget verdict.

The deny (`_em_write_budget.hand_write_deny`) holds unless terminal engine-failure recovery is
authorized or a recorded PM turn directed hand work; subagent and inside-engine worker payloads are
never touched. For an admitted write, this guard asks the same verdict the Edit/Write hook asks
(`_em_write_budget.shell_write_budget`) so a heredoc, `tee`, `sed -i`, `cp` or interpreter-body
write is counted against the lane exactly as an Edit would be. A literal `cat`/`tee` heredoc body
is projected in memory; any other shape is "not projectable". A budget verdict envelope (a deny, a
latch, a residue advisory) is appended to `guard_advisory_counter` under `xs-lane-shell-write` and
dropped. No subprocess. Fail-open on a crash (DR-402).
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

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
    """The first lane-verdict envelope (deny, latch or advisory) over the command's product write
    targets, or None. Every target joins the lane record and a verdict is logged, exactly as `check`
    does; a caller that forwards the envelope (the cold host chain) reads it here. Fail-open: None."""
    if not cmd or not (any(tok in cmd for tok in _PREFILTER_TOKENS) or _interpreter_body_write(cmd)):
        return None
    try:
        if is_steering_or_read_only(cmd):
            return None
        return _check(cmd, session_id, cwd, payload or {}, _hard)
    except Exception:  # noqa: BLE001 -- fail-open: the Edit/Write hook is the hard gate
        return None


def check(cmd: str, session_id: str, cwd: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    """The deny record for an EM main-session shell write to a product code path that is not admitted
    (`_em_write_budget.hand_write_deny`), else None. Every product write target joins the lane record
    through the shared verdict -- at PreToolUse, so a later guard's deny of the command leaves the
    path counted -- and a budget verdict envelope is logged, never returned."""
    from coordinator_core.hooks import _em_post_fire

    hard: list = []
    verdict(cmd, session_id, cwd, payload, hard)
    return _em_post_fire.deny_record(_GUARD_NAME, hard[0]) if hard else None


_INTERPRETER_RE = re.compile(
    r"(?:^|[\s;&|(`])(?:[^\s;&|()]*/)?(?:python[0-9.]*|py|node|nodejs|ruby|perl|php|bash|sh|zsh|deno|bun)(?=\s)"
)
_BODY_WRITE_RE = re.compile(
    r"open\s*\([^)]*,\s*(?:mode\s*=\s*)?['\"][rwxabt+]*[wax+][rwxabt+]*['\"]|write|append|unlink|rename|copy|shutil|File\.|\.dump|truncate|\bsed\s+-i"
)
_BODY_FLAG_LETTERS = frozenset("ceECs")


def _interpreter_body_write(cmd: str) -> bool:
    """True when an interpreter is fed its program by stdin or heredoc (`-`, `-s`) or inline
    (`-c`, `-e`) and the text carries a write marker: such a body can write any path it names."""
    if not _BODY_WRITE_RE.search(cmd):
        return False
    for m in _INTERPRETER_RE.finditer(cmd):
        for tok in cmd[m.end():].split(None, 6)[:6]:
            if tok == "-":
                return True
            if not tok.startswith("-"):
                break
            if tok == "--eval" or (not tok.startswith("--") and _BODY_FLAG_LETTERS.intersection(tok[1:])):
                return True
    return False


_REDIRECT_TARGET_RE = re.compile(r"(?<![<>])(?:&>>?|\d*>\|?|\d*>>)\s*(?!&)([^\s;&|<>()]+)")

_STEERING_PROGRAMS = frozenset({"coordinator-invoke", "unimatrix-send"})
_READ_PROGRAMS = frozenset({"ls", "cat", "grep", "rg", "head", "tail", "wc", "cd", "pwd", "echo", "sleep"})
_GIT_READ_SUBCOMMANDS = frozenset({"show", "log", "diff", "status"})
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;&|\n]")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_MASK = "\x00"


def _mask(cmd: str) -> str:
    """`cmd` with every quoted span's content and every heredoc body blanked to NULs, same length, so
    operators split the structure and text that is data (a JSON argument, a heredoc fed to a program)
    never reads as shell."""
    out = list(cmd)
    i, n = 0, len(cmd)
    pending: List[str] = []
    while i < n:
        c = cmd[i]
        if c == "\n" and pending:
            i += 1
            while pending and i < n:
                end = cmd.find("\n", i)
                end = n if end < 0 else end
                line = cmd[i:end]
                for j in range(i, end):
                    out[j] = _MASK
                if line.strip() == pending[0]:
                    pending.pop(0)
                i = end + 1 if end < n else n
            continue
        if c in "'\"":
            j = i + 1
            while j < n and cmd[j] != c:
                j += 2 if (c == '"' and cmd[j] == "\\") else 1
            for k in range(i + 1, min(j, n)):
                out[k] = _MASK
            i = j + 1
            continue
        m = _HEREDOC_RE.match(cmd, i) if c == "<" else None
        if m:
            pending.append(m.group(2))
            i = m.end()
            continue
        i += 1
    return "".join(out)


def _program_admitted(raw: List[str]) -> bool:
    """One simple command: a steering program, a read-only program, a read-only git subcommand, or a
    `python -c` whose body carries no write marker."""
    idx = 0
    while idx < len(raw) and _ENV_ASSIGN_RE.match(raw[idx]):
        idx += 1
    if idx >= len(raw):
        return False
    prog = os.path.basename(raw[idx].strip("'\"").replace("\\", "/"))
    if prog in _STEERING_PROGRAMS or prog in _READ_PROGRAMS:
        return True
    rest = raw[idx + 1:]
    if prog == "git":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in ("-C", "-c") else 1
        return k < len(rest) and rest[k].strip("'\"") in _GIT_READ_SUBCOMMANDS
    if re.fullmatch(r"python[0-9.]*|py", prog):
        for k, w in enumerate(rest):
            if w == "-c" and k + 1 < len(rest):
                return not _BODY_WRITE_RE.search(rest[k + 1])
            if not w.startswith("-"):
                return False
    return False


def is_steering_or_read_only(cmd: str) -> bool:
    """True when every simple command is a steering op (`coordinator-invoke`, `unimatrix-send`) or a
    read-only command (ls, cat, grep, git show/log/diff/status, a `python -c` that only reads), with no
    redirect to a file and no command substitution. Quoted text and heredoc bodies are data."""
    masked = _mask(cmd)
    if "`" in masked or "$(" in masked:
        return False
    for m in _REDIRECT_TARGET_RE.finditer(masked):
        if cmd[m.start(1):m.end(1)].strip("'\"") != "/dev/null":
            return False
    pos = 0
    saw = False
    for sep in list(_SEGMENT_SPLIT_RE.finditer(masked)) + [None]:
        end = sep.start() if sep else len(masked)
        seg_m = masked[pos:end]
        seg_r = cmd[pos:end]
        pos = sep.end() if sep else len(masked)
        spans = [(w.start(), w.end()) for w in re.finditer(r"\S+", seg_m)]
        if not seg_m.strip(f" \t\r{_MASK}"):
            continue
        raw = [seg_r[s:e] for s, e in spans]
        if not _program_admitted(raw):
            return False
        saw = True
    return saw
_PATH_TOKEN_SPLIT_RE = re.compile(r"[\s'\"()|;&=,{}]+")


def _unprojectable_extras(cmd: str, cwd: str, root: str, found: List[Any]) -> List[Any]:
    """In-repo paths the command names but `shell_writes` did not classify as targets: every
    redirect target, and -- when a heredoc or here-string feeds something other than a literal
    `cat`/`tee` write -- every path-like token, since an interpreter body can write any of them.
    Each joins as a body-less target, so the verdict counts it as unmeasurable."""
    from coordinator_core.bash_guards.write_claim_record import _rel_if_inside

    if any(t.body is not None for t in found):
        return []
    tokens = [m.group(1) for m in _REDIRECT_TARGET_RE.finditer(cmd)]
    if "<<" in cmd or _interpreter_body_write(cmd):
        tokens.extend(_PATH_TOKEN_SPLIT_RE.split(cmd))
    seen = {t.abs_path for t in found}
    out: List[Any] = []
    for raw in tokens:
        tok = raw.strip("'\"").lstrip("<>&|")
        if not tok or tok.startswith("-") or ("/" not in tok and "." not in tok):
            continue
        if "/" not in tok and f"{tok}(" in cmd:
            continue  # a dotted call such as `sys.stdout.write(`, not a file name
        absp = os.path.normpath(tok if os.path.isabs(tok) else os.path.join(cwd, tok))
        if absp in seen or _rel_if_inside(absp, root) is None:
            continue
        seen.add(absp)
        out.append(ShellWrite(absp, None, False))
    return out


def _check(
    cmd: str, session_id: str, cwd: str, payload: Dict[str, Any], hard_sink: Optional[list] = None
) -> Optional[Dict[str, Any]]:
    from coordinator_core.bash_guards._shell_write_projection import shell_writes
    from coordinator_core.bash_guards.guard_em_post_fire_shell_write import (
        _is_git_stage_commit_only,
        _reverts_only_own_writes,
    )
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.hooks._em_write_budget import advised_deny_envelope, hand_write_deny, shell_write_budget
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
    targets = list(shell_writes(cmd, base, root))
    real = {t.abs_path for t in targets}
    targets.extend(_unprojectable_extras(cmd, base, root, targets))
    redirected = {
        os.path.normpath(r if os.path.isabs(r) else os.path.join(base, r))
        for r in (m.group(1).strip("'\"") for m in _REDIRECT_TARGET_RE.finditer(cmd))
    }
    body_writes = _interpreter_body_write(cmd)
    plain_own_write = _is_git_stage_commit_only(cmd) or _reverts_only_own_writes(cmd, base, root, session_id)

    first: Optional[Dict[str, Any]] = None
    for target in targets:
        if not plain_own_write and (target.abs_path in real or target.abs_path in redirected or body_writes):
            hard = hand_write_deny(payload, session_id, target.abs_path)
            if hard is not None:
                _log(session_id, base)
                if hard_sink is not None:
                    hard_sink.append(hard)
                return hard
        envelope = advised_deny_envelope(root, session_id, (target.abs_path,))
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
            first = envelope
    return first
