"""
coordinator_core.hooks.track_touched_files — PostToolUse bookkeeping hook op.

Purpose: Records the file path modified by the current Edit/Write/MultiEdit/NotebookEdit
tool call into two append-only T-event logs:
  - per-session:  .coordinator-local/coordinator-sessions/<session_id>/touch-record.jsonl
  - per-agent:    .coordinator-local/coordinator-sessions/.agents/<agent_id>/touch-record.jsonl
    (agent-keyed write fires only for subagent tool calls — agent_id present and
    resolving to a known agent shape.)

Port of the retired ~/.claude/plugins/coordinator-claude/coordinator/hooks/scripts/
track-touched-files.sh (deleted 2026-07-22, DoE ``3a561713``).

Bookkeeping op (MUTATING) — the product is the on-disk write side-effect, NOT an advisory.
Returns no_advisory() (empty dict) on every invocation path.

Write confinement (hard): writes ONLY under .coordinator-local/coordinator-sessions/ (session-runtime
layer); NEVER writes state/, archive/, or any path outside that tree.

D6 write-atomicity: uses a module-level asyncio.Lock per target file to serialise
concurrent append invocations in the shared singleton engine. Process-isolation
is absent in-engine — the source's POSIX O_APPEND atomicity contract does not transfer
to in-engine thread-pool concurrency.

Input contract (flat-scalar, _payload.field() — treat "" as absent):
    session_id  — the firing session's id
    tool_name   — Write | Edit | MultiEdit | NotebookEdit
    file_path   — the file path declared by the tool call
    agent_id    — raw subagent id (present only for subagent fires)

Ownership back-pointer (subagent fires only): writes
.agents/<agent_id>/em-session-id.txt when absent, via two writers in order —
(1) an advisory write attributing a Workflow-internal agent() spawn to its
dispatching EM (Piece 2, docs/plans/2026-08-03-scope-guard-peer-claim-release.md
§ C7; skipped unless the resolved id is non-empty AND differs from `session_id`,
so it never misattributes the firing session's own work to itself), then (2) the
pre-existing `session_id` fallback (2026-08-03 break-class fix). Both reuse
track_dispatched_agents._write_backpointer_sync, so a real dispatch-time record
always wins (idempotent, non-empty-file-wins).

That first writer resolves the dispatching EM through
`session.core.resolve_session_id`, NOT a direct env read. This op
is registered, so it can be served by a resident warm engine whose own
environment names the session that spawned the server; reading the env there
yields a stranger, which passes the `!= session_id` test and gets written as the
owner. See coordinator_core/tests/test_warm_identity_env_reads.py, which pins the
absence of that read.

Negative-spec:
    Do NOT emit advisories — this op's value is the on-disk write side-effect.
    Do NOT write state/, archive/, or any path outside .coordinator-local/coordinator-sessions/.
    Do NOT trust the resolved session id as a subagent-vs-EM discriminator anywhere
    else — it is used here for attribution-when-absent ONLY, gated by the
    != session_id guard above.
    Do NOT resolve that id by reading os.environ directly (see the back-pointer
    note above) — this op is warm-servable and the server's env names its spawner.

C7 (docs/plans/2026-08-25-the-legacy-touch-record-is-retired-by-repointing-its-
writers.md): this writer emits ``T``-verb events via ``touch_record.append_event``
(``session/touch_record.py::encode_line``) into the same self-describing
``touch-record.jsonl`` sink ``session/scope.py::touch`` (C4) and self_claim's
``atomic_dedup_append`` (C6) already write, so the one read seam
(``touch_record.project_live_claims``) resolves every path via one dialect across
all three writers, never a mixed record.

Spec backlink: pln-pcore-08-async-bookkeeping-hoo-7920d5 § C1
Spec backlink: pln-release-a-peer-session-s-path--d04deb § C7
Spec backlink: pln-track-touched-files-emits-t-ev-0befc7 § C1
Spec backlink: pln-the-legacy-touched-txt-record-44ce48 § C7
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio

from coordinator_core._hook_envelope import payload_of
from coordinator_core.ipc import register_op

GENERATES = []
from coordinator_core.hooks._envelope import no_advisory
from coordinator_core.hooks._payload import field
from coordinator_core.lifecycle import git_common_dir, main_worktree_root
from coordinator_core.session import touch_record
from coordinator_core.session.scope import normalize_touch_path
from coordinator_core.session_hub_path import hub_for_common

# C7 (docs/plans/2026-08-25-the-legacy-touch-record-is-retired-by-repointing-
# its-writers.md): the SAME filename session/scope.py's `touch()` (C4) and
# `self_claim` (C6) already write, so every writer of a session- or
# agent-keyed claim lands in ONE dialect, ONE file, per sink --
# `touch_record.project_live_claims` is the one seam that reads all three.
# Mirrors `session/scope.py`'s own (module-private) `_TOUCH_RECORD_FILENAME`
# literal; not re-imported because that name is private to that module and
# this hook owns its own copy of the literal it must match.
_TOUCH_RECORD_FILENAME = "touch-record.jsonl"

# ---------------------------------------------------------------------------
# D6 — per-target-file asyncio.Lock registry.
#
# The engine is a per-repo singleton shared by concurrent sessions. Two sessions
# returning simultaneously can invoke this op concurrently — both dispatch
# asyncio.to_thread() tasks that touch the same touch-record.jsonl sink. Process-
# isolation (which serialises the source bash hook's concurrent O_APPEND writes) is
# absent in-engine. An asyncio.Lock per target file serialises concurrent
# in-engine invocations targeting the same sink (C7: no longer a read-check-then-
# append cycle — touch_record.append_event's single atomic append needs no
# application-level lock of its own; this lock predates that flip and is kept
# unchanged — see the block comment above `_append_touch_record`).
#
# Lazily created on first access; accessed ONLY from the event loop (async handler),
# so no cross-thread contention on the dict itself.
# ---------------------------------------------------------------------------
_FILE_LOCKS: dict[str, asyncio.Lock] = {}

# Bound _FILE_LOCKS growth. The engine may run for a full
# workday; sessions archive but locks were never evicted, accumulating O(sessions×agents)
# entries indefinitely. Two-tier eviction: (1) on new-path creation, sweep entries whose
# parent directory no longer exists (session archived → dir gone — cheap isdir check);
# (2) hard cap via oldest-entry eviction if the stale sweep wasn't sufficient.
#
# HELD-AWARE (docs/plans/2026-08-15-warm-engine-retires-the-per-invocation-cold-start.md
# § C9). The prior eviction policy (FIFO pop, no `.locked()` check) could evict a lock
# a peer dispatch currently holds (`async with lock:` in progress in `_handler`). After
# eviction, `_get_lock` creates a FRESH `asyncio.Lock()` for the same path on the next
# call, so the held peer and the new caller serialise on TWO DIFFERENT lock objects for
# the SAME path — i.e. they do not serialise at all, defeating D6's entire purpose. This
# is a policy redesign, not a trigger tweak: both the stale sweep and the hard-cap
# eviction below now consult `lock.locked()` and NEVER remove an entry whose lock is
# currently held, regardless of table size. If every entry is held when the cap is
# reached, growing past `_MAX_FILE_LOCKS` is the correct behaviour — not evicting a held
# lock.
_MAX_FILE_LOCKS = 256


def _get_lock(path: str) -> "asyncio.Lock":
    """Return (creating if absent) the per-file asyncio.Lock for path.

    On new-path creation, evicts stale UNHELD entries (parent dir gone — session
    archived) to bound _FILE_LOCKS to O(active sessions × agents). Falls back to
    oldest-entry eviction among UNHELD entries if the stale sweep alone isn't
    sufficient (safety cap: _MAX_FILE_LOCKS). A currently-HELD lock (``lock.locked()``
    True — some concurrent caller is inside its ``async with`` block) is NEVER evicted,
    by either tier, regardless of table size: evicting a held lock would let two
    dispatches serialise on different lock objects for the same path, silently
    defeating D6's cross-dispatch serialisation. If the cap is reached and every
    entry is held, the table grows past `_MAX_FILE_LOCKS` — that is correct behaviour,
    not a bug.

    Accessed only from the event loop — no threading synchronisation needed on _FILE_LOCKS
    itself (all callers are async coroutines running in the event loop thread).
    """
    import asyncio

    if path not in _FILE_LOCKS:
        if len(_FILE_LOCKS) >= _MAX_FILE_LOCKS:
            stale = [
                p for p, lock in _FILE_LOCKS.items()
                if not lock.locked() and not os.path.isdir(os.path.dirname(p))
            ]
            for p in stale:
                del _FILE_LOCKS[p]
        while len(_FILE_LOCKS) >= _MAX_FILE_LOCKS:
            evict_path = next(
                (p for p, lock in _FILE_LOCKS.items() if not lock.locked()), None
            )
            if evict_path is None:
                break
            del _FILE_LOCKS[evict_path]
        _FILE_LOCKS[path] = asyncio.Lock()
    return _FILE_LOCKS[path]


# ---------------------------------------------------------------------------
# Agent-id resolution — Port of: coordinator-session.sh::resolve_subagent_identity
# (DoE e34f2484, 2026-07-22)
#
# Three resolution paths (including the C10 named-teammate
# extension; docs/plans/2026-06-30-loe-dispatch-undercount-teammate-shape.md § C10):
#   (a) Bare hex  ^[a-f0-9]{12,}$  — unnamed agent; return unchanged.
#   (b) Named teammate  ^a(.+)-[a-f0-9]{16}$  — extract name, build canonical id
#       via cs_build_canonical_agent_id equivalent: "<name>@session-<short>".
#   (c) Unrecognised shape — return "" (fail-closed; agent-keyed write skipped).
# ---------------------------------------------------------------------------
#: Already-canonical teammate shape, matching _subagent_identity's
#: _TEAMMATE_CANONICAL_RE. A subagent-context PostToolUse fire can carry the
#: agent_id in this form too (not just the raw a<name>-16hex shape below) —
#: see the (d) branch's docstring note.
_TEAMMATE_CANONICAL_RE = re.compile(r"^[A-Za-z0-9_.-]+@session-[a-z0-9-]+$")


def _resolve_subagent_identity(agent_id: str, session_id: str) -> str:
    if re.match(r"^[a-f0-9]{12,}$", agent_id):
        return agent_id

    m = re.match(r"^a(.+)-[a-f0-9]{16}$", agent_id)
    if m:
        name = m.group(1)
        if name and len(session_id) >= 8:
            short = session_id[:8]
            return f"{name}@session-{short}"
        return ""

    # (d) Already-canonical <name>@session-<short> — rebuild against the LIVE
    # session_id rather than trusting the embedded short verbatim. The harness
    # stamps that short once at team creation and never refreshes it across
    # /clear, resume, compact, or fork, so a verbatim id here would key a
    # DIFFERENT .agents/<id>/ directory than the one branch (b) above (and
    # track_dispatched_agents, once normalized) uses for the same teammate.
    # See coordinator_core.write_guards._subagent_identity.
    # normalize_teammate_agent_id for the full mechanism.
    if _TEAMMATE_CANONICAL_RE.match(agent_id):
        from coordinator_core.write_guards._subagent_identity import (
            normalize_teammate_agent_id,
        )

        return normalize_teammate_agent_id(agent_id, session_id)

    return ""


# ---------------------------------------------------------------------------
# C7 (the writer flip, part two): both appends below now route through
# ``touch_record.append_event`` -> ``atomic_append.append_line`` -- the same
# single-write-syscall primitive session/scope.py::touch (C4) and self_claim
# (C6) already use. No read-modify-write, no `locked_rmw`: that primitive's
# own negative-spec (touch_record.py module docstring) forbids `locked_rmw`
# on this append path -- the serialisation it bought was never cross-session,
# only within one session's own file, and atomic_append already gives O(1)
# cross-process safety without it (POSIX real O_APPEND kernel atomicity;
# Windows FILE_APPEND_DATA via CreateFileW -- see atomic_append.py's own
# negative-spec for the live-reproduced data-loss bug that backs this). The
# per-file asyncio.Lock (D6, ``_get_lock``/``_FILE_LOCKS`` above) is KEPT
# unchanged around each call: it still serialises concurrent in-engine
# invocations targeting the same sink, and removing it is out of this
# chunk's scope (external coverage in
# coordinator_core/tests/test_hooks_bookkeeping.py drives it directly).
# ---------------------------------------------------------------------------


def _append_touch_record(
    sink: str,
    session_id: str,
    agent_id: "str | None",
    path: str,
    content_hash: "str | None" = None,
) -> None:
    try:
        touch_record.append_event(
            sink,
            session_id=session_id,
            agent_id=agent_id,
            verb=touch_record.VERB_TOUCH,
            path=path,
            content_hash=content_hash,
            # KIND_WRITE unconditionally: this hook is PostToolUse on
            # Edit/Write/MultiEdit/NotebookEdit and fires on nothing else (see
            # the module docstring's input contract), so every event it records
            # is a mutation by construction. No branch is needed and none should
            # be added -- a `kind` that varied here would mean the hook had
            # started firing on a tool it does not own.
            kind=touch_record.KIND_WRITE,
        )
    except (touch_record.LineTooLong, touch_record.OutOfWorktreePath):
        pass
    except Exception:
        pass


def _ensure_session_record_sync(
    session_dir: str, session_id: str, sessions_base: str, worktree_root: str
) -> None:
    """Create the session directory and, ONCE per session, its ``meta.json``
    liveness record — a precondition ``_append_touch_record`` no longer
    depends on for itself (``touch_record.append_event`` creates its own
    sink's parent directory — see the block comment above), plus the
    registry entry that makes the claim this record is about visible to
    peers.

    ONE call, to ``core.ensure_session`` — the session directory's single
    constructor, which produces the directory and the record together or
    neither. This function used to open with its own
    ``os.makedirs(session_dir, exist_ok=True)`` ahead of an
    absence-guarded ``core.init``, described as "belt-and-suspenders" and
    provably redundant on both halves. That mkdir is deleted: belt-and-
    suspenders is exactly how a session directory came to exist without a
    record, because a mkdir that succeeds while the record write is skipped
    or fails is precisely the litter this constructor exists to prevent. The
    ``session_dir`` parameter is retained as the resolved path this hook
    already computed (its ``touch_record`` sink's parent) and for the
    existing call shape; ``ensure_session`` re-derives nothing, since the hub
    and worktree root are handed over pre-resolved below.

    Steady-state cost of the record half: **+0.018ms** per Edit/Write against
    the ``makedirs``+``isfile`` pair it replaces (RUSAGE process time, n=2000,
    2026-08-26), and NO ``mkdir`` syscall at all once the record exists — one
    ``init`` per session lifetime.

    WHY THIS IS NOT THE BOOTSTRAP C1 REMOVED. C1 stripped session bootstrap
    from this hook on the premise that liveness stamping "belongs at the
    claiming ceremony ... which already performs the identical ``ensure_meta``
    write" (that function was deleted 2026-08-26; ``ensure_session`` is the
    constructor now, and the ceremony still performs the write). That premise holds for every claim a *ceremony* makes and fails for
    the claim an *edit* makes: appending a ``T`` event IS claim acquisition,
    and a session that only ever edits through Write/Edit runs no ceremony and
    no CLI, so it holds claims while absent from the registry
    (``session/liveness.py`` keys liveness on ``meta.json``; with none,
    ``bash_guards/dispatch_checks.py::_rm_peer_claim_of`` cannot see the holder
    at all and degrades to its 30-minute mtime backstop). Sibling writer
    ``session/scope.py::touch`` already carries the identical absence-guarded
    fail-safe (defect A, 2026-07-24); this is that fail-safe on the other
    writer of the same record, not a reinstated ``_bootstrap_session``.

    Cost, measured on this box (2026-08-26, ``time.process_time``, psutil
    resident so Guard-1 really ran). **ZERO spawns in BOTH the resolving and
    the pre-resolved shape** — that is the number that matters, because it is
    what keeps C1's guard green on its own terms rather than by exemption, and
    it is the first thing a reader re-deriving this will want. Latency, for
    completeness: 0.39ms per resolving ``init`` (k=40), the pre-resolved call
    below under this box's 15.625ms tick at k=30 (independently re-measured by
    agent-klabauter-c2); through ``_handler``, 5.73ms first fire against 2.60ms
    steady state (k=30). Paid once per session lifetime.

    The ~36ms figure this hook's own closing note and C1 both argued from
    priced a per-call ``last_activity`` read-modify-write, i.e. a refresh
    cadence, which this deliberately is NOT. A "~41ms / 3 spawns" figure for
    ``init`` circulated briefly in the originating bug report; it was a cold
    fresh-process measurement restated as a property of the function, and its
    author has retracted it. Do not re-cite it.

    Negative-spec:
        - Guard on ABSENCE of ``meta.json``, never on staleness. This is
          record CREATION; it must never become a per-tool-call heartbeat —
          that is the distinction ``session/scope.py::touch``'s docstring
          pins, and DoE's ``session-heartbeat.py`` was retired over.
        - Routed through ``core.ensure_session`` (the session directory's one
          constructor) as of 2026-08-26. This bullet used to forbid the
          predecessor ``core.ensure_meta`` on the grounds that its re-stamp arm
          reads and parses ``meta.json`` on the PRESENT path, i.e. on every
          Edit/Write. Re-measured on this box (RUSAGE process time, n=2000):
          that present-path read costs **+0.018ms** against the
          ``makedirs``+``isfile`` pair it replaces, and ``ensure_session``
          issues NO ``mkdir`` syscall at all once the record exists. The
          objection was real and is retired by the number, not waived — and the
          hook stops being one of the lazy initializers whose race decided
          which sessions got a record at all.
        - Write confinement: the hub and worktree root are handed to
          ``core.init`` PRE-RESOLVED, from the same ``_common_dir`` this
          handler already resolved ``session_dir`` from — ``init`` never
          re-derives either, so it cannot land the record in a tree this call
          did not resolve, and this handler stays at ZERO ``core.git_root``
          calls (``tests/test_track_touched_files_normalize.py``
          ``TestHandlerZeroSpawnFastArmAtCaller``). That guard is correct and
          must not be exempted; the seam on ``init`` is what keeps it green.
        - Silent-failure contract, as everywhere else in this module. The
          detection surface for a record that never appeared already exists:
          ``session/stable_pid_watch.py`` (widened off the single
          ``touched.txt`` literal, C5) counts a T-record-carrying dir with
          no ``meta.json`` as a ``no_meta_json`` miss.
    """
    try:
        from coordinator_core.session.core import ensure_session as _ensure_session

        _ensure_session(session_id, sessions_base=sessions_base, root=worktree_root)
    except Exception:
        pass


def _owning_repo_root(file_path: str, repo_root):
    """The repo whose store records this touch: the one holding the file.

    `repo_root` is the caller's cwd repo. An agent whose cwd is one repo but
    which edits an absolute path in a sibling repo would otherwise normalize
    to an empty path and drop the touch silently, and the sibling's
    committer then refuses the file as an orphan. Pure `.git` walk from the
    file's directory; no spawn, and never `CLAUDE_PROJECT_DIR` (that names
    the caller, not the file)."""
    if not repo_root or not os.path.isabs(file_path):
        return repo_root
    target = Path(file_path)
    try:
        target.relative_to(Path(repo_root))
        return repo_root
    except ValueError:
        pass
    for candidate in target.parents:
        if (candidate / ".git").exists():
            return candidate
    return repo_root


@register_op("hooks.track_touched_files")
async def _handler(params: dict, repo_root=None) -> dict:
    """PostToolUse bookkeeping op: append T-events for touched file paths into per-session records.

    Records file_path (normalized to repo-relative) into:
      - .coordinator-local/coordinator-sessions/<session_id>/touch-record.jsonl  (session-keyed, always)
      - .coordinator-local/coordinator-sessions/.agents/<agent_id>/touch-record.jsonl  (agent-keyed, subagent only)

    Defense-in-depth: exits early on non-edit tool names — the hooks.json matcher
    already restricts to Write|Edit|MultiEdit|NotebookEdit; the check here is a
    redundant fast-exit.

    NAMED LIMIT (DR-258, ratified permanent — not a gap awaiting a fix). Because the
    matcher is exactly those four tools, a path written **through Bash** — a generator,
    a formatter, ``python bin/*.py``, an engine op rewriting a state file — records NO
    claim here. ``compute_scope`` then sees a dirty file with no record anywhere and treats it
    as an **mtime-only candidate**: Step 4(d) drops it from ``my_scope`` entirely and
    Step 5 reports it as an ORPHAN (``coordinator_core/session/scope.py ::
    compute_scope``). It is EXCLUDED, never joined.

    **CORRECTED 2026-08-19 -- this paragraph previously said the opposite**, citing
    DoE's ``scoped-safety-commits.md:131`` for a claim that such a file "joins it to
    the CALLING session: a co-toucher can take a live peer's Bash-authored content
    into ``my_scope``". That was true once and is not now. The same DoE doc section
    records the reversal: twelve SIGKILL runs measured that the population reaching
    this path is healthy live peers' Bash-mediated writes, not crashed peers, so the
    resolution moved to an orphans bucket -- "an orphan is visible and recoverable, a
    misattributed commit is silent and corrupts Session-Id-trailer-derived
    coverage/chain-ancestry accounting". ``ops/session/safe_commit_offer.py`` already
    cites DR-258 with the orphan framing; only this docstring lagged.

    The live consequence runs the OTHER way, and is why the limit below still matters:
    a Bash-written file is not stolen from a peer, it is silently **dropped from your
    own** commit. Guard: ``bash_guards`` ``heredoc-repo-write-advise`` advises at
    write time.

    Do NOT "fix" this by widening the matcher to Bash. Three mechanisms were tried and
    each is unsound in the WIDENING direction, which is the direction this record exists
    to prevent: shell parsing (SC-DR-001 — heredocs, xargs, subshell redirection), a
    PostToolUse mtime scan (cannot tell "my Bash did it" from "a peer wrote it during my
    Bash call" — an attribution race that falsely claims a peer's path), and a pre/post
    ``git status`` delta (same race, plus two git spawns on a hot path). Widening this
    matcher is a doctrine reversal in a repo agent-klabauter does not own; it needs a decision
    record and a memo to coordinator-content-repo BEFORE any code, never after.

    All disk I/O is dispatched via asyncio.to_thread(). Per-file asyncio.Lock (D6)
    serialises concurrent append invocations on shared files in the singleton engine.
    """
    params = payload_of(params)
    import asyncio

    session_id = field(params, "session_id")
    tool_name = field(params, "tool_name")
    file_path = field(params, "file_path")
    raw_agent_id = field(params, "agent_id")

    if tool_name not in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        return no_advisory()

    if not session_id or not file_path:
        return no_advisory()

    opened = await _open_session_store(session_id, file_path, repo_root)
    if opened is None:
        return no_advisory()
    file_path_norm = await asyncio.to_thread(
        normalize_touch_path, file_path, opened[1], root=opened[1]
    )
    if file_path_norm:
        await _append_touch(*opened, session_id, raw_agent_id, file_path_norm)
    # Note: meta.json last_activity is NOT updated here (costs ~36ms on Windows;
    # matches sh:225-226). Activity is updated by cs_touch at commit time.
    # The record's CREATION is a different question and IS this hook's job --
    # see _ensure_session_record_sync. Creation once per session, on
    # absence; refresh never. Do not read this note as an argument against the
    # former: it prices a per-call read-modify-write, not a one-time create.
    return no_advisory()


async def record_patched_file(session_id: str, raw_agent_id: str, file_path: str, repo_root) -> None:
    """Record one file of an applied patch by its path alone.

    invariant: starts no process. A patch deletes and moves files, and `normalize_touch_path` asks git about a path that is
    gone, once per file. The folder is resolved, the name is not: a link that was edited is recorded as the link."""
    import asyncio

    opened = await _open_session_store(session_id, file_path, repo_root)
    if opened is None:
        return
    path = Path(opened[1], file_path)
    try:
        rel = (path.parent.resolve() / path.name).relative_to(Path(opened[1]).resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return
    await _append_touch(*opened, session_id, raw_agent_id, rel)


async def _open_session_store(session_id: str, file_path: str, repo_root) -> "tuple[Path, str] | None":
    """`(sessions folder, worktree root)` of the repo holding `file_path`, the session's own record created; None without one."""
    import asyncio

    _effective_root = _owning_repo_root(file_path, repo_root)
    git_root = str(_effective_root) if _effective_root else ""
    _common_dir: Path | None = None
    try:
        _common_dir = git_common_dir(_effective_root) if _effective_root else None
        _sessions_base = hub_for_common(_common_dir) if _common_dir else None
        if _sessions_base is None:
            return None
    except RuntimeError:
        _sessions_base = hub_for_common(Path(git_root))

    _worktree_root = str(main_worktree_root(_common_dir)) if _common_dir else git_root
    await asyncio.to_thread(
        _ensure_session_record_sync,
        str(_sessions_base / session_id),
        session_id,
        str(_sessions_base),
        _worktree_root,
    )
    return _sessions_base, _worktree_root


async def _append_touch(_sessions_base: Path, _worktree_root: str, session_id: str, raw_agent_id: str, file_path_norm: str) -> None:
    """Append the touch to the session's record and, for a subagent, to its own."""
    import asyncio

    session_dir = str(_sessions_base / session_id)
    touch_record_sink = os.path.join(session_dir, _TOUCH_RECORD_FILENAME)

    # --- C12 (plan 2026-08-27-a-pathspec-is-not-a-scope): fingerprint the
    # file this tool call just wrote, so a later commit-time comparator (C11)
    # has a recorded hash to check disk-now against. The hook already stats
    # the file it is recording (normalize_touch_path's own resolution above);
    # this adds one read, not a walk -- ~0.148ms/file, in-process, zero
    # spawns (touch_record.compute_content_hash's own docstring). Computed
    # against the ABSOLUTE path (worktree root + repo-relative norm form):
    # compute_content_hash takes whatever path it is given literally and
    # never resolves against a cwd of its own. A ``None`` result (file
    # deleted between the tool's write and this read, a permission race) is
    # passed straight through to ``append_event`` unchanged -- omitted from
    # the encoded line, never guessed at (see ``compute_content_hash``'s own
    # degrade contract).
    _content_hash = await asyncio.to_thread(
        touch_record.compute_content_hash,
        os.path.join(_worktree_root, file_path_norm),
    )

    session_lock = _get_lock(touch_record_sink)
    async with session_lock:
        await asyncio.to_thread(
            _append_touch_record,
            touch_record_sink,
            session_id,
            None,
            file_path_norm,
            _content_hash,
        )

    if raw_agent_id:
        canonical_agent_id = _resolve_subagent_identity(raw_agent_id, session_id)
        if canonical_agent_id:
            agent_dir = str(_sessions_base / ".agents" / canonical_agent_id)
            agent_touch_record_sink = os.path.join(agent_dir, _TOUCH_RECORD_FILENAME)

            await asyncio.to_thread(
                lambda: os.makedirs(agent_dir, exist_ok=True)
            )

            from coordinator_core.hooks.track_dispatched_agents import (
                _write_backpointer_sync,
            )

            # Piece 2 — Workflow-internal agent-spawn attribution (2026-08-03,
            # docs/plans/2026-08-03-scope-guard-peer-claim-release.md § C7).
            #
            # A Workflow-internal `agent()` spawn never fires the Agent-tool-matched
            # track_dispatched_agents hook, so the fallback below (which attributes
            # ownership to `session_id`, the firing session) is the only writer that
            # ever runs for it — and `session_id` there is the SUBAGENT's own distinct
            # id, not the dispatching EM's (see the branch (b) rationale below), so a
            # Workflow-internal spawn's agent dir still ends up ownerless in practice.
            #
            # CLAUDE_CODE_SESSION_ID is inherited by this hook's own process from its
            # Workflow-internal parent — probe-confirmed (Workflow run
            # `wf_b7ef5d89-7ca`, single `env` read) to equal the DISPATCHING EM's
            # session id, byte-identical, for the Workflow-internal spawn shape (not
            # merely the Agent-tool shape it was previously documented for). Advisory
            # attribution ONLY — every other consumer deliberately distrusts
            # CLAUDE_CODE_SESSION_ID as a subagent-vs-EM discriminator (see
            # `nudge_unrouted_sizing._is_subagent_session` and
            # `runtime-tripwire-em-check.py`'s docstring); attribution-when-absent is
            # the one thing it is good for here.
            #
            # Fails closed on all four fronts — this arm can WIDEN `my_scope`:
            #   - env unset/empty -> skip (nothing to attribute).
            #   - env == session_id -> that IS the firing session (this hook's own
            #     session_id param), not a distinct dispatching parent; writing it
            #     would misattribute the firing session's own work to itself.
            #   - existing non-empty back-pointer -> never overwritten; the writer
            #     below is the idempotent (non-empty-file-wins) shared helper, so a
            #     real dispatch-time record always wins over this advisory write.
            #   - OSError -> swallowed inside `_write_backpointer_sync` itself; this
            #     call never raises, matching this hook's fail-open contract.
            #   - warm-served dispatch -> the canonical resolver, never a raw env
            #     read. This handler is a REGISTERED op (`hooks.track_touched_files`),
            #     so it can execute inside a resident warm server whose own
            #     environment names whoever SPAWNED that server rather than the
            #     session on whose behalf it is serving. A raw env read there yields
            #     a STRANGER's id, which fails the `!= session_id` test above and so
            #     gets WRITTEN as this agent dir's owner back-pointer -- the one
            #     outcome this arm's fail-closed conditions exist to prevent.
            #     `resolve_current_session_id` reads the per-request identity binding
            #     first and lands on exactly the value this site wants: the id the
            #     hook's own (cold) process resolved before the call crossed the wire.
            #     Deliberate widening: the resolver's ladder also consults
            #     `COORDINATOR_SESSION_ID`/`CLAUDE_SESSION_ID` ahead of
            #     `CLAUDE_CODE_SESSION_ID`. Accepted rather than special-cased -- this
            #     write is advisory and idempotent (a real dispatch-time record always
            #     wins), and an identity ladder that disagrees with the canonical one
            #     is the defect class this whole seam is being swept for.
            # Function-local: this hooks module is eagerly imported by the
            # hooks package sweep. Imported directly from session.core rather
            # than through ops.session_context (2026-08-22, § C2) so this
            # hook's cost no longer depends on whether the invoking process
            # armed lazy ops — ops.session_context is a thin delegate to the
            # same core.resolve_session_id (KS-6, 2026-08-07), nothing lost.
            from coordinator_core.session.core import resolve_session_id

            _em_session_id = resolve_session_id() or ""
            _piece2_fired = bool(_em_session_id and _em_session_id != session_id)
            if _piece2_fired:
                await asyncio.to_thread(
                    _write_backpointer_sync,
                    os.path.join(agent_dir, "em-session-id.txt"),
                    _em_session_id,
                )
                await asyncio.to_thread(
                    _write_backpointer_sync,
                    os.path.join(session_dir, "em-session-id.txt"),
                    _em_session_id,
                )

            if not _piece2_fired:
                await asyncio.to_thread(
                    _write_backpointer_sync,
                    os.path.join(agent_dir, "em-session-id.txt"),
                    session_id,
                )

            agent_lock = _get_lock(agent_touch_record_sink)
            async with agent_lock:
                await asyncio.to_thread(
                    _append_touch_record,
                    agent_touch_record_sink,
                    session_id,
                    canonical_agent_id,
                    file_path_norm,
                    _content_hash,
                )
