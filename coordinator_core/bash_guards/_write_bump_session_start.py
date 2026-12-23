"""
coordinator_core.bash_guards._write_bump_session_start — SessionStart anchor record.

Purpose: the write-confinement speed bump (docs/plans/2026-08-02-write-confinement-guards.md
[coordinator-content-repo repo], chunk C0) needs to know, later in a session and from an arbitrary Bash or
tool-surface call, "what repo did this session actually launch in" — a value an ordinary `cd`
must NOT be able to move (the Director of Engineering F1: the harness Bash tool contract states "Working directory
persists between calls", so the live payload `cwd` drifts under an agent with no adversarial
intent at all). This module writes that value ONCE, at SessionStart, keyed on session id, and
lets it be read back later regardless of how many `cd`s happened in between.

Anchor status — settled by a live liveness probe, not assumed (see § Liveness probe below):
this record is, as far as this probe can establish, the PRIMARY anchor for the write-confinement
bump, not mere corroboration of `CLAUDE_PROJECT_DIR`. `CLAUDE_PROJECT_DIR` was UNVERIFIED as
present in a real PreToolUse(Bash) hook subprocess's environment before this probe — the only two
call sites elsewhere in this codebase
(coordinator/bin/workday-start-inbox-blitz-assemble.py, coordinator_core/ops/check_em_environment.py,
the `orient-assemble brief` clean-ops directive reader) are all NON-hook call sites, and all three
fall back to `os.environ.get("PWD")` / `os.getcwd()` when it is absent — meaning nobody in this
codebase actually depends on it being live. This module's own probe (run from a live confined
Bash-tool subprocess, the closest first-party evidence obtainable without harness introspection
tooling this dispatch does not have) found `CLAUDE_PROJECT_DIR` ABSENT from the process
environment. See :data:`CLAUDE_PROJECT_DIR_LIVE_IN_HOOK_ENV` and
``coordinator_core/bash_guards/tests/test_write_bump_session_start.py::test_liveness_probe_verdict_is_pinned``
for the pinned fixture — chunk C2's applicability module MUST read this constant (or the pinned
test fixture) and describe itself accordingly, rather than presenting two anchors where the
harness in fact only gives it one live one.

FAIL OPEN — the opposite of this package's fail-closed neighbours (deliberate, per the plan's
§ Design posture: this is a passable speed bump, not a security boundary). Every branch here that
cannot write or read the record — an unresolved git root, a permission error, a missing
directory, a stray/unparseable file — returns a falsy/None result. No exception ever escapes this
module's public functions. Absence of the record is not an error condition anywhere in this
plan's design: C2 simply falls back to whichever anchor the liveness probe found live. Do NOT
"fix" this to raise on a write/read failure — that would silently invert the one property this
module exists to have.

Storage location: TWO records are written, per
`docs/plans/2026-08-03-write-bump-anchor-outside-the-guarded-repo.md` chunk C1 (the "write-both,
read-settings-home-first" call in that plan's Problem section; the hub now lives under the engine data root):

  1. The existing per-session state hub this fleet already keeps
     (:func:`coordinator_core.session.core.sessions_dir` — `session_hub_path.hub_for_common(<git-common-dir>)`,
     i.e. `<main checkout>/.coordinator-local/coordinator-sessions/`, worktree-safe). A plain single-value text file
     (`write_bump_launch_cwd`), matching the existing `started_at` / `head_at_start` convention in
     `coordinator_core.session.core.init()`. This hub is REPO-RELATIVE — it moves when `cwd`
     crosses a repo boundary, which is exactly the defect the data-root hub below fixes.
  2. A data-root hub, `<engine_data_root>/write-bump-anchor/
     <session_id>/write_bump_launch_cwd`, resolved via
     :func:`coordinator_core._data_root.engine_data_root` — cwd-independent by
     construction (no git involved), so it survives a `cd` across a repo boundary, a linked
     worktree, a bare checkout, or a `cd` outside any git repo. The path is governed by
     `docs/reference/boundary-and-data-planes.md` § Durable-data plane: under the machine-local
     engine data root, never the settings home or an ad-hoc `~/` path. Lifecycle: this record
     is session ephemera, not durable data, and does NOT survive
     by uninstall's blanket-with-provenance default — it is deleted on session end by
     :func:`delete_settings_home_session_record`, called from
     `coordinator_core.session.scope.archive()` (the live seam DoE's real `SessionEnd` hook
     actually calls), by an EXACT `session_id` match — no prefix matching, so it shares no
     collision hazard with `_write_bump_marker.py`'s prefix-match bug (C6's fix, a different
     record entirely).

Both writes are best-effort and independent: a data-root write failure never affects this
module's return-value semantics (see :func:`write_session_start_record`'s own docstring) and
never masks or is masked by the in-repo write's own success/failure.

No unforgeability machinery (this is not the marker — see `_write_bump_marker.py` / § Design
posture — but the same posture applies): an agent that later edits this record has no incentive
to, since it exists to help the bump fire correctly, not to gate anything the agent wants.

Negative-spec:
    - Do NOT import from `coordinator_core.hooks` (the mcp_tool op package) — it eagerly imports
      13 hook modules for their `register_op()` side effects on every Bash tool call, and
      `coordinator_core/tests/test_bash_guards_avoid_hooks_package.py` pins the bash-guard
      chain's import graph away from it. This module needs none of that machinery: it is a plain
      read/write pair, invoked directly (not via the mcp_tool/ipc envelope), by whatever
      SessionStart entry point wires it — see the install-surface note below.
    - Do NOT add a bounded-age expiry to the read path. The record is valid for the life of the
      session, exactly like the marker in `_write_bump_marker.py` § Marker liveness; a crashed
      session's stale record is later hygiene (if any), never a load-bearing correctness gate.
    - Do NOT raise on any write/read failure. See "FAIL OPEN" above.
    - Do NOT delete the data-root record by prefix match. `delete_settings_home_session_record`
      matches `session_id` EXACTLY — the data-root hub is keyed one-record-per-`session_id`
      under its own directory, so there is no prefix-collision hazard to guard against in the
      first place (unlike `_write_bump_marker.py`'s `sweep_stale_markers`, C6's surface).
    - Do NOT let a data-root write/read/delete failure change this module's return-value
      semantics for the in-repo record. The data-root hub is additive; see each function's
      own docstring for exactly what its return value reflects.

Install-surface note (2026-08-03, C0 dispatch; wiring landed 2026-08-03, C8 dispatch): the plan's
chunk body named `coordinator_core/install/gen_settings_hooks.py` as the file to "register" this
hook in. That generator is data-driven entirely off `coordinator/hooks/hooks.json` [coordinator-content-repo
repo] — it has no per-hook registration list of its own to edit (confirmed by reading the whole
module: the only per-hook-shaped logic is the generic CPR-rewrite/portability-assert pipeline,
which applies uniformly to every `hooks.json` entry). C8 landed the actual wiring: a
`type=="command"` `SessionStart` entry (matcher `startup|resume|clear|compact|fork`) in
`coordinator/hooks/hooks.json` [coordinator-content-repo repo], plus a thin shim,
`coordinator/hooks/scripts/session-start-write-bump-anchor.py` [coordinator-content-repo repo], that imports
this module directly (not via `coordinator_core.hooks`/`coordinator_core.ipc`, per this module's
own "Negative-spec" above) and calls :func:`write_session_start_record` in-process. Both are
Coordinator-content-repo-resident and were out of C0's file scope, hence this breadcrumb; it now points at the
landed wiring rather than describing a gap.

Spec backlink: coordinator-content-repo:pln-write-confinement-guards-cross-996567 § Anchor applicability
    on something an agent cannot move; chunk C0.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.session.core import init as _session_init, sessions_dir
from coordinator_core._data_root import engine_data_root
from coordinator_core import request_cwd

#: Directory name of the anchor hub under `engine_data_root()`.
_ANCHOR_SUBDIR = "write-bump-anchor"

# Generator-provenance declaration (coordinator_core/ops/generator_census).
# write_session_start_record writes write_bump_launch_cwd under
# sessions_dir()/<session_id>/ (.coordinator-local/coordinator-sessions/, untracked) and
# under the data-root write-bump-anchor hub -- neither is a tracked
# repo artifact.
GENERATES = []

#: Liveness-probe verdict for `CLAUDE_PROJECT_DIR` inside a real, live confined Bash-tool
#: subprocess (the closest first-party evidence available to this dispatch — see the module
#: docstring's "Anchor status" paragraph). `False` means ABSENT: this session-start record is the
#: PRIMARY anchor, not corroboration. Pinned as a fixture by
#: `test_write_bump_session_start.py::test_liveness_probe_verdict_is_pinned` so a later change in
#: harness behaviour shows up as a failing test rather than silent doctrine drift. If a future
#: probe on a live PreToolUse(Bash) hook subprocess (not merely a Bash-tool subprocess, which is
#: the nearest available proxy) finds it present and live, flip this constant AND update the
#: fixture AND C2's docstring in the same change — the three must never disagree.
CLAUDE_PROJECT_DIR_LIVE_IN_HOOK_ENV = False

#: Single-value record file name, written once per session under
#: `<hub>/<session_id>/` (the `session_hub_path` hub) AND under the data-root hub's
#: `<session_id>/` directory -- same filename, same single-scalar content, two locations.
_RECORD_FILENAME = "write_bump_launch_cwd"


def _is_safe_settings_home_session_id(session_id: str) -> bool:
    """`True` iff `session_id` resolves to a direct child of the data-root anchor hub.

    This is the first `session_id`-keyed write to land
    outside the repo tree, under a data-root directory this fleet also uses for other
    consumers' durable data, so a `session_id` containing a path separator or a `.`/`..`
    segment could escape `write-bump-anchor/<session_id>/` into sibling data-root
    content. Deliberately NOT a full `_SESSION_ID_FORMAT_RE`-shaped format check (that regex
    lives in `subagent_sandbox.engine` and is out of scope here) -- this only rejects the
    traversal shape, so short test session ids like `abc` remain valid.
    """
    return (
        bool(session_id)
        and "/" not in session_id
        and "\\" not in session_id
        and session_id not in (".", "..")
    )


def _settings_home_anchor_dir(env: Optional[dict] = None) -> str:
    """`<engine_data_root>/write-bump-anchor`, resolved via the
    injected `env` mapping (defaulting to `os.environ` when `env` is `None` -- the same
    optional-`env` contract every function in this module honours, per this chunk's
    cross-repo-writer constraint: DoE's `session-start-write-bump-anchor.py` calls
    `write_session_start_record` with no `env`, so a required parameter would break that
    call site).

    Returns `""` (fail open) when the data root itself cannot be resolved -- callers
    treat an empty string exactly like "no data-root hub available" and skip the
    data-root leg of whatever they're doing, never raising.
    """
    resolved_env = os.environ if env is None else env
    try:
        return os.path.join(str(engine_data_root(resolved_env)), _ANCHOR_SUBDIR)
    except OSError:
        return ""


def _ensure_initialised_session_dir(
    session_id: str, sessions_base: str, launch_cwd: str
) -> Optional[Path]:
    """Return `<sessions_base>/<session_id>` once it carries a `meta.json`, or
    `None` when it does not — NEVER a bare `mkdir` of its own.

    This function is why the SessionStart anchor cannot mint a half-initialised
    session directory. It used to be `sdir.mkdir(parents=True, exist_ok=True)`
    inline, and this hook is the FIRST thing to reach the per-session hub in a
    session's life: `session/core.py::init` has had no SessionStart caller since
    `session-init.py` was deleted in the 2026-07-15 hook kill, so a session whose
    directory was minted here and which then never edited a file and never ran a
    ceremony held a directory with `write_bump_launch_cwd` in it and no
    `meta.json` — no `stable_pid` (K-006's F0 hazard, Layer-1 liveness disarmed),
    no `started_at`/`head_at_start`, no `goal`, and every `update_meta_field`
    write by every later bookkeeping writer silently no-opping against the absent
    record (`session/core.py::update_meta_field` documents that no-op contract;
    it cited `ensure_meta`, deleted 2026-08-26, until this repoint).
    Measured live on this box 2026-08-26: three peer sessions born 12:41-13:01 in
    exactly that shape.

    `init` is the session directory's ONE constructor, and SessionStart is the
    moment it is meant to run: the POSIX `CLAUDE_PID` leg that closed K-006's
    measured 65.3% capture miss (`init`'s Guard-1 leg (b), `2a4f8b918`) reads the
    harness parent, which is exactly what this hook has. `init` is also
    spawn-free (both `head_at_start` and `branch` are in-process `.git/HEAD`
    reads — see its own docstring), so hosting it here costs the
    SessionStart fan-in no process creations; `sessions_base` is handed over
    PRE-RESOLVED from the caller's own `sessions_dir(launch_cwd)` so it is not
    resolved a second time.

    FAIL OPEN, like every other branch in this module: an `init` that raises, or
    that leaves no `meta.json`, returns `None` and the caller skips the in-repo
    write entirely. That degrades this record to its data-root twin, which
    `read_session_start_record` consults FIRST anyway — a strictly better failure
    than minting the directory shape whose absence of a record is the defect.

    Negative-spec:
        - Do NOT re-add a `mkdir` here, or in the caller, as a fallback for a
          failed `init`. A directory this module creates and does not initialise
          is the whole defect; a directory it declines to create costs a fallback
          anchor read that is already the primary read order.
        - Do NOT guard on directory EXISTENCE instead of `meta.json` presence.
          Another bookkeeping writer reaching the hub first is precisely how a
          record-less directory is already reachable.
    """
    sdir = Path(sessions_base) / session_id
    try:
        # Imported lazily so this module's import graph stays what its
        # negative-spec pins it to on the paths that never write.
        from coordinator_core.lifecycle import main_worktree_root

        # `sessions_base` IS the `session_hub_path` hub: `<main checkout>/.coordinator-local/
        # coordinator-sessions` for a normal repo (the checkout is two levels up), else
        # `<bare common dir>/coordinator-sessions` -- pure path logic,
        # `main_worktree_root` spawns nothing. Handing `init` BOTH
        # pre-resolved answers is what keeps this call at zero process
        # creations; without `root` it would fall through to `core.git_root`,
        # which spawns `git rev-parse` on the interactive boot path.
        hub_parent = Path(sessions_base).parent
        if hub_parent.name == ".coordinator-local":
            root = str(hub_parent.parent)
        else:
            root = str(main_worktree_root(hub_parent))
    except Exception:
        root = ""
    try:
        _session_init(
            session_id,
            cwd=launch_cwd,
            sessions_base=sessions_base,
            root=root or None,
        )
    except Exception:
        return None
    return sdir if (sdir / "meta.json").is_file() else None


def _canonical_cwd(path: str) -> str:
    """Comparison form of a recorded cwd: realpath (symlinked tmp, trailing separator) + normcase."""
    return os.path.normcase(os.path.realpath(path))


def write_session_start_record(
    session_id: str, launch_cwd: Optional[str] = None, env: Optional[dict] = None
) -> bool:
    """Write the launch cwd for `session_id`, keyed on session id, ONCE at SessionStart.

    `launch_cwd` defaults to `os.getcwd()` — the natural choice at the moment a SessionStart
    hook actually fires, before anything has had a chance to `cd`. The same value is used both
    as the content recorded AND as the `cwd` from which the IN-REPO session hub is resolved
    (`sessions_dir(launch_cwd)`) — at SessionStart these are definitionally the same directory,
    and resolving that hub from anywhere else would be resolving the wrong session's tree.

    Writes BOTH records (see module docstring "Storage location"):
      1. The in-repo `sessions_dir(launch_cwd)/<session_id>/write_bump_launch_cwd` record —
         unchanged from this module's original behaviour.
      2. The data-root `<session_id>/write_bump_launch_cwd` record, resolved via
         `_settings_home_anchor_dir(env)` — cwd-independent, keyed only on `session_id`.
         A machine-wide `session_id` collision (astronomically unlikely) does not have an
         unconditional safety guarantee: it either has no effect (the two sessions' recorded
         values happen to agree) or produces a wrong-but-still-anchored verdict for one of
         them. Review: code-reviewer (`e2a586f9`) — a wrong-but-anchored verdict is far more
         likely to bump spuriously (the overwritten value rarely matches this session's live
         cwd) than to suppress a needed bump (which requires the overwritten value to
         coincidentally equal this session's live cwd too) — but neither absolute claim holds.

    A `session_id` that would escape the data-root hub (a path separator, or `.`/`..`)
    is rejected by `_is_safe_settings_home_session_id` for the data-root leg only —
    fail-open, matching every other guard in this module: the data-root write is
    silently skipped, never raised, and the in-repo write and this function's return value
    are unaffected.

    `env` is optional, defaulting to `None` (meaning: resolve the data root from
    `os.environ`) — see `_settings_home_anchor_dir`'s own docstring for why this MUST stay
    optional: DoE's `coordinator/hooks/scripts/session-start-write-bump-anchor.py` calls this
    function with no `env` argument, and a required parameter would break that cross-repo
    call site.

    WRITE-ONCE per session: when the data-root record already exists and names a cwd that
    differs from `launch_cwd` (compared after `normcase(realpath(...))` on both sides), NEITHER
    record is written and the call returns `False` — even if an in-repo hub under the new cwd
    would have been writable. A later `cd` into a nested clone must not move the anchor. Trap:
    a resumed or colliding `session_id` keeps its FIRST anchor. An unresolvable data root
    leaves no record to compare, so that call fails open to write-both.

    RETURN-VALUE SEMANTICS: absent a refusal, the return
    value reflects ONLY the in-repo write's own success (`True` iff it wrote; `False` on any
    resolution/write failure — no git root, permission error, read-only filesystem, ...). The
    data-root write in step 2 is a fully independent, best-effort, fail-open side effect:
    its failure (an unresolvable or unwritable data root) is swallowed unconditionally and
    never turns a successful in-repo write into a `False` return, exactly as its own failure
    never turns an ALREADY-failed in-repo write into a `True` one. Never raises, from either
    write. Idempotent — a later call with the same `session_id` and the same cwd rewrites the
    same file(s) with the same content, so a repeat SessionStart fire (double-fire, a compact)
    is harmless; a different cwd is refused per the write-once paragraph above.
    """
    if not session_id:
        return False
    resolved_cwd = launch_cwd if launch_cwd else request_cwd.current()

    existing = _read_settings_home_record(session_id, env)
    if existing is not None and _canonical_cwd(existing) != _canonical_cwd(resolved_cwd):
        return False

    in_repo_ok = False
    try:
        base = sessions_dir(resolved_cwd)
        if base:
            sdir = _ensure_initialised_session_dir(session_id, base, resolved_cwd)
            if sdir is not None:
                atomic_write_bytes(sdir / _RECORD_FILENAME, resolved_cwd.encode("utf-8"))
                in_repo_ok = True
    except Exception:
        # Fail open, unconditionally -- see module docstring "FAIL OPEN". A record that
        # cannot be written is a missed bump for this session, never a raised error.
        in_repo_ok = False

    try:
        hub = _settings_home_anchor_dir(env)
        if hub and _is_safe_settings_home_session_id(session_id):
            hdir = Path(hub) / session_id
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / _RECORD_FILENAME).write_text(resolved_cwd, encoding="utf-8", newline="\n")
    except Exception:
        # Fail open, unconditionally, and independently of the in-repo write above -- see
        # this function's own "RETURN-VALUE SEMANTICS" paragraph.
        pass

    return in_repo_ok


def _read_settings_home_record(session_id: str, env: Optional[dict]) -> Optional[str]:
    """Read the data-root hub's record for `session_id`, or `None` if absent/unreadable.
    Fail-open helper backing `read_session_start_record`'s data-root-first read order --
    see that function's own docstring. A traversal-shaped `session_id` (rejected by
    `_is_safe_settings_home_session_id`) is treated exactly like an absent record."""
    try:
        if not _is_safe_settings_home_session_id(session_id):
            return None
        hub = _settings_home_anchor_dir(env)
        if not hub:
            return None
        record_path = Path(hub) / session_id / _RECORD_FILENAME
        if not record_path.is_file():
            return None
        text = record_path.read_text(encoding="utf-8").strip()
        return text or None
    except Exception:
        return None


def read_session_start_record(
    session_id: str, cwd: Optional[str] = None, env: Optional[dict] = None
) -> Optional[str]:
    """Read back the launch cwd recorded for `session_id`, or None if absent/unreadable.

    Read order (data-root-first — the headline fix this chunk's plan makes):
      1. The data-root hub (`_settings_home_anchor_dir(env)`), cwd-INDEPENDENT by
         construction. Tried first because it is the only one of the two records that
         survives `cwd` drifting across a repo boundary — see item 2 below for why the other
         record cannot be relied on for that case.
      2. The in-repo `sessions_dir(cwd)/<session_id>/write_bump_launch_cwd` record, tried only
         when the data-root read comes back empty (absent data root, absent record, or
         any read failure).

    `cwd` is where to resolve the IN-REPO session hub FROM (typically the live payload cwd at
    read time, which may have drifted from the launch cwd via an intervening `cd`). Docstring
    correction (this record previously claimed passing the live `cwd` here was safe because it
    resolved "the SAME hub regardless of which subdirectory of the repo it's resolved from" —
    that claim is TRUE for subdirectories of one repo, but SILENTLY FALSE once `cwd` crosses a
    repo boundary: `sessions_dir` then resolves an entirely different repo's hub, where this
    session's record was never written, and this function's in-repo leg alone would return
    `None`. That drift is exactly the defect
    `docs/plans/2026-08-03-write-bump-anchor-outside-the-guarded-repo.md` fixes — which is why
    the data-root hub above, not this in-repo record, is now the PRIMARY read for the
    cross-repo case; this in-repo record remains a same-repo (or data-root-unavailable)
    fallback, still correct for the case it was always correct for.

    `env` is optional, defaulting to `None` (meaning: resolve the data root from
    `os.environ`) — same optional-`env` contract as `write_session_start_record` and
    `_settings_home_anchor_dir`, so a caller resolving other data-root-anchored facts
    (e.g. `_write_bump_applicability`'s `~/.claude` fleet-recovery hatch) from an injected
    `env` mapping can thread the SAME mapping in here, rather than one leg of a single verdict
    resolving from injected `env` and the other from live `os.environ`.

    FAIL OPEN: returns None on any resolution/read failure at either tier (no git root, no
    data root, missing record, permission error, undecodable content, an
    unexpectedly-empty file). Never raises.
    """
    if not session_id:
        return None
    hub_value = _read_settings_home_record(session_id, env)
    if hub_value is not None:
        return hub_value
    try:
        base = sessions_dir(cwd)
        if not base:
            return None
        record_path = Path(base) / session_id / _RECORD_FILENAME
        if not record_path.is_file():
            return None
        text = record_path.read_text(encoding="utf-8").strip()
        return text or None
    except Exception:
        # Fail open, unconditionally -- see module docstring "FAIL OPEN". An unreadable or
        # unparseable record is treated exactly like an absent one.
        return None


def delete_settings_home_session_record(session_id: str, env: Optional[dict] = None) -> bool:
    """Delete the data-root anchor record for `session_id`, by EXACT match only.

    Called by `coordinator_core.session.scope.archive()` at session end (see module docstring
    "Storage location" item 2, and AC12 of the write-bump-anchor plan) — the data-root
    anchor is session ephemera, not durable data, so it must not survive its own session by
    riding uninstall's blanket-with-provenance default. This is a plain exact-`session_id`
    delete: the data-root hub is keyed one-record-per-`session_id` under its own directory,
    so there is no prefix-collision hazard here at all, unlike `_write_bump_marker.py`'s
    `sweep_stale_markers` (C6's surface, a different record, fixed separately).

    FAIL OPEN, matching every other function in this module: returns `True` on a successful
    delete OR when the record was already absent (idempotent — "already archived or never
    existed" is success, not failure). Returns `False` only when a delete was actually
    attempted and failed (e.g. a permission error). Never raises. A traversal-shaped
    `session_id` (rejected by `_is_safe_settings_home_session_id`) is treated as "nothing to
    clean up" — returns `True`, no delete attempted.
    """
    if not session_id:
        return False
    try:
        if not _is_safe_settings_home_session_id(session_id):
            # A traversal-shaped session_id resolves to
            # nothing this hub owns; treat it like an already-absent record (idempotent
            # success), never attempt the delete.
            return True
        hub = _settings_home_anchor_dir(env)
        if not hub:
            return True  # no data-root hub resolvable -- nothing to clean up, not a failure
        sdir = Path(hub) / session_id
        if not sdir.exists():
            return True  # idempotent -- already gone or never written
        shutil.rmtree(sdir)
        return True
    except Exception:
        return False
