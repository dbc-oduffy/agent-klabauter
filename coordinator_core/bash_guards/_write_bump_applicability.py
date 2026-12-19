"""coordinator_core.bash_guards._write_bump_applicability -- the single entry
point all three write-confinement bump guards (`bump_foreign_repo_write.py`
[C4], `bump_outside_repo_write.py` [C5], `write_guards.bump_out_of_repo_tool_write`
[C7]) consult before deciding whether to bump at all.

Spec backlink: coordinator-content-repo:pln-write-confinement-guards-cross-996567 [coordinator-content-repo
repo], chunk C2, "Applicability -- anchor on a value agents cannot move,
resolve the two no-bump conditions".

THIS IS A SPEED BUMP, NOT A SECURITY BOUNDARY. Read the plan's "Design
posture -- passable by construction" section before touching this module.
FAIL OPEN, EVERYWHERE, IS THE WHOLE POINT of this module -- the opposite of
this package's fail-closed neighbours (`_blanket_disarm.py`,
`_sentinel_creation_guard.py`). Every branch below that cannot resolve an
anchor, cannot read the registry, or cannot find a session record returns
"does not apply" (no bump). A bump that misfires on legitimate work gets
disabled, and a disabled guard prevents nothing -- so uncertainty here always
resolves toward NOT bumping, never toward bumping. Do not "fix" this back
toward fail-closed; that undoes the one property the plan asked for.

WHAT THIS MODULE ANSWERS -- exactly two questions, per the plan's own
framing, nothing more:

  1. Does the bump apply at all to this session? (`bump_applies`) -- False
     when the session's anchored launch root sits under `~/.claude` (the
     fleet-recovery hatch: an EM bricked large parts of the fleet once, and
     the tool that repairs that must not itself be obstructed by it), or
     when the anchor cannot be resolved at all.
  2. When the session's own anchored launch root is in no git repo, is a
     given cross-repo commit TARGET a registered repo? (`target_is_registered_repo`)
     -- per the plan's "Where the bump does not fire": a session launched
     to scaffold a brand-new project writes freely into it and into the
     settings home, but committing into a repo the operator has already
     registered in the machine-local registry still bumps.

ANCHORING -- WHY NOT THE LIVE PAYLOAD `cwd`. The harness Bash tool contract
states "Working directory persists between calls" -- an ordinary `cd` in one
tool call leaves every later call reporting the NEW location, with no
adversarial intent required. Anchoring on the live payload `cwd` would make
this module's verdict flip on an incidental `cd`, defeating AC12. Anchoring
instead on a value the session recorded ONCE, at launch, and that an
in-session `cd` cannot move.

WHY "RESOLVE ONCE" HAS NO REFERENT HERE. Every bash-guard hook invocation is
a fresh, stateless, per-call subprocess -- there is no long-lived guard
object whose field could cache "the anchor" across calls the way an
in-process singleton would. "Resolve once, reuse forever" is not something
this module can DO; the only way that property can exist at all is if
something OUTSIDE this process's lifetime persists the value and this
module re-reads it, cheaply, on every call. That something is C0's
SessionStart record (`_write_bump_session_start.py`) -- written once, at
the one moment in a session's life that precedes every `cd` a later Bash
call could perform, and read back here on every guard invocation regardless
of which subprocess is doing the reading. A future reader tempted to
"simplify" this into a module-level cache should stop here: a module-level
cache does not survive process exit, and every guard invocation IS a new
process.

TWO ANCHORS, NOT TWO EQUAL ANCHORS. C0's own liveness probe (see
`_write_bump_session_start.CLAUDE_PROJECT_DIR_LIVE_IN_HOOK_ENV`, currently
pinned `False`) found `CLAUDE_PROJECT_DIR` ABSENT from a live confined
Bash-tool subprocess's environment -- the closest first-party evidence
available without harness-introspection tooling this dispatch does not
have. Consequence, stated exactly as the plan requires: C0's session-start
record is the PRIMARY anchor, not mere corroboration of a live
`CLAUDE_PROJECT_DIR`. `CLAUDE_PROJECT_DIR` is consulted here ONLY as a
fallback for the (currently unobserved) case where a future harness change
makes it live -- if that ever happens, `CLAUDE_PROJECT_DIR_LIVE_IN_HOOK_ENV`
must flip to `True` in the SAME change that promotes this fallback, so the
two modules never disagree about which anchor is primary.

RESOLUTION PRIMITIVES -- REUSED, NEVER REIMPLEMENTED.
  - `~/.claude` is resolved via `trusted_root_guard._home_from_env` (the
    `CLAUDE_HOME` -> `HOME` -> `USERPROFILE` precedence that module already
    carries, including its Windows-without-`HOME`-set fix) rather than a
    literal `os.path.join(os.environ["HOME"], ".claude")`. This module does
    NOT call `trusted_root_guard.is_trusted()` -- that predicate also trusts
    the coordinator-content-repo and agent-klabauter anchors, which would wrongly hand the
    fleet-recovery hatch to every session launched in either of THIS
    plan's own two working repos. Only the home-resolution helper is
    reused; the trust decision itself is this module's own, narrower one.
  - The registered-repos registry lookup goes through
    `machine_resolver._load_toml` / `_flatten` over EVERY `repos.*` entry
    in the machine-local registry (`registry.local.toml` takes precedence
    over `registry.toml`, matching every other reader in this package) --
    not the two named keys (`repos.content_root`, `repos.agent_klabauter`)
    `trusted_root_guard.py` reads. Those two are a fixed pair for a fixed
    trust decision; this module's job is "is the target ANY repo the
    operator has registered", which needs the full, open-ended set.
  - The publish-destination registry lookup (`_all_publish_destinations`,
    consumed by `target_is_publish_destination` / `publish_destination_owner`)
    names the open publish rounds' mirror clones (`publish_round.
    live_round_mirrors`, one scandir) as the destination set, with
    `publish.mirrors.<key>.owner` carried alongside for context only. C1
    (docs/plans/2026-08-03-narrow-write-confinement-bump.md).

PATH COMPARISON -- BOTH OPERANDS RESOLVED AND CASE-FOLDED, per the plan's
Anti-scope: `os.path.realpath` on both sides (DR-148's realpath ban is
bash/coreutils portability and is superseded by DR-042 for this plan, per
The Director of Engineering F11 -- this module is Python, not bash), then
`write_guards._case_fold_path.casefold_path` on both resolved strings
before the prefix test. Resolving only one operand false-classifies a
session or target reached through a symlink. `casefold_path` itself strips
a Windows extended-length prefix (plain or UNC form) as part of its
normalize -> strip -> casefold pipeline (AC11 / drift D9, generalized
repo-wide by `state/handoffs/2026-08-03-windows-extended-length-prefix-
desync.md`) -- but `_resolve_path` (below) ALSO strips the prefix
explicitly, once more, BEFORE `os.path.realpath` runs (via the same
shared `strip_extended_length_prefix`, not a second implementation of
it): on a POSIX host `realpath` does not recognize a backslash-prefixed
Windows string as absolute and joins it onto cwd instead, which moves the
prefix off the string's head and defeats a strip that only runs AFTER
resolution. The dual strip is deliberate, not redundant -- see
`_resolve_path`'s own docstring for the full argument. Review: code-reviewer
cb2c4bcd, Finding 1 -- module docstring previously said "no longer strips
it separately", contradicting `_resolve_path`'s explicit pre-realpath
strip three lines below it.

OBSERVABILITY (AC18) -- this plan's only evidence channel for the PM's
"prevent 95% of missteps" claim being checkable in a month rather than a
shrug. Whenever `bump_applies` (or a caller acting on its verdict) resolves
"applies", the calling guard SHOULD call `record_applicability_event` to
append one line -- repo, target, session, agent class -- to a small,
append-only per-session log alongside C0's own record. This is
observation, not enforcement: a failed append (unwritable disk, missing
session hub, a race) NEVER blocks the write it is merely logging, and never
raises.

Negative-spec:
  - Does NOT resolve or compare against the live payload `cwd` AS THE
    SESSION'S IDENTITY -- see "ANCHORING" above. Every function here takes
    an explicit `cwd` only to locate the *in-repo* session hub (mirroring
    `_write_bump_session_start.read_session_start_record`'s own `cwd`
    parameter, which exists for the same reason). That in-repo hub MOVES
    when `cwd` crosses a repo boundary -- `sessions_dir(cwd)` resolves a
    different repo's hub entirely, where this session's record was never
    written. That is exactly why `resolve_launch_anchor` does not rely on
    the in-repo hub alone: `read_session_start_record` reads the
    data-root anchor (cwd-INDEPENDENT by construction) first, falling
    back to the in-repo hub only when the data-root read is empty. See
    `_write_bump_session_start.read_session_start_record`'s own docstring
    for the corrected argument. `own_repo_write_gitdir` (coordinator-
    claude#42 B2) is the one deliberate, narrow exception: a same-request
    tiebreaker consulted ONLY inside a caller's already-established
    no-repo-anchor branch, never a second route to the session identity
    this bullet otherwise forbids -- see that function's own docstring for
    why it does not reopen AC12.
  - Does NOT add a bounded-age expiry to anything it reads or writes here
    -- matches `_write_bump_marker.py` / `_write_bump_session_start.py`'s
    own "no read-path expiry" posture; irrelevant to this module's scope,
    stated here only so a later reader does not import one by analogy.
  - Does NOT raise from any public function. Every failure mode collapses
    to a `bool`/`Optional[str]`/no-op, per the module docstring's opening
    paragraph.
  - Does NOT call `trusted_root_guard.is_trusted()` -- see "RESOLUTION
    PRIMITIVES" above for why that predicate is too broad for this
    module's narrower `~/.claude`-only hatch check.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Optional

from coordinator_core.bash_guards._override_log_path import NO_SESSION_BUCKET
from coordinator_core import publish_round
from coordinator_core.bash_guards._write_bump_marker import resolve_gitdir
from coordinator_core.bash_guards._write_bump_session_start import (
    _RECORD_FILENAME as _SESSION_RECORD_FILENAME,
    _read_settings_home_record,
    read_session_start_record,
)
from coordinator_core.bash_guards._write_bump_sink_shapes import (
    _host_is_windows,
    nearest_existing_ancestor,
)
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core.machine_resolver import _flatten, _load_toml, registry_dir
from coordinator_core.session.core import now_iso, session_dir, sessions_dir
from coordinator_core.trusted_root_guard import _home_from_env, _settings_home_dir_from_env
from coordinator_core.write_guards._case_fold_path import (
    casefold_path,
    strip_extended_length_prefix,
)


GENERATES = []

_REGISTRY_REPOS_PREFIX = "repos."

#: `repos.*` keys whose value is a CONTAINER of repos, not a repo. They carry
#: the prefix but not its semantics, and enumerating one as a repo root is a
#: correctness bug, not a cosmetic one: `repos.fleet_root` resolves to a bare
#: drive root on this box, so `target_is_registered_repo` answered True for
#: EVERY path on that drive, and rule B7's foreign-root leg (which reads this
#: same enumeration) compiled it to a two-character, case-insensitive
#: drive-letter pattern -- reporting the tail of the English word "prefi|x:|"
#: as an absolute foreign repo root. Measured 2026-08-30.
#:
#: The concept is NOT new here: `coordinator/bin/lib/git_hook_install.py`
#: already carries `_CONTAINER_REGISTRY_KEYS` with the identical membership
#: and reasoning (its heal sweep would otherwise report a correct entry as a
#: broken repo). Duplicated rather than imported because this module sits on
#: the PreToolUse hot path and must not pull `coordinator/bin/lib` into its
#: import graph; `test_container_registry_keys_agree_across_holders` pins the
#: two copies together so they cannot drift silently.
_CONTAINER_REGISTRY_KEYS = frozenset({"repos.fleet_root"})

#: Prefix of the registry key carrying a mirror's owner --
#: `publish.mirrors.<name>.owner`, disjoint from `_REGISTRY_REPOS_PREFIX` by
#: construction. A mirror clone's tree is never a registry value: it exists
#: only inside an open publish round.
_REGISTRY_PUBLISH_MIRRORS_PREFIX = "publish.mirrors."

_PUBLISH_OWNER_SUFFIX = ".owner"

#: Append-only observability log filename (AC18), sibling to C0's own
#: single-value `write_bump_launch_cwd` record under the same per-session
#: directory. Deliberately a SEPARATE file: C0's record is a single scalar
#: overwritten idempotently at SessionStart, and appending log lines into
#: it would break that single-value contract for every reader of this
#: package's other modules.
_APPLICABILITY_LOG_FILENAME = "write_bump_applicability_log"


_strip_windows_extended_length_prefix = strip_extended_length_prefix


def _resolve_path(raw: str) -> Optional[str]:
    """`os.path.realpath` -> `casefold_path`, or `None` on any resolution
    failure. Both operands of every comparison in this module go through
    this exact helper -- see module docstring, "PATH COMPARISON".

    The raw string is ALSO stripped of a Windows extended-length prefix
    BEFORE `os.path.realpath` runs (via the shared `strip_extended_length_
    prefix`, not a second implementation of it) -- not merely relying on
    `casefold_path`'s own post-resolve strip. On a POSIX test/dev host,
    `os.path.realpath` does not recognize a backslash-prefixed Windows path
    as absolute and joins it onto the current directory instead, which
    moves the prefix away from the string's start and defeats a strip that
    only runs AFTER resolution -- pre-stripping keeps the prefixed and bare
    forms textually identical going INTO `realpath`, so they resolve
    identically regardless of host. `casefold_path`'s own post-resolve
    strip still runs too (idempotent, defensive) for the real-Windows case
    where `realpath` itself is the one that adds the prefix."""
    if not raw:
        return None
    raw = strip_extended_length_prefix(raw)
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        return None
    return casefold_path(resolved)


def _is_under(candidate_cf: str, parent_cf: str) -> bool:
    parent_stripped = parent_cf.rstrip("/")
    return candidate_cf == parent_stripped or candidate_cf.startswith(parent_stripped + "/")


is_under = _is_under


def _posix_tmp_literal() -> Optional[str]:
    """The `/tmp` literal `_all_temp_roots` resolves on POSIX -- broken out
    as its own one-line function, rather than inlined, purely so a test can
    monkeypatch THIS ONE SEAM to point somewhere other than the real `/tmp`
    without touching `tempfile.gettempdir()` (which a caller may need to
    patch independently for its own, unrelated isolation need). On a
    platform where pytest's own `tmp_path` fixture defaults to living
    directly under the real system temp root (e.g. Linux, where
    `tempfile.gettempdir()` is `/tmp` by default with no `TMPDIR` set), a
    test built entirely from `tmp_path` subdirectories would otherwise
    always resolve under this literal, regardless of any `gettempdir()`
    patch -- this seam is what lets such a test isolate itself.

    NEGATIVE SPEC -- returns `None` on Windows, and the platform check lives
    HERE rather than at the `_all_temp_roots` append site on purpose. A test
    that repoints this seam at its own `tmp_path` must keep working on every
    platform; moving the check to the caller would discard the PATCHED value
    on Windows too and break that isolation. Patch the seam, get the patched
    value; leave it alone on Windows, get nothing.

    Why `None` and not `"/tmp"` on Windows: `/tmp` is a drive-RELATIVE
    absolute path there, so `os.path.realpath("/tmp")` resolves it against
    the current drive -- a session cwd'd on a given drive blessed that
    drive's own top-level `\\tmp` as a temp root, and it became a
    silent write-confinement hole that the guard then declined to deny. This
    module's prior docstring asserted the opposite ("on Windows `/tmp`
    simply will not resolve to anything meaningful"); that assertion was
    never executed on Windows, because every test in the suite monkeypatches
    this seam away. `test_posix_tmp_literal_is_dropped_on_windows` is the
    one that does not."""
    if _host_is_windows():
        return None
    return "/tmp"


def _is_bare_drive_relative_tmp(raw: str) -> bool:
    """True iff `raw` is a Windows DRIVE-RELATIVE path (rooted -- starts
    with a separator -- but carries no drive letter and is not a UNC path)
    whose final segment is a bare `tmp`/`temp` name, case-insensitively.

    THE GENERAL SHAPE `_posix_tmp_literal`'s NEGATIVE SPEC documents for the
    hardcoded `/tmp` literal specifically: such a string resolves against
    whatever drive the process happens to be cwd'd on
    (`os.path.realpath`/`ntpath` on Windows), blessing that drive's own
    top-level tmp/temp directory as an always-allowed temp root regardless
    of which drive holds the actual repo -- a per-drive write-confinement
    hole. This predicate generalizes the check to EVERY temp-root source
    `_all_temp_roots` consults (`tempfile.gettempdir()`, `TMPDIR`/`TEMP`/
    `TMP`), not only the one hardcoded POSIX literal -- per code review:
    (1) real Windows `tempfile.gettempdir()`'s own fallback returns a
    backslash-relative `\\tmp`/`\\temp`, never the literal `/tmp` a narrower,
    string-equality guard would need to match; (2) `TMPDIR`/`TEMP`/`TMP` can
    carry the identical drive-relative shape from a POSIX-flavoured
    environment layered onto a Windows host (e.g. Git Bash exporting
    `TMPDIR=/tmp`) and were previously not filtered at all.

    Uses `ntpath` (Windows path semantics) UNCONDITIONALLY, regardless of
    the actual host running this process -- the same reason the sibling
    test module imports it directly rather than deriving from `os.path`:
    the shape being tested is "would this string be drive-relative if
    interpreted as a Windows path", which `ntpath` answers on any host.

    Deliberately requires the tail be ROOTED (start with `/` or `\\`) to
    count as drive-relative, per the plan's own wording -- a plain relative
    name (`tmp`, no leading separator at all) is a different path shape and
    is not a realistic `gettempdir()`/env-var value; only the rooted,
    no-drive-letter shape is what `_resolve_path`'s `os.path.realpath` call
    silently anchors onto the current drive.
    """
    if not raw:
        return False
    drive, tail = ntpath.splitdrive(raw)
    if drive or not tail:
        return False
    if tail[0] not in ("\\", "/"):
        return False
    normalized = tail.replace("\\", "/").strip("/")
    return normalized.lower() in ("tmp", "temp")


def _all_temp_roots(env: Optional[dict] = None) -> list:
    """Every recognized temp root -- resolved, case-folded, deduplicated --
    a bare scratch path might resolve under. See `target_is_bare_temp_scratch`
    for why this is a SET rather than the single `tempfile.gettempdir()`
    value: on macOS, `TMPDIR` (what `gettempdir()` reports) points into
    `/var/folders/...`, but the harness-designated per-session scratchpad
    lives under `/private/tmp` -- a path `gettempdir()` alone never covers.
    `os.path.realpath("/tmp")` closes that gap on POSIX (`/tmp` ->
    `/private/tmp` via the macOS symlink); on Windows `_posix_tmp_literal`
    returns `None` and contributes nothing -- read its NEGATIVE SPEC before
    restoring the unconditional literal, which opened a per-drive
    write-confinement hole.
    `TMPDIR`/`TEMP`/`TMP` are also consulted directly (not merely via
    `gettempdir()`) since a caller may have set one without it being the
    value `tempfile` itself would report.

    On a Windows host (`_host_is_windows()`), any RAW candidate from ANY of
    these sources is dropped before resolution when `_is_bare_drive_relative_
    tmp` recognizes it -- not only the hardcoded POSIX literal (see that
    predicate's own docstring for why the check must be source-agnostic).
    The filter runs on the pre-resolution raw string, never the resolved
    one: `os.path.realpath` is exactly the step that silently anchors a
    drive-relative string onto the current drive, so the shape must be
    caught before that happens, not inferred from its result afterward.
    """
    env = os.environ if env is None else env
    raw_candidates = []
    try:
        gettempdir_val = tempfile.gettempdir()
    except OSError:
        gettempdir_val = None
    if gettempdir_val:
        raw_candidates.append(gettempdir_val)
    posix_tmp = _posix_tmp_literal()
    if posix_tmp:
        raw_candidates.append(posix_tmp)
    for var in ("TMPDIR", "TEMP", "TMP"):
        val = env.get(var)
        if val:
            raw_candidates.append(val)
    on_windows = _host_is_windows()
    resolved = []
    seen = set()
    for raw in raw_candidates:
        if on_windows and _is_bare_drive_relative_tmp(raw):
            continue
        rp = _resolve_path(raw)
        if rp is None or rp in seen:
            continue
        seen.add(rp)
        resolved.append(rp)
    return resolved


def target_is_bare_temp_scratch(path: str, env: Optional[dict] = None) -> bool:
    """True only when BOTH: `path` resolves under ANY recognized temp root
    (`_all_temp_roots`), AND `path` resolves to NO git repo at all.

    THE CONJUNCTION IS LOAD-BEARING AND MUST NOT BE WEAKENED. A real
    checkout that happens to live under the temp root IS a foreign repo and
    must still bump; an unconditional temp exemption would open a hole the
    size of `git clone $TMPDIR/...`. This predicate answers "is this a bare
    scratch path with nothing else at stake", never "is this merely under
    temp".

    Single shared classifier for both write-confinement bump surfaces (the
    Bash-surface `bump_outside_repo_write.py` [C5] and the tool-surface
    `write_guards.bump_out_of_repo_tool_write` [C7]) -- previously each
    surface derived its own notion of "system temp" independently
    (`bump_outside_repo_write.py` via `tempfile.gettempdir()` alone in its
    always-allowed-roots list; `bump_out_of_repo_tool_write.py` via a
    same-shaped but separately-maintained `_target_is_bare_temp_scratch`).
    Two classifiers derived the same way are not corroboration -- collapsed
    here so both surfaces answer identically, by construction, going
    forward.

    Fails OPEN (returns `True` -- i.e. "treat as scratch, do not bump") on
    any resolution failure, matching this module's overall posture (see
    module docstring's opening paragraph): an unresolvable path gives the
    guard no way to tell what it is, and uncertainty here always resolves
    toward NOT bumping.

    `path` is walked to its NEAREST EXISTING ANCESTOR
    (`_write_bump_sink_shapes.nearest_existing_ancestor`, the SAME latent-bug
    fix C4/C5 already share) before `resolve_gitdir` is consulted --
    `resolve_gitdir` shells out with the candidate as `cwd`, which requires
    an existing DIRECTORY, and a write-sink target (or a not-yet-created
    `Write`-tool `file_path`) is very often a file/directory that does not
    exist yet. Probing the raw leaf directly would silently mis-resolve to
    "no git repo" for every not-yet-created path inside a real repo under
    the temp root -- exactly the conjunction this predicate exists to get
    right.
    """
    try:
        target_cf = _resolve_path(path)
        if target_cf is None:
            return True
        under_temp = any(
            _is_under(target_cf, root_cf) for root_cf in _all_temp_roots(env=env)
        )
        if not under_temp:
            return False
        probe_dir = nearest_existing_ancestor(path)
        if probe_dir is None:
            return True
        return resolve_gitdir(probe_dir) is None
    except Exception:
        return True


def is_agent_memory_store_path(path: str) -> bool:
    """True iff `path` resolves under `<home>/.claude/projects/<slug>/memory/`
    for ANY project slug -- Claude Code's own persistent per-project agent
    memory store, not a sibling repo, not a doctrine surface, and not a
    cross-repo delivery. Callers (C4/C5/C7's per-candidate loops) treat
    `True` as "never bump" -- the identical shape this module's sibling
    exemptions (`target_is_bare_temp_scratch`, and each surface's own
    lessons-outbox/settings-home carve-outs) already use.

    Defect this closes: nudging an agent toward `cross-repo-memo` for a
    write into its OWN harness-owned memory store is incoherent advice --
    there is no sibling repo on the other end, the path is namespaced to
    THIS project's own slug, and `guard_memory_store_cap.py` already governs
    this exact surface on its own terms (a size cap), so it should not also
    be swept up by the generic foreign-repo/outside-repo bump.

    REUSES `guard_memory_store_cap._guarded_project_roots()` -- the SAME
    `<home>/.claude/projects` root resolver that guard already carries
    (USERPROFILE/HOME/`Path.home()` union, plus `CLAUDE_HOME` treated as a
    direct `.claude` root) -- rather than a second, independently-derived
    definition of the same path shape. Deliberately NOT
    `guard_memory_store_cap._memory_target`, which additionally requires the
    candidate be a DIRECT child of `memory/` (exactly three path parts) --
    that guard's own scope is narrower (only the index file and its sibling
    body files), whereas this predicate must match the `memory/` directory
    prefix itself and anything beneath it, per this fix's own scope.

    Kept narrow ON PURPOSE: matches ONLY beneath `<slug>/memory/`, never the
    bare `<slug>/` project directory itself -- `settings.json`, `CLAUDE.md`,
    `skills/`, `plugins/`, `rules/`, `agents/`, and any other path under
    `<slug>/` that is not `memory/` are discovery/doctrine surfaces and MUST
    still bump.

    Both operands resolved via `_resolve_path` (realpath + case-fold, with
    the Windows extended-length-prefix strip already folded in) before the
    prefix comparison -- Windows first-class, matching this module's own
    "PATH COMPARISON" convention. Fails open (`False`, i.e. "not the memory
    store, evaluate the ordinary bump") on any resolution failure, matching
    this module's overall fail-toward-not-classified-away posture for a
    withheld carve-out (see `target_is_publish_destination`'s own docstring,
    "Fail-closed ON THE EXEMPTION ONLY" -- an unresolvable path here means
    the caller falls through to its ordinary verdict, never a raise).
    """
    from coordinator_core.write_guards.guard_memory_store_cap import (
        _MEMORY_DIRNAME,
        _guarded_project_roots,
    )

    target_cf = _resolve_path(path) if path else None
    if target_cf is None:
        return False
    for raw_root in _guarded_project_roots():
        root_cf = _resolve_path(str(raw_root))
        if root_cf is None:
            continue
        if not _is_under(target_cf, root_cf):
            continue
        suffix = target_cf[len(root_cf.rstrip("/")):].lstrip("/")
        parts = suffix.split("/") if suffix else []
        if len(parts) >= 2 and parts[1] == _MEMORY_DIRNAME.casefold():
            return True
    return False


def resolve_launch_anchor(
    session_id: str, cwd: Optional[str] = None, env: Optional[dict] = None
) -> Optional[str]:
    """The session's anchored launch directory -- PRIMARY: C0's session-start
    record (itself data-root-first, falling back to the in-repo hub --
    see `_write_bump_session_start.read_session_start_record`); FALLBACK:
    `CLAUDE_PROJECT_DIR`, currently known-absent from a live hook subprocess
    (see module docstring, "TWO ANCHORS"). Returns `None` (fail open) when
    neither resolves -- no anchor means no way to tell where this session
    launched, so every downstream question in this module answers "does not
    apply" rather than guessing.

    `env` is threaded into `read_session_start_record` (optional, defaulting
    to `None` -- resolve from `os.environ`) so its data-root-first read
    resolves from the SAME injected `env` mapping this function's own
    `CLAUDE_PROJECT_DIR` fallback and `_anchor_is_under_claude_home` use --
    otherwise a single `bump_applies` verdict could resolve the anchor from
    live `os.environ` while resolving the `~/.claude` fleet-recovery hatch
    from an injected `env`, inside the same decision.
    """
    if not session_id:
        return None
    primary = read_session_start_record(session_id, cwd=cwd, env=env)
    if primary:
        return primary
    env = os.environ if env is None else env
    fallback = env.get("CLAUDE_PROJECT_DIR")
    return fallback or None


def _toplevel_key(path: Optional[str]) -> Optional[str]:
    """normcase+realpath of `path`'s enclosing repo toplevel, or None (walk only, no spawn)."""
    if not path:
        return None
    try:
        top = show_toplevel(path)
        if not top:
            return None
        return os.path.normcase(os.path.realpath(top))
    except Exception:
        return None


def launch_anchor_disagreement(
    session_id: str, cwd: Optional[str], env: Optional[dict] = None
) -> Optional[tuple[str, str]]:
    """`(anchor_path, launch_path)` when the session's anchor repo and its launch repo
    resolve to different `show_toplevel`s, else `None`.

    Anchor is `resolve_launch_anchor`. Launch is `CLAUDE_PROJECT_DIR` when `env` carries it,
    else the in-repo record under `cwd`'s `sessions_dir` when it differs from the data-root
    record. FAIL OPEN: no session, no launch source, or either side not resolving to a repo
    returns `None`. The returned paths are the raw recorded values, for the refusal message.
    """
    try:
        if not session_id:
            return None
        anchor = resolve_launch_anchor(session_id, cwd=cwd, env=env)
        if not anchor:
            return None
        env_map = os.environ if env is None else env
        launch = env_map.get("CLAUDE_PROJECT_DIR") or None
        if not launch:
            base = sessions_dir(cwd)
            if not base:
                return None
            record = Path(base) / session_id / _SESSION_RECORD_FILENAME
            if not record.is_file():
                return None
            in_repo = record.read_text(encoding="utf-8").strip()
            if not in_repo or in_repo == _read_settings_home_record(session_id, env):
                return None
            launch = in_repo
        anchor_top = _toplevel_key(anchor)
        launch_top = _toplevel_key(launch)
        if anchor_top is None or launch_top is None or anchor_top == launch_top:
            return None
        return (anchor, launch)
    except Exception:
        return None


def _anchor_is_under_claude_home(anchor: str, env: Optional[dict] = None) -> bool:
    """True iff `anchor` sits under `~/.claude` (the fleet-recovery hatch).

    Fail-open direction here matches the module's overall posture: if the
    home directory itself cannot be resolved (`_home_from_env` returns an
    empty string -- no `CLAUDE_HOME`/`HOME`/`USERPROFILE` in `env`), this
    returns `True` -- i.e. treats the unresolvable case as "assume the
    hatch", because the module's fail-open direction throughout is "do not
    bump", and suppressing the bump is what returning `True` here causes
    the caller to do. An unresolvable anchor path (broken symlink, race)
    also returns `True` for the identical reason.
    """
    env = os.environ if env is None else env
    home = _home_from_env(env)
    if not home:
        return True
    claude_home_cf = _resolve_path(os.path.join(home, ".claude"))
    anchor_cf = _resolve_path(anchor)
    if claude_home_cf is None or anchor_cf is None:
        return True
    return _is_under(anchor_cf, claude_home_cf)


def target_is_under_claude_home(path: str, env: Optional[dict] = None) -> bool:
    """True iff `path` resolves under `~/.claude` -- the TARGET-side
    counterpart of `_anchor_is_under_claude_home`, added by
    docs/plans/2026-08-10-carve-claude-out-and-close-the-backslash-bypass.md
    chunk C1 (AC1-AC4).

    Model is `_anchor_is_under_claude_home`, NOT `write_guards.
    bump_out_of_repo_tool_write._target_is_under_settings_home`. The
    settings-home predicate short-circuits `return False` whenever the
    caller has already resolved a `target_gitdir` (a real checkout under
    that root is still treated as a foreign repo) -- but `~/.claude` IS a
    real git checkout on this machine (`git rev-parse --show-toplevel`
    resolves inside it, verified live by the reviewer), so a predicate
    built on that same short-circuit would never fire for it, which is
    exactly why the settings-home exemption never covered `~/.claude` in
    the first place. This predicate is therefore UNCONDITIONAL on git-dir
    state -- callers consult it before, or independently of, any
    `target_gitdir is not None` check, mirroring how `is_agent_memory_
    store_path` (immediately above) already fires for a target inside
    `~/.claude` despite that same git-checkout fact.

    `~/.claude` is resolved from `env` via `trusted_root_guard.
    _home_from_env` (`CLAUDE_HOME` -> `HOME` -> `USERPROFILE`), never a
    hardcoded path -- same resolver `_anchor_is_under_claude_home` uses,
    per the plan's Anti-scope ("Do not carve out by matching on a path
    string"). `env` threads through explicitly so a single verdict cannot
    resolve the anchor from live `os.environ` while resolving THIS
    predicate from an injected mapping -- the same hazard `resolve_launch_
    anchor`'s own docstring names for the anchor side.

    Fails CLOSED on the exemption itself (`False` -- not under `~/.claude`,
    so the carve-out is withheld and the ordinary bump logic decides) when
    the home directory or `path` cannot be resolved. This does not invert
    the module's overall fail-open posture: withholding an unresolvable
    carve-out and falling through to the caller's own (already fail-open)
    verdict is the same shape `target_is_publish_destination` documents
    under "Fail-closed ON THE EXEMPTION ONLY".
    """
    env = os.environ if env is None else env
    home = _home_from_env(env)
    if not home:
        return False
    claude_home_cf = _resolve_path(os.path.join(home, ".claude"))
    target_cf = _resolve_path(path) if path else None
    if claude_home_cf is None or target_cf is None:
        return False
    return _is_under(target_cf, claude_home_cf)


def target_is_under_settings_home(
    path: str, env: Optional[dict] = None, target_gitdir: Optional[Path] = None
) -> bool:
    """True iff `path` resolves under the coordinator settings home and no git
    checkout rooted inside the settings home owns it. A repo that merely
    encloses the settings home (a git-tracked `$HOME`) does not make it
    foreign; a real checkout nested under it still does. Unresolvable inputs
    return False, withholding the exemption."""
    env = os.environ if env is None else env
    settings_home = _settings_home_dir_from_env(env)
    if not settings_home or not path:
        return False
    home_cf = _resolve_path(settings_home)
    target_cf = _resolve_path(path)
    if home_cf is None or target_cf is None or not _is_under(target_cf, home_cf):
        return False
    if target_gitdir is None:
        return True
    if target_gitdir.name != ".git":
        return False
    root_cf = _resolve_path(str(target_gitdir.parent))
    return root_cf is not None and not _is_under(root_cf, home_cf)


#: Per-run output roots a dispatched fan-out declares for its readers to write
#: (`ops/dispatch_emit/op.py :: _dispatch_emit`, pipeline route). One JSON file
#: per run, `{run_id}.json`, under the machine-local registry dir -- disjoint
#: from the session repo, so a sibling-repo pipeline root is reachable from any
#: reader's guard without knowing which repo the EM sits in.
RUN_OUTPUT_ROOTS_DIRNAME = "run-output-roots"

#: A declaration older than this stops exempting (checked by mtime at read; the
#: declaring op also prunes past it). A run's readers write within hours, so the
#: bound only retires roots nobody is writing to.
RUN_OUTPUT_ROOT_TTL_SECONDS = 3 * 24 * 3600

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def run_output_roots_dir() -> Path:
    return registry_dir() / RUN_OUTPUT_ROOTS_DIRNAME


def declare_run_output_root(run_id: str, root: str) -> Path:
    """Record `root` as the output root readers of run `run_id` may write, and
    return the declaration path.

    Raises `ValueError` for a `run_id` that is not one safe path segment or a
    `root` that is not absolute. Also prunes declarations past
    `RUN_OUTPUT_ROOT_TTL_SECONDS`, best-effort. The guard honours only roots
    declared here; this is the one writer."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id) or ".." in run_id:
        raise ValueError(f"run output root: run_id must be one safe path segment, got {run_id!r}")
    if not (isinstance(root, str) and (os.path.isabs(root) or ntpath.isabs(root))):
        raise ValueError(f"run output root: root must be an absolute path, got {root!r}")
    directory = run_output_roots_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{run_id}.json"
    record = {"run_id": run_id, "root": str(root), "declared_at": now_iso()}
    atomic_write_bytes(target, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    cutoff = time.time() - RUN_OUTPUT_ROOT_TTL_SECONDS
    try:
        for entry in os.scandir(directory):
            if entry.name.endswith(".json") and entry.name != target.name and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
    except OSError:
        pass
    return target


#: `{declaration path: ((mtime_ns, size), root)}` from the last scan: a fleet leaves hundreds of
#: declarations inside the TTL and every cross-tree write asks about all of them.
_DECLARED_ROOTS: dict = {}


def _live_declared_roots() -> list:
    global _DECLARED_ROOTS
    cutoff = time.time() - RUN_OUTPUT_ROOT_TTL_SECONDS
    kept: dict = {}
    with os.scandir(run_output_roots_dir()) as it:
        entries = [e for e in it if e.name.endswith(".json")]
    for entry in entries:
        try:
            st = entry.stat()
            if st.st_mtime < cutoff:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            hit = _DECLARED_ROOTS.get(entry.path)
            if hit is None or hit[0] != sig:
                with open(entry.path, encoding="utf-8") as fh:
                    hit = (sig, json.load(fh).get("root"))
        except (OSError, ValueError, AttributeError):
            continue
        kept[entry.path] = hit
    _DECLARED_ROOTS = kept
    return list(dict.fromkeys(root for _, root in kept.values() if isinstance(root, str) and root))


def target_is_under_declared_run_output_root(path: str) -> bool:
    """True iff `path` resolves under a root some live run declared through
    `declare_run_output_root`. Callers treat `True` as "never bump".

    A declaration stops counting past `RUN_OUTPUT_ROOT_TTL_SECONDS`, when it is
    unreadable, or when its root is itself a git checkout's top level -- a run's
    output root is a directory inside a tree, never the tree. Fails closed on the
    exemption only (`False`: the ordinary bump decides), never raises."""
    try:
        target_cf = _resolve_path(path) if path else None
        if target_cf is None:
            return False
        for root in _live_declared_roots():
            root_cf = _resolve_path(root)
            if root_cf is None or not _is_under(target_cf, root_cf):
                continue
            if os.path.exists(os.path.join(root, ".git")):
                continue
            return True
        return False
    except Exception:
        return False


def anchor_subtree_contains(anchor: str, target: str) -> bool:
    """True iff `target` resolves at or under the session's own anchored
    launch-directory SUBTREE -- the Narrow shape for a rootless session
    (PM ruling 2026-08-10, `state/bug-backlog/2026-08-10-a-session-
    anchored-outside-any-git-repo-88ca86c1f8bf.yaml`; costed recommendation
    `state/subagent-share/fe113177-19f4-4220-a8be-e2ae0c711dea/
    coordinatoreng-director-de26add3.md`).

    Consulted ONLY by the three write-confinement bump surfaces' own
    NO-REPO-ANCHOR branch (`session_anchor_has_git_repo` / `own_gitdir is
    None`) -- when the session's own anchor sits in NO git repo, today's
    unconditional allow for every UNREGISTERED cross-repo target (§ measured
    in `docs/research/spike-verdicts/2026-08-10-rootless-session-write-
    boundary.md`) narrows to "allow only inside the anchor's own subtree" --
    a REGISTERED target still bumps unconditionally, as it always has
    (`target_is_registered_repo`, unaffected by this predicate).

    NOT consulted by `bump_outside_repo_write.py`'s own no-repo-anchor bail
    (`session_anchor_has_git_repo(...) is False -> return None`, unchanged
    by this fix): that guard's own defining predicate requires the TARGET
    also resolve to no git root, so under a rootless anchor there is no
    gitdir anywhere -- neither the anchor's nor the target's -- to site a
    clearable marker at. Narrowing that specific cell would produce exactly
    the unclearable deny this shape was chosen to avoid (see the eng-
    director recommendation, "The only unclearable residue is 'outside the
    anchor subtree AND in no repo' ... can legitimately keep failing open").
    A firing denial under THIS predicate is always sited at the TARGET's own
    resolved gitdir -- a real repo, confirmed non-`None` by the caller
    before this predicate is ever consulted -- so the existing target-gitdir
    marker fallback keeps working unchanged; see this module's docstring,
    "WHAT THIS MODULE ANSWERS", point 2, for the shared no-bump condition
    this predicate narrows.

    Both operands go through `_resolve_path` (realpath + case-fold, Windows
    extended-length-prefix strip already folded in) before the SAME
    boundary-anchored `_is_under` prefix test every other predicate in this
    module uses -- `_is_under` appends a trailing `/` to the parent before
    the `startswith` check, so an anchor named `work` does NOT admit a
    sibling directory `workspace` merely sharing the leading characters of
    its own name (illustrative shape, not a machine-specific path).

    Fails OPEN (`True` -- "at/under the anchor, do not bump") on any
    resolution failure for EITHER operand, matching this module's overall
    fail-toward-not-bumping posture (module docstring's opening paragraph):
    an unresolvable anchor or target gives this predicate no way to tell
    whether containment holds, and uncertainty here always resolves toward
    NOT bumping.
    """
    anchor_cf = _resolve_path(anchor) if anchor else None
    target_cf = _resolve_path(target) if target else None
    if anchor_cf is None or target_cf is None:
        return True
    return _is_under(target_cf, anchor_cf)


def own_repo_write_gitdir(
    cwd: Optional[str],
    payload: Optional[dict] = None,
    env: Optional[dict] = None,
) -> Optional[Path]:
    """coordinator-claude#42 B2 root-cause fix: an OWN-REPO signal for THIS
    ONE write, independent of the session-start anchor record.

    NARROWER THAN "ANCHORING -- WHY NOT THE LIVE PAYLOAD `cwd`" ABOVE, not a
    reversal of it. That section forbids using live `cwd` as the SESSION's
    persistent identity -- the value that decides `session_repo` display,
    sandbox routing, and every OTHER write this session makes for the rest
    of its life -- because an ordinary intervening `cd` would then silently
    move that identity out from under a later, unrelated call (AC12). This
    function is consulted for none of that: callers use it ONLY as a
    same-request tiebreaker, and ONLY inside the no-repo-anchor branch
    (`own_gitdir`/`anchor_has_repo` is already `False`, i.e. the session-
    start record itself resolved to no git repo at all) -- never when the
    anchor already resolved to a real, different repo, which is exactly the
    case AC12's protection covers. Re-derived fresh from THIS call's own
    payload every time, never cached across calls, so it cannot accumulate
    into a standing identity claim the way a session-wide anchor would.

    Root cause this closes: on a launcher-less host (a Claude Code Cloud
    container, `HOME` pointing outside the repo tree, repos cloned one
    level under an ungoverned parent directory), the session-start record
    this module's anchor primarily reads can resolve to a directory that is
    itself in no git repo (e.g. the parent workspace directory) even though
    the write actually lands squarely inside the session's OWN, correctly
    cloned repo. Before this fix, the no-repo-anchor branch's own "a
    REGISTERED target still bumps unconditionally" rule (2026-08-10 PM
    ruling, aimed at a genuinely foreign sibling checkout) fired for that
    same-repo write too, because a repo this fleet already knows about is,
    by definition, registered. The top-level, PM-facing session then saw
    its OWN repo bumped to a subagent sandbox that does not apply to it at
    all (`coordinator-claude#42` issue body, "B2").

    Tries, in order, the payload's own `cwd` (the harness-supplied working
    directory for THIS tool call) and a declared `CLAUDE_PROJECT_DIR` --
    read from the payload's own `env` mapping if it carries one, else from
    `env`/`os.environ` -- exactly the same declared-project-dir fallback
    `resolve_launch_anchor` already treats as a legitimate (if normally
    unpopulated) anchor source. Returns the first candidate's resolved
    git-dir (a pure filesystem walk via the already-memoized
    `_write_bump_marker.resolve_gitdir` -- no new process spawn on this
    path), or `None` if neither candidate resolves to a git repo at all.

    Fail open (`None`) on any resolution failure, matching this module's
    overall posture: an unresolvable candidate here means the caller's
    EXISTING no-repo-anchor verdict stands, never a wrong ALLOW manufactured
    from nothing.
    """
    candidates = []
    if cwd:
        candidates.append(cwd)
    payload_env = payload.get("env") if isinstance(payload, dict) else None
    if isinstance(payload_env, dict) and payload_env.get("CLAUDE_PROJECT_DIR"):
        candidates.append(payload_env["CLAUDE_PROJECT_DIR"])
    env = os.environ if env is None else env
    declared = env.get("CLAUDE_PROJECT_DIR")
    if declared:
        candidates.append(declared)

    for candidate in candidates:
        probe_dir = nearest_existing_ancestor(candidate)
        if probe_dir is None:
            continue
        gitdir = resolve_gitdir(probe_dir)
        if gitdir is not None:
            return gitdir
    return None


def bump_applies(
    session_id: str, cwd: Optional[str] = None, env: Optional[dict] = None
) -> bool:
    """Does the write-confinement bump apply at all to this session?

    `False` (no bump, fail open) when:
      - the anchor cannot be resolved at all (`resolve_launch_anchor`
        returns `None` -- no session-start record AND no live
        `CLAUDE_PROJECT_DIR`), or
      - the anchor sits under `~/.claude` -- the fleet-recovery hatch (see
        module docstring).

    `True` otherwise. This is deliberately NOT the full verdict any
    individual guard needs -- a caller must still check
    `session_anchor_has_git_repo` / `target_is_registered_repo` for the
    second no-bump condition (see module docstring, "WHAT THIS MODULE
    ANSWERS").
    """
    anchor = resolve_launch_anchor(session_id, cwd=cwd, env=env)
    if not anchor:
        return False
    if _anchor_is_under_claude_home(anchor, env=env):
        return False
    return True


def session_anchor_has_git_repo(
    session_id: str, cwd: Optional[str] = None, env: Optional[dict] = None
) -> bool:
    anchor = resolve_launch_anchor(session_id, cwd=cwd, env=env)
    if not anchor:
        return False
    return resolve_gitdir(anchor) is not None


def _all_registered_repo_roots(env: Optional[dict] = None) -> list:
    """Every value under a `repos.*` key across the machine-local registry
    (`registry.local.toml` precedence over `registry.toml`, both flattened
    via `machine_resolver._load_toml`/`_flatten` -- no second TOML parser).

    Fail open: an unreadable/missing registry directory or file yields an
    empty list (`_load_toml` already degrades to `{}` on any read/parse
    failure), never raises.

    `env` is accepted for call-site symmetry with this module's other
    functions but is not consulted directly -- registry LOCATION is
    resolved the same way every other reader in this package resolves it
    (`machine_resolver.registry_dir()`, which honours the real
    `MACHINE_LOCAL_REGISTRY_DIR` process env var for test isolation, same
    as `registry_get`).
    """
    reg_dir = registry_dir()
    merged: dict = {}
    for fname in ("registry.toml", "registry.local.toml"):
        flat = _flatten(_load_toml(Path(reg_dir) / fname))
        merged.update(flat)
    roots = []
    for key, value in merged.items():
        if not key.startswith(_REGISTRY_REPOS_PREFIX):
            continue
        if key in _CONTAINER_REGISTRY_KEYS:
            continue
        if isinstance(value, list):
            value = "\n".join(str(i) for i in value)
        s = str(value) if value is not None else ""
        if s:
            roots.append(s)
    return roots


def target_is_registered_repo(target_root: str, env: Optional[dict] = None) -> bool:
    target_cf = _resolve_path(target_root) if target_root else None
    if target_cf is None:
        return False
    for raw_root in _all_registered_repo_roots(env=env):
        root_cf = _resolve_path(raw_root)
        if root_cf is None:
            continue
        if _is_under(target_cf, root_cf):
            return True
    return False


def _all_publish_destinations(env: Optional[dict] = None) -> list:
    """Every `(path, owner)` pair for the mirror clones of open publish rounds.

    `path` is a `publish_round.live_round_mirrors()` entry (`<round>/mirror-<key>`,
    one scandir, no spawn); `owner` is the merged registry's
    `publish.mirrors.<key>.owner` (`registry.toml` then `registry.local.toml`,
    later wins; empty when undeclared). No round open yields an empty list.

    Fail open: an unreadable registry or an unset `paths.scratch_root` yields an
    empty list, never raises.

    `env` is accepted for call-site symmetry; registry LOCATION is resolved by
    `machine_resolver.registry_dir()`, which honours `MACHINE_LOCAL_REGISTRY_DIR`.
    """
    try:
        mirrors = publish_round.live_round_mirrors()
    except Exception:  # noqa: BLE001 -- a guard that cannot enumerate allows
        return []
    if not mirrors:
        return []
    reg_dir = registry_dir()
    merged: dict = {}
    for fname in ("registry.toml", "registry.local.toml"):
        merged.update(_flatten(_load_toml(Path(reg_dir) / fname)))
    destinations = []
    for mirror in sorted(mirrors):
        key = mirror.name[len(publish_round.MIRROR_PREFIX) :]
        raw_owner = merged.get(f"{_REGISTRY_PUBLISH_MIRRORS_PREFIX}{key}{_PUBLISH_OWNER_SUFFIX}")
        destinations.append((str(mirror), str(raw_owner) if raw_owner is not None else ""))
    return destinations


def _all_publish_destination_roots(env: Optional[dict] = None) -> list:
    """Open publish rounds' mirror clone trees."""
    return [path for path, _owner in _all_publish_destinations(env=env)]


def target_is_publish_destination(target_root: str, env: Optional[dict] = None) -> bool:
    """Is `target_root` inside (or equal to) any open publish round's mirror clone?

    Closed set, never a path-pattern match (plan § Anti-scope: "Do not
    match publish destinations by path pattern"). Membership alone decides
    the verdict -- `owner` is consulted only by `publish_destination_owner`,
    never here (plan § Anti-scope: "Do not gate the verdict on `owner`").

    `repos.*` and `publish.mirrors.*` are disjoint namespaces (verified at
    HEAD -- plan § Design), so a sibling source repo registered under
    `repos.*` can never match this test.

    Fail-closed ON THE EXEMPTION ONLY: `False` (not a publish destination,
    so the carve-out is withheld and the ordinary foreign-repo bump fires)
    when `target_root` is empty/unresolvable, or when the registry cannot
    be read at all (`_all_publish_destinations` already degrades to `[]`
    in that case). This does not invert the module's overall fail-open
    posture -- see module docstring's opening paragraph and plan § Design:
    withholding a carve-out is the module's existing fail-open direction
    expressed one level down, not a new deny-on-uncertainty branch.

    Consumes `_all_publish_destination_roots` as its roots source, mirroring
    how `target_is_registered_repo` consumes `_all_registered_repo_roots` --
    same shape, same reason: the membership test only needs the path set,
    never the owner. Review: code-reviewer a19c32b7, Finding 1.
    """
    target_cf = _resolve_path(target_root) if target_root else None
    if target_cf is None:
        return False
    for raw_root in _all_publish_destination_roots(env=env):
        root_cf = _resolve_path(raw_root)
        if root_cf is None:
            continue
        if _is_under(target_cf, root_cf):
            return True
    return False


def publish_destination_owner(target_root: str, env: Optional[dict] = None) -> str:
    target_cf = _resolve_path(target_root) if target_root else None
    if target_cf is None:
        return ""
    for raw_root, owner in _all_publish_destinations(env=env):
        root_cf = _resolve_path(raw_root)
        if root_cf is None:
            continue
        if _is_under(target_cf, root_cf):
            return owner
    return ""


def record_applicability_event(
    session_id: str,
    repo: str,
    target: str,
    agent_class: str,
    cwd: Optional[str] = None,
) -> None:
    """Append ONE line to a per-session, append-only observability log
    (AC18) -- `repo`, `target`, `session_id`, `agent_class`, timestamped.

    Best-effort ONLY: this exists so the PM's "prevent 95% of missteps"
    claim is checkable in a month rather than a shrug (see module
    docstring, "OBSERVABILITY"). A failed append -- unwritable disk, no
    session hub resolvable, a permission error, a race -- is silently
    swallowed and NEVER blocks or alters the write the caller is
    otherwise permitting/denying. Never raises.

    Callers (C4/C5/C7) are expected to call this exactly when their own
    verdict is "the bump fires" -- this module does not call it itself
    from `bump_applies`, because `bump_applies` answers only the
    APPLICABILITY question, not the final per-guard verdict (a session for
    which the bump "applies" may still not bump on a same-repo write, a
    read, or a carved-out CLI invocation -- logging at the applicability
    layer would over-record relative to what actually bumped).
    """
    if not session_id:
        return
    try:
        sdir = session_dir(session_id, cwd)
    except ValueError:
        return
    if not sdir:
        return
    log_dir = Path(sdir)
    if not log_dir.is_dir():
        log_dir = log_dir.parent / NO_SESSION_BUCKET
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        line = (
            f"{now_iso()} repo={repo} target={target} "
            f"session={session_id} agent_class={agent_class}\n"
        )
        with open(
            log_dir / _APPLICABILITY_LOG_FILENAME, "a", encoding="utf-8", newline="\n"
        ) as f:
            f.write(line)
    except Exception:
        pass
