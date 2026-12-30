"""worktree_isolation_strip -- shared library, NOT a registered hook.

Ported from coordinator-content-repo `coordinator/hooks/scripts/_worktree_isolation_strip.py`
per docs/plans/2026-09-18-doe-holds-no-scripts.md chunk W4-C4.

Single-emitter fix (2026-07-31): `strip-worktree-isolation.py` and
`enforce-agent-dispatch-mode.py` used to independently build their own
`hookSpecificOutput.updatedInput` from a full copy of the same `tool_input`
on overlapping PreToolUse matchers (`Agent|Workflow` and `Agent`
respectively). Claude Code runs same-event hooks in parallel with undefined
completion order, and `updatedInput` is last-writer-wins -- so on an `Agent`
dispatch carrying BOTH `isolation: "worktree"` AND a mode-elevation/sidecar/
role-framing trigger, exactly one hook's rewrite silently clobbered the
other's (confirmed live on harness 2.1.220; see
`docs/plans/2026-07-31-agent-updated-input-single-emitter.md` -- or the
dispatch brief that fixed this, if that plan was never written).

Fix shape: the worktree-isolation-strip COMPUTATION (this module) is now
shared, pure, and side-effect-free (no stdout, no sys.exit). The only two
callers that may EMIT `updatedInput` for a tool_name are:
  - `enforce-agent-dispatch-mode.py` for `Agent` -- folds this module's
    result into its own single merged `updatedInput` (mode elevation +
    sidecar + contract-blocks + role-framing + worktree-strip, all layered
    onto ONE `merged` dict, ONE emission site).
  - `strip-worktree-isolation.py` for `Workflow` -- `Workflow`'s tool_input
    has no `prompt` key (it carries `script`/`scriptPath`), so it cannot
    share `enforce-agent-dispatch-mode.py`'s Agent-only emit path; it stays
    its own hook, scoped to `Workflow` only, importing this module instead
    of re-implementing the strip.

Neither caller re-implements the key removal -- both import `compute_strip`
from here. This is the "one function, one module" shape: two matchers still
need the computation, but the merge-and-emit path per matcher exists exactly
once.

Only the literal value "worktree" is banned. `isolation: "remote"` (and any
other value) is a legitimate, unrelated isolation mode and passes through
byte-identical -- `compute_strip` returns `None` for it, same as when no
`isolation` key is present at all.

Nothing lifts the ban: no marker file, no environment variable. A file an agent can `touch` and a
variable it can set are both reachable from the call this module binds.

Both callers remain responsible for their own stdin/JSON/tool_name/
tool_input validation; this module only computes the strip once the caller
has already established `tool_input` is a dict.
"""

from __future__ import annotations

from typing import Optional

_STRIP_NOTE = (
    "[worktree guard] isolation: \"worktree\" stripped -- per-dispatch "
    "worktrees are banned (shared-tree discipline); dispatch proceeds "
    "without it."
)


def compute_strip(tool_input: dict) -> Optional[tuple[dict, str]]:
    if tool_input.get("isolation") != "worktree":
        return None
    merged = dict(tool_input)
    del merged["isolation"]
    return merged, _STRIP_NOTE
