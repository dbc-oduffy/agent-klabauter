"""coordinator_core.ops.dispatch_emit.em_only_act -- is a plan row the EM's to perform.

INVARIANT: one predicate answers every em-performance decision. A row is em-performed when it
declares `performer: em`, or when its only act is a command dispatch forbids every subagent
(`guard_subagent_heavy_ue_launch.launches_heavy`, the single forbidden-command list; never copied).

TRAP: a row with any write act (`writes` non-empty, `writes_under`, `appends`) stays agent-performed
even when its body runs a heavy command: that is the needs_slot author lane, where the agent writes
and the EM runs the slot leg. Deriving em there would strand the authoring. A row without a
declared `writes` key is unknown and never derived.

A row whose `blocked_on.capability` names a capability only the EM session holds (the Workflow tool,
the Agent tool, SendMessage, "EM session") is em-performed too: an executor lacks that tool, so the
row cannot finish there whatever it writes. `em_only_capability` reads it.

Rows carry no commands field, so the command is read from the body's code spans (fenced blocks
line by line, then inline single-backtick spans). Prose naming a script is a mention, not a run.
A code span quoting a forbidden command in negation ("never run `build-plugin.ps1 ...`") is
indistinguishable from a run and derives em.
Pure Python: no spawn, no I/O.

INVARIANT: `executor_commit_act` reuses the Commit Gate's own matchers
(`block_subagent_commit._has_git_commit`, `_has_committing_op_invoke`, `_has_coordinator_safe_commit`),
imported lazily after a substring prefilter, so the plan bar and the guard agree on what a commit is.
The deploy list `_DEPLOY_ACT` is closed: each entry ships a committed tree.

INVARIANT: `executor_merge_act` reuses the subagent guard's `_real_git_subcommand` (lazy, after a
"merge" prefilter) and its `--ff-only` token exemption, so plan and guard agree on a denied merge.
The plan bar is stricter than the guard in one place: it ignores the guard's scratch-context merge
allowance (`_SCRATCH_CTX`), so it over-flags a scratch merge and never under-flags a denied one.

INVARIANT: a row that declares `writes: []` and whose act is a commit or push (`publication_sole_act`)
is em-performed: an executor never commits or pushes, so the EM owns it. A hand-over names the engine's own
command (`publication_command`), never the row's text. A row that writes files and also commits keeps `executor_commit_act`.

TRAP: `executor_commit_act` and `executor_merge_act` flag a backticked commit, deploy or merge quoted
in negation ("never run `git commit`"); drop the backticks to make it a mention.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, Optional

from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import launches_heavy
from coordinator_core.ops.dispatch_emit import stage_family
from coordinator_core.ops.dispatch_emit.prompt_pointer import strip_glued_pointers

_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE = re.compile(r"`([^`\n]+)`")


def _spans_in_context(body: str) -> Iterator[tuple]:
    """Each code span of `body` with the prose before and after it on its line. A fenced line's lead is the prose
    line that introduces the fence when that line ends in a colon, else empty."""
    in_fence = False
    intro = ""
    for line in body.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            yield line, intro, ""
        else:
            if line.strip():
                intro = line if line.rstrip().endswith(":") else ""
            for match in _INLINE.finditer(line):
                yield match.group(1), line[: match.start()], line[match.end() :]


def _code_spans(body: str) -> Iterator[str]:
    for span, _lead, _tail in _spans_in_context(body):
        yield span


# Capabilities a dispatched executor lacks: the harness grants them to the EM session alone.
_EM_ONLY_CAPABILITY = re.compile(
    r"\bworkflow\b|\bagent tool\b|\bsendmessage\b|\bem[- ](?:session|only)\b", re.IGNORECASE
)


def em_only_capability(raw: Dict[str, Any]) -> Optional[str]:
    """`blocked_on.capability` when it names a capability only the EM session has, else None."""
    blocked = raw.get("blocked_on")
    capability = blocked.get("capability") if isinstance(blocked, dict) else None
    if isinstance(capability, str) and _EM_ONLY_CAPABILITY.search(capability):
        return capability
    return None


def forbidden_sole_act(raw: Dict[str, Any]) -> Optional[str]:
    """The first body code span dispatch forbids a subagent to run, or None.

    None unless the row declares `writes: []` and carries no `writes_under` or `appends`.
    """
    if raw.get("writes") != [] or raw.get("writes_under") or raw.get("appends"):
        return None
    body = raw.get("body")
    if not isinstance(body, str):
        return None
    for span in _code_spans(body):
        span = span.strip()
        if span and launches_heavy(span):
            return span
    return None


# Closed list of commands that publish a committed tree, so an executor (who never commits) cannot
# finish them: firebase/gcloud deploy upload the checked-in sources; npm/pnpm/yarn/bun deploy[:target]
# scripts wrap those. Tolerates a path-prefixed argv0 and .cmd/.exe spellings.
_DEPLOY_ACT = re.compile(
    r"(?:^|[\s;&|(])(?:[^\s;&|]*[\\/])?(?:"
    r"(?:firebase|gcloud)(?:\.cmd|\.exe)?\s+(?:[^;&|\n]*\s)?deploy\b"
    r"|(?:npm|pnpm|yarn|bun)(?:\.cmd|\.exe)?\s+(?:run\s+)?deploy(?::[\w-]+)?(?=\s|$)"
    r")",
    re.IGNORECASE,
)


def _span_commits(span: str) -> bool:
    """True when `span` is a commit by the Commit Gate's own matchers."""
    if "commit" not in span.lower():
        return False
    from coordinator_core.bash_guards.block_subagent_commit import (
        _has_committing_op_invoke,
        _has_coordinator_safe_commit,
        _has_git_commit,
    )

    return (
        _has_git_commit(span)
        or _has_committing_op_invoke(span)
        or _has_coordinator_safe_commit(span)
    )


def _span_commits_or_deploys(span: str) -> bool:
    if _span_commits(span):
        return True
    return "deploy" in span.lower() and _DEPLOY_ACT.search(span) is not None


def executor_commit_act(raw: Dict[str, Any]) -> Optional[str]:
    """The first body code span an executor would run to commit or deploy, or None.

    None when row_is_em_performed(raw) (performer: em, or an agent-forbidden sole act).
    """
    if row_is_em_performed(raw):
        return None
    body = raw.get("body")
    if not isinstance(body, str):
        return None
    for span in _code_spans(body):
        span = span.strip()
        if span and _span_commits_or_deploys(span):
            return span
    return None


_SEGMENT_BREAKS = frozenset({";", "&", "&&", "|", "||", "(", ")"})
_GIT_ARGV0 = re.compile(r"(?:^|[\\/])git(?:\.exe)?$", re.IGNORECASE)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PLAIN_WRAPPERS = frozenset({"command", "exec", "nohup", "time", "sudo"})


def _strip_command_prefix(segment: list) -> list:
    """`segment` without leading `VAR=x` assignments and `env`/`command`-style wrappers, as the guard sees git."""
    from coordinator_core.bash_guards.block_subagent_destructive_action import _strip_env_prefix

    while segment:
        if _ASSIGNMENT.match(segment[0]):
            segment = segment[1:]
        elif segment[0] == "env":
            segment = _strip_env_prefix(segment)
        elif segment[0] in _PLAIN_WRAPPERS:
            segment = segment[1:]
        else:
            break
    return segment


def _git_segments(span: str) -> Iterator[tuple]:
    """Each `git` segment of `span` as `(subcommand, ambiguous, remaining, segment_after_git)`.

    `_real_git_subcommand` resolves the subcommand; `ambiguous` is its flag for an unparseable
    global option. An unlexable span yields nothing.
    """
    import shlex

    from coordinator_core.bash_guards.block_subagent_destructive_action import _real_git_subcommand

    lexer = shlex.shlex(span.replace("\\", "/"), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return
    segments: list = [[]]
    for token in tokens:
        if token in _SEGMENT_BREAKS:
            segments.append([])
        else:
            segments[-1].append(token)
    for segment in segments:
        segment = _strip_command_prefix(segment)
        if segment and _GIT_ARGV0.search(segment[0]):
            sub, ambiguous, remaining = _real_git_subcommand(segment[1:])
            yield sub, ambiguous, remaining, segment[1:]


def _span_merges(span: str) -> bool:
    """True when a segment of `span` runs `git merge` without `--ff-only` (the guard's deny kind)."""
    if "merge" not in span.lower():
        return False
    for sub, ambiguous, remaining, after_git in _git_segments(span):
        if ambiguous:
            # The guard resolves an unparseable global option conservatively; so does the plan bar.
            if "merge" in after_git and "--ff-only" not in after_git:
                return True
        elif sub == "merge" and "--ff-only" not in remaining:
            return True
    return False


def executor_merge_act(raw: Dict[str, Any]) -> Optional[str]:
    """The first body code span an executor would run as `git merge` (not --ff-only), or None.

    None when row_is_em_performed(raw). The subagent guard always denies the span, so the row
    changes nothing; the plan must put the merge on an EM-owned row.
    """
    if row_is_em_performed(raw):
        return None
    body = raw.get("body")
    if not isinstance(body, str):
        return None
    for span in _code_spans(body):
        span = span.strip()
        if span and _span_merges(span):
            return span
    return None


_DRY_RUN_FLAG = re.compile(r"^(?:--dry-run|-[A-Za-z]*n[A-Za-z]*)$")


def _span_pushes(span: str) -> bool:
    """True when a segment of `span` runs `git push` that is not a dry run (`--dry-run`, `-n`).

    An ambiguous global option before the subcommand counts as a push, as the guard resolves it.
    """
    if "push" not in span.lower():
        return False
    for sub, ambiguous, remaining, after_git in _git_segments(span):
        tokens = after_git if ambiguous else remaining
        if (ambiguous and "push" in after_git) or (not ambiguous and sub == "push"):
            if not any(_DRY_RUN_FLAG.match(t) for t in tokens):
                return True
    return False


# A span is an instruction only when its clause says to run it: nothing, or one of these, stands right before it.
_RUN_LEAD = re.compile(
    r"(?:^|\b(?:run|execute|invoke|then|and|with|using|via)|,|\b(?:run|execute|invoke|commands?|steps?)\b[^:]*:)\s*$", re.IGNORECASE
)
_NOT_RUN = re.compile(
    r"\b(?:never|not|don['\u2019]?t|cannot|can['\u2019]?t|without|if|whether|when|unless|would|how|why|what"
    r"|tests?|guards?|hooks?|workers?|executors?|(?:sub)?agents?)\b",
    re.IGNORECASE,
)
_MENTION_TAIL = re.compile(
    r"^\s*(?:is|are|was|were|would|should|may|might|can|cannot|never|must|does|did|has|fails?|succeeds?)\b", re.IGNORECASE
)
_CLAUSE_END = re.compile(r"[.;!?]\s+")

_PUBLISH_VERB = r"(?:commit|push|publish|ship)"
_PUBLISH_PROSE = re.compile(
    rf"^(?P<verbs>{_PUBLISH_VERB}(?:\s*(?:,|and|then|&|\+)\s*(?:then\s+)?{_PUBLISH_VERB})*)"
    r"(?P<object>\s+(?:(?:the|this|our|your|all|current|local|working|branch|branch's)\s+)*(?:branch|HEAD|commits?|work|changes))?"
    r"(?:\s+(?:to|on|onto)\s+(?:the\s+)?(?:origin|remote|upstream|(?:current\s+)?branch))?\s*\.?$",
    re.IGNORECASE,
)
_SHELL_META = re.compile(r"[;&|<>$`()\n\\]")
_PUSH_OPTIONS = frozenset({"-u", "--set-upstream", "-q", "--quiet"})
_PUSH_COMMAND = "git push origin HEAD"


def _instructed(lead: str, tail: str) -> bool:
    """True when the prose around a code span tells the reader to run it, not merely names it."""
    if lead.count('"') % 2 or lead.count("\u201c") > lead.count("\u201d"):
        return False
    clause = _CLAUSE_END.split(lead)[-1].strip(" \t-*>0123456789.")
    return not _NOT_RUN.search(clause) and _RUN_LEAD.search(clause) is not None and not _MENTION_TAIL.match(tail)


def _prose_verbs(raw: Dict[str, Any]) -> str:
    """The verbs of a title or first body line that is, whole, a request to commit, push, publish or ship the branch; else ""."""
    title, body = raw.get("title"), raw.get("body")
    first = next((ln for ln in body.splitlines() if ln.strip()), "") if isinstance(body, str) else ""
    for text in (title, first):
        match = _PUBLISH_PROSE.match(text.strip()) if isinstance(text, str) else None
        if match and (match.group("object") or {"commit", "push"} <= set(re.findall(r"\w+", match.group("verbs").lower()))):
            return match.group("verbs").lower()
    return ""


def _publication_spans(raw: Dict[str, Any]) -> list:
    """Each body code span the row instructs to run that commits or pushes."""
    body = raw.get("body")
    if not isinstance(body, str):
        return []
    return [
        span.strip() for span, lead, tail in _spans_in_context(body)
        if span.strip() and _instructed(lead, tail) and (_span_commits(span) or _span_pushes(span))
    ]


def _plain_halves(span: str) -> Optional[set]:
    """{"commit"} / {"push"} halves of `span` when each step is an ordinary commit or a push of HEAD to origin, else None."""
    import shlex

    halves = set()
    for step in span.split("&&"):
        if _SHELL_META.search(step):
            return None
        try:
            tokens = shlex.split(step)
        except ValueError:
            return None
        if tokens[:2] == ["git", "push"]:
            if [t for t in tokens[2:] if t not in _PUSH_OPTIONS] not in ([], ["origin"], ["origin", "HEAD"]):
                return None
            halves.add("push")
        elif tokens[:1] == ["coordinator-safe-commit"] or (
            tokens[:2] == ["git", "commit"] and len(tokens) == 4 and tokens[2] in ("-m", "-am", "--message")
        ):
            halves.add("commit")
        elif tokens[:2] != ["git", "add"]:
            return None
    return halves


def publication_command(raw: Dict[str, Any]) -> Optional[str]:
    """The engine's own command for the commit or push a row asks for, or None.

    invariant: the row's text only selects which halves to name (commit, push); none of its command text is copied,
    and a forced, deleting, other-branch, other-repo or compound span yields None, so the EM reads the row instead.
    """
    import shlex

    halves: set = set()
    spans = _publication_spans(raw)
    for span in spans:
        plain = _plain_halves(span)
        if plain is None:
            return None
        halves |= plain
    if not spans:
        verbs = _prose_verbs(raw)
        halves = {h for h, words in (("commit", ("commit",)), ("push", ("push", "publish", "ship"))) if any(w in verbs for w in words)}
    parts = []
    if "commit" in halves:
        title = raw.get("title")
        subject = " ".join(title.split()) if isinstance(title, str) and title.strip() else "Commit the branch's changes"
        parts.append(f"coordinator-safe-commit {shlex.quote(subject)} -- PATHS_TO_COMMIT")
    if "push" in halves:
        parts.append(_PUSH_COMMAND)
    return " && ".join(parts) or None


def publication_sole_act(raw: Dict[str, Any]) -> bool:
    """True when the row declares `writes: []`, no `writes_under` or `appends`, is not a memo-send row (the send op
    makes its own commit), and instructs a commit or push."""
    if raw.get("writes") != [] or raw.get("writes_under") or raw.get("appends"):
        return False
    from coordinator_core.ops.dispatch_emit.memo_rows import _is_memo_send_row

    return not _is_memo_send_row(raw) and bool(_publication_spans(raw) or _prose_verbs(raw))


#: Agent types naming the EM itself: no agent definition exists, so the row is the EM's to discharge.
EM_OWNED_AGENT_TYPES = frozenset({"coordinator:em"})


_RULING_ASK = re.compile(r"^\s*ask\s+`?coordinator:apm\b", re.IGNORECASE)


def ruling_ask_act(raw: Dict[str, Any]) -> bool:
    """True when the row's act is asking the APM for a ruling: no write act, and the body's first
    non-blank line opens `Ask coordinator:apm`. An executor holds no agent-spawn or SendMessage tool."""
    if raw.get("writes") or raw.get("writes_under") or raw.get("appends"):
        return False
    body = raw.get("body")
    if not isinstance(body, str):
        return False
    for line in body.splitlines():
        if line.strip():
            return _RULING_ASK.match(line) is not None
    return False


_CODE_SUFFIXES = (".py", ".ts", ".js", ".cs", ".cpp", ".h", ".ps1")


def code_deliverable(raw: Dict[str, Any]) -> bool:
    """True when a `writes` or `writes_under` entry names a code file (`_CODE_SUFFIXES`)."""
    for key in ("writes", "writes_under"):
        entries = raw.get(key)
        if isinstance(entries, str):
            entries = [entries]
        if not isinstance(entries, (list, tuple)):
            continue
        for entry in entries:
            if isinstance(entry, str) and entry.strip().lower().endswith(_CODE_SUFFIXES):
                return True
    return False


def _names_family_runner(raw: Dict[str, Any]) -> bool:
    """True when the row's `family` is non-claude: the family names the runner.

    An invalid family is True too, so the declared legs yield False and
    `spine_read._row_family_dispatch` raises its refusal rather than the row going EM-owed.
    """
    try:
        return stage_family.resolve(raw.get("family")) != stage_family.FALLBACK
    except ValueError:
        return True


_EM_RUN_HALF = re.compile(
    r"\bEM[- ](?:slot|run|runs|performed|performs)\b"
    r"|\b(?:run|performed|executed) by the EM\b"
    r"|\bthe EM (?:runs|performs|executes)\b",
    re.IGNORECASE,
)
# Bare wording that names an EM run only when the clause also carries the command to run.
_EM_RUN_BARE = re.compile(r"\bslot (?:run|leg)\b", re.IGNORECASE)
_QUOTED_PROSE = re.compile(r'"[^"\n]*"|(?<!\w)\'[^\'\n]*\'(?!\w)')
_CLAUSE_SPLIT = re.compile(r"(?<=[.;])\s+|\n+")


def _mask_quoted_prose(text: str) -> str:
    """Replace non-backticked double- and single-quoted prose spans with equal-length spaces."""
    out: list[str] = []
    pos = 0
    for match in _INLINE.finditer(text):
        seg = text[pos : match.start()]
        out.append(_QUOTED_PROSE.sub(lambda m: " " * len(m.group(0)), seg))
        out.append(match.group(0))
        pos = match.end()
    out.append(_QUOTED_PROSE.sub(lambda m: " " * len(m.group(0)), text[pos:]))
    return "".join(out)


def em_run_acceptance_half(raw: Dict[str, Any]) -> Optional[str]:
    """The EM-run act of a `code_deliverable` row whose `acceptance` names an EM-run slot or command, else None.

    The act is the first backticked span of the acceptance clause that names the EM run, else that clause.
    A `needs_slot` row with no such wording and a backticked acceptance command returns that command.
    The row stays an executor row: `row_is_em_performed` is unchanged and still False for it.
    """
    if not code_deliverable(raw) or row_is_em_performed(raw):
        return None
    acceptance = raw.get("acceptance")
    if not isinstance(acceptance, str) or not acceptance.strip():
        return None
    acceptance = strip_glued_pointers(acceptance)
    masked = _mask_quoted_prose(acceptance)
    bounds: list[tuple[int, int]] = []
    pos = 0
    for sep in _CLAUSE_SPLIT.finditer(masked):
        bounds.append((pos, sep.start()))
        pos = sep.end()
    bounds.append((pos, len(masked)))
    for start, end in bounds:
        masked_clause = masked[start:end]
        orig_clause = acceptance[start:end]
        span = _INLINE.search(orig_clause)
        if _EM_RUN_HALF.search(masked_clause) or (span and _EM_RUN_BARE.search(masked_clause)):
            return (span.group(1) if span else orig_clause).strip().rstrip(".;") or None
    if raw.get("needs_slot") is True:
        span = _INLINE.search(acceptance)
        if span:
            return span.group(1).strip()
    return None


def verification_sole_act(raw: Dict[str, Any]) -> bool:
    """True for a `change_kind: verification` row declaring `writes: []` (no `writes_under`,
    `appends` or code deliverable) whose body names a command in a code span: it only runs checks."""
    if raw.get("change_kind") != "verification" or raw.get("writes") != []:
        return False
    if raw.get("writes_under") or raw.get("appends") or code_deliverable(raw):
        return False
    body = raw.get("body")
    return isinstance(body, str) and any(span.strip() for span in _code_spans(body))


def row_is_em_performed(raw: Dict[str, Any]) -> bool:
    """True for a declared `performer: em` or `em_run: true` row, an `agent_type` in
    `EM_OWNED_AGENT_TYPES`, a ruling-ask row, one whose only act is agent-forbidden, a writes-empty
    verification row (`verification_sole_act`), a writes-empty commit or push row
    (`publication_sole_act`), or one blocked on a capability only the EM session has.

    INVARIANT: the declared-field legs (performer, em_run, agent_type) yield False for a
    `code_deliverable` row (code routes to an executor) and for a row naming a non-claude `family`
    (the family runner). `forbidden_sole_act` and `em_only_capability`
    still hold: a genuine EM-only capability stays EM.
    """
    declared = not code_deliverable(raw) and not _names_family_runner(raw) and (
        raw.get("performer") == "em"
        or raw.get("em_run") is True
        or raw.get("agent_type") in EM_OWNED_AGENT_TYPES
    )
    return (
        declared
        or ruling_ask_act(raw)
        or forbidden_sole_act(raw) is not None
        or verification_sole_act(raw)
        or publication_sole_act(raw)
        or em_only_capability(raw) is not None
    )
