"""
coordinator_core.ops.engine_drift — JSON-RPC "engine.drift" operation.

Purpose: a read-only drift PROBE for the running coordinator_core engine — compares the
running engine's SOURCE-HEAD (resolve_engine_source_head(), engine_version.py: HEAD for a
source tree, the publish stamp for the mirror) against the committed known-good floor
(MIN_KNOWN_GOOD_SHA, a agent-klabauter sha) and reports which of THREE states apply. Ancestry runs
in a git dir that holds agent-klabauter history: the engine's own repo for a source tree,
engine_root.engine_source_root() for the mirror (history is distinct from agent-klabauter's).
Mirrors the offers-not-nags shape of coordinator-content-repo's check-plugin-drift.sh (adapted, not
re-derived): silent when clean, an offer naming the concrete refresh action when behind,
and — the one genuine correctness gap this op closes relative to a naive two-state
behind/clean check — a DISTINCT notice when freshness cannot be verified at all.

THREE states (do not collapse to two):
  - "clean"        — running SHA resolved and at-or-ahead of the floor. Silent; no offer.
  - "behind"       — running SHA resolved and strictly behind the floor. An offer naming
                      the delta and the refresh action (offers-not-nags: lead with the fix).
  - "indeterminate"— running SHA is unresolved (git absent / not a repo / detached HEAD /
                      shallow clone, unstamped mirror) OR ancestry could not be computed
                      (floor absent, shallow, no registered agent-klabauter source tree, git error).
                      Result carries "cause". This is NEITHER
                      silent-clean NOR a behind-floor alarm: treating "unknown" as clean
                      is a false all-clear on exactly the broken-checkout condition most
                      likely to accompany a stale engine; treating it as behind is a false
                      alarm on every legitimately git-less deployment (e.g. a tarball
                      install with no .git dir). The indeterminate notice names WHY
                      freshness is unverifiable and how to make it resolvable.

Mirror with no registered source tree adds two more states, decided from the clone's refs
files (no spawn): "current" (HEAD == origin/candidate) and "unverifiable_here" (HEAD differs).

Decision provenance: chunk C3 of the agent-klabauter-engine-version-surface-drift-probe plan.
Spec backlink: pln-agent-klabauter-engine-version-surface--c130a8

Self-registration: importing this module calls register_op("engine.drift", ...) as a
side-effect (same pattern as ops/emit_cadence.py / ops/artifact_emit.py).
"""

from __future__ import annotations
import sys

from pathlib import Path
from typing import Callable, Optional

from coordinator_core.engine_version import MIN_KNOWN_GOOD_SHA, engine_identity, resolve_engine_source_head
from coordinator_core.git.git_dir import checkout_is_shallow
from coordinator_core.git_scope import (
    PROBE_NO,
    PROBE_UNKNOWN,
    PROBE_YES,
    git_predicate,
)
from coordinator_core.ipc import register_op

CAUSE_FLOOR_ABSENT = "floor_absent"
CAUSE_SHALLOW = "shallow"
CAUSE_GIT_ERROR = "git_error"
CAUSE_MIRROR_UNSTAMPED = "mirror_unstamped"
CAUSE_SOURCE_HISTORY_UNAVAILABLE = "source_history_unavailable"
CAUSE_REFS_UNREADABLE = "refs_unreadable"


def classify_drift(
    running_sha: Optional[str],
    floor_sha: str,
    is_behind: Callable[[str, str], Optional[bool]],
    diagnose: Optional[Callable[[str], str]] = None,
    unresolved_cause: Optional[str] = None,
) -> dict:
    """Pure decision logic — no git I/O, deterministically testable.

    Args:
        running_sha: the SHA the engine actually resolved for itself, or None if
            unresolvable (engine_version.resolve_engine_sha()'s sentinel).
        floor_sha: the committed known-good floor (MIN_KNOWN_GOOD_SHA).
        is_behind: callable(running, floor) -> True if running is strictly an ancestor
            of floor (older than the floor — genuinely behind), False if running is
            at-or-ahead of floor, or None if ancestry is indeterminable (e.g. git
            errored, unrelated histories, shallow clone missing the floor commit).
        diagnose: callable(floor_sha) -> CAUSE_*, consulted only when is_behind
            returns None; None means CAUSE_GIT_ERROR.

    Returns a result dict with a "state" key set to one of "clean" | "behind" |
    "indeterminate", plus state-specific fields (see each branch below). The dict
    shape is stable across states only for "state"/"running_sha"/"floor_sha" — callers
    should branch on "state" before reading state-specific keys.
    """
    if running_sha is None and unresolved_cause == CAUSE_MIRROR_UNSTAMPED:
        return {
            "state": "indeterminate",
            "cause": CAUSE_MIRROR_UNSTAMPED,
            "running_sha": None,
            "floor_sha": floor_sha,
            "reason": "mirror HEAD commit carries no source-head stamp",
            "notice": (
                "engine version indeterminate — cannot verify freshness. "
                "The published mirror's HEAD commit has no [source-head <sha>] stamp or "
                "Percolate-Source-Head trailer. Republish the mirror to stamp it."
            ),
        }

    if running_sha is None:
        return {
            "state": "indeterminate",
            "cause": CAUSE_GIT_ERROR,
            "running_sha": None,
            "floor_sha": floor_sha,
            "reason": "engine SHA unresolved (not a git repo, detached HEAD, or git unavailable)",
            "notice": (
                "engine version indeterminate — cannot verify freshness. "
                "The running engine checkout does not resolve a git HEAD SHA "
                "(not a git repo / git not installed / detached HEAD with no ref). "
                "To make this resolvable, ensure the engine's checkout "
                "(coordinator_core/) is a normal git working tree with git on PATH."
            ),
        }

    behind = is_behind(running_sha, floor_sha)

    if behind is None:
        cause = diagnose(floor_sha) if diagnose is not None else CAUSE_GIT_ERROR
        head = (
            "engine version indeterminate — cannot verify freshness. "
            f"Ancestry between the running SHA ({running_sha[:12]}) and the known-good "
            f"floor ({floor_sha[:12]}) could not be computed"
        )
        if cause == CAUSE_SOURCE_HISTORY_UNAVAILABLE:
            reason = "no agent-klabauter source tree is registered on this box"
            head = (
                "engine version indeterminate — cannot verify freshness. "
                f"The engine's source-head ({running_sha[:12]}) is known, but comparing it "
                f"with the floor ({floor_sha[:12]}) needs the agent-klabauter source history"
            )
            tail = ": no source tree is registered on this box. Register the agent-klabauter checkout as the engine source."
        elif cause == CAUSE_FLOOR_ABSENT:
            reason = (
                f"floor commit {floor_sha[:12]} is not an object in this full (non-shallow) "
                "engine clone"
            )
            tail = (
                f": the floor commit is absent from the engine history. Fetching more history "
                "cannot add it; re-pin MIN_KNOWN_GOOD_SHA (engine_version.py) to a commit "
                "reachable from the engine's HEAD."
            )
        elif cause == CAUSE_SHALLOW:
            reason = "shallow engine clone does not contain the floor commit"
            tail = (
                ": the engine checkout is a shallow clone missing the floor commit. "
                "Fetch full history for the engine checkout to make this resolvable."
            )
        else:
            reason = "ancestry between running SHA and floor SHA could not be determined"
            tail = " (git error or unrelated histories). Run git in the engine checkout to see the error."
        return {
            "state": "indeterminate",
            "cause": cause,
            "running_sha": running_sha,
            "floor_sha": floor_sha,
            "reason": reason,
            "notice": head + tail,
        }

    if behind:
        return {
            "state": "behind",
            "running_sha": running_sha,
            "floor_sha": floor_sha,
            "offer": (
                f"engine is behind the known-good floor — running {running_sha[:12]}, "
                f"floor is {floor_sha[:12]}. Refresh/pull the engine checkout "
                "(coordinator_core/) to pick up the fix this floor tracks."
            ),
        }

    return {
        "state": "clean",
        "running_sha": running_sha,
        "floor_sha": floor_sha,
    }


def _same_commit(a: str, b: str) -> bool:
    """Prefix equality: a subject-only stamp may be abbreviated to 7+ hex."""
    return a.startswith(b) or b.startswith(a)


def _git_is_behind(running_sha: str, floor_sha: str, repo: Path) -> Optional[bool]:
    if running_sha == floor_sha:
        return False

    verdict, reason = git_predicate(
        repo,
        ["merge-base", "--is-ancestor", running_sha, floor_sha],
        timeout=10,
    )
    if verdict == PROBE_UNKNOWN:
        print(f"skip: _git_is_behind: could not determine ancestry: {reason}", file=sys.stderr)
        return None
    return verdict == PROBE_YES


def _diagnose_indeterminate(floor_sha: str, engine_dir: Path) -> str:
    """Why ancestry failed in `engine_dir` (the ancestry repo): runs only on the
    indeterminate path (at most one spawn).

    Floor present, or the probe itself failing, is a generic git error; floor absent splits
    on whether the clone is shallow.
    """
    verdict, _ = git_predicate(
        engine_dir,
        ["rev-parse", "--verify", "--quiet", f"{floor_sha}^{{commit}}"],
        timeout=10,
    )
    if verdict != PROBE_NO:
        return CAUSE_GIT_ERROR
    from coordinator_core.git.repo_root import _walk_for_repo

    # `engine_dir` may be a subdirectory; checkout_is_shallow reads a checkout root.
    start = Path(engine_dir).resolve()
    found = _walk_for_repo(start)
    shallow = checkout_is_shallow(found[1] if found else start)
    if shallow is None:
        return CAUSE_GIT_ERROR
    return CAUSE_SHALLOW if shallow else CAUSE_FLOOR_ABSENT


_ORIGIN_CANDIDATE_REF = "refs/remotes/origin/candidate"


def _read_origin_candidate(engine_dir: Path) -> Optional[str]:
    """The sha of origin/candidate from the clone's refs files (loose ref, then
    packed-refs); None when the clone is not a plain `.git` directory or neither holds it."""
    git_dir = engine_dir / ".git"
    try:
        loose = git_dir / _ORIGIN_CANDIDATE_REF
        if loose.is_file():
            value = loose.read_text(encoding="utf-8").strip()
            return value or None
        packed = git_dir / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                sha, _, name = line.partition(" ")
                if name.strip() == _ORIGIN_CANDIDATE_REF and sha and not sha.startswith(("#", "^")):
                    return sha
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _merge_parent_is(head, candidate: str, engine_dir: Path) -> bool:
    """True when HEAD is an unstamped merge of `candidate` over a same-tree stamped parent.

    Installed main is a merge of candidate, so the merge HEAD itself never equals
    origin/candidate. In-process object read: no spawn.
    """
    if head.basis != "merge-parent" or head.engine_head is None:
        return False
    from coordinator_core.git.git_state import read_commit

    info = read_commit(engine_dir, head.engine_head)
    return info is not None and any(_same_commit(p, candidate) for p in info.parents)


def _mirror_only_verdict(head, floor: str, engine_dir: Path) -> dict:
    """Verdict for a mirror with no registered source tree, from the clone's own refs.

    Floor ancestry needs agent-klabauter history this box lacks, so a stamped HEAD that is the
    last-fetched published head is `current` (floor unchecked, said so) and any other
    stamped HEAD is `unverifiable_here`. Unreadable refs return an
    `indeterminate` result with cause `refs_unreadable`.
    """
    candidate = _read_origin_candidate(engine_dir)
    if candidate is None or head.engine_head is None:
        return {
            "state": "indeterminate",
            "cause": CAUSE_REFS_UNREADABLE,
            "running_sha": head.sha,
            "floor_sha": floor,
            "reason": "origin/candidate could not be read from the engine clone's refs",
            "notice": (
                "engine version indeterminate — cannot verify freshness. "
                f"The engine's source-head ({head.sha[:12]}) is known, but origin/candidate "
                "is unreadable in the engine clone. Fetch origin in the engine checkout."
            ),
        }
    if _same_commit(head.engine_head, candidate) or _merge_parent_is(head, candidate, engine_dir):
        return {
            "state": "current",
            "running_sha": head.sha,
            "floor_sha": floor,
            "floor_checked": False,
            "reason": "engine clone HEAD is the last-fetched origin/candidate; floor ancestry needs agent-klabauter history, absent on this box",
        }
    return {
        "state": "unverifiable_here",
        "cause": CAUSE_SOURCE_HISTORY_UNAVAILABLE,
        "running_sha": head.sha,
        "floor_sha": floor,
        "reason": "engine clone HEAD differs from origin/candidate and no agent-klabauter source tree is registered",
        "notice": (
            f"engine freshness unverifiable here — the engine clone HEAD ({head.engine_head[:12]}) "
            f"is not origin/candidate ({candidate[:12]}) and floor ancestry needs the agent-klabauter "
            "source history. Pull the engine checkout to origin/candidate."
        ),
    }


def probe_engine_drift(engine_dir: Optional[Path] = None) -> dict:
    """Probe the engine at `engine_dir` (default: the running engine's own checkout).

    `running_sha` is `engine_identity(...).sha` (the published `_engine_stamp` sha when
    stamped, else the source head). The source-head resolution still picks the ancestry
    repo (the engine repo for a source tree; engine_root.engine_source_root() for a
    mirror, None when unregistered); classify_drift() makes the three-state decision.
    Adds `basis` (the identity's), `source_head` (lag beside `running_sha`) and `engine_head`.
    """
    from coordinator_core.engine_root import engine_source_root

    engine_dir = engine_dir if engine_dir is not None else Path(__file__).resolve().parents[2]
    ident = engine_identity(engine_dir)
    head = resolve_engine_source_head(engine_dir)._replace(sha=ident.sha)
    floor = MIN_KNOWN_GOOD_SHA
    # Every basis but "source-tree" is a published mirror, whose history is not agent-klabauter's.
    mirror = head.basis != "source-tree"

    repo: Optional[Path]
    if mirror:
        source = engine_source_root() if head.sha is not None else None
        repo = Path(source) if source else None
    else:
        repo = engine_dir

    def is_behind(running: str, floor_sha: str) -> Optional[bool]:
        if _same_commit(running, floor_sha):
            return False
        if repo is None:
            return None
        return _git_is_behind(running, floor_sha, repo)

    def diagnose(floor_sha: str) -> str:
        if repo is None:
            return CAUSE_SOURCE_HISTORY_UNAVAILABLE
        return _diagnose_indeterminate(floor_sha, repo)

    result = None
    if mirror and repo is None and head.sha is not None and not _same_commit(head.sha, floor):
        result = _mirror_only_verdict(head, floor, engine_dir)
    if result is None:
        result = classify_drift(
            head.sha, floor, is_behind, diagnose,
            unresolved_cause=CAUSE_MIRROR_UNSTAMPED if mirror else None,
        )
    result["basis"] = ident.basis
    result["source_head"] = ident.source_head
    result["engine_head"] = head.engine_head
    return result


@register_op("engine.drift")
def _engine_drift(params: dict, repo_root=None) -> dict:
    """JSON-RPC 'engine.drift' handler — probe the running engine's freshness.

    Params: none consumed (no engine_dir over RPC).
    repo_root: unused — this op inspects the engine's OWN checkout (Path(__file__)),
    not the caller's repo.

    Returns probe_engine_drift()'s result: state, running_sha (the engine identity
    checked), floor_sha, basis, source_head, engine_head, plus offer/notice/cause per state.
    """
    result = probe_engine_drift()
    from coordinator_core import agy_grant_guard

    marker = agy_grant_guard.read_marker()
    if marker:
        result = {**result, "agy_grant_tamper": marker}
    return result
