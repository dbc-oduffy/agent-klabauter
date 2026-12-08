"""coordinator_core.bash_guards.block_empty_source_push -- PreToolUse(Bash,
PowerShell) hard deny: a `git push` that can delete a remote branch by accident.

Denied, from the command text alone (zero spawns, no git config read):
  - `--delete` / `-d`;
  - a refspec `<src>:<dst>` whose source is empty (`:refs/heads/x` is a delete);
  - a source holding `$`, `$(` or a backtick that is not a literal 40-hex sha
    and not a variable proven nonempty (the variable may expand to empty at run time).

A source `$VAR` / `${VAR}` is proven nonempty only by an earlier segment of the same
command: a nonempty literal assignment run unconditionally (`VAR=abc;` or `VAR=abc &&`),
or a double-quoted `[ -n "$VAR" ]` / `test -n "$VAR"` / `[[ -n $VAR ]]` joined to the push
by `&&` links alone. A source `${VAR:?...}` is always admitted. Assignments inside
groups, pipelines, `||` branches, background jobs or `-c` payloads prove nothing, and
an empty, substituted or later reassigned value un-proves the variable.

Allowed: `--dry-run` / `-n`, a refspec without `:`, a literal 40-hex source.
Known uncovered shapes: `--mirror` and `--prune`.

Sanctioned delete route: the `delete-only` directive of `consolidate-assemble`
(`consolidate_assemble/apply.py`), which refuses a tip that is not an ancestor of HEAD.
Override: `COORDINATOR_OVERRIDE_PUSH_DELETE=1` in the call's env, for a delete
that route does not cover.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from coordinator_core.bash_guards._command_tokenizer import (
    resolve_command_positions,
    tokenize_full_command,
)
from coordinator_core.bash_guards._rewrite_support import _override
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards.block_topic_branch import (
    _PUSH_DELETE_FLAGS,
    _QUOTED_RE,
    _cd_target,
    _git_argv,
    _push_positional,
)

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 44

ANCHOR = "A-PUSH-WITH-AN-EMPTY-SOURCE-DELETES-A-BRANCH"
OVERRIDE_ENV = "COORDINATOR_OVERRIDE_PUSH_DELETE"

_PRE_FILTER_RE = re.compile(r"\bpush\b")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_DRY_RUN_FLAGS = ("-n", "--dry-run")
_BUNDLED_DELETE_RE = re.compile(r"^-[A-Za-z]*d[A-Za-z]*$")


def _unquote(tok: str) -> str:
    """The refspec with a wrapping pair of quotes dropped."""
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "'\"":
        return tok[1:-1]
    return tok


_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ASSIGN_RE = re.compile(rf"^({_NAME})=(.*)$", re.S)
_ANY_ASSIGN_RE = re.compile(rf"^[({{]*({_NAME})=")
_VAR_SRC_RE = re.compile(rf"^\$(?:({_NAME})|\{{({_NAME})\}})$")
_REQUIRED_SRC_RE = re.compile(rf"^\$\{{{_NAME}:\?[^}}$`]*\}}[^$`]*$")
_TEST_HEADS = ("[", "test", "[[")
_LEADING_KEYWORDS = ("do", "then", "else", "elif", "{", "!")


def _split_segments(tokens: List[str]) -> List[Any]:
    """Flat token stream -> [(segment tokens, connector before, connector after)]."""
    segs: List[Any] = []
    cur: List[str] = []
    before: Optional[str] = None
    for tok in tokens:
        if tok and set(tok) <= set(";&|"):
            segs.append((cur, before, tok))
            cur, before = [], tok
        else:
            cur.append(tok)
    segs.append((cur, before, None))
    return segs


def _proof_records(cmd: str) -> List[Any]:
    """Per top-level segment: (tokens, variable names proven nonempty when it runs).

    Fails closed: an unparseable command, or any construct this walk does not model,
    leaves a variable unproven.
    """
    tokens = tokenize_full_command(cmd, preserve_windows_backslashes=True)
    if not tokens:
        return []
    proven: set = set()
    guards: set = set()
    broken = False
    depth = 0
    out: List[Any] = []
    for seg, before, after in _split_segments(tokens):
        if before == ";":
            guards, broken = set(), False
        elif before is not None and before != "&&":
            broken = True
        out.append((seg, frozenset(proven | (set() if broken else guards))))
        depth_before = depth
        for tok in seg:
            if "$(" in tok:
                continue
            depth += len(tok) - len(tok.lstrip("("))
            depth -= len(tok) - len(tok.rstrip(")"))
            depth = max(depth, 0)
        grouped = (
            depth_before > 0
            or depth > 0
            or any(t.startswith("(") or t.endswith(")") or t in ("{", "}") for t in seg)
        )
        solo = (
            not grouped
            and before in (None, ";", "&&", "||")
            and after in (None, ";", "&&", "||")
        )
        _apply_segment(seg, solo, before, broken, proven, guards, cmd)
    return out


def _apply_segment(
    seg: List[str], solo: bool, before: Optional[str], broken: bool, proven: set, guards: set, cmd: str
) -> None:
    """Update `proven`/`guards` for one segment; any unmodelled mention of a name kills it."""
    head = seg[0] if seg else ""
    body = seg[1:] if head == "export" else seg
    if body and all(_ASSIGN_RE.match(t) for t in body):
        chain_start = before in (None, ";")
        for tok in body:
            name, value = _ASSIGN_RE.match(tok).groups()
            proven.discard(name)
            guards.discard(name)
            literal = value != "" and not any(c in value for c in "$`(){}")
            if literal and solo and chain_start and not broken:
                proven.add(name)
        return
    if head in _TEST_HEADS and solo and not broken:
        names = _guard_names(seg, cmd)
        if names:
            guards.update(names)
        return
    if head in ("for", "select") and len(seg) > 1:
        proven.discard(seg[1])
        guards.discard(seg[1])
    for i, tok in enumerate(seg):
        m = _ANY_ASSIGN_RE.match(tok)
        if m:
            proven.discard(m.group(1))
            guards.discard(m.group(1))
        if tok in ("unset", "read", "export", "readonly", "declare", "typeset", "local"):
            for name in seg[i + 1:]:
                bare = name.split("=", 1)[0].lstrip("-")
                proven.discard(bare)
                guards.discard(bare)


def _guard_names(seg: List[str], cmd: str) -> List[str]:
    """The variable a `-n` test segment proves nonempty (quoted in `[`/`test`), else []."""
    head = seg[0]
    if head == "[[":
        if len(seg) != 4 or seg[1] != "-n" or seg[3] != "]]":
            return []
    elif head == "[":
        if len(seg) != 4 or seg[1] != "-n" or seg[3] != "]":
            return []
    elif len(seg) != 3 or seg[1] != "-n":
        return []
    m = _VAR_SRC_RE.match(seg[2])
    if not m:
        return []
    name = m.group(1) or m.group(2)
    if head != "[[" and not re.search(rf'-n\s+"\$(?:{name}|\{{{name}\}})"', cmd):
        return []
    return [name]


def _source_proven(src: str, proven: frozenset) -> bool:
    if _REQUIRED_SRC_RE.match(src):
        return True
    m = _VAR_SRC_RE.match(src)
    return bool(m and (m.group(1) or m.group(2)) in proven)


def _offending_refspec(args: List[str], proven: frozenset = frozenset()) -> Optional[str]:
    """The first reason string for a deleting or possibly-empty-source push, else None."""
    if any(a in _DRY_RUN_FLAGS or a.startswith("--dry-run") for a in args):
        return None
    if any(a in _PUSH_DELETE_FLAGS or _BUNDLED_DELETE_RE.match(a) for a in args):
        return "--delete"
    for spec in _push_positional(args)[1:]:
        spec = _unquote(spec)
        if spec.startswith("+"):
            spec = spec[1:]
        if ":" not in spec:
            continue
        src = _unquote(spec.rpartition(":")[0])
        if src == "":
            return spec
        if ("$" in src or "`" in src) and not _SHA_RE.match(src):
            if _source_proven(src, proven):
                continue
            return spec
    return None


def _deny_record(offender: str) -> Any:
    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord,
        EscalationRoute,
        Override,
    )

    # Trap: an explicit `--delete` is a deliberate remote ref deletion, not an accidental empty
    # source; naming it "empty source" sends the reader hunting for a variable that isn't there.
    if offender == "--delete":
        summary = f"BLOCKED: `git push --delete` deletes a remote ref, which is irreversible. {ANCHOR}."
        alternative = (
            "Alternative: leave the remote ref and ask the G-EM; "
            "a merged remote branch goes through its consolidate-assemble delete-only directive."
        )
    else:
        summary = f"BLOCKED: `git push` with {offender} can delete a remote branch. {ANCHOR}."
        alternative = (
            "Alternative: push an explicit 40-char sha or branch name; "
            'or prove the variable nonempty in the same command: `SHA=<literal>; git push ... "$SHA:ref"`, '
            '`[ -n "$SHA" ] && git push ... "$SHA:ref"`, or `"${SHA:?}:ref"`; '
            "to delete a merged remote branch, run its consolidate-assemble delete-only directive."
        )
    return AlternativeRecord(
        verdict_kind="deny",
        guard_name="block-empty-source-push",
        summary=summary,
        em_text=f"{summary} {alternative}",
        members=(
            EscalationRoute(
                report_what="the branch the push was meant to update",
                authorize_what="a human running the delete",
            ),
            Override(env_var=OVERRIDE_ENV),
        ),
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if (payload.get("tool_name") or "") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd or not _PRE_FILTER_RE.search(cmd):
        return None
    cmd = cmd.replace("\r", "")
    cwd = payload.get("cwd")
    follow_cd = not any(c in _QUOTED_RE.sub("", cmd) for c in "()")
    records = _proof_records(cmd)
    cursor = 0
    for resolved in resolve_command_positions(cmd, preserve_windows_backslashes=True):
        proven: frozenset = frozenset()
        if resolved.depth == 0:
            for idx in range(cursor, len(records)):
                if records[idx][0] == resolved.raw_tokens:
                    proven, cursor = records[idx][1], idx + 1
                    break
        if follow_cd and resolved.depth == 0 and resolved.tokens[:1] == ["cd"]:
            cwd = _cd_target(cwd, resolved.tokens[1:])
            continue
        toks = list(resolved.tokens)
        while toks and toks[0] in _LEADING_KEYWORDS:
            toks = toks[1:]
        parsed = _git_argv(toks)
        if not (parsed and parsed[0] == "push"):
            continue
        offender = _offending_refspec(parsed[1], proven)
        if offender is None:
            continue
        if _override(OVERRIDE_ENV, payload=payload):
            return None
        return _deny_record(offender)
    return None
