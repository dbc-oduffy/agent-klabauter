"""coordinator_core.bash_guards.guard_head_tail_rewrite --
``check_head_tail_plumbing_rewrite`` (BX-16 shape 7 -- MULTI_PROBE_BANNER's
sibling gap for HEAD_TAIL_PLUMBING), extracted out of ``dispatch_checks.py``.

Pure move (M1 F9 widening, 2026-07-29): this module's own logic is unchanged
from its prior home. Extracted alongside ``guard_offer_git_c.py`` (beyond
either source plan's ratified scope, PM-assented per Merge Finding F9) so
`dispatch_checks.py` is wanted by two fewer waves on the critical path.

Shared helpers this module still imports from ``dispatch_checks``/the
package's shared tokenizer/shape-classifier rather than duplicating (this
file's own private helpers below -- ``_bt_head_tail_count``,
``_bt_parse_find_census_segment``, ``_bt_parse_ls_segment``,
``_bt_build_generator_lines``, ``_bt_head_short_circuit_lines``,
``_bt_tail_ring_buffer_lines`` -- are used ONLY by
``check_head_tail_plumbing_rewrite`` and each other): ``_crlf_strip``,
``_override``, ``_advisory_record``, ``_allow_rewrite_record``, ``_bt_has_redirection``
(also consumed by ``check_grep_via_bash_rewrite``'s
``_bt_grep_flags_and_operands``, which stays behind),
``_bt_grep_flags_and_operands``/``_GREP_FAMILY_BINARIES_BT`` (also consumed
by ``check_grep_via_bash_rewrite``), ``_bt_python3_invocation`` (also
consumed by ``check_find_exec_rewrite``/``check_grep_via_bash_rewrite``/
``check_multiprobe_banner_rewrite``), and the shared tokenizer/shape
classifier.

Spec backlink: coordinator-content-repo:pln-bash-guard-merged-execution-shape-a71e05 M1
"""

from __future__ import annotations

import json
import os
import shlex
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.bash_guards.dispatch_checks import (
    _GREP_FAMILY_BINARIES_BT,
    _bt_grep_flags_and_operands,
    _bt_has_redirection,
    _bt_python3_invocation,
    _crlf_strip,
    _override,
)
from coordinator_core.bash_guards._rewrite_support import (
    _advisory_record,
    _allow_rewrite_record,
    _bt_ps_python_c,
    _em_stamped,
)
from coordinator_core.bash_guards._helpers import operator_override_note
from coordinator_core.bash_guards._command_tokenizer import (
    segments_from_tokens_with_pipe_flag as _bt_segments_from_tokens_with_pipe_flag,
    token_matches_binary as _bt_token_matches_binary,
)
from coordinator_core.bash_guards._shape_classifier import (
    Shape as _BT_Shape,
    classify_command as _bt_classify_command,
)
from coordinator_core.bash_guards import _dialect
from coordinator_core import request_cwd


def _bt_head_tail_count(tokens_rest: List[str]) -> Optional[int]:
    if not tokens_rest:
        return 10
    if len(tokens_rest) == 1:
        tok = tokens_rest[0]
        if tok.startswith("-n") and tok[2:].isdigit():
            return int(tok[2:])
        if tok.startswith("-") and tok[1:].isdigit():
            return int(tok[1:])
        return None
    if len(tokens_rest) == 2 and tokens_rest[0] == "-n" and tokens_rest[1].isdigit():
        return int(tokens_rest[1])
    return None


def _bt_select_object_first_last(tokens_rest: List[str]) -> Tuple[bool, bool, Optional[int]]:
    is_head = False
    is_tail = False
    n: Optional[int] = None
    i = 0
    while i < len(tokens_rest):
        tok = tokens_rest[i]
        low = tok.lower()
        if low == "-first" and i + 1 < len(tokens_rest) and tokens_rest[i + 1].isdigit():
            if is_tail:
                return False, False, None
            is_head = True
            n = int(tokens_rest[i + 1])
            i += 2
            continue
        if low == "-last" and i + 1 < len(tokens_rest) and tokens_rest[i + 1].isdigit():
            if is_head:
                return False, False, None
            is_tail = True
            n = int(tokens_rest[i + 1])
            i += 2
            continue
        return False, False, None
    if n is None:
        return False, False, None
    return is_head, is_tail, n


def _bt_parse_find_census_segment(tokens: List[str]) -> Optional[Dict[str, Any]]:
    if not tokens or not _bt_token_matches_binary(tokens[0], "find"):
        return None
    if "-exec" in tokens:
        return None
    if _bt_has_redirection(tokens[1:]):
        return None
    pred = tokens[1:]
    path = "."
    i = 0
    if pred and not pred[0].startswith("-"):
        path = pred[0]
        i = 1
    name_pattern: Optional[str] = None
    only_files = False
    while i < len(pred):
        tok = pred[i]
        if tok == "-name" and i + 1 < len(pred):
            name_pattern = pred[i + 1]
            i += 2
            continue
        if tok == "-type" and i + 1 < len(pred):
            only_files = pred[i + 1] == "f"
            i += 2
            continue
        return None
    return {"path": path, "name_pattern": name_pattern, "only_files": only_files}


def _bt_parse_ls_segment(tokens: List[str]) -> Optional[Dict[str, Any]]:
    if not tokens or not _bt_token_matches_binary(tokens[0], "ls"):
        return None
    if _bt_has_redirection(tokens[1:]):
        return None
    path = "."
    for tok in tokens[1:]:
        if tok.startswith("-"):
            if tok not in ("-1", "-a"):
                return None
            continue
        path = tok
    return {"path": path}


def _bt_build_generator_lines(kind: str, parsed: Dict[str, Any]) -> Optional[List[str]]:
    if kind == "find":
        path = parsed["path"]
        pattern = parsed["name_pattern"]
        only_files = parsed["only_files"]
        match_expr = (
            "fnmatch.fnmatchcase(fn, %s)" % json.dumps(pattern) if pattern else "True"
        )
        entries_expr = "files" if only_files else "files + dirs"
        return [
            "import fnmatch, os, posixpath",
            "_out = []",
            "for root, dirs, files in os.walk(%s):" % json.dumps(path),
            "    for fn in sorted(%s):" % entries_expr,
            "        if %s:" % match_expr,
            "            _out.append(posixpath.join(root, fn))",
        ]
    if kind == "ls":
        path = parsed["path"]
        return [
            "import os",
            "_out = sorted(os.listdir(%s))" % json.dumps(path),
        ]
    if kind == "grep":
        flags = parsed["flags"]
        lines = [
            "import os, posixpath, re",
            "pat = re.compile(%s%s)"
            % (
                json.dumps(parsed["pattern"]),
                ", re.IGNORECASE" if "i" in flags else "",
            ),
            "targets = %s" % json.dumps(parsed["targets"]),
            "_out = []",
            "for base in targets:",
            "    walk = os.walk(base) if os.path.isdir(base) else "
            '[(posixpath.dirname(base) or ".", [], [posixpath.basename(base)])]',
            "    for root, dirs, files in walk:",
            "        for fn in sorted(files):",
            "            p = posixpath.join(root, fn)",
            "            try:",
            '                with open(p, encoding="utf-8", errors="replace") as fh:',
            "                    lines_ = fh.readlines()",
            "            except OSError:",
            "                continue",
            "            hits = [(i + 1, ln) for i, ln in enumerate(lines_) if pat.search(ln)]",
        ]
        if "l" in flags:
            lines.append("            if hits:")
            lines.append("                _out.append(p)")
        elif "c" in flags:
            lines.append("            if hits:")
            lines.append('                _out.append(p + ":" + str(len(hits)))')
        else:
            lines.append("            for lineno, ln in hits:")
            lines.append(
                '                _out.append(p + ":" + str(lineno) + ":" + ln.rstrip())'
            )
        return lines
    return None  # pragma: no cover -- callers only ever pass a recognized kind


def _bt_script_compiles(script: str) -> bool:
    """True when `script` is valid Python source; a rewrite whose script
    does not compile must yield the original command, never a broken one."""
    try:
        compile(script, "<head-tail-rewrite>", "exec")
    except (SyntaxError, ValueError):
        return False
    return True


def _bt_head_short_circuit_lines(gen_lines: List[str], n: int) -> List[str]:
    """Wrap `gen_lines` (the flat `_out.append(...)`-populating generator
    body from `_bt_build_generator_lines`, `kind` in ``{"find", "grep"}``)
    so a HEAD slice of the first `n` items stops the underlying tree/file
    walk the moment the n-th item is collected, instead of enumerating every
    remaining item only to discard it in the final `_out[:n]` slice -- the
    fix for the fork-count benchmark's finding that `head -n 5` over a large
    tree walked the WHOLE tree first, growing without a ceiling.

    Requires `n > 0` -- the caller special-cases `n <= 0` separately (there
    is nothing to collect, so the generator body is skipped entirely rather
    than run and then immediately unwound).

    Inserts an `if len(_out) >= n: raise _BtHeadDone()` guard at the SAME
    indentation immediately after every `_out.append(...)` line found (both
    `find`'s and `grep`'s generator bodies append inside nested `for`
    loops -- ANY depth of nesting is covered, since the guard is re-emitted
    at each append site's own indent, not just the outermost loop), then
    wraps the WHOLE body in `try/except _BtHeadDone: pass` so the raise
    unwinds every nesting level at once, cleanly -- a plain `break` cannot
    escape more than its own immediately-enclosing `for`, and this walk may
    be nested two or three loops deep.

    The guard fires strictly AFTER the append that reaches `n`, so `_out`
    holds AT MOST `n` items when the walk stops early (fewer only if the
    walk exhausts before reaching `n`) -- `_out[:n]` in the caller's final
    slice is then a no-op over an already-bounded list, never a behavior
    change: the SEQUENCE of collected items is unaffected by when the walk
    stops, only the amount of unnecessary extra work after item `n` is
    eliminated.

    `ls`'s generator body (`_out = sorted(os.listdir(path))`) carries no
    `_out.append(...)` call to instrument -- returned UNCHANGED (detected via
    the `any(...)` guard below). This is not a gap: `os.listdir` is a single
    syscall with no incremental/partial form, so there is no walk to
    short-circuit for that generator kind -- the caller only routes `find`/
    `grep` bodies through this function for that reason.
    """
    if not any("_out.append(" in line for line in gen_lines):
        return gen_lines
    body: List[str] = []
    for line in gen_lines:
        body.append("    " + line)
        stripped = line.lstrip()
        if stripped.startswith("_out.append("):
            indent = line[: len(line) - len(stripped)]
            body.append("    " + indent + "if len(_out) >= %d:" % n)
            body.append("    " + indent + "    raise _BtHeadDone()")
    return (
        ["class _BtHeadDone(Exception): pass", "try:"]
        + body
        + ["except _BtHeadDone:", "    pass"]
    )


def _bt_tail_ring_buffer_lines(gen_lines: List[str], kind: str, n: int) -> List[str]:
    """Bound the TAIL generator body's peak memory to O(n) via a
    `collections.deque(maxlen=n)` ring buffer, instead of accumulating the
    WHOLE stream into a plain list before slicing the last `n` off the end
    at the caller's `_out[-n:]`. Unlike the head short-circuit above, a tail
    slice genuinely needs to OBSERVE every item -- there is no way to know
    which items are the last `n` without seeing them all -- so this bounds
    memory, not walk time.

    Requires `n > 0` -- the caller special-cases `n <= 0` separately (a
    `deque(maxlen=0)` is legal but pointless; `tail -n 0`'s existing empty-
    list handling already covers it).

    `find`/`grep` generator bodies (see `_bt_build_generator_lines`)
    initialize `_out = []` then `.append(...)` inside nested loops --
    swapping the ONE init line for `_out = collections.deque(maxlen=n)` is
    sufficient: `deque.append` already evicts the oldest entry once
    `maxlen` is reached, so every later `.append(...)` call needs no
    change, and iteration order (oldest to newest) matches the original
    list's order, so the caller can print the deque directly instead of
    re-slicing it.

    `ls`'s body builds the whole line in one assignment
    (`_out = sorted(os.listdir(path))`) -- there is no incremental append to
    swap, so this appends a second line coercing the already-built list into
    a bounded deque afterward. `os.listdir` itself has no partial form (see
    `_bt_head_short_circuit_lines`'s identical note) -- this bounds the
    final RETAINED size, not the syscall itself, which still lists the
    whole directory in one call either way.

    Returns `gen_lines` UNCHANGED if no `_out = []` init line is found for a
    non-`ls` kind (defensive -- every currently recognized `find`/`grep`
    generator body emits exactly one) rather than silently skipping the
    memory bound.
    """
    if kind == "ls":
        return gen_lines + ["_out = collections.deque(_out, maxlen=%d)" % n]
    out: List[str] = []
    replaced = False
    for line in gen_lines:
        if not replaced and line.strip() == "_out = []":
            out.append(line.replace("_out = []", "_out = collections.deque(maxlen=%d)" % n))
            replaced = True
        else:
            out.append(line)
    if not replaced:
        return gen_lines
    return out


_GUARD = "head-tail-plumbing-rewrite"
_OVERRIDE_ENV = "COORDINATOR_ALLOW_HEAD_TAIL_PLUMBING"


def _em_line(msg: str, payload: Optional[Dict[str, Any]], git_root: Optional[str] = None) -> str:
    """The EM-facing text: `msg` followed by the override pointer."""
    return "%s %s" % (
        msg,
        operator_override_note(_OVERRIDE_ENV, payload=payload, git_root=git_root),
    )


def _select_object_offer(flag: str = "-First") -> Any:
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    return AdaptableOffer(
        template="<upstream command> | Select-Object %s N" % flag,
        what_to_adapt="the upstream command and N",
    )


def _python_slice_offer(binary: str) -> Any:
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    return AdaptableOffer(
        template="python3 -c 'import sys; print(\"\".join(sys.stdin.readlines()[:N]))'",
        what_to_adapt="the slice (%s) and the upstream command piped into it" % binary,
    )


def _bt_session_cwd(payload: Optional[Dict[str, Any]]) -> str:
    return (payload or {}).get("cwd") or request_cwd.current()


def _bt_root_exists(path: str, payload: Optional[Dict[str, Any]]) -> bool:
    """Whether a `find`/`ls` operand resolves against the session folder (payload `cwd`)."""
    return bool(path) and os.path.exists(os.path.join(_bt_session_cwd(payload), path))


def _bt_serve_find_census(
    up_tokens: List[str],
    is_head: bool,
    n: int,
    payload: Optional[Dict[str, Any]],
) -> Any:
    """SERVE (not rewrite) a `find`-census-into-`head`/`tail` pipeline whose upstream
    segment falls inside `coordinator_core.search.census`'s certified subset (C0's
    spike, docs/research/2026-09-10-in-process-census-evaluator-spike.md; AC13/AC14) --
    the actual in-process evaluator ASK-1 asked for. Returns the served
    `rewrite_input` envelope on success (`updatedInput.command == "true"`, the answer
    and an already-handled footer in `additionalContext`, mirroring
    `guard_inprocess_search.check`'s established shape) or `None` for anything
    `coordinator_core.search.census` declines (`Unanswerable`), a missing/malformed
    `tool_input`, or an import failure -- the caller falls back to the existing
    `python3 -c` generator rewrite UNCHANGED on `None`, never guessing at a partial
    answer (AC4).
    """
    tool_input = (payload or {}).get("tool_input") if payload else None
    if not isinstance(tool_input, dict) or not tool_input.get("command"):
        return None
    host = payload.get("host")
    if host and host != "claude":
        return None
    try:
        from coordinator_core.search import census as _census
        from coordinator_core.search.engine import Unanswerable
    except Exception:
        return None
    try:
        spec = _census.parse_find_census_segment(up_tokens)
        entries = sorted(_census.run(spec, cwd=_bt_session_cwd(payload)))
    except Unanswerable:
        return None
    except Exception:
        return None
    served = entries[:n] if is_head else (entries[-n:] if n > 0 else [])
    footer = (
        "[Answered in-process: recognized as a find census feeding "
        "head/tail, no subprocess spawned.]"
    )
    context = "%s\n\n%s" % (footer, "\n".join(served))
    return _allow_rewrite_record(
        _GUARD,
        "true",
        context,
        tool_input=tool_input,
        em_text=_em_stamped(context),
        rewrite_allow=False,
    )


def _check_head_tail_plumbing_powershell(
    cmd: str, payload: Optional[Dict[str, Any]] = None
) -> Any:
    """PowerShell-dialect leg of `check_head_tail_plumbing_rewrite` (row 13,
    docs/reference/guard-dialect-coverage.md): the `find`/`ls` upstream-
    generator recognition (`_bt_parse_find_census_segment`/
    `_bt_parse_ls_segment`/the grep-family branch) is DIALECT-NEUTRAL
    already -- `find`/`ls`/a grep-family binary is the SAME external exe
    invoked the same way from a PowerShell prompt, and `token_matches_binary`
    operates on a plain token string regardless of dialect (see `_dialect.py`
    module docstring, "Output shape") -- so only the HEAD/TAIL half of this
    shape needs a PowerShell-specific recognizer
    (`_bt_select_object_first_last`, keyed on `Select-Object -First`/
    `-Last` rather than a `head`/`tail` binary choice).

    STALE CLAIM CORRECTED (C3, pln-the-shape-classifier-reaches-a-e743e5):
    this docstring used to say "there is no PowerShell-dialect
    `_shape_classifier.classify_command` this module can call" -- C2 of that
    plan made that sentence false; the classifier's POWERSHELL table now
    exists. It remains correct that this function does NOT call it: D3 (that
    plan's own negative spec) rules an in-process cmdlet like `Select-Object
    -First N` is never a classifier shape MEMBER -- it forks nothing on its
    own, so `_shape_classifier`'s POWERSHELL table carries no HEAD_TAIL_
    PLUMBING entry keyed on it (that shape's classifier detector is the
    bash-native `head`/`tail`-binary predicate, reused unchanged, which a
    `Select-Object` cmdlet never matches). This function's own `Select-Object
    -First`/`-Last` recognition is therefore a guard-level concern, not a
    classifier one -- re-deriving just the ONE gate it needs locally (does
    any segment pipe into a `Select-Object -First`/`-Last` invocation at
    all) is correct on its own terms, not a workaround for a capability gap
    that no longer exists.
    Returns bare `None` (a genuine clean, not a decline) for any PowerShell
    command that never pipes into `Select-Object`/`select` at all.
    """
    tokens = _dialect.tokenize_command(
        cmd, _dialect.Dialect.POWERSHELL, guard_name="guard_head_tail_rewrite"
    )
    if tokens is None:
        return None

    segments = _bt_segments_from_tokens_with_pipe_flag(tokens)

    def _is_select_object(tok: str) -> bool:
        return _bt_token_matches_binary(tok, "Select-Object") or _bt_token_matches_binary(
            tok, "select"
        )

    has_select_object_target = any(
        pipe_before and seg_tokens and _is_select_object(seg_tokens[0])
        for seg_tokens, pipe_before in segments
    )
    if not has_select_object_target:
        return None

    if len(segments) != 2:
        return None
    (up_tokens, up_pipe_before), (ht_tokens, ht_pipe_before) = segments
    if up_pipe_before or not ht_pipe_before or not ht_tokens or not up_tokens:
        return None
    if not _is_select_object(ht_tokens[0]):
        return None
    # The PowerShell tokenizer keeps quotes; a quoted `-name` pattern would match nothing.
    up_tokens = [
        t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "'\"" else t for t in up_tokens
    ]

    is_head, is_tail, n = _bt_select_object_first_last(ht_tokens[1:])
    if n is None:
        msg = (
            "Advisory: '... | %s' truncates output via an extra subprocess "
            "-- this rewrite recognizes '-First N' and '-Last N' forms "
            "only; this invocation's own arguments ('%s') are not one of "
            "those, so the rewrite is not offered automatically."
            % (ht_tokens[0], " ".join(ht_tokens[1:]))
        )
        return _advisory_record(
            _GUARD,
            msg,
            (_select_object_offer(),),
            _OVERRIDE_ENV,
            em_text=_em_line(msg, payload),
        )

    kind: Optional[str] = None
    parsed: Optional[Dict[str, Any]] = None
    if _bt_token_matches_binary(up_tokens[0], "find"):
        parsed = _bt_parse_find_census_segment(up_tokens)
        kind = "find" if parsed else None
    elif _bt_token_matches_binary(up_tokens[0], "ls"):
        parsed = _bt_parse_ls_segment(up_tokens)
        kind = "ls" if parsed else None
    elif any(_bt_token_matches_binary(up_tokens[0], b) for b in _GREP_FAMILY_BINARIES_BT):
        parsed = _bt_grep_flags_and_operands(up_tokens)
        kind = "grep" if parsed else None

    if kind is None or parsed is None:
        return None

    if kind in ("find", "ls") and not _bt_root_exists(parsed["path"], payload):
        return None

    if kind == "find":
        served = _bt_serve_find_census(up_tokens, is_head, n, payload)
        if served is not None:
            return served

    gen_lines = _bt_build_generator_lines(kind, parsed)
    if gen_lines is None:  # pragma: no cover -- defensive, kind is always recognized here
        return None

    if is_head:
        slice_expr = "_out[:%d]" % n
        if n > 0:
            body_lines = _bt_head_short_circuit_lines(gen_lines, n)
        else:
            body_lines = ["_out = []"]
    elif n > 0:
        slice_expr = "_out"
        body_lines = ["import collections"] + _bt_tail_ring_buffer_lines(gen_lines, kind, n)
    else:
        slice_expr = "[]"
        body_lines = gen_lines

    script_lines = body_lines + ["for _l in %s:" % slice_expr, "    print(_l)"]
    script = "\n".join(script_lines)
    if not _bt_script_compiles(script):
        return None
    return _allow_rewrite_record(
        _GUARD,
        _bt_ps_python_c(script),
        "Auto-rewrite: '%s' piped through head/tail forked twice; "
        "replaced with one python3 -c doing the same slice." % (ht_tokens[0],),
        override_env=_OVERRIDE_ENV,
        em_text=_em_line(
            "Auto-rewrite: '%s' piped through head/tail forked twice; "
            "replaced with one python3 -c doing the same slice." % (ht_tokens[0],),
            payload,
        ),
    )


def _bash_shaped_head_tail_advisory_powershell(
    cmd: str, payload: Optional[Dict[str, Any]]
) -> Any:
    """A `<generator> | head/tail` pipeline sent through the PowerShell tool.
    Advises only: the bash rewrite (`updatedInput`, `python3 -c`) is not a
    valid PowerShell command, so the remedy offered is `Select-Object`."""
    classification = _bt_classify_command(cmd)
    if classification.tokens is None or not classification.has_shape(
        _BT_Shape.HEAD_TAIL_PLUMBING
    ):
        return None
    segments = _bt_segments_from_tokens_with_pipe_flag(classification.tokens)
    if len(segments) != 2:
        return None
    (up_tokens, up_pipe_before), (ht_tokens, ht_pipe_before) = segments
    if up_pipe_before or not ht_pipe_before or not ht_tokens or not up_tokens:
        return None
    if not any(_bt_token_matches_binary(ht_tokens[0], b) for b in ("head", "tail")):
        return None
    flag = "-First" if _bt_token_matches_binary(ht_tokens[0], "head") else "-Last"
    return _advisory_record(
        _GUARD,
        "Advisory: '... | %s' truncates output via an extra subprocess -- "
        "use Select-Object %s N in-process." % (ht_tokens[0], flag),
        (_select_object_offer(flag),),
        _OVERRIDE_ENV,
        em_text=_em_line(
            "Advisory: '... | %s' truncates output via an extra subprocess -- "
            "use '... | Select-Object %s N' in-process." % (ht_tokens[0], flag),
            payload,
        ),
    )


def check_head_tail_plumbing_rewrite(
    cmd: str,
    session_id: str = "",
    dialect: "Optional[_dialect.Dialect]" = None,
    payload: Optional[Dict[str, Any]] = None,
    git_root: Optional[str] = None,
) -> Any:
    """BX-16 shape 7 (BX-8's rewrite target, head/tail half) -- `... | head
    -n N` / `... | tail -n N` truncates a subprocess's output via ANOTHER
    subprocess. A third of all measured forks are this text-plumbing shape
    rather than the question being asked (BX-8's own body) -- the founding
    incident's own flagship example (`find ... -exec sh -c ...` piped
    through `head`) is `check_find_exec_rewrite`'s shape, not this one; this
    check owns the SIMPLE-generator-into-head/tail pipelines
    (`find`/`ls`/`grep` feeding `head`/`tail`, no `-exec`).

    Auto-rewrites to a single `python3 -c` one-liner reproducing the SAME
    generator output and slicing head/tail inside that ONE python3
    subprocess -- one fork replacing the pipeline's two, never zero: the
    rewrite is itself a real fork+exec, and calling it "in-process" (as
    this docstring and three sibling messages in this module did until
    2026-07-29) is the false-capability claim `_alternative_liveness.py`'s
    `_capability_id` docstring already names for this guard --
    when the entire observable output is reproducible -- the upstream stage
    is one of `_bt_parse_find_census_segment`/`_bt_parse_ls_segment`/the
    substitutable-residue grep form (`_bt_grep_flags_and_operands`, same
    rule as `check_grep_via_bash_rewrite`), the pipeline is exactly two
    segments (no further composition after `head`/`tail`), and the
    `head`/`tail` count is one of `_bt_head_tail_count`'s recognized forms.
    Advises with a skeleton, unchanged command, when any stage is not.
    Never denies -- see this section's module comment.

    AC16 CALLEE-GRAPH AUDIT (C6, pln-the-shape-classifier-reaches-a-e743e5):
    this function's own `dialect` gate below (`if dialect is Dialect.
    POWERSHELL`) already dispatches correctly -- the risk C6 exists to close
    is a CALLER that reaches PowerShell text down to this function's BASH-
    default branch without ever passing `dialect=Dialect.POWERSHELL`. Audited
    both live call sites at the time `guard_multiprobe_banner.py` and
    `guard_plumbing_and_loops.py` had their own `MATCHERS` widened in this
    same change:

      - `guard_plumbing_and_loops.py` -- SAFE. `check()`'s own
        `if dialect is _dialect.Dialect.POWERSHELL: return _verdict_
        powershell(...)` runs BEFORE either of its two calls into this
        function (`_verdict_head_tail` -> here with no `dialect=`, only
        reachable once `check()` has already ruled out POWERSHELL;
        `_verdict_powershell` -> here WITH `dialect=Dialect.POWERSHELL`
        explicitly). Neither call site can hand this function PowerShell
        text on the BASH-default branch.
      - `guard_multiprobe_banner.py` -- was NOT safe (its own seam call,
        `check_multiprobe_banner_rewrite` in `dispatch_checks.py`, has the
        identical bash-default shape as this function but no `dialect=`
        parameter at all to gate with) -- fixed in this same change by
        gating that call to `Dialect.BASH` at the call site instead (see
        that module's `_POWERSHELL_BANNER_GENERIC_SUMMARY` comment).

    This function's own BASH-default (`dialect=None` behaves identically to
    `dialect=Dialect.BASH`) is D1's contract, not a gap: "a caller not
    participating in dialect routing passes nothing [and] gets `Dialect.
    BASH` -- today's behaviour exactly." The dispatch.py `"head-tail-
    plumbing-rewrite"` chain entry (a SEPARATE registration from either
    guard above, out of this chunk's write scope) calls this function with
    no `dialect=` too, but its own `matchers=("Bash",)` is a literal in
    `dispatch.py`, not sourced from this module -- that entry cannot reach
    this function on a PowerShell payload regardless of anything this file
    declares, so no module-level `MATCHERS` is added here (there is no
    consumer that would read it).
    """
    if not cmd:
        return None
    cmd = _crlf_strip(cmd)
    if _override("COORDINATOR_ALLOW_HEAD_TAIL_PLUMBING"):
        return None

    if dialect is _dialect.Dialect.POWERSHELL:
        ps_result = _check_head_tail_plumbing_powershell(cmd, payload=payload)
        if ps_result is not None:
            return ps_result
        return _bash_shaped_head_tail_advisory_powershell(cmd, payload)

    classification = _bt_classify_command(cmd)
    if classification.tokens is None:
        return None
    if not classification.has_shape(_BT_Shape.HEAD_TAIL_PLUMBING):
        return None

    segments = _bt_segments_from_tokens_with_pipe_flag(classification.tokens)
    if len(segments) != 2:
        return None
    (up_tokens, up_pipe_before), (ht_tokens, ht_pipe_before) = segments
    if up_pipe_before or not ht_pipe_before or not ht_tokens or not up_tokens:
        return None
    is_head = _bt_token_matches_binary(ht_tokens[0], "head")
    is_tail = _bt_token_matches_binary(ht_tokens[0], "tail")
    if not (is_head or is_tail):
        return None  # HEAD_TAIL_PLUMBING matched on a different segment; not ours

    n = _bt_head_tail_count(ht_tokens[1:])
    if n is None:
        msg = (
            "Advisory: '... | %s' truncates output via an extra subprocess -- "
            "this rewrite recognizes bare '%s', '%s -N', and '%s -n N' "
            "line-count forms only; this invocation's own arguments ('%s') "
            "are not one of those, so the rewrite is not offered "
            "automatically."
            % (
                ht_tokens[0],
                ht_tokens[0],
                ht_tokens[0],
                ht_tokens[0],
                " ".join(ht_tokens[1:]),
            )
        )
        return _advisory_record(
            _GUARD,
            msg,
            (_python_slice_offer(ht_tokens[0]),),
            _OVERRIDE_ENV,
            em_text=_em_line(msg, payload, git_root),
        )

    kind: Optional[str] = None
    parsed: Optional[Dict[str, Any]] = None
    if _bt_token_matches_binary(up_tokens[0], "find"):
        parsed = _bt_parse_find_census_segment(up_tokens)
        kind = "find" if parsed else None
    elif _bt_token_matches_binary(up_tokens[0], "ls"):
        parsed = _bt_parse_ls_segment(up_tokens)
        kind = "ls" if parsed else None
    elif any(_bt_token_matches_binary(up_tokens[0], b) for b in _GREP_FAMILY_BINARIES_BT):
        parsed = _bt_grep_flags_and_operands(up_tokens)
        kind = "grep" if parsed else None

    if kind is None or parsed is None:
        return None

    # Fail open when the upstream `find`/`ls` root does not resolve on THIS
    # host -- an unquoted Windows path (`find C:\Users\x\tmp`) is
    # de-escaped by bash's own tokenizing before this guard ever sees it
    # (`C:\Users\x\tmp` -> `C:Usersxtmp`; not this guard's doing, see
    # `_command_tokenizer.py`'s own module docstring), and the generated
    # `os.walk`/`os.listdir` root would then be that same de-separated,
    # non-existent path. Left alone, the ORIGINAL `find`/`ls` command would
    # fail LOUDLY (`find: 'C:Usersxtmp': No such file or directory`) --
    # substituting a rewrite here instead would swap that loud failure for
    # a silent, zero-line, exit-0 result an agent reads as "no matches"
    # rather than "your path was wrong". Not offering the rewrite (`None`,
    # not `_advisory`) lets the original command run and produce its own
    # error -- no guess at intent, no attempt to repair the path. A root
    # that DOES exist is completely unaffected by this check.
    if kind in ("find", "ls") and not _bt_root_exists(parsed["path"], payload):
        return None

    # SERVE the answer in-process instead of handing back a python3 one-liner,
    # for the `find`-census shape C0's spike (docs/research/2026-09-10-in-
    # process-census-evaluator-spike.md) certified faithful. `None` here means
    # `coordinator_core.search.census` declined the shape -- fall through to
    # the existing generator rewrite below UNCHANGED, never guessing (AC4).
    if kind == "find":
        served = _bt_serve_find_census(up_tokens, is_head, n, payload)
        if served is not None:
            return served

    gen_lines = _bt_build_generator_lines(kind, parsed)
    if gen_lines is None:  # pragma: no cover -- defensive, kind is always recognized here
        return None

    if is_head:
        slice_expr = "_out[:%d]" % n
        if n > 0:
            body_lines = _bt_head_short_circuit_lines(gen_lines, n)
        else:
            body_lines = ["_out = []"]
    # TAIL: the whole stream must still be OBSERVED (there is no way to know
    # which items are the last `n` without seeing them all), so this bounds
    # MEMORY via a fixed-size ring (`_bt_tail_ring_buffer_lines`) rather than
    # walk time -- `_out` is already exactly the last `n` items once the
    # ring buffer is in place, so the final slice collapses to `_out` itself
    # instead of re-slicing a list that was never allowed to grow past `n`.
    elif n > 0:
        slice_expr = "_out"
        body_lines = ["import collections"] + _bt_tail_ring_buffer_lines(gen_lines, kind, n)
    else:
        slice_expr = "[]"
        body_lines = gen_lines

    script_lines = body_lines + ["for _l in %s:" % slice_expr, "    print(_l)"]
    script = "\n".join(script_lines)
    if not _bt_script_compiles(script):
        return None
    return _allow_rewrite_record(
        _GUARD,
        "%s -c %s" % (_bt_python3_invocation(), shlex.quote(script)),
        "Auto-rewrite: '%s' piped through head/tail forked twice; "
        "replaced with one python3 -c doing the same slice." % (ht_tokens[0],),
        override_env=_OVERRIDE_ENV,
        em_text=_em_line(
            "Auto-rewrite: '%s' piped through head/tail forked twice; "
            "replaced with one python3 -c doing the same slice." % (ht_tokens[0],),
            payload,
            git_root,
        ),
    )
