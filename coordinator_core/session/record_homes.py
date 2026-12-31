"""The work-record root: one owner for where a work-record kind lives, on
both the write side (a directory join) and the read side (a path pattern).

WHAT THIS IS. The declared set of work-record kinds, which are the first
segments under `state/` (`HOMES`), plus the accessors over it: `home_dir` and
`record_path` on the write side, `home_pattern` on the read side. Nothing
here reads, writes, or interprets a record's contents; this module owns
only WHERE a kind lives and WHETHER a given path is one.

WHY IT EXISTS. The machinery relocation
(`docs/plans/2026-09-02-state-keeps-the-work-not-the-machinery.md`) gave
derived-state buckets a single owner, `session/machinery_paths.py`. The
work-record half of `state/` got no equivalent: a record's home is still a
`"state/<segment>"` literal spelled out at every site that needs one --
271 code-context sites across 119 production files, measured the session
this module was written. A missed WRITER puts a file in the wrong place,
which someone sees. A missed READER returns a well-formed empty answer --
`artifact_owner._SUBAGENT_SHARE_DIR_RE` hard-required the pre-relocation
root and silently reported "no owner" for every post-relocation sidecar
until fixed by hand at `2acd5ca032`. That is the half this module exists
to close: `home_pattern` is the one place a reader asks "is this path a
record of kind X," instead of each reader spelling its own guess.

THE DECLARATION IS CODE, NOT A DATA FILE. The simpler shape -- read
`docs/reference/state-corpus-allowlist.txt` at import and derive `HOMES`
from it -- was considered and rejected on two counts. (1) `session/` is on
the per-turn Stop-family hook path, where `machinery_paths.py`'s own
negative-spec forbids import-time work: a file read per hook invocation,
on a box running ~50 concurrent sessions, is spend against the 500ms
brightline for a value that never changes within a process. (2) It points
the arrow the wrong way -- a module deriving itself from a file that
records where files ended up is descriptive by construction, which is the
exact property this plan exists to remove. `HOMES` is declared here, and
`session/tests/test_record_homes.py` asserts it AGREES with the allowlist
at test time, so a divergence names which side moved instead of one side
silently winning.

`HOMES` was seeded by measuring, not by copying a count out of a plan:
every directory-shaped segment the allowlist names that is also a real
`git`-tracked directory under `state/` at the time this module was
written, EXCLUDING the machinery relocation set
(`state/memo-outbox` and its siblings) that `machinery_paths.py` already
owns and that the allowlist itself deliberately excludes
(`test_machinery_paths.test_every_tracked_state_first_segment_is_on_the_allowlist`'s
own `relocation_set`). A loose top-level file (`cruft-sweep-log.md`, a
dated one-off note) is not a work-record KIND -- there is no directory to
join a basename onto -- so those allowlist lines are not represented here.

WHY `session/` AND NOT SOMEWHERE ELSE. Same reasoning as
`machinery_paths.py`'s own docstring: `session/` is imported by both
`group_em` and `hooks` and imports neither, so homing a path accessor here
never creates a dependency arrow the relocation exists to avoid.

Negative-spec:
    - Owns the write-side join and the read-side pattern. NOT the record
      shapes, NOT which sessions may write a kind, NOT the allowlist file
      itself (read-only from this chunk's Anti-scope -- it sits in a live
      peer plan's scope and is never edited here).
    - Stdlib only, and no import-time work -- same Stop-family-hook
      constraint `machinery_paths.py` states for the same package.
    - Never creates a directory. A caller that writes makes its own, so a
      reader importing this module leaves no trail of empty dirs behind
      (`machinery_paths.py`'s own rule, inherited rather than restated
      differently).
    - `home_pattern` matches EITHER root (`state/` and
      `.coordinator-local/`) rather than only the current one. No work
      record has moved -- Out of scope, this plan's own text: "nothing on
      disk shifts" -- but the read side exists precisely so the next
      relocation does not repeat `2acd5ca032`'s silent-empty-answer
      failure, and a pattern that only accepts today's root would recreate
      the defect this module exists to close the day a home actually
      moves.
"""

from __future__ import annotations

import datetime
import os
import re
from functools import lru_cache
from typing import Pattern

HOMES = frozenset({
    "apm-rulings",
    "audits",
    "backlog-pass",
    "backlogs",
    "baselines",
    "bash-guards",
    "bug-backlog",
    "bug-queue",
    "capabilities",
    "completion-receipts",
    "cross-repo",
    "cross-repo-commitments",
    "cross-repo-declarations",
    "cross-repo-outbound",
    "debt-backlog",
    "delivery-verdicts",
    "distillation-log",
    "fact-contract-gate",
    "falsifiers",
    "generator-provenance",
    "goal-blitz",
    "goals",
    "handoffs",
    "health",
    "improvement-queue",
    "initiatives",
    "lessons",
    "measurements",
    "memos",
    "mise-inventory",
    "mise-workflows",
    "owed-legs",
    "parked",
    "pending-patches",
    "plan-blitz",
    "pm-flags",
    "pm-rulings",
    "post-run",
    "problems",
    "queue-grind",
    "records",
    "recovery",
    "red-baseline-2026-07-20",
    "red-set",
    "release",
    "research",
    "review-claims",
    "review-findings",
    "review-sidecars",
    "review-slices",
    "reviews",
    "roadmap",
    "rulings",
    "run-evidence",
    "run-watermarks",
    "sizings",
    "spawn-deletions",
    "spend",
    "stand-downs",
    "strategic",
    "superseding-reviews",
    "symbol-knowledge",
    "tasks",
    "test-lists",
    "test-red",
    "test-tiers",
    "tests",
    "warm",
    "warp",
    "wave-maps",
    "week-changelog",
    "workstreams",
})


def _declared(kind: str) -> str:
    if kind not in HOMES:
        raise KeyError(kind)
    return kind


def home_dir(repo_root: str, kind: str) -> str:
    return os.path.join(repo_root, "state", _declared(kind))


def home_rel(kind: str) -> str:
    """Repo-relative POSIX home (`state/<kind>`) for globs and key-prefix
    matching against forward-slash repo keys; `home_dir` would emit `\\` on
    Windows and never match those keys."""
    return f"state/{_declared(kind)}"


def record_path(repo_root: str, kind: str, basename: str) -> str:
    """Path of a record of `kind`. For a month-sharded kind with a real
    `repo_root`: the existing path (flat or sharded), else the REDIRECTS target,
    else the `<YYYY-MM>/` shard (today's month for an undated name). An empty
    `repo_root` (a repo-relative string for an existing record) has nothing to
    stat and keeps the flat join.
    """
    if repo_root:
        from coordinator_core.session import output_tree_layout as layout

        tree = f"state/{_declared(kind)}"
        if layout.tree_disposition(tree)[0] == layout.SHARD_MONTH:
            entry = basename.replace("\\", "/")
            rel = layout.locate(repo_root, f"{tree}/{entry}")
            if (
                rel == f"{tree}/{entry}"
                and not layout.is_month_dir(entry.partition("/")[0])
                and not os.path.exists(os.path.join(repo_root, rel))
            ):
                rel = layout.write_rel(tree, entry, datetime.date.today())
            return os.path.join(repo_root, rel)
    return os.path.join(home_dir(repo_root, kind), basename)


@lru_cache(maxsize=None)
def home_pattern(kind: str) -> Pattern[str]:
    """Compiled pattern matching a path of `kind` under EITHER root
    (`state/` or `.coordinator-local/`), accepting `/` and `\\` alike
    regardless of host OS.

    Precedent: `artifact_owner._SUBAGENT_SHARE_DIR_RE` and
    `artifact_owner._basename_cross_platform` already state and accept
    this same tradeoff -- a genuine POSIX filename containing a literal
    backslash byte would split on it too. This module's record-kind
    universe (machine-authored directory segments, never a filename) never
    contains one, so the tradeoff is inherited unchanged rather than
    rediscovered.

    Raises `KeyError` for an undeclared kind, same as `home_dir`.
    """
    segment = _declared(kind)
    return re.compile(
        r"(?:^|[/\\])(?:state|\.coordinator-local)[/\\]"
        + re.escape(segment)
        + r"(?:[/\\](?:[0-9]{4}-[0-9]{2}[/\\])?|$)"
    )


SIZING_PATH_RE = re.compile(r"^state/sizings/(?:[0-9]{4}-[0-9]{2}/)?[^/]+\.ya?ml$")
"""Repo-relative, forward-slash sizing path: flat `state/sizings/<name>.yaml`
or one `<YYYY-MM>/` shard level. Forward-slash input only; call
`is_sizing_path` to accept `\\` separators."""

_SIZING_PATH_ANYWHERE_RE = re.compile(
    r"(?:^|/)state/sizings/(?:[0-9]{4}-[0-9]{2}/)?[^/]+\.ya?ml$", re.IGNORECASE
)


def is_sizing_path(path: str, *, anywhere: bool = False) -> bool:
    """True when `path` is a sizing record in the flat or month-directory
    layout. `\\` is read as `/`. Default is anchored at the repo-relative
    `state/sizings/` and case-sensitive; `anywhere=True` also accepts an
    absolute path (a `state/sizings/` preceded by `/`) and any letter case."""
    norm = path.replace("\\", "/")
    if anywhere:
        return _SIZING_PATH_ANYWHERE_RE.search(norm) is not None
    return SIZING_PATH_RE.match(norm) is not None
