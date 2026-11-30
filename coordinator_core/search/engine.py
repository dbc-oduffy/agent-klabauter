"""coordinator_core.search.engine -- answer a grep-shaped Bash command IN-PROCESS.

Purpose: parse a grep-family Bash command (optionally with pipe-connected downstream
stages), execute the search inside the calling process, and render exactly what the
command would have printed -- so the coordinator PreToolUse(Bash) hook can ANSWER a
search instead of spawning one.

Why in-process is the whole point
---------------------------------
The coordinator PreToolUse(Bash) dispatcher is already a Python process, spawned on
every Bash tool call (`coordinator/hooks/hooks.json` -> `preuse-bash-dispatch.py`).
That interpreter startup -- measured ~38ms on the authoring host -- is paid
unconditionally, before any guard logic runs. A search executed in THAT process
therefore costs zero additional forks.

This is the only construction under which the claim the guard package used to make
("the harness can do this search in-process / no subprocess fork") is actually true.
The shipped alternative it replaced rewrote the command into a SECOND `python3 -c`
subprocess -- which pays the same startup again and saves no fork at all on the
dominant shape.

Why it also absorbs the downstream pipeline stage
--------------------------------------------------
Measured against a 69,329-command corpus: bare single-segment grep -- the only shape a
Bash-to-Bash rewrite can even attempt -- is 2.7% of real usage. 97.3% is a pipeline or
chain, and the single most common real shape is `grep -n PAT path | <cmd>`. A rewrite
can only ever replace the grep segment, leaving the downstream fork in place; answering
in-process collapses `| head -20` into a slice and `| wc -l` into a count, taking the
whole command to zero forks.

Negative-spec -- what this module deliberately does NOT do:
  - Does NOT answer a command whose grep is fed by an upstream stage
    (`<cmd> | grep ...`). That upstream output does not exist until the upstream command
    runs, so there is nothing to search. ~74% of real search-shaped commands are this
    shape and they correctly stay on bash; this module refuses rather than guessing.
  - Does NOT answer a `;`/`&&`-joined compound. Other real work is sequenced around the
    grep, and answering only the grep half would silently drop it.
  - Does NOT translate regex dialects itself. `coordinator_core.search.regex_translate`
    owns that, refusal discipline included; a second translation here would drift.
  - Does NOT answer when a cap truncated the result AND a downstream stage needs the
    complete input (`wc`, `sort`, `uniq`, `tail`). A truncated count is a confidently
    wrong answer, which is worse than any refusal -- see `Stage.needs_complete_input`.
  - Does NOT emit or apply a rewrite. It either answers fully and faithfully, or returns
    None and lets existing guard behaviour proceed untouched.
  - Does NOT treat an unreadable file as an empty one. A file the process cannot open
    is a hole in the result set, not an absence of matches, and under concurrent peers
    the holes land on the files being edited. See `_read_text`.
  - Does NOT treat an operand the shell would have resolved as an opaque filename. See
    `_expand_targets`: an unexpanded glob or a nonexistent operand refuses, because both
    otherwise render as an authoritative "(no matches)" for a search that never ran.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from coordinator_core.search.regex_translate import translate as _translate_pattern
from coordinator_core.warm.polite_io import ReadRateLimiter, open_bulk

#: Hot-path caps. This module runs inside the PreToolUse hook, which gates EVERY Bash
#: call -- unbounded work here does not merely slow one command, it wedges the session.
#: These are correctness-relevant, not defensive garnish: exceeding one is what flips an
#: answer into a refusal when a downstream stage cannot tolerate truncation.
#:
#: MAX_PROCESS_SECONDS is measured against `time.process_time()` (this process's own
#: user+system CPU time), never wall clock. `time.perf_counter()` -- what this constant
#: was checked against before -- is wall clock, the instrument CLAUDE.md forbids for
#: exactly this reason ("process time and spawn count, never wall clock -- wall clock
#: measures peer load"): under the box's normal 50-70 concurrent sessions, a wall-clock
#: cap fires EARLIER the busier the box is, truncating answers that would have completed
#: and charging this search for load it did not cause. Observed live on this box: an
#: ordinary two-term grep returned "2500ms ... truncated at the time-cap" under load that
#: never touched the CPU this search itself consumed.
#:
#: `benchmarks.process_time.batched_process_time_ms` is NOT reused here -- that module
#: measures a SPAWNED subprocess tree's rusage from the parent (job object / kevent
#: reap), a different question from this call's own in-process CPU consumption.
#: `time.process_time()` answers this call's question directly, with no subprocess to
#: attach to.
#:
#: 500ms is DR-344's brightline (`docs/decisions/DR-344-the-brightline-process-budget-
#: for-agent-klabauter.md` -- "process its entire job in 500ms end-to-end, including under an
#: [everyday] load"), not a preserved fraction of the old 2.5s wall-clock number.
MAX_PROCESS_SECONDS = 0.5
MAX_FILES_SCANNED = 20000
#: Bytes one search may read; past it the answer truncates as `byte-cap`. Bounds the
#: page-cache churn a bulk scan causes on a memory-starved box.
MAX_BYTES_SCANNED = 256 * 1024 * 1024
#: Reads under this size never wait on the limiter; the limiter throttles bulk reads only.
_READ_RATE_THRESHOLD = 1024 * 1024
_READ_RATE_BYTES_PER_SEC = 128 * 1024 * 1024
_READ_LIMITER = ReadRateLimiter(_READ_RATE_BYTES_PER_SEC, _READ_RATE_THRESHOLD)
MAX_MATCH_LINES = 2000
MAX_RENDER_BYTES = 48_000

from coordinator_core.search._prune_dirs import DEFAULT_PRUNE_DIRS  # noqa: E402,F401

GREP_FAMILY = ("grep", "egrep", "fgrep", "rg")

_VALUE_FLAGS = frozenset({"A", "B", "C", "m", "e"})

_LONG_BOOL = {
    "recursive": "r", "line-number": "n", "ignore-case": "i",
    "files-with-matches": "l", "count": "c", "word-regexp": "w",
    "invert-match": "v", "extended-regexp": "E", "fixed-strings": "F",
    "no-filename": "h", "with-filename": "H", "only-matching": "o",
}
_LONG_VALUE = frozenset({"include", "exclude", "exclude-dir", "max-count", "regexp",
                         "after-context", "before-context", "context"})

_TOLERATED_NOOP = frozenset({"s", "a", "I", "H"})


class Unanswerable(Exception):
    pass


@dataclass
class SearchSpec:

    pattern: str
    targets: List[str] = field(default_factory=list)
    dialect: str = "basic"
    recursive: bool = False
    ignore_case: bool = False
    line_numbers: bool = False
    files_only: bool = False
    count_only: bool = False
    only_matching: bool = False
    word: bool = False
    invert: bool = False
    no_filename: bool = False
    with_filename: bool = False
    include: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    exclude_dir: List[str] = field(default_factory=list)
    after: int = 0
    before: int = 0
    max_count: Optional[int] = None


@dataclass
class Stage:

    name: str
    apply: Callable[[List[str]], List[str]]
    needs_complete_input: bool
    early_stop: Optional[int] = None


@dataclass
class SourceOutcome:

    lines: List[str]
    raw_text: Optional[str]
    truncated: bool
    cap_hit: Optional[str]
    note: str
    empty_body_text: str


class Source:

    def execute(self, cwd: str, stop_after: Optional[int]) -> SourceOutcome:  # pragma: no cover
        raise NotImplementedError

    def clip(self, body: str) -> Tuple[str, bool]:  # pragma: no cover
        raise NotImplementedError

    def finalize_note(self, note_base: str, cap_hit: Optional[str], truncated: bool,
                       clipped: bool) -> str:  # pragma: no cover
        raise NotImplementedError


@dataclass
class GrepSource(Source):

    spec: SearchSpec
    throttle: bool = False

    def execute(self, cwd: str, stop_after: Optional[int]) -> SourceOutcome:
        result = run(self.spec, cwd=cwd, stop_after=stop_after, throttle=self.throttle)
        note = (
            "[searched in-process: %d file(s), %.0fms, no subprocess spawned]"
            % (result.files_scanned, result.elapsed_ms)
        )
        return SourceOutcome(
            lines=result.lines,
            raw_text=None,
            truncated=result.truncated,
            cap_hit=result.cap_hit,
            note=note,
            empty_body_text="(no matches)",
        )

    def clip(self, body: str) -> Tuple[str, bool]:
        if len(body) <= MAX_RENDER_BYTES:
            return body, False
        return body[:MAX_RENDER_BYTES].rsplit("\n", 1)[0], True

    def finalize_note(self, note_base: str, cap_hit: Optional[str], truncated: bool,
                       clipped: bool) -> str:
        if truncated or clipped:
            note_base += (
                "\n[truncated at the %s -- narrow it with --include='*.py' or a "
                "tighter path to see the rest]" % (cap_hit or "render cap")
            )
        return note_base


@dataclass
class AnswerPlan:
    source: Source
    stages: List[Stage]

    @property
    def tolerates_truncation(self) -> bool:
        return not any(s.needs_complete_input for s in self.stages)

    @property
    def early_stop(self) -> Optional[int]:
        bounds = [s.early_stop for s in self.stages]
        if not bounds or any(b is None for b in bounds):
            return None
        return min(b for b in bounds if b is not None)


def parse_grep_segment(tokens: Sequence[str]) -> SearchSpec:
    if not tokens:
        raise Unanswerable("empty grep segment")
    binary = os.path.basename(tokens[0])
    spec = SearchSpec(pattern="")
    if binary == "egrep":
        spec.dialect = "extended"
    elif binary == "fgrep":
        spec.dialect = "fixed"
    elif binary == "rg":
        spec.dialect = "extended"
        spec.recursive = True
        spec.line_numbers = True

    e_seen = False
    operands: List[str] = []
    i, n = 1, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            operands.extend(tokens[i + 1:])
            break
        if tok.startswith("--"):
            name, _, inline = tok[2:].partition("=")
            if name in _LONG_BOOL:
                _apply_short_flag(spec, _LONG_BOOL[name])
                i += 1
                continue
            if name in _LONG_VALUE:
                if inline:
                    value, i = inline, i + 1
                else:
                    if i + 1 >= n:
                        raise Unanswerable("long option --%s is missing its value" % name)
                    value, i = tokens[i + 1], i + 2
                _apply_long_value(spec, name, value)
                if name == "regexp":
                    e_seen = True
                continue
            raise Unanswerable("unsupported long option --%s" % name)
        if tok.startswith("-") and len(tok) > 1:
            i, e_seen = _consume_short_cluster(spec, tokens, i, e_seen)
            continue
        operands.append(tok)
        i += 1

    if not e_seen:
        if not operands:
            raise Unanswerable("no search pattern operand")
        spec.pattern = operands.pop(0)
    spec.targets = list(operands) or ["."]
    if spec.only_matching:
        raise Unanswerable("-o (only-matching) output shape not implemented")
    return spec


def _consume_short_cluster(spec: SearchSpec, tokens: Sequence[str], i: int,
                           e_seen: bool) -> Tuple[int, bool]:
    tok = tokens[i]
    j = 1
    while j < len(tok):
        ch = tok[j]
        if ch in _VALUE_FLAGS:
            glued = tok[j + 1:]
            if glued:
                value, nxt = glued, i + 1
            else:
                if i + 1 >= len(tokens):
                    raise Unanswerable("-%s is missing its value" % ch)
                value, nxt = tokens[i + 1], i + 2
            if ch == "e" and e_seen:
                raise Unanswerable("multiple -e patterns not supported")
            _apply_value_flag(spec, ch, value)
            if ch == "e":
                e_seen = True
            return nxt, e_seen
        _apply_short_flag(spec, ch)
        j += 1
    return i + 1, e_seen


def _apply_value_flag(spec: SearchSpec, ch: str, value: str) -> None:
    if ch in ("A", "B", "C"):
        try:
            count = int(value)
        except ValueError:
            raise Unanswerable("-%s expects an integer, got %r" % (ch, value))
        if ch in ("A", "C"):
            spec.after = count
        if ch in ("B", "C"):
            spec.before = count
    elif ch == "m":
        try:
            spec.max_count = int(value)
        except ValueError:
            raise Unanswerable("-m expects an integer, got %r" % value)
    elif ch == "e":
        spec.pattern = value


def _apply_long_value(spec: SearchSpec, name: str, value: str) -> None:
    if name == "include":
        spec.include.append(value)
    elif name == "exclude":
        spec.exclude.append(value)
    elif name == "exclude-dir":
        spec.exclude_dir.append(value)
    elif name == "max-count":
        spec.max_count = int(value)
    elif name == "regexp":
        spec.pattern = value
    elif name in ("after-context", "before-context", "context"):
        count = int(value)
        if name in ("after-context", "context"):
            spec.after = count
        if name in ("before-context", "context"):
            spec.before = count


def _apply_short_flag(spec: SearchSpec, ch: str) -> None:
    if ch in ("r", "R"):
        spec.recursive = True
    elif ch == "n":
        spec.line_numbers = True
    elif ch == "i":
        spec.ignore_case = True
    elif ch == "l":
        spec.files_only = True
    elif ch == "c":
        spec.count_only = True
    elif ch == "w":
        spec.word = True
    elif ch == "v":
        spec.invert = True
    elif ch == "o":
        spec.only_matching = True
    elif ch == "h":
        spec.no_filename = True
    elif ch == "E":
        spec.dialect = "extended"
    elif ch == "F":
        spec.dialect = "fixed"
    elif ch == "P":
        raise Unanswerable("-P (PCRE) has no provable Python re equivalent")
    elif ch == "f":
        raise Unanswerable("-f reads patterns from a file")
    elif ch == "H":
        spec.with_filename = True
    elif ch in _TOLERATED_NOOP:
        return
    else:
        raise Unanswerable("unsupported short flag -%s" % ch)


def compile_spec(spec: SearchSpec) -> "re.Pattern[str]":
    source = _translate_pattern(spec.pattern, spec.dialect)
    if source is None:
        raise Unanswerable("regex dialect not provably translatable")
    if spec.word:
        source = r"\b(?:%s)\b" % source
    try:
        return re.compile(source, re.IGNORECASE if spec.ignore_case else 0)
    except re.error as exc:
        raise Unanswerable("translated pattern did not compile: %s" % exc)


def _stage_head(args: Sequence[str]) -> Stage:
    count = _line_count_arg(args, default=10)
    return Stage("head", lambda lines: lines[:count], False, early_stop=count)


def _stage_tail(args: Sequence[str]) -> Stage:
    count = _line_count_arg(args, default=10)
    return Stage("tail", lambda lines: lines[-count:], True)


def _stage_wc(args: Sequence[str]) -> Stage:
    """Absorb `wc -l` as a line count.

    KNOWN, DELIBERATE DIVERGENCE: BSD `wc` (macOS) right-pads its count to width 8,
    GNU `wc` (Linux) does not. Reproducing the host's padding faithfully would mean
    probing the host's own `wc` -- a process spawn, which is precisely the cost this
    package exists to avoid. So the count is emitted unpadded on every platform.
    The VALUE is always correct; only the leading whitespace differs, and only against
    BSD. Declared here rather than discovered later by a reader diffing outputs.
    """
    if list(args) != ["-l"]:
        raise Unanswerable("only `wc -l` is absorbed")
    return Stage("wc", lambda lines: ["%d" % len(lines)], True)


def _stage_sort(args: Sequence[str]) -> Stage:
    unique = False
    for a in args:
        if a in ("-u", "--unique"):
            unique = True
        else:
            raise Unanswerable("unsupported sort option %r" % a)

    def apply(lines: List[str]) -> List[str]:
        out = sorted(lines)
        if unique:
            deduped: List[str] = []
            for ln in out:
                if not deduped or deduped[-1] != ln:
                    deduped.append(ln)
            return deduped
        return out

    return Stage("sort", apply, True)


def _stage_uniq(args: Sequence[str]) -> Stage:
    counting = False
    for a in args:
        if a in ("-c", "--count"):
            counting = True
        else:
            raise Unanswerable("unsupported uniq option %r" % a)

    def apply(lines: List[str]) -> List[str]:
        out: List[str] = []
        for ln in lines:
            if out and _uniq_key(out[-1], counting) == ln:
                if counting:
                    n, text = out[-1].split(" ", 1)
                    out[-1] = "%d %s" % (int(n) + 1, text)
                continue
            out.append(("1 %s" % ln) if counting else ln)
        return out

    return Stage("uniq", apply, True)


def _uniq_key(rendered: str, counting: bool) -> str:
    return rendered.split(" ", 1)[1] if counting and " " in rendered else rendered


def _stage_grep_filter(args: Sequence[str]) -> Stage:
    spec = parse_grep_segment(["grep", *args])
    if spec.targets != ["."] or spec.recursive:
        raise Unanswerable("downstream grep names its own targets")
    if spec.count_only or spec.files_only:
        raise Unanswerable("downstream grep -c/-l changes output shape")
    if spec.after or spec.before:
        raise Unanswerable("downstream grep -A/-B/-C context is not derivable from piped lines")
    rx = compile_spec(spec)
    invert = spec.invert

    def apply(lines: List[str]) -> List[str]:
        return [ln for ln in lines if bool(rx.search(ln)) != invert]

    # coordinator-content-repo#85 row 10: `needs_complete_input=True`, not False. A downstream
    # filter grep is order/selection-sensitive over the UPSTREAM search's raw
    # match set -- if the upstream truncated at a cap (match-cap/file-cap/byte-cap) before
    # this filter ran, matches that would have passed the filter may already be
    # gone, and the caller has no way to tell a genuinely-filtered result from a
    # truncated-then-filtered one. That is exactly the class `needs_complete_input`
    # exists to force a refusal for (see `Stage`'s own docstring); `False` here let
    # a truncated upstream search render as a confidently complete filtered answer.
    return Stage("grep", apply, True)


def _stage_cut(args: Sequence[str]) -> Stage:
    delim, fields = "\t", None
    it = list(args)
    i = 0
    while i < len(it):
        a = it[i]
        if a.startswith("-d"):
            delim = a[2:] or (it[i + 1] if i + 1 < len(it) else "\t")
            i += 1 if a[2:] else 2
            continue
        if a.startswith("-f"):
            raw = a[2:] or (it[i + 1] if i + 1 < len(it) else "")
            i += 1 if a[2:] else 2
            if not raw.isdigit():
                raise Unanswerable("only a single numeric cut -f field is absorbed")
            fields = int(raw)
            continue
        raise Unanswerable("unsupported cut option %r" % a)
    if fields is None:
        raise Unanswerable("cut without -f")

    def apply(lines: List[str]) -> List[str]:
        out = []
        for ln in lines:
            parts = ln.split(delim)
            out.append(parts[fields - 1] if len(parts) >= fields else "")
        return out

    return Stage("cut", apply, False)


def _line_count_arg(args: Sequence[str], default: int) -> int:
    it = list(args)
    for idx, a in enumerate(it):
        if a == "-n":
            if idx + 1 >= len(it):
                raise Unanswerable("head/tail -n missing its value")
            return int(it[idx + 1])
        if a.startswith("-n") and a[2:].isdigit():
            return int(a[2:])
        if a.startswith("-") and a[1:].isdigit():
            return int(a[1:])
        raise Unanswerable("unsupported head/tail option %r" % a)
    return default


_STAGE_BUILDERS = {
    "head": _stage_head,
    "tail": _stage_tail,
    "wc": _stage_wc,
    "sort": _stage_sort,
    "uniq": _stage_uniq,
    "cut": _stage_cut,
    "grep": _stage_grep_filter,
    "egrep": _stage_grep_filter,
    "fgrep": _stage_grep_filter,
}


def build_stage(tokens: Sequence[str]) -> Stage:
    if not tokens:
        raise Unanswerable("empty pipeline stage")
    verb = os.path.basename(tokens[0])
    builder = _STAGE_BUILDERS.get(verb)
    if builder is None:
        raise Unanswerable("downstream stage %r is not absorbable" % verb)
    return builder(tokens[1:])


@dataclass
class SearchResult:
    lines: List[str]
    files_scanned: int
    truncated: bool
    cap_hit: Optional[str]
    elapsed_ms: float


#: How often (in scanned lines) the render-mode hit-collection loop re-checks the wall
#: clock. Checking every line would add measurable per-line overhead; checking only
#: between files (the pre-F8 behaviour) lets one pathological file blow the whole
#: MAX_WALL_SECONDS budget before any cap engages. This is the compromise.
_WALL_CHECK_STRIDE = 4096


_GLOB_METACHARS = ("*", "?", "[")


def _expand_targets(targets: Sequence[str], cwd: str) -> List[str]:
    resolved: List[str] = []
    for target in targets:
        if any(ch in target for ch in _GLOB_METACHARS):
            matches = sorted(glob.glob(target, root_dir=cwd, recursive=False))
            if not matches:
                raise Unanswerable("glob operand %r matches nothing" % target)
            resolved.extend(matches)
            continue
        base = target if os.path.isabs(target) else os.path.join(cwd, target)
        if not os.path.exists(base):
            raise Unanswerable("target %r does not exist" % target)
        resolved.append(target)
    return resolved


#: Metacharacters that make a read-source operand something other than a plain,
#: literal filename. Brace is included here (unlike `_GLOB_METACHARS` above) because
#: a read source declines on a glob/brace operand outright rather than expanding it
#: -- see `resolve_plain_path_operand`.
_GLOB_OR_BRACE_METACHARS = ("*", "?", "[", "{")


def resolve_plain_path_operand(operand: str, cwd: str) -> str:
    if any(ch in operand for ch in _GLOB_OR_BRACE_METACHARS):
        raise Unanswerable("glob/brace operand %r not supported" % operand)
    base = operand if os.path.isabs(operand) else os.path.join(cwd, operand)
    if not os.path.isfile(base):
        raise Unanswerable("operand %r is not a readable regular file" % operand)
    if not os.access(base, os.R_OK):
        raise Unanswerable("operand %r is not readable" % operand)
    return base


def run(
    spec: SearchSpec, cwd: str = ".", stop_after: Optional[int] = None, throttle: bool = False
) -> SearchResult:
    """`throttle` charges `_READ_LIMITER` per file read; only a background bulk scan sets
    it -- the hook path must never wait."""
    rx = compile_spec(spec)
    targets = _expand_targets(spec.targets, cwd)
    prune = DEFAULT_PRUNE_DIRS | set(spec.exclude_dir)
    limit = MAX_MATCH_LINES if stop_after is None else min(stop_after, MAX_MATCH_LINES)

    searching_a_tree = spec.recursive and any(
        os.path.isdir(t if os.path.isabs(t) else os.path.join(cwd, t))
        for t in targets
    )
    show_name = spec.with_filename or (
        (searching_a_tree or len(targets) > 1) and not spec.no_filename
    )

    if spec.include or spec.exclude:
        for target in targets:
            base = target if os.path.isabs(target) else os.path.join(cwd, target)
            if not os.path.isdir(base):
                raise Unanswerable(
                    "--include/--exclude on an explicitly-named target diverges "
                    "between GNU and BSD grep"
                )

    out: List[str] = []
    files_scanned = 0
    truncated = False
    cap_hit: Optional[str] = None
    # coordinator-content-repo#85 row 16: whether the DEFAULT prune set (not the caller's own
    # `--exclude-dir`) actually removed a directory this walk would otherwise have
    # descended into. Pruning is a deliberate, accepted divergence from real grep
    # when the answer still has real content (see `DEFAULT_PRUNE_DIRS`'s own
    # docstring) -- but an EMPTY result under a pruned walk is unverifiable: real
    # grep may have matched only inside a pruned directory (a huge `.venv`/
    # `node_modules`/`dist` tree is exactly where a common word is likeliest to
    # hit), and rendering a confident "(no matches)" for that case is the module's
    # own documented worst failure mode. See the decline below.
    user_exclude_dirs = set(spec.exclude_dir)
    default_prune_hit = False
    last_group: Optional[Tuple[str, int]] = None
    started = time.process_time()
    bytes_scanned = [0]

    def budget_exhausted() -> bool:
        nonlocal truncated, cap_hit
        if len(out) >= limit:
            truncated, cap_hit = True, "match-cap"
            return True
        if files_scanned > MAX_FILES_SCANNED:
            truncated, cap_hit = True, "file-cap"
            return True
        if bytes_scanned[0] > MAX_BYTES_SCANNED:
            truncated, cap_hit = True, "byte-cap"
            return True
        if time.process_time() - started > MAX_PROCESS_SECONDS:
            raise Unanswerable("search exceeded the %.1fs process-time budget" % MAX_PROCESS_SECONDS)
        return False

    def scan(path: str, shown: str) -> bool:
        nonlocal files_scanned, truncated, cap_hit, last_group
        name = os.path.basename(path)
        if spec.include and not any(fnmatch.fnmatch(name, p) for p in spec.include):
            return True
        if spec.exclude and any(fnmatch.fnmatch(name, p) for p in spec.exclude):
            return True
        if budget_exhausted():
            return False
        files_scanned += 1
        text = _read_text(path, bytes_scanned, throttle)
        if text is None:
            return True
        lines = text.splitlines()

        if spec.files_only:
            for line in lines:
                if bool(rx.search(line)) != spec.invert:
                    out.append(shown)
                    return len(out) < limit
            return True

        if spec.count_only:
            count = 0
            checked_at = 0
            for idx, line in enumerate(lines, 1):
                if bool(rx.search(line)) != spec.invert:
                    count += 1
                    if spec.max_count and count >= spec.max_count:
                        break
                if idx - checked_at >= _WALL_CHECK_STRIDE:
                    checked_at = idx
                    if time.process_time() - started > MAX_PROCESS_SECONDS:
                        raise Unanswerable(
                            "search exceeded the %.1fs process-time budget" % MAX_PROCESS_SECONDS
                        )
            out.append("%s:%d" % (shown, count) if show_name else str(count))
            return True

        hits: List[Tuple[int, str]] = []
        checked_at = 0
        for idx, line in enumerate(lines, 1):
            if bool(rx.search(line)) != spec.invert:
                hits.append((idx, line))
                if spec.max_count and len(hits) >= spec.max_count:
                    break
                if len(hits) >= MAX_MATCH_LINES:
                    truncated, cap_hit = True, "match-cap"
                    break
            if idx - checked_at >= _WALL_CHECK_STRIDE:
                checked_at = idx
                if time.process_time() - started > MAX_PROCESS_SECONDS:
                    raise Unanswerable(
                        "search exceeded the %.1fs process-time budget" % MAX_PROCESS_SECONDS
                    )
        if not hits:
            return True

        groups, matched = _merge_windows(hits, spec.before, spec.after, len(lines))
        has_context = bool(spec.before or spec.after)
        for lo, hi in groups:
            if has_context and last_group is not None and not (
                last_group[0] == shown and lo <= last_group[1] + 1
            ):
                out.append("--")
                if len(out) >= limit:
                    truncated, cap_hit = True, "match-cap"
                    return False
            for ctx_no in range(lo, hi + 1):
                rendered = _render_line(shown, ctx_no, lines[ctx_no - 1], spec, show_name,
                                        separator=":" if ctx_no in matched else "-")
                out.append(rendered)
                if len(out) >= limit:
                    truncated, cap_hit = True, "match-cap"
                    return False
            last_group = (shown, hi)
        if cap_hit == "match-cap" and truncated:
            return False
        return True

    for target in targets:
        base = target if os.path.isabs(target) else os.path.join(cwd, target)
        if os.path.isdir(base):
            if not spec.recursive:
                continue
            stop = False
            for root, dirs, files in os.walk(base):
                if any(d in DEFAULT_PRUNE_DIRS and d not in user_exclude_dirs for d in dirs):
                    default_prune_hit = True
                dirs[:] = [d for d in dirs if d not in prune]
                relative = os.path.relpath(root, base)
                for filename in sorted(files):
                    shown = (os.path.join(target, filename) if relative == "."
                             else os.path.join(target, relative, filename))
                    # The DISPLAYED path is grep's output, not a filesystem path,
                    # and grep prints `/` on every host including Git-for-Windows.
                    # Emitting `.\pkg\mod.py` here makes the substituted answer
                    # differ textually from the command it replaced, on the one
                    # field callers most often paste, split, or re-grep. No-op
                    # where `os.sep` is already `/`; the path actually opened
                    # below is unchanged.
                    shown = shown.replace(os.sep, "/")
                    if not scan(os.path.join(root, filename), shown):
                        stop = True
                        break
                if stop:
                    break
            if stop:
                break
        else:
            if not scan(base, target):
                break

    if not out and default_prune_hit:
        raise Unanswerable(
            "no matches found, but the walk skipped default-pruned dir(s) that "
            "were never searched -- cannot confirm this answer against real grep"
        )

    return SearchResult(out, files_scanned, truncated, cap_hit,
                        (time.process_time() - started) * 1000)


def _merge_windows(hits: List[Tuple[int, str]], before: int, after: int,
                   nlines: int) -> Tuple[List[Tuple[int, int]], "set[int]"]:
    groups: List[List[int]] = []
    matched = {lineno for lineno, _ in hits}
    for lineno, _ in hits:
        lo = max(1, lineno - before)
        hi = min(nlines, lineno + after)
        if groups and lo <= groups[-1][1] + 1:
            groups[-1][1] = max(groups[-1][1], hi)
        else:
            groups.append([lo, hi])
    return [(lo, hi) for lo, hi in groups], matched


def _render_line(path: str, lineno: int, line: str, spec: SearchSpec,
                 show_name: bool, separator: str) -> str:
    prefix = ""
    if show_name:
        prefix += path + separator
    if spec.line_numbers:
        prefix += "%d%s" % (lineno, separator)
    return prefix + line


def _read_text(
    path: str, bytes_read: Optional[List[int]] = None, throttle: bool = False
) -> Optional[str]:
    """Read a file as text, None if binary, or raise Unanswerable if unreadable.

    Opens via `polite_io.open_bulk` (sequential-scan hint, no mmap); `bytes_read[0]`, when
    given, accumulates the bytes for the caller's `MAX_BYTES_SCANNED` budget. The shared
    `ReadRateLimiter` is charged (and may sleep) only when `throttle` is true: the hook
    path leaves it false, because a hook must never wait (500ms brightline); only a bulk
    background scan opts in.

    Binary detection mirrors grep's own NUL-byte heuristic rather than guessing at
    encodings -- grep prints `Binary file X matches` and does not dump content, so
    skipping is closer to the caller's expectation than emitting mojibake. A binary
    file contributing nothing is FAITHFUL; the caller keeps scanning.

    An OSError is not. This used to return None for both cases, which made a file
    the process could not open indistinguishable from a file with no matches -- and
    on Windows the dominant cause of that OSError is a sharing violation from one of
    the peers concurrently editing the same tree, so the omission is not random but
    concentrated on exactly the files under active work. The caller was then handed
    an authoritative `(no matches)` for a search that skipped them, the identical
    confidently-wrong shape `_expand_targets` exists to close. Real grep reports the
    unreadable path on stderr and exits 2; this seam has no stderr, so it refuses
    and the caller pays one bash spawn for a complete answer.
    """
    try:
        with open_bulk(path) as handle:
            head = handle.read(8192)
            if b"\x00" in head:
                return None
            rest = handle.read()
    except OSError as exc:
        raise Unanswerable("cannot read %r: %s" % (path, exc))
    if throttle:
        _READ_LIMITER.acquire(len(head) + len(rest))
    if bytes_read is not None:
        bytes_read[0] += len(head) + len(rest)
    return (head + rest).decode("utf-8", errors="replace")
