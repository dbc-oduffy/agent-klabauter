"""Shared shell write targets and the Bash memory cap."""

from __future__ import annotations
import os
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple
from coordinator_core.bash_guards._command_tokenizer import (
    ResolutionConfidence,
    normalize_executable_basename,
    resolve_command_positions,
)
from coordinator_core.bash_guards._sentinel_creation_guard import (
    _BUNDLED_C_FLAG_RE,
    _C_FLAG_INTERPRETERS,
)
from coordinator_core.bash_guards._dialect import Dialect, dialect_from_tool_name
from coordinator_core.bash_guards._write_bump_applicability import (
    bump_applies,
    is_agent_memory_store_path,
    resolve_launch_anchor,
    session_anchor_has_git_repo,
)
from coordinator_core.bash_guards._write_bump_marker import resolve_gitdir
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    _host_is_windows,
    extract_interpreter_payload_write_sink_targets,
    extract_write_sink_targets_for_segment,
    interpreter_write_target_readings,
    nearest_existing_ancestor as _nearest_existing_ancestor,
    resolve_relative as _resolve_relative,
)
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.write_guards.guard_memory_store_cap import bash_write_verdict
from coordinator_core import request_cwd


def _levelled_deny(guard_name: str, reason: str, apply_level: Any, **level_kwargs: Any) -> Any:
    """The deny record for ``reason``; a non-strict guard level returns the levelled envelope.

    The EM text is ``reason`` verbatim, so the EM render is the legacy envelope byte for byte.
    """
    from coordinator_core.guard_messages.alternative_record import (
        AdaptableOffer,
        AlternativeRecord,
        Audience,
        EscalationRoute,
    )
    from coordinator_core.guard_messages.render import render

    record = AlternativeRecord(
        verdict_kind="deny",
        guard_name=guard_name,
        summary=reason,
        em_text=reason,
        members=(
            AdaptableOffer(
                template="write under <repo>/scratch/ or the session scratchpad instead",
                what_to_adapt="<repo>",
            ),
            EscalationRoute(
                report_what="the refused write target to whoever dispatched you",
                authorize_what="a write outside this session's repo",
            ),
        ),
    )
    envelope = render(record, Audience.EM)
    leveled = apply_level(guard_name, envelope, **level_kwargs)
    return record if leveled == envelope else leveled


def _is_under(candidate_cf: str, parent_cf: str) -> bool:
    parent_stripped = parent_cf.rstrip("/")
    return candidate_cf == parent_stripped or candidate_cf.startswith(parent_stripped + "/")


def _extract_inline_c_payload(tokens_after_interpreter: List[str]) -> Optional[str]:
    """Mirrors `_command_tokenizer._extract_dash_c_payload`'s own scan
    (standalone `-c` or a bundled short flag containing `c`, e.g. `-ic`),
    reusing `_BUNDLED_C_FLAG_RE` per this chunk's own reuse instruction
    rather than re-deriving the pattern. Returns the token immediately
    following the flag, or `None` if no such flag/payload is present."""
    n = len(tokens_after_interpreter)
    for i, tok in enumerate(tokens_after_interpreter):
        is_c_flag = tok == "-c" or (
            tok != "-"
            and tok.startswith("-")
            and not tok.startswith("--")
            and _BUNDLED_C_FLAG_RE.match(tok)
        )
        if is_c_flag:
            return tokens_after_interpreter[i + 1] if i + 1 < n else None
    return None


_PROBE_BASE_A = os.path.abspath(os.sep + "probe-a")
_PROBE_BASE_B = os.path.abspath(os.sep + "probe-b")


def _is_relative_target(raw_target: str) -> bool:
    """True when `raw_target` resolves differently under two distinct bases --
    i.e. its value depends on a cwd the caller does not know. Uses the same
    `_resolve_relative` the candidates go through, so MSYS/drive/`~` absolutes
    classify as the guard itself sees them."""
    return _resolve_relative(_PROBE_BASE_A, raw_target) != _resolve_relative(
        _PROBE_BASE_B, raw_target
    )


def _iter_write_sink_candidates(
    cmd: str, cwd: Optional[str], preserve_windows_backslashes: Optional[bool] = None
) -> Iterator[Tuple[str, str, str]]:
    """Yield `(resolved_target, head_base, raw_target)` for every write-sink
    candidate this command carries -- every depth of `resolve_command_positions`'s own
    result (so `bash`/`sh`/`zsh -c` payloads, already unwrapped by that
    shared tokenizer, are covered for free), PLUS a manual unwrap of any
    depth-0 `python`/`python3 -c` payload (the one leg the shared tokenizer
    does not auto-recurse -- see module docstring).

    `preserve_windows_backslashes` defaults to `None`, which resolves to
    `_host_is_windows()` -- every caller before this parameter existed gets
    byte-identical behavior. An explicit `True`/`False` lets a caller force
    the OTHER resolution for the SAME `cmd`/`cwd` -- `_no_git_repo_target_
    label` below is the one caller that does, running this generator a
    second time with the flag forced OFF to see what THIS SAME quote-aware
    extraction path resolves an unquoted-backslash token to once bash's own
    escape rule (not this guard's opt-in preservation) applies -- see that
    function's own docstring for why a second run through this real
    extraction path is correct where a naive re-lex of an already-dequoted
    token is not.

    `raw_target` (R1, docs/plans/2026-08-08-the-bump-message-never-showed-
    the-operat.md) is the literal token this segment carried BEFORE
    `_resolve_relative`/`translate_msys_path` touched it -- captured here,
    at the point of extraction, rather than reconstructed later from
    `target_dir` (AC2: a reconstructed value is the translated path wearing
    a different label, not a raw token).

    `cd` cwd-tracking applies only at depth 0 -- a `cd` inside a nested `-c`
    payload does not move the OUTER command's own effective cwd, and
    tracking it there too is disproportionate for a passable speed bump
    (fail-open direction: under-tracking a nested `cd` only means an
    under-resolved candidate path, dropped harmlessly by the caller's own
    `resolve_gitdir` check, never a false deny).

    `target_dir` is NOT YET resolved to a git root -- callers do that via
    `resolve_gitdir`/`nearest_existing_ancestor`.

    ALSO yields, once, every candidate `_write_bump_sink_shapes.extract_
    interpreter_payload_write_sink_targets` finds inside `cmd`'s own heredoc
    bodies and `python`/`python3 -c` payloads (2026-08-14 PM-ratified
    reversal -- see module docstring, "WRITE-SINK CLASSIFICATION"). These
    are resolved against the `effective_cwd` the depth-0 `cd` walk ends on:
    the extractor carries no position, and the dominant shape is `cd <dir>
    && python3 - <<EOF ... open('rel','w')`, where the payload runs in the
    cd'd directory -- resolving against the starting cwd read a mirror write
    as in-repo. When a depth-0 `cd` could not be resolved, the cwd is
    unknown, so a RELATIVE payload target is dropped (never composed onto a
    guessed base); an absolute one still yields.

    `resolve_command_positions` (both here and the nested `-c`-payload
    re-entry below) is called with `preserve_windows_backslashes=
    _host_is_windows()` -- see `bump_foreign_repo_write._iter_write_sink_
    candidates`'s own docstring (C2, docs/plans/2026-08-10-carve-claude-out-
    and-close-the-backslash-bypass.md, AC5-AC6) for the mangled-token defect
    this closes; both write-bump guards share this ONE opt-in flag on the
    shared tokenizer rather than each re-deriving their own normalization.

    Negative-spec: this flag makes the guard rule on the TYPED path, not the
    EXECUTED one -- deliberate. Modelling execution instead would mean
    ALLOWING an unquoted-backslash write and leaving the operator a silent
    junk file (Git Bash consumes an unquoted backslash exactly as `shlex`
    does, per state/audits/2026-08-07-bash-guard-tokenizer-eats-windows-
    path-separators.md's measured probes -- `echo probe > sub\\dir\\out.txt`
    lands as `subdirout.txt` in cwd, never at the typed path). The
    Bash-leg tokenizer mangling this flag reverses is NOT otherwise a
    defect for THIS tool's executor, for the identical reason: Git Bash
    mangles the same unquoted backslashes the same way, so a target this
    flag resolves from an unquoted backslash token never lands where it
    was typed either -- see `_no_git_repo_target_label` below,
    which names that real landing name in the denial rather than only the
    typed one.
    """
    if not cmd or not cmd.strip():
        return
    preserve = _host_is_windows() if preserve_windows_backslashes is None else preserve_windows_backslashes
    try:
        resolved_segments = resolve_command_positions(
            cmd, preserve_windows_backslashes=preserve
        )
    except Exception:  # noqa: BLE001 -- fail open, never let a parse crash reach the dispatcher
        return

    effective_cwd = cwd or request_cwd.current()
    cwd_unknown = False
    for rc in resolved_segments:
        if rc.confidence == ResolutionConfidence.UNRESOLVED or not rc.tokens:
            continue
        head_base = normalize_executable_basename(rc.tokens[0])

        if rc.depth == 0 and head_base == "cd":
            positional = [t for t in rc.tokens[1:] if not t.startswith("-")]
            if len(positional) == 1:
                resolved = None
                if "$" not in positional[0] and "`" not in positional[0]:
                    resolved = _resolve_relative(effective_cwd, positional[0])
                if resolved is not None:
                    effective_cwd = resolved
                else:
                    cwd_unknown = True
            continue

        for raw_target in extract_write_sink_targets_for_segment(rc.tokens, head_base):
            resolved_target = _resolve_relative(effective_cwd, raw_target)
            if resolved_target is None:
                continue
            yield (resolved_target, head_base, raw_target)

        if rc.depth == 0 and head_base in _C_FLAG_INTERPRETERS:
            inline_payload = _extract_inline_c_payload(rc.tokens[1:])
            if not inline_payload:
                continue
            try:
                nested_segments = resolve_command_positions(
                    inline_payload, preserve_windows_backslashes=preserve
                )
            except Exception:  # noqa: BLE001 -- fail open
                continue
            for nrc in nested_segments:
                if nrc.confidence == ResolutionConfidence.UNRESOLVED or not nrc.tokens:
                    continue
                nested_head = normalize_executable_basename(nrc.tokens[0])
                for raw_target in extract_write_sink_targets_for_segment(nrc.tokens, nested_head):
                    resolved_target = _resolve_relative(effective_cwd, raw_target)
                    if resolved_target is None:
                        continue
                    yield (resolved_target, nested_head, raw_target)

    for payload_target in extract_interpreter_payload_write_sink_targets(cmd):
        if cwd_unknown and _is_relative_target(payload_target):
            continue
        for raw_target in interpreter_write_target_readings(payload_target, effective_cwd):
            resolved_target = _resolve_relative(effective_cwd, raw_target)
            if resolved_target is None:
                continue
            yield (resolved_target, "interpreter-payload", raw_target)


_UNEXPANDED_VAR_TARGET_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")
_ASSIGNED_NAME_RE = re.compile(
    r"(?:^|[\s;&|(])(?:(?:export|local|declare|readonly|typeset)\s+(?:-\w+\s+)*)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\+?="
    r"|\bfor\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b"
    r"|\bread\s+(?:-\w+\s+)*([A-Za-z_][A-Za-z0-9_]*)"
)


def _names_assigned_in(cmd: str) -> frozenset:
    return frozenset(n for m in _ASSIGNED_NAME_RE.finditer(cmd) for n in m.groups() if n)


def _is_unexpanded_variable_target(raw_target: str, assigned: frozenset = frozenset()) -> bool:
    """True when `raw_target` is NOTHING but a bare, never-expanded shell
    variable reference (`$D`, `${D}`) -- the shape a redirect/mv/cp target
    takes when the caller meant to interpolate a variable that was never
    set or exported, so bash passes the LITERAL text through unexpanded and
    the write lands at a file/directory named after the variable itself,
    not its intended value (state/bug-backlog/2026-08-14-write-guards-fail-
    open-on-unexpanded-variable-targets-4a1e7c93b256.yaml).

    Deliberately SHAPE-only, never an evaluation: this function does not
    and must not attempt to look up whether the named variable actually
    has a value (the bug record's own scoping caution -- "the fix must not
    become variable expansion", a much larger and more fragile thing than
    detecting this one shape). Quotes are stripped first because bash
    performs no parameter expansion difference between `$D` and `"$D"` --
    both are still literally unexpanded if the variable itself was never
    set; only single-quoting (`'$D'`) suppresses expansion by shell rule,
    but that case is indistinguishable from "author really did want the
    literal string `$D`" and is correctly left alone -- SEE NEGATIVE-SPEC.

    Negative-spec:
      - Does NOT fire on `$D/sub/out.txt` or `out-$D.txt` -- a variable
        used as part of a larger path is not this guard's concern; only a
        target that is the bare reference and nothing else matches.
      - Does NOT fire on `$(cmd)`/backtick command substitution -- that is
        a different, unrelated shell construct, not an unexpanded simple
        variable.
      - Does NOT resolve, evaluate, or look up the named variable's actual
        value anywhere in this module.
      - Does NOT fire on a name in `assigned` -- one the same command sets
        (`D=/x/t; mkdir -p $D`). Its value is known to exist; only whether
        it is outside the repo is unknown, and that is not this shape.
    """
    stripped = raw_target.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ('"', "'"):
        stripped = stripped[1:-1]
    m = _UNEXPANDED_VAR_TARGET_RE.match(stripped)
    return bool(m) and m.group(1) not in assigned


def check_memory_write(
    cmd: str, session_id: str, cwd: str, payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Preserve the Bash memory-store cap for resolved non-repository targets."""
    if not cmd or not cmd.strip() or not session_id:
        return None
    if dialect_from_tool_name(payload.get("tool_name") if isinstance(payload, dict) else None) is Dialect.POWERSHELL:
        return None
    env = os.environ
    if not bump_applies(session_id, cwd=cwd, env=env):
        return None
    candidates = list(_iter_write_sink_candidates(cmd, cwd))
    if not candidates or not session_anchor_has_git_repo(session_id, cwd=cwd, env=env):
        return None
    anchor = resolve_launch_anchor(session_id, cwd=cwd, env=env)
    if not anchor or resolve_gitdir(anchor) is None:
        return None
    assigned = _names_assigned_in(cmd)
    for target, _, raw_target in candidates:
        if _is_unexpanded_variable_target(raw_target, assigned):
            continue
        probe = _nearest_existing_ancestor(target)
        if probe is None or resolve_gitdir(probe) is not None or not is_agent_memory_store_path(probe):
            continue
        reason = bash_write_verdict(target)
        if reason:
            return _levelled_deny("guard-memory-store-cap", reason, apply_guard_level, risk=reason)
    return None
