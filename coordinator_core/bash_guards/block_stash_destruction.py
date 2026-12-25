"""coordinator_core.bash_guards.block_stash_destruction -- PreToolUse(Bash)
hard-deny guard closing the `git stash drop`/`git stash clear` main-loop gap.

Why this guard exists alongside `block_subagent_destructive_action.py`: that
guard already classifies `git stash drop`/`clear` as a deny (its
`_STASH_DROP_CLEAR_RE` branch, with a fully-written forward path in its
deny-reason table) -- but it is IDENTITY-GATED to resolved subagents only.
Its Layer-2 gate resolves `agent_id`/back-pointer `subagent_type` and fails
OPEN -- allows -- when no subagent identity resolves, so the main-loop EM is
explicitly exempt: an EM-typed `git stash drop` sails through untouched.
This module is the non-identity-gated leg, same shape and same rationale as
the sibling `block_worktree_creation.py` ("the ban needs a SECOND guard with
no identity gate at all") and `check_raw_pid_liveness.py` ("the anti-pattern
is wrong regardless of who types it").

WHY THE EM IS THE MORE DANGEROUS CALLER HERE, NOT THE LESS. `git stash drop`
acts on a STACK POSITION (`stash@{0}` by default), and on a shared working
tree the entry at position 0 belongs to whichever session pushed last -- not
necessarily the session about to drop it. A subagent at least stashes inside
one narrow dispatch; the EM runs long, interleaves with peer sessions on the
same branch, and accumulates the most stack drift between its own push and
its own drop. Confirmed live 2026-07-30: an EM dropped `stash@{0}` believing
it to be its own path-scoped stash, then discovered the entry described work
from a PEER session's commit. Recovery was possible only because the dangling
commit had not yet been gc'd.

WHY DROP/CLEAR AND NOT POP/APPLY. `drop`/`clear` are the IRRECOVERABLE pair
and the only shapes this guard denies. Unlike a deleted branch, a dropped
stash leaves no reflog entry to walk back to -- `git stash` maintains no
per-entry reflog of its own deletions, so the content survives ONLY as a
dangling commit until the next gc, findable by `git fsck --unreachable` and
by nothing else. `pop`/`apply` are a different (and lesser) failure mode: they
are stack-position-ambiguous too, but a conflicted pop leaves the entry in
place, and `apply` never removes it at all. They remain denied for subagents
by the sibling guard and remain ALLOWED for the EM here -- deliberately, and
not an oversight to "tighten" later: `pop` is the EM's own restore path, and
denying it would leave a stash pushed by the EM with no sanctioned way back.
Note that a SUCCESSFUL `pop` does implicitly drop the entry it applied; that
is accepted, because the EM has just seen the content land in its tree and is
therefore no longer guessing about whose entry it was. The deny message below
names `pop` for exactly this reason.

DELIBERATE ALLOW-LIST. Everything that is not `drop`/`clear`: `list`, `show`,
`push`, `save`, `branch`, `create`, `store`, `apply`, `pop`, and bare `git
stash`. This guard is NOT default-deny on an unrecognized second-level token,
which is the one place it diverges from `block_worktree_creation.py`'s
posture -- and the divergence is required, not stylistic. `git worktree`
always takes a second-level subcommand, so an unknown token there is genuinely
anomalous. `git stash` does not: bare `git stash` and the flag-only implicit-
push form (`git stash -u`) are its most common shapes, and both would deny
under a default-deny rule. Denying the EM's ability to stash at all is not
what this guard is for, and the unscoped-stash concern that DOES apply to
those shapes belongs to `dispatch_checks.check_destructive_git_revert` (hard
deny) and its sibling `dispatch_checks.check_destructive_git_revert_advisory`
(split 2026-08-05, Review: staff-eng Finding 0, into separate CONFINEMENT_DENY
and ADVISORY_REWRITE chain positions so an advisory can never shadow a hard
deny), not this guard's -- the non-identity-gated, EM-side legs (unlike this
module's own sibling `block_subagent_destructive_action.py`, which is
identity-gated to resolved subagents): the hard-deny leg denies a sweep
touching a load-bearing or peer-claimed path, and separately denies outright
(no path classification) whenever its `git status` oracle call times out; the
advisory leg fires a non-blocking nudge (allow + additionalContext, never a
deny) otherwise.

CLASSIFICATION IS `remaining[0]`, NOT A FLAG-SKIPPING SCAN. `git stash`
requires its subcommand in first position -- `git stash -q drop` is not valid
git -- so the token immediately after `stash` is the only one that can be the
verb. A scan that skipped leading flags to find the "real" subcommand would
buy nothing and would false-deny on a flag VALUE that happens to read as a
verb: `git stash push -m drop -- <paths>` is a legitimate scoped push whose
first non-flag token is the literal word `drop`. Positional matching never
sees it.

`remaining[0]` IS STRIPPED OF A LEADING REDIRECTION FIRST (2026-08-23 fix, one
shared helper: `block_subagent_destructive_action._strip_leading_redirection_
tokens`, imported here rather than copied). `shlex`/the PowerShell tokenizer
has no concept of shell redirection -- `git stash 2>&1 drop` tokenizes to
`["2>&1", "drop"]` after `stash`, and reading `remaining[0]` unstripped hands
`_classify_stash_subcommand` `"2>&1"` instead of `"drop"`, which this module's
own DELIBERATE ALLOW-LIST then allows as unrecognized -- exactly the
irrecoverable case this guard exists to deny. This was the identical shape
already fixed in the two sibling create-side guards; this file's own two
`remaining[0]` sites had not been patched.

NOT a `stash`-substring ban, and specifically not the sibling module's
`_STASH_DROP_CLEAR_RE` (`\bstash\b.*\b(?:drop|clear)\b`). That regex is
correct in its own module, where it runs only as a free-text fallback on a
segment already resolved to a git invocation; used as a primary classifier it
matches any command line containing both words in order -- `git stash push --
src/drop_handler.py`, or a message mentioning a dropped stash. This guard
REUSES the anchored-classifier approach from `block_subagent_destructive_
action.py` (its `_real_git_subcommand`/`_tokenize_full_command`/`_segments_
from_tokens`/`_normalize_executable_basename`, imported directly rather than
re-implemented) so the git subcommand is resolved from argv POSITION.

Shell-shape handling (leading env-var assignments, passthrough wrappers and
their own argv, `sh -c` payload unwrapping, `&&`/`;`/`|` chaining, POSIX
quoting) reuses the SAME helpers as `block_worktree_creation.py` rather than
inventing a second, weaker parser -- see that module's docstring for the
bypass history (BX-13/BX-14) each of those skips closes.

FAIL-CLOSED FALLBACK, narrowly scoped. If the shared tokenizer cannot parse a
segment (unbalanced quoting), or `_real_git_subcommand` reports an
unrecognized-global-option ambiguity for a segment that DOES contain the word
`stash`, this guard falls back to `_evaluate_legacy` -- a free-text search for
a stand-alone `stash` word whose immediately-following plain word is `drop` or
`clear` -- rather than silently allowing. Deliberately narrow: only ever
invoked on text already known (via the cheap `_STASH_WORD_RE` pre-filter in
`check()`) to contain a `stash` word.

HEREDOC BODIES are stdin DATA, never shell command text, and are stripped
before classification via `_strip_heredoc_bodies` (imported from
`block_subagent_destructive_action.py` -- the same helper
`block_worktree_creation.py` and `_sentinel_creation_guard.py` already reuse,
not a new copy). Without this, a document being persisted through a heredoc
whose prose quotes `git stash drop` -- an incident writeup, or this module's
own docstring -- can mis-tokenize into a segment whose head resolves to `git`,
and the guard reads prose as a live invocation. That exact false-deny was
observed on the worktree guard on 2026-07-29; it is pre-empted here rather
than rediscovered. Anti-bypass: an interpreter FED by a heredoc (`bash <<'EOF'
... EOF`) is untouched by the strip, so a real invocation outside the body
still denies.

OVERRIDE -- NONE at this layer, by design. Same reasoning as the sibling
non-identity-gated guards: any `COORDINATOR_OVERRIDE_*` escape hatch is
settable by the very caller being constrained, and a stash entry is cheap to
leave orphaned, so there is no legitimate need that the forward path in the
deny message does not already serve.
"""

from __future__ import annotations

import re
import shlex
from typing import Any, Dict, Optional

from coordinator_core.bash_guards.block_subagent_destructive_action import (
    _BUNDLED_C_FLAG_RE,
    _normalize_executable_basename,
    _ps_normalize_verb_token,
    _real_git_subcommand,
    _segments_from_tokens,
    _strip_heredoc_bodies,
    _strip_leading_redirection_tokens,
    _strip_leading_subshell_and_env,
    _tokenize_full_command,
)
from coordinator_core.bash_guards._command_tokenizer import (
    _skip_wrapper_own_argv,
)
from coordinator_core.bash_guards._dialect import (
    Dialect,
    dialect_from_tool_name,
    resolve_segments_for_dialect,
    strip_powershell_prose_noise,
)
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 41

_STASH_WORD_RE = re.compile(r"\bstash\b")

_DENY_SUBCOMMANDS = frozenset({"drop", "clear"})

_NEXT_WORD_AFTER_RE = re.compile(r"\s+(\S+)")

#: A bare leading `VAR=value` shell assignment token (`GIT_TRACE=1 git stash
#: drop`) -- `_strip_leading_subshell_and_env` only peels a literal `env` word
#: prefix, not a bare assignment, so command-position resolution needs its own
#: skip for the assignment-prefix shape.
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_PASSTHROUGH_WRAPPERS = frozenset(
    {
        "sudo", "command", "time", "exec", "nice", "nohup", "ionice", "timeout",
        "stdbuf", "which", "type", "setsid", "strace", "doas", "busybox",
    }
)

_C_FLAG_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


def _skip_leading_env_assignments(tokens: "list[str]") -> "list[str]":
    i = 0
    n = len(tokens)
    while i < n:
        if _ENV_ASSIGNMENT_RE.match(tokens[i]):
            i += 1
            continue
        base = _normalize_executable_basename(tokens[i])
        if base in _PASSTHROUGH_WRAPPERS:
            i += 1
            i = _skip_wrapper_own_argv(tokens, i, base)
            continue
        break
    return tokens[i:]


def _classify_stash_subcommand(second: Optional[str]) -> Optional[str]:
    """Return a deny_kind label for the second-level `git stash` subcommand
    `second` (the token immediately following `stash`), or `None` (allow).

    `second is None` -- bare `git stash` -- allows: it is an implicit push,
    not a deletion. An unrecognized token also allows; see module docstring
    "DELIBERATE ALLOW-LIST" for why this guard is not default-deny.
    """
    if second is None:
        return None
    if second in _DENY_SUBCOMMANDS:
        return "git stash %s" % second
    return None


def _evaluate_legacy(text: str) -> Optional[str]:
    """Narrow free-text fallback -- see module docstring "FAIL-CLOSED
    FALLBACK, narrowly scoped". Only ever called on text already known to
    contain a `stash` word; never the guard's primary classification path.
    """
    for m in _STASH_WORD_RE.finditer(text):
        nxt = _NEXT_WORD_AFTER_RE.match(text, m.end())
        second = nxt.group(1).rstrip(";&|") if nxt else None
        verdict = _classify_stash_subcommand(second)
        if verdict is not None:
            return verdict
    return None


def _evaluate(cmd: str) -> Optional[str]:
    tokens = _tokenize_full_command(cmd)
    if tokens is None:
        return _evaluate_legacy(cmd)

    for seg_tokens, _pipe_before in _segments_from_tokens(tokens):
        if not seg_tokens:
            continue

        working = _strip_leading_subshell_and_env(seg_tokens)
        working = _skip_leading_env_assignments(working)
        if not working:
            continue

        # `sh -c 'git stash drop'` tokenizes its quoted payload as ONE shlex
        # word, so the head is the interpreter and the segment would be
        # skipped while the wrapped command drops for real. Unwrap and recurse
        # into the SAME `_evaluate` on the nested payload text.
        # `_BUNDLED_C_FLAG_RE` matches bundled short flags (`-ic`, `-ci`) too,
        # which an exact `"-c" in working[1:]` test misses.
        head_base = _normalize_executable_basename(working[0])
        if head_base in _C_FLAG_SHELL_INTERPRETERS:
            c_flag_positions = [
                i for i in range(1, len(working)) if _BUNDLED_C_FLAG_RE.match(working[i])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < len(working):
                    verdict = _evaluate(working[idx + 1])
                    if verdict is not None:
                        return verdict
                    continue

        if head_base != "git":
            continue

        subcmd, ambiguous, remaining = _real_git_subcommand(working[1:])
        if ambiguous:
            seg_text = " ".join(shlex.quote(t) for t in seg_tokens)
            verdict = _evaluate_legacy(seg_text)
            if verdict is not None:
                return verdict
            continue

        if subcmd != "stash":
            continue

        # `remaining[0]`, never a flag-skipping scan -- see module docstring
        # "CLASSIFICATION IS `remaining[0]`". 2026-08-23 fix (same
        # UNSCOPED-STASH GAP shape as the sibling create-side guards, see
        # `_strip_leading_redirection_tokens`'s docstring): this module never
        # applied the strip, so `git stash 2>&1 drop` displaced `remaining[0]`
        # to `"2>&1"`, `_classify_stash_subcommand` allowed it as an
        # unrecognized token (this module's own DELIBERATE ALLOW-LIST), and
        # the irrecoverable `drop`/`clear` this guard exists to catch sailed
        # through.
        stash_remaining = _strip_leading_redirection_tokens(remaining)
        second = stash_remaining[0] if stash_remaining else None
        verdict = _classify_stash_subcommand(second)
        if verdict is not None:
            return verdict

    return None


def _evaluate_legacy_powershell(text: str) -> Optional[str]:
    stripped = strip_powershell_prose_noise(text)
    for m in _STASH_WORD_RE.finditer(stripped):
        nxt = _NEXT_WORD_AFTER_RE.match(stripped, m.end())
        second = nxt.group(1).rstrip(";&|") if nxt else None
        verdict = _classify_stash_subcommand(second)
        if verdict is not None:
            return verdict
    return None


def _evaluate_powershell(cmd: str) -> Optional[str]:
    """PowerShell-dialect leg of classification, parallel in shape to
    `_evaluate` above but sourcing tokens from `_dialect.resolve_
    segments_for_dialect` (tree-sitter-pwsh) instead of `shlex`.

    Quote-normalization (Conventions (b)): PowerShell tokens retain their
    surrounding quotes as emitted by the tokenizer, so every token is run
    through `_ps_normalize_verb_token` (quote-strip via `_dialect._strip_ps_
    quotes`, then backtick-escape removal -- imported directly from
    `block_subagent_destructive_action`, which already applies this exact
    normalization for its own PowerShell classifiers) BEFORE any literal
    comparison -- an unstripped `"drop"` would silently fail to match
    `_DENY_SUBCOMMANDS` and drop a real deny (fail-OPEN).

    `sh -c` recursion (Conventions (c) / Anti-scope): the payload of an
    `sh -c '...'`/`bash -c '...'`/etc. invocation is POSIX shell text even
    when the outer call arrives via the PowerShell tool -- the recursive
    call below is `_evaluate` (the BASH-dialect evaluator, tokenizing via
    `shlex`), never `_evaluate_powershell`, so the payload dialect is never
    inherited from the outer call. `powershell -Command "..."` is not in
    `_C_FLAG_SHELL_INTERPRETERS` at all, so it does not trigger this path.
    """
    segments = resolve_segments_for_dialect(
        cmd, Dialect.POWERSHELL, guard_name="block_stash_destruction"
    )
    if segments is None:
        return _evaluate_legacy_powershell(cmd)

    for tokens, _pipe_before in segments:
        if not tokens:
            continue
        clean = [_ps_normalize_verb_token(tok) for tok in tokens]

        head_base = _normalize_executable_basename(clean[0])
        if head_base in _C_FLAG_SHELL_INTERPRETERS:
            c_flag_positions = [
                i for i in range(1, len(clean)) if _BUNDLED_C_FLAG_RE.match(clean[i])
            ]
            if c_flag_positions:
                idx = c_flag_positions[0]
                if idx + 1 < len(clean):
                    verdict = _evaluate(clean[idx + 1])
                    if verdict is not None:
                        return verdict
                    continue

        if head_base != "git":
            continue

        subcmd, ambiguous, remaining = _real_git_subcommand(clean[1:])
        if ambiguous:
            seg_text = " ".join(clean)
            verdict = _evaluate_legacy_powershell(seg_text)
            if verdict is not None:
                return verdict
            continue

        if subcmd != "stash":
            continue

        stash_remaining = _strip_leading_redirection_tokens(remaining)
        second = stash_remaining[0] if stash_remaining else None
        verdict = _classify_stash_subcommand(second)
        if verdict is not None:
            return verdict

    return None


def _deny_reason(deny_kind: str) -> str:
    return (
        "BLOCKED: `%s` discards stash content for good (no reflog entry), and on a "
        "shared tree the entry at a position may not be yours.\n\n"
        "Use instead:\n"
        "  - Read: `git show stash@{N}:<path> > <path>` or `git stash show -p stash@{N}`\n"
        "  - Restore your own: `git stash pop stash@{N}`, never position 0.\n"
    ) % (deny_kind,)


def _record(verdict_kind: str, summary: str, em_text: str, *members: Any) -> Any:
    """Record whose EM render is ``em_text`` byte for byte; the typed members
    and the route drive the subagent render. Imports lazily: hot-path budget."""
    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord,
        EscalationRoute,
    )

    return AlternativeRecord(
        verdict_kind=verdict_kind,
        summary=summary,
        em_text=em_text,
        members=members
        + (
            EscalationRoute(
                report_what="the stash you need to read or discard",
                authorize_what="a stash-discarding command",
            ),
        ),
        guard_name="block-stash-destruction",
    )


def check(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tool_name = payload.get("tool_name") or ""
    dialect = dialect_from_tool_name(tool_name)
    if dialect is None:
        return None

    tool_input = payload.get("tool_input") or {}
    cmd = (tool_input.get("command") if isinstance(tool_input, dict) else None) or ""
    if not cmd:
        return None
    cmd = cmd.replace("\r", "")

    # Heredoc bodies are stdin DATA, not shell command text. The deny-reason
    # display below still uses the ORIGINAL `cmd` so the operator sees what
    # they actually ran. `_strip_heredoc_bodies` matches bash `<<`-shaped
    # syntax only -- a no-op on PowerShell text carrying no such marker.
    cmd_for_classification = _strip_heredoc_bodies(cmd)

    if not _STASH_WORD_RE.search(cmd_for_classification):
        return None

    if dialect is Dialect.POWERSHELL:
        deny_kind = _evaluate_powershell(cmd_for_classification)
    else:
        deny_kind = _evaluate(cmd_for_classification)
    if deny_kind is None:
        return None

    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    legacy = _deny_reason(deny_kind)
    return _record(
        "deny",
        legacy,
        legacy,
        AdaptableOffer(
            template="git show stash@{N}:<path> > <path>",
            what_to_adapt="N and <path> (read one path without touching the stack)",
        ),
        AdaptableOffer(
            template="git stash show -p stash@{N}",
            what_to_adapt="N (see the whole diff)",
        ),
    )
