"""coordinator_core.bash_guards._dialect -- a dialect-aware tokenizer seam
behind the EXISTING `_command_tokenizer.py` contract (C2 of
`docs/plans/2026-08-07-guards-reach-a-verdict-on-powershell-or-stay-silent.md`).

Problem this module exists to close: `_command_tokenizer.tokenize_full_command`
lexes with `shlex(posix=True)`, a correct model of `sh` and a structurally
wrong one for PowerShell (see that module's own docstring and the spike
verdict record this plan cites). Feeding it PowerShell input either raises
inside `shlex` or silently produces garbage tokens (a Windows path loses its
separators -- see `state/audits/2026-08-07-bash-guard-tokenizer-eats-
windows-path-separators.md`, and this module's own "Bash-leg escape defect"
section below for why that specific mangling is NOT this chunk's to fix).

MANDATED SHAPE -- dialect is a PARAMETER, never inferred (plan Anti-scope:
"do not build a dialect detector"; `git push --force` is byte-identical in
both dialects, so detection is undecidable on exactly the commands that
matter most). `dialect_from_tool_name` is the one recognized carry path --
`payload["tool_name"]`, already present in every guard's payload (confirmed
on `block_reviewer_bash_outside_allowlist.check` and
`block_subagent_destructive_action.check`) -- and it returns `None` (never a
bash default) for any `tool_name` this module does not recognize. No
function in this module inspects a command STRING to guess which dialect it
is written in.

OUTPUT SHAPE -- deliberately NOT a new segmentation abstraction. The
PowerShell tokenizer below (`_powershell_tokens`) emits a `List[str]`
token stream shaped so it can be handed DIRECTLY to
`_command_tokenizer.segments_from_tokens_with_pipe_flag` /
`segments_from_tokens_simple` UNCHANGED: a PowerShell `;` or a newline
between executable statements becomes the literal token `";"`, and a leading `&` call-operator
becomes the literal token `"&"` -- both already recognized separator
punctuation by `_command_tokenizer._SEPARATOR_TOKEN_RE`. This is what lets
`tokenize_command`'s callers (C4/C5's per-guard conversions) reuse the
EXISTING segmentation function bodies without their own edits: only the
tokenize call at the front of a guard's parse needs to become dialect-aware,
never the segmentation call after it. `token_matches_binary` and
`normalize_executable_basename` also apply unchanged to a PowerShell token,
since both operate on a plain token string, not on dialect-specific syntax.

Grammar package: `tree-sitter-pwsh` (wharflab), NOT `tree-sitter-powershell`
(Airbus CERT) -- see "Package head-to-head" below for the measured reason.
Import of `tree_sitter`/`tree_sitter_pwsh` is LAZY, confined to
`_parser()` below, so a Bash-dialect (the ~99% case) or an absent-dialect
call pays zero import cost -- see "Cold-import cost" below and C8's own
lazy-import mandate, which this module's structure exists to satisfy ahead
of C8 landing the dependency declaration.

Package head-to-head (10-minute evaluation mandated by this chunk's body,
measured 2026-08-07 on this box, `tree-sitter` 0.25.2): fed both packages
the plan's own named grammar-gap case, a backtick-escaped paren in argument
mode (`Write-Output `(hello`)`):

    airbus (tree-sitter-powershell 0.26.4):  root_node.has_error == True
      -- the paren characters fall OUTSIDE the `pipeline` node entirely, as
      two separate top-level `ERROR` children; this is the "backtick-
      escaped parens in argument mode yield has_error=True" gap the plan's
      body names explicitly, confirmed independently on this measurement.
    wharflab (tree-sitter-pwsh 0.38.1):      root_node.has_error == False
      -- the whole `` `(hello`) `` span parses cleanly as a single
      `escape_character` node inside `command_elements`.

wharflab parses the plan's own named gap case correctly where Airbus does
not, so wharflab is the package this module uses, DESPITE Airbus's being
the one already smoke-tested in the spike (this chunk's body explicitly
warns against skipping the head-to-head for that reason). Per the plan's
own lineage note, this is not two independent implementations converging
by chance -- wharflab's contributor list includes Airbus CERT's own handle
(`citronneur`) alongside `tinovyatkin`, i.e. a disconnected derivative of
the same grammar that has since diverged and, on this case, closed a gap
the ancestor still has. `cmd &> out.txt` (the plan's SECOND named gap) was
independently re-verified against wharflab alone (Airbus was not
re-checked for this second case, since the head-to-head above already
settled which package this module uses): `root_node.has_error == True`,
correctly routing to SILENT via the `has_error` check in `_parse_powershell`
below -- confirmed NOT a silent mis-split (the `&` is a top-level `ERROR`
child, not absorbed into a `redirection` node), consistent with the plan's
own note that this shape is genuinely ambiguous between "combine-redirect"
and "background + new command" and must not be guessed.

`py-tree-sitter` version constraint for C8 to pin (not this chunk's job to
declare, per the plan's C2/C8 split -- this is the constraint C8 must
provision): `tree-sitter` at 0.21 or above and below 1, for the SAME reason
the plan's own body
names -- 0.21+ replaced `Parser.set_language(LANG)` with `Parser(LANG)` /
`parser.language = LANG`, and the two-arg `Language(path, name)`
constructor with the single-arg `Language(ptr)` form. This module uses ONLY
the 0.21+ spellings (`Parser(lang)`, `Language(mod.language())`) --
pinning below 0.21 would break `_parser()` outright, and the plan's own cited
history says an unpinned upper bound is exactly how the pattern breaks
again on some future major release C8 has not evaluated. Measured on this
box at `tree-sitter==0.25.2`.

Cold-import cost (C8's REQUIRED sub-measurement, done here since it gates
this module's own lazy-import design, not asserted): `import tree_sitter`
+ `Language(tsp2.language())` + `Parser(lang)`, cold subprocess, three runs
on this box (Windows, Git for Windows): 17.2ms / 17.6ms / 17.7ms. Small in
absolute terms but NOT charged to the ~99% of Bash-tool dispatches that
never reach this path, because the import is lazy -- see `_parser()`.

Bash-leg escape defect (carried obligation from
`state/audits/2026-08-07-bash-guard-tokenizer-eats-windows-path-separators.md`,
not this chunk's to fix): that audit found `_command_tokenizer
.tokenize_full_command`'s `shlex(posix=True)` ALSO mangles a Windows path on
the BASH leg (a Windows path such as ``C:`` + backslash + ``Users`` + backslash +
``example-operator`` + backslash + ``foreign`` losing its separators), because
<!-- abs-path-ok: verbatim quote of that audit's own measured tokenizer input/output pair -->
`shlex` under `posix=True` treats backslash as an escape character, which is
correct for real POSIX shells and wrong for a Windows-path-bearing string
typed at a Windows-first agent seam. DISPOSITION: not handled here, and this
session's own measurement is why: the Bash tool's executor is Git Bash,
which consumes an unquoted backslash exactly as `shlex` does, so a payload
this tokenizer fails to recognize is also a payload that does not execute
<!-- abs-path-ok: verbatim probe path run this session to confirm the claim above -->
(confirmed this session: `ls` on ``X:`` + backslash + ``agent-klabauter`` +
backslash + ``CLAUDE.md`` errors `cannot access 'X:agent_klabauterCLAUDE.md'`,
and a redirect to ``sub`` + backslash + ``dir`` + backslash + ``out.txt``
creates a file literally named `subdirout.txt`, not a nested path). This
module's `dialect_from_tool_name` and BASH branch
(`resolve_segments_for_dialect`) delegate to `_command_tokenizer
.tokenize_full_command` UNCHANGED -- no edit to that function or its
`shlex` construction. The shipped fix for the caller that actually needed
Windows-backslash-preserving behavior is a separate, opt-in mechanism, not a
change to this shared `shlex` construction: commit `05fb6ef70` added
`tokenize_full_command`'s `preserve_windows_backslashes` keyword, which
masks an unquoted backslash with a private-use sentinel before `shlex` sees
the text and un-masks it in the resulting tokens, leaving `shlex.escape` at
its POSIX default for every caller that does not pass it. Two callers now
opt in via `resolve_command_positions(..., preserve_windows_backslashes=
_host_is_windows())`: `bump_foreign_repo_write.py` and
`bump_outside_repo_write.py`. This module's OWN surface is `_dialect.py`,
not `_command_tokenizer.py` -- widening scope to also patch the bash leg's
default would be exactly the "the wave-map author works out the partition"
style scope-creep this repo's north star exists to rule out; that remains
the standing structural reason this module makes no such change. Full
record, including this same resolution annotated onto the audit itself in
this same change: `state/audits/2026-08-07-bash-guard-tokenizer-eats-
windows-path-separators.md`.

Required segmentation/tokenization test cases (measured returning `None` in
the spike verdict record, Table 1; see `tests/test_command_tokenizer_length
_ceiling.py`'s `TestDialectAwareTokenizer` for the pinned assertions):
backtick line-continuation, the `;`-chain form, and the `&` call-operator
form -- all three route through `_powershell_tokens` -> the EXISTING
`_command_tokenizer.segments_from_tokens_with_pipe_flag` unchanged.

NEGATIVE SPEC: this module does not edit `dispatch.py` (Anti-scope), does
not add a dialect detector (Anti-scope), and does not change a single
guard's own body (that is C4/C5's job) -- it only builds the capability
those chunks wire in.

DURABLE OBSERVABILITY FOR THE ImportError BRANCH (residual fix, this
session): `_powershell_tokens`'s three SILENT-routing cases are NOT
equivalent. `has_error=True` and the generic-exception branch are both
per-command grammar residue -- expected, and correctly silent-only, exactly
like every other guard's `record_silent` call, because `record_silent` is a
no-op unless a caller opens `collecting()` (see `_verdict.py`'s own
docstring: "inert in production ... observable only to a caller that
deliberately opens it"), and `dispatch.py` never opens one (Anti-scope).
The ImportError branch is different in kind: it is not a property of any
one command, it is a property of the INSTALL -- `tree-sitter`/
`tree-sitter-pwsh` missing disables PowerShell command classification for
EVERY guard, machine-wide, and with only `record_silent`, that fires with
zero observable signal in production. So the ImportError branch alone also
writes a durable, out-of-band record (`_log_dialect_parser_unavailable`,
mirroring `block_subagent_destructive_action._log_fail_open`'s settings-
home-rooted, never-raise, best-effort append) -- `record_silent` is kept
alongside it unchanged (tests still rely on the SILENT channel), and no
allow/deny verdict changes as a result of either.

Spec backlink: pln-guards-reach-a-verdict-on-powe-0e4bc3 § C2
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import List, Optional, Tuple, Union

from . import _command_tokenizer
from ._verdict import record_silent
from coordinator_core._settings_home import settings_home
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Tree
    from tree_sitter import Parser

GENERATES = []

__all__ = [
    "Dialect",
    "dialect_from_tool_name",
    "tokenize_command",
    "resolve_segments_for_dialect",
    "expand_start_process_invocations",
    "strip_powershell_prose_noise",
    "dialect_degrade_rows",
]


class Dialect(Enum):

    BASH = "bash"
    POWERSHELL = "powershell"


#: The one recognized carry path (AC2): `payload["tool_name"]` -> `Dialect`.
#: `"PowerShell"` IS live as of 2026-08-07: the conversion plan named below
#: landed its C1/C2/C3, so a `PowerShell` `tool_name` now clears the master
#: gate and reaches every guard whose own `MATCHERS` declares it. This entry
#: is no longer forward-declared -- it carries real traffic. Absent from this
#: table == unrecognized == `None`, never a bash default (Anti-scope: "do not
#: let an absent dialect default to bash silently").
#:
#: SUPERSEDED 2026-08-07 -- this comment previously read that `"PowerShell"`
#: was "NOT yet emitted by any tool-name site in this repo", naming
#: `docs/plans/2026-08-07-command-guards-fire-under-both-tool-names.md` as
#: what would change that. It did. The stale sentence is recorded here rather
#: than silently dropped because it was scoped to *guard payloads inside this
#: repo* and was read once, the same day, as a claim about *harness
#: transcripts* -- which it never was, and which measurement refutes outright
#: (1,753 of 9,665 shell-tool invocations across 1,476 local transcripts
#: arrive as `PowerShell`). If you are reaching for this comment as evidence
#: that some surface never sees PowerShell, it does not say that and never
#: did.
_TOOL_NAME_TO_DIALECT = {
    "Bash": Dialect.BASH,
    "PowerShell": Dialect.POWERSHELL,
}


def dialect_from_tool_name(tool_name: Optional[str]) -> Optional[Dialect]:
    if not tool_name:
        return None
    return _TOOL_NAME_TO_DIALECT.get(tool_name)


_ATOMIC_ARGUMENT_NODE_TYPES = frozenset({
    "expandable_bareword",
    "expandable_string_literal",
    "expandable_here_string_literal",
})

_parser_cache = None


# ---------------------------------------------------------------------------
# DURABLE ImportError OBSERVABILITY (OBSERVABILITY ONLY -- it never changes
# an allow/deny verdict). Mirrors `block_subagent_destructive_action.py`'s
# `_FAIL_OPEN_LOG_RELPATH` / `_log_fail_open` precedent: settings-home-
# rooted (machine-scoped, like that log -- this is about the INSTALL, not
# any one target repo), best-effort append, NEVER raises. A separate file
# from that guard's own log (not folded in) for the same reason that log
# gives for staying separate from ITS sibling: different grammar/verbs, a
# different failure class (grammar-package absence vs. identity-resolution
# fail-open).
#
# Deliberately NOT gated behind `_parser_cache` for de-duplication: unlike
# the SUCCESS path (`_parser()` sets `_parser_cache` once and reuses it),
# an ImportError is raised BEFORE `_parser_cache` is ever assigned, so this
# branch re-raises and re-enters on every single PowerShell-dialect call for
# the life of the process, not once (verified by reading `_parser()` below --
# do not assume otherwise). Left unbounded per-call would make a broken
# install's log grow once per PowerShell command.
#
# GATED BY GUARD IDENTITY, NOT BY PROCESS (Y3 fix,
# state/debt-backlog/2026-09-01-the-dialect-degrade-row-names-one-guard-
# a2f800037e9e.yaml, defect one). The prior single `bool` gate capped the
# durable row to whichever guard happened to hit the ImportError branch
# FIRST in a process -- a second, different guard degrading in the same
# process was silently dropped, so the record under-reported without
# saying so (one-guard-degraded and first-of-several-degraded rendered
# identically). `_LOGGED_PARSER_UNAVAILABLE_GUARDS` tracks which GUARD
# NAMES have already been recorded this process: a dispatch that runs many
# guards over one PowerShell command still writes one row per DISTINCT
# guard (bounded by the guard roster's own size, ~54, not by call volume),
# while the SAME guard calling in on every subsequent command -- the
# actual hot-path repetition -- still costs nothing beyond the first call,
# identical to the old gate's cost on that axis. The FIRST occurrence per
# guard is still never lost.
# ---------------------------------------------------------------------------
_DIALECT_PARSER_UNAVAILABLE_LOG_RELPATH = ("state", "dialect-parser-unavailable.log")
_LOGGED_PARSER_UNAVAILABLE_GUARDS: set = set()

_DEGRADE_CAUSE_PREFIX = "PowerShell dialect guard disarmed for "


def _dialect_parser_unavailable_log_path() -> Path:
    return settings_home() / Path(*_DIALECT_PARSER_UNAVAILABLE_LOG_RELPATH)


def _log_dialect_parser_unavailable(guard_name: str, reason: str) -> None:
    """Best-effort, once-PER-GUARD durable append recording that the
    PowerShell grammar package could not be imported -- i.e. PowerShell
    command classification is disabled for `guard_name`. NEVER raises
    (mirrors `_log_fail_open`'s own never-raise contract one layer up: a
    guard hot path must never fail because its observability write
    failed).

    OBSERVABILITY ONLY -- it never changes an allow/deny verdict.

    Agent-facing register (`docs/wiki/guard-messaging.md` § Register): the
    remedy line names `/coordinator:install`, never an override key.

    DR-402 alignment (2026-09-01, C12): a disarmed dialect guard is exactly
    the "guard that cannot run allows, and says so" shape DR-402 names --
    the guard proceeds (SILENT, never a deny) and the proceed must be loud.
    Advisory text on stdout/a settings-home log alone is not the record
    format DR-402 settles on; `warm/telemetry.py::record_degrade` is, so
    this now ALSO appends one `KIND_COLD_FAILED` row there -- reused
    because the semantics match exactly ("the guard chain could not
    produce a verdict") even though this call site is not the warm/cold
    hook-serving path `KIND_COLD_FAILED`'s sibling call sites in
    `hook_http.py` guard: this module's dialect-parse layer never reaches
    the warm/cold hook split at all (see module docstring, `dispatch.py`
    Anti-scope), so there is no narrower existing kind to reuse instead of
    widening `DEGRADE_KINDS` -- out of `writes:` scope for this chunk. The
    settings-home log stays, unchanged, as the guard-messaging-facing
    remedy line's own record; `record_degrade` is the second, durable,
    attributable row DR-402 requires and does not replace it.

    GATE (Y3 fix): keyed by `guard_name`, not a single process-wide flag --
    see `_LOGGED_PARSER_UNAVAILABLE_GUARDS`'s own comment above for why. A
    guard already recorded this process returns immediately, before either
    write is attempted; a guard seen for the first time is added to the set
    up front (so a write failure on ONE guard's row never causes a retry
    storm on later calls for that same guard -- matching the old gate's own
    "attempt once" shape, just scoped per guard instead of per process).
    """
    global _LOGGED_PARSER_UNAVAILABLE_GUARDS
    if guard_name in _LOGGED_PARSER_UNAVAILABLE_GUARDS:
        return
    _LOGGED_PARSER_UNAVAILABLE_GUARDS.add(guard_name)
    try:
        log_path = _dialect_parser_unavailable_log_path()
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = (
            f"[{timestamp}] PARSER-UNAVAILABLE guard={guard_name!r} "
            f"reason={reason!r} remedy='/coordinator:install rebuilds the venv'\n"
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except Exception:  # noqa: BLE001 -- observability must never raise into a guard
        pass
    try:
        from coordinator_core.warm.telemetry import KIND_COLD_FAILED, record_degrade

        record_degrade(
            kind=KIND_COLD_FAILED,
            cause=f"{_DEGRADE_CAUSE_PREFIX}{guard_name!r}: {reason}",
        )
    except Exception:  # noqa: BLE001 -- observability must never raise into a guard
        pass


def dialect_degrade_rows(engine_root=None) -> list:
    """The subset of `warm.telemetry.degrade_samples` attributable to THIS
    module's own disarm event -- not just any row in the shared
    `degrade.jsonl` sink (Y3 fix, defect two: a probe field that reads
    `degrade_path(...).exists()` is true for an unrelated `cold_run`/
    `hook_timeout`/`hook_http.py`-authored `cold_failed` row, conflating
    "the dialect guard degraded" with "something, anything, degraded").
    Filters by `kind == KIND_COLD_FAILED` AND the exact cause prefix
    `_log_dialect_parser_unavailable` writes, so a caller asking "did THIS
    guard degrade" gets an answer scoped to that guard, not to the whole
    sink. Never raises: an unreadable/absent sink reads as `[]`, matching
    `degrade_samples`'s own contract.
    """
    try:
        from coordinator_core.warm.telemetry import KIND_COLD_FAILED, degrade_samples
    except Exception:  # noqa: BLE001 -- advisory reader, never raises
        return []
    rows = degrade_samples(engine_root)
    return [
        row
        for row in rows
        if row.get("kind") == KIND_COLD_FAILED
        and str(row.get("cause", "")).startswith(_DEGRADE_CAUSE_PREFIX)
    ]


def dialect_parser_unavailable_log_path() -> Path:
    return _dialect_parser_unavailable_log_path()


#: Windows-only: suppress the console-window flash a subprocess spawn would
#: otherwise cause when this module is invoked from a non-interactive
#: install/doctor path. `getattr(..., 0)` makes this a no-op on POSIX,
#: matching `scripts/setup.py`'s own `_NO_CONSOLE` precedent (not imported
#: from there -- that module is the installer's own entry point, not a
#: dependency this package should carry).
_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def probe_armed(
    interpreter: str, agent_klabauter_root: Union[str, Path], *, timeout: float = 10.0
) -> Tuple[bool, str]:
    probe_src = (
        "import sys\n"
        f"sys.path.insert(0, {str(agent_klabauter_root)!r})\n"
        # Mirrors engine_interpreter.append_site: stamp must match this interpreter's major.minor,
        # and engine-site goes LAST so it only fills packages the path lacks.
        # Self-contained so the probe needs no other module of the engine-site change.
        "try:\n"
        "    from coordinator_core._settings_home import settings_home\n"
        "    _site = settings_home() / 'engine-site'\n"
        "    _maj, _min = (_site / '.engine-site-stamp').read_text(encoding='utf-8').splitlines()[0].strip().split('.')\n"
        "    if (int(_maj), int(_min)) == tuple(sys.version_info[:2]) and str(_site) not in sys.path:\n"
        "        sys.path.append(str(_site))\n"
        "except Exception:\n"
        "    pass\n"
        "from coordinator_core.bash_guards._dialect import _powershell_tokens\n"
        "from coordinator_core.bash_guards._verdict import collecting\n"
        "with collecting() as declarations:\n"
        "    r = _powershell_tokens('Get-Item .', guard_name='install-time-armed-check')\n"
        "if r is not None:\n"
        "    sys.exit(0)\n"
        "reason = declarations[-1].reason if declarations else 'unknown (no SILENT declaration recorded)'\n"
        "print(reason)\n"
        "sys.exit(1)\n"
    )
    try:
        proc = subprocess.run(
            [interpreter, "-c", probe_src],
            timeout=timeout,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_NO_CONSOLE,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not run {interpreter!r}: {exc!r}"
    if proc.returncode == 0:
        return True, f"ARMED under {interpreter}"
    reason = proc.stdout.strip() or "unknown (probe produced no output)"
    cause = "missing-package" if reason.startswith("tree-sitter-pwsh not importable") else "not-a-missing-package"
    return False, f"SILENT under {interpreter} -- cause: {cause} -- {reason}"


def _parser() -> Parser:
    global _parser_cache
    if _parser_cache is None:
        from tree_sitter import Language, Parser
        import tree_sitter_pwsh

        lang = Language(tree_sitter_pwsh.language())
        _parser_cache = Parser(lang)
    return _parser_cache


def _parse_powershell(cmd_text: str) -> Tree:
    parser = _parser()
    return parser.parse(cmd_text.encode("utf-8", errors="surrogateescape"))


def _data_end(node, src: bytes) -> int:
    """End of a closed Bash heredoc to cat or tee on a dual-dialect host."""
    if node.type != "pipeline" or b"<<" not in src[node.start_byte:node.end_byte]:
        return 0
    from coordinator_core.protected_rm_target import _quoted_segments, _verb_and_args
    from coordinator_core.remote_rm_target import _HEREDOC_RE, _ssh

    line = src[node.start_byte:node.end_byte].decode("utf-8", errors="surrogateescape")
    intro = _HEREDOC_RE.search(line)
    if not intro or intro.end() != len(line):
        return 0
    parts = _quoted_segments(line[:intro.start()])
    if len(parts) != 1:
        return 0
    verb, args = _verb_and_args(parts[0])
    if verb == "ssh":
        target = _ssh(args)
        parts = _quoted_segments(" ".join(target.words)) if target else []
        verb = _verb_and_args(parts[0])[0] if len(parts) == 1 else ""
    if verb not in ("cat", "tee"):
        return 0
    tag = intro[2].strip("'\"").encode("utf-8", errors="surrogateescape")
    tabs = rb"\t*" if intro[1] else b""
    end = re.compile(rb"^" + tabs + re.escape(tag) + rb"\r?$", re.MULTILINE).search(src, node.end_byte)
    return end.end() if end else 0


def _invoked_block(node, src: bytes) -> bool:
    """A script block literal can be a value or an executable body."""
    parent = node.parent
    while parent is not None and parent.type in (
        "unary_expression", "pipeline_chain", "pipeline", "parenthesized_expression",
    ):
        parent = parent.parent
    if parent is None:
        return False
    if parent.type in ("command_name_expr", "switch_clause_condition"):
        return True
    if parent.type == "invocation_expression":
        return any(
            part.type == "member_name"
            and src[part.start_byte:part.end_byte].lower() in (b"invoke", b"invokereturnasis")
            for part in parent.children
        )
    if parent.type != "command_elements":
        return False
    name = parent.parent.child_by_field_name("command_name")
    if name is None:
        return False
    raw = src[name.start_byte:name.end_byte].decode("utf-8", errors="surrogateescape")
    verb = _command_tokenizer.normalize_executable_basename(_strip_ps_quotes(raw))
    if verb in ("pwsh", "powershell"):
        # A script block can itself be the command. After -File or a
        # positional script, a block is just an argument to that script.
        implicit = True
        command = False
        for part in parent.children:
            if part.type in ("command_argument_sep", "comment"):
                continue
            here = part.start_byte <= node.start_byte < part.end_byte
            if command or here:
                return here and (command or implicit)
            if part.type != "command_parameter":
                implicit = False
                continue
            flag = src[part.start_byte:part.end_byte].lower()
            if flag in (b"-file", b"-f", b"-encodedcommand", b"-ec", b"-e"):
                return False
            command = flag.startswith(b"-c") and b"-command".startswith(flag)
            if flag not in (b"-noprofile", b"-nop", b"-nologo", b"-nol", b"-noninteractive", b"-noni"):
                implicit = False
        return False
    return verb in (
        "foreach-object", "foreach", "%", "where-object", "where", "?",
        "invoke-command", "icm", "start-job", "start-threadjob", "measure-command",
    )


def _flatten_powershell_tokens(node, src: bytes, executable: bool = True) -> List[str]:
    """Walk a `tree-sitter-pwsh` parse tree and emit a flat `List[str]`
    token stream shaped for `_command_tokenizer.segments_from_tokens_*`
    (see module docstring "Output shape").

    - `empty_statement` (a bare `;` between two statements) emits the
      literal token `";"` -- the existing bash-shaped segmenter already
      treats this as an always-separate punctuation token.
    - A node in `_ATOMIC_ARGUMENT_NODE_TYPES` emits its own full source
      span as ONE token, without descending into its named children (see
      that set's own comment).
    - A true leaf (no children at all, named or unnamed) emits its own
      source span as one token, UNLESS that span is pure whitespace -- this
      is what makes the backtick-line-continuation case a no-op with no
      special-casing: the grammar already folds `` `<newline><indent> ``
      into an unnamed whitespace-only child of `command_argument_sep`, so
      the general "whitespace produces no token" rule already drops it
      (confirmed by direct parse: `Remove-Item `+"`"+`\\n  -Recurse -Force
      C:\\scratch` tokenizes to `['Remove-Item', '-Recurse', '-Force',
      'C:\\scratch']`, the continuation contributing nothing).
    - Any other node (a structural container -- `program`, `statement_list`,
      `pipeline`, `pipeline_chain`, `command`, `command_elements`,
      `command_invocation_operator`, etc.) recurses through ALL of its
      children (both named and unnamed) in source order. Recursing through
      UNNAMED children too is what makes a bare `&` call-operator prefix
      (an unnamed child of `command_invocation_operator`) surface as its
      own literal `"&"` token, matching the existing bash separator-token
      shape (`_command_tokenizer._SEPARATOR_TOKEN_RE`) so
      `segments_from_tokens_with_pipe_flag` drops it as a leading no-op
      separator with no special-casing here either (confirmed: `&
      Remove-Item -Recurse -Force C:\\scratch` tokenizes to `['&',
      'Remove-Item', '-Recurse', '-Force', 'C:\\scratch']`, and segmenting
      that yields one segment, `['Remove-Item', '-Recurse', '-Force',
      'C:\\scratch']`, with the leading `&` consumed as an empty-current
      separator).
    """
    if node.type == "empty_statement":
        return [";"]
    if node.type == "member_access":
        # The member dot is part of one operand, never a cwd argument.
        text = src[node.start_byte:node.end_byte]
        if text.lower() in (b"$_.fullname", b"$psitem.fullname"):
            return [text.decode("ascii")]
    if node.type in _ATOMIC_ARGUMENT_NODE_TYPES:
        text = src[node.start_byte:node.end_byte].decode("utf-8", errors="surrogateescape")
        return [text] if text.strip() else []
    if len(node.children) == 0:
        text = src[node.start_byte:node.end_byte].decode("utf-8", errors="surrogateescape")
        return [text] if text.strip() else []
    # Only statement lists introduce boundaries. Array elements and
    # hashtable entries can span lines without starting another command.
    if executable and node.type == "script_block_expression":
        executable = _invoked_block(node, src)
    parent = node.parent if node.type == "statement_list" else None
    body = executable and parent is not None and parent.type in ("statement_block", "script_block_body")
    if executable and parent is not None and parent.type == "sub_expression":
        # A parameter default can run a statement list. Do not split a
        # command's own arguments at an ordinary $(...) expansion.
        outer = parent.parent
        if outer is not None and outer.type == "unary_expression":
            outer = outer.parent
        body = outer is not None and outer.type == "script_parameter_default"
    separate = body or node.type == "program" or (parent is not None and parent.type == "program")
    # Keep the opener and closing brace out of the command's argv.
    tokens: List[str] = [";"] if body else []
    mixed = separate and b"<<" in src
    data_end = 0
    previous = None
    for child in node.children:
        if (
            separate and previous is not None and previous.type != "empty_statement"
            and child.start_byte >= data_end and child.type not in ("comment", "empty_statement")
            and b"\n" in src[previous.end_byte:child.start_byte]
        ):
            tokens.append(";")
        if mixed and child.start_byte >= data_end:
            data_end = _data_end(child, src)
        tokens.extend(_flatten_powershell_tokens(child, src, executable))
        previous = child
    if body:
        tokens.append(";")
    return tokens


def _powershell_tokens(cmd_text: str, *, guard_name: str) -> Optional[List[str]]:
    try:
        tree = _parse_powershell(cmd_text)
    except ImportError as exc:
        reason = "tree-sitter-pwsh not importable: %r" % (exc,)
        record_silent(guard_name, reason)
        _log_dialect_parser_unavailable(guard_name, reason)
        return None
    except Exception as exc:  # pragma: no cover - defensive, mirrors record_silent's own contract
        record_silent(guard_name, "PowerShell parse raised %r" % (exc,))
        return None

    if tree.root_node.has_error:
        record_silent(
            guard_name,
            "PowerShell parse has_error=True (unparseable or a known grammar "
            "gap -- see _dialect.py module docstring)",
        )
        return None

    src = cmd_text.encode("utf-8", errors="surrogateescape")
    return _flatten_powershell_tokens(tree.root_node, src)


def tokenize_command(
    cmd_text: str, dialect: Optional[Dialect], *, guard_name: str
) -> Optional[List[str]]:
    """Tokenize `cmd_text` according to `dialect`, returning a
    `List[str]` shaped for `_command_tokenizer.segments_from_tokens_*`
    (BASH) or `None`.

    - `Dialect.BASH` delegates UNCHANGED to
      `_command_tokenizer.tokenize_full_command` -- zero behavior change on
      the bash leg (AC4). Does NOT itself call `record_silent` on a bash
      parse failure: that is pre-existing fail-closed behavior each bash
      guard already owns (some deny on a `None` tokenize result, some do
      not), not a "declined to rule" SILENT this module introduces.
    - `Dialect.POWERSHELL` routes through `_powershell_tokens`, which
      itself records SILENT on any failure (see that function's docstring).
    - `None` (absent/unrecognized dialect) records SILENT for `guard_name`
      and returns `None` -- the Anti-scope-mandated "absent dialect is
      SILENT, never a bash default" behavior.
    """
    if dialect is Dialect.BASH:
        return _command_tokenizer.tokenize_full_command(cmd_text)
    if dialect is Dialect.POWERSHELL:
        return _powershell_tokens(cmd_text, guard_name=guard_name)
    record_silent(guard_name, "no recognized dialect (dialect=%r)" % (dialect,))
    return None


#: `Start-Process`'s two recognized aliases (`saps` -- the built-in cmdlet
#: alias -- and `start`, a cmd.exe-compatibility alias PowerShell also
#: registers). Matched case-insensitively (see `expand_start_process_
#: invocations`'s own lower-casing) since PowerShell cmdlet/alias names are
#: case-insensitive by language design, same convention `_RUNNER_PREFILTER_RE`
#: already documents for `Invoke-Pester`.
_START_PROCESS_NAMES = frozenset({"start-process", "saps", "start"})

_ARGUMENT_LIST_FLAGS = frozenset({"-argumentlist", "-args"})

_FILE_PATH_FLAGS = frozenset({"-filepath"})

#: Separator/statement-boundary tokens this walk must stop consuming
#: argument-list elements at -- the SAME punctuation
#: `_command_tokenizer._SEPARATOR_TOKEN_RE` already treats as always-separate
#: (this module's own "Output shape" section names `;`/`&` as the two forms a
#: PowerShell statement boundary is emitted as).
_STATEMENT_BOUNDARY_TOKENS = frozenset({";", "&", "|"})


def _strip_ps_quotes(token: str) -> str:
    """Strip a leading PowerShell quote from `token`, if present -- the
    PowerShell tokenizer above emits a quoted leaf's full source span
    VERBATIM (quotes included, see `_flatten_powershell_tokens`'s own
    docstring), unlike `shlex`, which strips them during lexing. Guards
    consuming reconstructed argv expect a plain value (`pytest`, not
    `'pytest'`), matching what the real process actually receives as its
    argv element once PowerShell's own quote-parsing removes them.

    Residual of `023d4b63c` (see
    `state/bug-backlog/2026-08-08-unbalanced-or-backtick-escaped-quotes-
    st-aaf1e89862ae.yaml`): the prior version only recognized a token
    wholly wrapped in ONE matching pair (`token[0] == token[-1]`), which a
    naive last-char comparison leaves fooled by two spellings that still
    reach `os.path.isabs()` with a leading quote intact -- the SAME
    fail-open direction `023d4b63c` closed (a foreign-repo write judged
    same-repo and ALLOWED because the leading quote defeats
    `os.path.isabs()`, falling through to `os.path.join(cwd, ...)`):

      (a) an unbalanced/truncated quote -- a target opening with a quote
          that never closes (`token[-1]` is not the matching quote at
          all).
      (b) a backtick-escaped embedded quote inside a double-quoted
          string, e.g. `` "C:\\foo`"bar" `` -- a naive last-char check
          can land on an ESCAPED quote as the presumed closer,
          misreading the token's true bounds.
          # abs-path-ok: illustrative synthetic token text in a
          # docstring, never resolved/executed against a real path.

    This walks forward from the opening quote, honoring backtick as
    PowerShell's escape character (an escaped quote is NOT a terminator;
    backtick is not itself a quote character and is otherwise inert
    outside a double-quoted string, so this walk only special-cases it
    inside one) and PowerShell's doubled-single-quote literal (`''`
    inside a single-quoted string is one literal quote, also not a
    terminator). `023d4b63c`'s own well-formed cases -- balanced double
    quotes, balanced single quotes, unquoted tokens -- are unaffected:
    each still resolves its real closing quote at the token's last
    character and strips identically to before.

    FAIL-OPEN DIRECTION, NOT PRESERVATION (per this bug's own remedy
    framing): when no real closing quote is found at all (case (a)), the
    opening quote is still stripped -- exposing the token's true content
    to `os.path.isabs()` rather than leaving a leading quote that hides
    it. A token that does not OPEN with a quote is returned unchanged
    (no interior quote is ever touched), so a legitimate path containing
    a quote character but not itself quote-wrapped is never corrupted by
    this function -- see this function's own tests for that
    non-mangling case."""
    if len(token) < 2 or token[0] not in ("'", '"'):
        return token
    quote = token[0]
    n = len(token)
    i = 1
    if quote == '"':
        while i < n:
            ch = token[i]
            if ch == "`" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                break
            i += 1
    else:
        while i < n:
            ch = token[i]
            if ch == quote:
                if i + 1 < n and token[i + 1] == quote:
                    i += 2
                    continue
                break
            i += 1

    if i < n and token[i] == quote and i == n - 1:
        inner = token[1:i]
        if quote == '"':
            inner = inner.replace("`\"", "\"")
        else:
            inner = inner.replace("''", "'")
        return inner

    return token[1:]


def expand_start_process_invocations(tokens: List[str]) -> List[str]:
    """Rewrite every `Start-Process`/`saps`/`start` call in `tokens` (a
    PowerShell token stream, as emitted by `_powershell_tokens` --
    `tokenize_command(..., Dialect.POWERSHELL, ...)`) so the LAUNCHED
    command's own argv becomes visible in COMMAND POSITION, exactly as if
    it had been typed directly.

    Problem this closes: `Start-Process python -ArgumentList '-m','pytest'`
    is the idiomatic PowerShell spelling of "run this without blocking my
    prompt" -- exactly what an agent reaches for to background a suite run
    -- and every EXISTING token-consuming guard (this module's own
    docstring: "hides argv from every command guard that inspects tokens,
    not just the suite guard") sees `Start-Process` in command position and
    the real runner (`python`, and its own `-m pytest` argv) buried inside
    a quoted, comma-separated `-ArgumentList` array it never inspects.
    Measured live (2026-08-07, `dispatch.evaluate_payload_json`):
    `check_test_suite_invocation.check()` ALLOWED this shape for a resolved
    subagent, while the byte-identical un-wrapped `python -m pytest` (and
    seven other idioms) correctly DENIED.

    Widens the tokenizer's own OUTPUT, never a guard's verdict (module
    docstring's own "Fail-open stays fail-open, fail-closed stays
    fail-closed" contract, restated here since this is the function that
    contract binds): this only ever REPLACES `Start-Process ...` with the
    launched command's own argv, so any guard that already recognized
    `Start-Process notepad` as harmless recognizes the identically-shaped
    `notepad` after expansion too -- no new token is invented that was not
    already present (as a `-ArgumentList`/`-FilePath` value) in the input.

    Shapes handled (per this chunk's dispatch brief):
      - `-ArgumentList`/`-Args`, single- OR double-quoted elements
        (`-ArgumentList '-m','pytest'`, `-ArgumentList "-m","pytest"`).
      - A single (unsplit) `-ArgumentList` string value
        (`-ArgumentList '-m pytest'`) -- split on whitespace after
        unquoting, since `Start-Process` accepts either an array of
        already-split arguments or one pre-joined command-line string;
        this widens detection either way (see "Widens... never a verdict"
        above).
      - `-FilePath <target>` named explicitly, OR the bare positional
        immediately following the `Start-Process`/alias token (the cmdlet's
        own positional-1 binding) when `-FilePath` is absent.
      - The `saps` and `start` aliases (case-insensitively).
      - Parameter order variation -- `-ArgumentList` before `-FilePath`, a
        named `-FilePath` before or after `-ArgumentList`, either flag
        appearing before or after the bare positional target -- this walk
        scans every token in the call's own span rather than assuming a
        fixed order.

    Shapes deliberately NOT resolved to a value (see this module's own
    "NEGATIVE SPEC", same discipline applied here): a `-ArgumentList`
    element that is a variable or sub-expression (`-ArgumentList $args`)
    cannot be evaluated statically, so its LITERAL source text (`$args`) is
    carried through as the reconstructed argv element verbatim, rather than
    the value it would expand to at runtime -- this is the same class of
    gap `_dialect.py`'s own module docstring already accepts for command
    SUBSTITUTION generally (`_INDETERMINATE_HEAD_RE`'s sibling limitation
    one layer down in `_command_tokenizer.py`). Only when NO `-FilePath`
    value and no bare positional target can be resolved AT ALL (the
    launched executable itself is indeterminate) is the `Start-Process`
    call left entirely untouched, so no rewrite is emitted with an unknown
    head. This function is not exhaustive against adversarial
    `-ArgumentList` input -- per this chunk's own dispatch brief, the goal
    is that the honest idioms an agent actually reaches for are seen, not
    that every conceivable obfuscation is unwound.

    Runs BEFORE segmentation (called from `resolve_segments_for_dialect`'s
    POWERSHELL branch, ahead of `segments_from_tokens_with_pipe_flag`), so
    the reconstructed argv participates in ordinary command-position
    resolution exactly like any other segment -- no second segmentation
    pass, no new output shape.
    """
    out: List[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.lower() not in _START_PROCESS_NAMES:
            out.append(tok)
            i += 1
            continue

        j = i + 1
        filepath: Optional[str] = None
        arg_tokens: List[str] = []
        while j < n and tokens[j] not in _STATEMENT_BOUNDARY_TOKENS:
            t = tokens[j]
            low = t.lower()
            if low in _FILE_PATH_FLAGS:
                j += 1
                if j < n and tokens[j] not in _STATEMENT_BOUNDARY_TOKENS:
                    filepath = _strip_ps_quotes(tokens[j])
                    j += 1
                continue
            if low in _ARGUMENT_LIST_FLAGS:
                j += 1
                while j < n and tokens[j] not in _STATEMENT_BOUNDARY_TOKENS:
                    elem = tokens[j]
                    if elem == ",":
                        j += 1
                        continue
                    # A bare `-Flag`-shaped element with no quoting at all is
                    # a DIFFERENT Start-Process parameter beginning after an
                    # unquoted/unterminated argument-list value this walk
                    # cannot resolve as a literal -- stop consuming rather
                    # than swallowing an unrelated flag as an argv element.
                    if elem.startswith("-") and elem[:1] not in ("'", '"'):
                        break
                    unquoted = _strip_ps_quotes(elem)
                    if unquoted.strip():
                        arg_tokens.extend(unquoted.split())
                    j += 1
                continue
            if low.startswith("-"):
                j += 1
                continue
            if filepath is None:
                filepath = _strip_ps_quotes(t)
                j += 1
                continue
            break

        if filepath:
            out.append(filepath)
            out.extend(arg_tokens)
            i = j
            continue

        out.append(tok)
        i += 1
    return out


def resolve_segments_for_dialect(
    cmd_text: str, dialect: Optional[Dialect], *, guard_name: str
):
    """Tokenize AND segment `cmd_text` for `dialect` in one call, reusing
    the EXISTING `_command_tokenizer.segments_from_tokens_with_pipe_flag`
    for the segmentation step regardless of dialect (see module docstring
    "Output shape") -- this is the seam C4/C5's per-guard conversions call
    instead of `tokenize_full_command` + `segments_from_tokens_with_pipe_flag`
    directly, gaining dialect coverage with no change to the segmentation
    logic itself.

    Returns `None` when `tokenize_command` returns `None` (SILENT already
    recorded by that call, or pre-existing bash fail-closed `None` for the
    BASH branch -- see `tokenize_command`'s own docstring for which is
    which); otherwise the same `List[Tuple[List[str], bool]]` shape
    `segments_from_tokens_with_pipe_flag` always returns.

    POWERSHELL-only: the raw token stream is run through
    `expand_start_process_invocations` BEFORE segmentation, so a
    `Start-Process <target> -ArgumentList ...` call's hidden argv is
    already reconstructed and visible in command position by the time
    every caller of this function (every guard sourcing tokens through
    this seam) sees its segments -- see that function's own docstring for
    the bypass this closes and the shapes handled. BASH is unaffected
    (AC4): the expansion runs only on the POWERSHELL leg, after
    `tokenize_command` has already dispatched on dialect.
    """
    tokens = tokenize_command(cmd_text, dialect, guard_name=guard_name)
    if tokens is None:
        return None
    if dialect is Dialect.POWERSHELL:
        tokens = expand_start_process_invocations(tokens)
    return _command_tokenizer.segments_from_tokens_with_pipe_flag(tokens)


_HERE_STRING_RE = re.compile(r"@'.*?'@|@\".*?\"@", re.DOTALL)


def strip_powershell_prose_noise(raw_text: str) -> str:
    """Strip PowerShell here-string bodies (`@'...'@`, `@"..."@`) and
    quoted spans (`'...'`, `"..."`) out of `raw_text`, returning the
    residue for a CALLER's own free-text pattern scan.

    THE SHARED HELPER FOR C2's "tokens-is-None route" (AC3): when
    `_powershell_tokens` above cannot produce a token stream at all
    (`has_error=True`, ImportError, or any other parse failure --
    `tokenize_command`/`resolve_segments_for_dialect` return `None`), a
    caller that still wants to apply its own free-text hazard patterns to
    the raw command text needs the SAME quote/here-string-blind spot this
    function closes: a hazard-documenting prose string quoting a
    destructive git command (the real-world shape this chunk's own
    dispatch brief names -- coordinator-content-repo hit it live) must not read as an
    issued command merely because the destructive words appear inside a
    quoted or here-string span. This function does NOT itself decide
    deny/allow -- it only returns the residual text with those spans
    removed; the calling guard applies its own patterns to the result and
    denies on a hit per the PM ruling this chunk's brief cites. See that
    brief's own required test set (here-string body containing `git stash
    drop`, double-quoted span containing `worktree add`, the coordinator-content-repo
    hazard-prose shape, and the inverse -- a real command that merely
    RESEMBLES quoted prose must still deny, i.e. must NOT be stripped).

    THREE-PASS shape, here-strings first: `@'...'@`/`@"..."@` are
    stripped via `_HERE_STRING_RE` BEFORE the character walk below, because
    a here-string's own opening `'`/`"` (immediately following `@`) would
    otherwise be mis-read by the character walk as an ordinary quote
    opener, truncating the strip at the FIRST embedded quote/newline
    inside the body rather than consuming the whole here-string span.

    Quoted-span walk mirrors `_strip_ps_quotes`'s own escaping rules
    (module-internal reuse of the SAME semantics, not a re-derivation):
    inside a double-quoted span, a backtick escapes the following
    character (an escaped quote is not a terminator); inside a
    single-quoted span, a doubled single-quote (`''`) is one literal quote,
    also not a terminator. An UNTERMINATED quote (no real closing quote
    found before the text ends) consumes to the end of `raw_text` -- the
    same fail-closed-for-a-scanner direction as leaving prose text
    unscanned past that point, rather than guessing a boundary and risking
    a false split that exposes a fragment of prose as if it were bare
    command text.

    Each stripped span is replaced with a single space (never deleted
    outright), so a caller's own `\\b...\\b` word-boundary pattern never
    sees two previously-quote-separated words glued into one accidental
    match across the seam.
    """
    text = _HERE_STRING_RE.sub(" ", raw_text)
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n:
                c = text[j]
                if c == "`" and j + 1 < n:
                    j += 2
                    continue
                if c == '"':
                    j += 1
                    break
                j += 1
            out.append(" ")
            i = j
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                c = text[j]
                if c == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(" ")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)
