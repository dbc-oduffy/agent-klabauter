"""
coordinator_core.session.stale_claims — FACTS-only stale-claim-handoff enumerator.

Purpose: enumerate live ``state/handoffs/*.md`` entries whose recorded claimer
session is NOT live, per ``coordinator_core.session.liveness.session_live`` (the
single shared liveness key — see that module's docstring). This exists to give
DoE's ``workstream-complete`` Step 0 crash-recovery detector a FACTS answer it
can key its own chain-terminal decision on, without duplicating agent-klabauter's
liveness logic into a bash re-implementation (see
``cross-repo/inbox/2026-07-23-agent-klabauter-em-wsc-step0-fails-open-crash-recovery.md``).

This is a PURE IN-PROCESS LIBRARY, not an IPC op — mirrors
``coordinator_core.session.claims`` / ``coordinator_core.session.liveness``'s
own "not an IPC op" posture (neither is in ``coordinator_core/_registry_map.py``
or ``op_scopes.py``). Consumed by ``coordinator/bin/session-claim-cli``'s
``list-stale-claim-handoffs`` subcommand, itself a direct-import CLI trampoline
(template-variant #1, no ``cc_invoke``/IPC hop) — same shape as that CLI's
existing ``claim-artifact`` family.

BOUNDARY — load-bearing, read before touching this file: this module reports
FACTS ONLY and makes NO disposition decision. It does not decide chain-terminal,
does not rank candidates, does not guess which baton a session is "continuing",
and MUST NEVER mutate a handoff or any other artifact. Agent-klabauter owns the liveness
MECHANISM; DoE owns the POLICY that consumes it (their Step 0 detector). Do NOT
add a "resolve my baton" / "pick the winner" convenience here — that is the
exact boundary violation this module exists to prevent. A future caller that
wants a disposition decision belongs on DoE's side of the fence, reading this
module's output as one input among several.

Claimer resolution is ledger-first (C5, 2026-08-07) via
``coordinator_core.claim_state.resolve_claim_state`` — the ledger
(``<session hub>/handoff-claims/``, branch-independent)
wins over the tracked-frontmatter mirror whenever it holds a live claim, so a
handoff whose mirror reverted to ``status: open`` on a branch switch (while
the ledger still holds the claim) is no longer silently excluded from this
enumerator's output. ``resolve_claim_state`` itself stays DR-084 dual-tolerant
on the mirror side (``claimed_by`` canonical, ``consumed_by`` legacy fallback,
``claimed_by``-wins-on-both-present) — see that module's own docstring.

Mirror claimers are read through ``handoff_claim_index`` (signature-revalidated); only
ledger-named handoffs go through ``resolve_claim_state`` on every call.

Spec backlink: cross-repo/inbox/2026-07-23-agent-klabauter-em-wsc-step0-fails-open-crash-recovery.md
Spec backlink: pln-claim-state-make-the-ledger-th-6641e3
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List, NamedTuple, Optional, Set

from coordinator_core.claim_state import handoff_claim_dir, resolve_claim_state
from coordinator_core.lifecycle import git_common_dir
from coordinator_core.ops.fleet._common import collect_live_handoff_paths
from coordinator_core.session import handoff_claim_index, record_homes
from coordinator_core.session.liveness import session_live
from coordinator_core import request_cwd


class StaleClaimHandoff(NamedTuple):

    path: str
    claimer_sid: str


def _claimer_sid(handoff_path: str, repo_root: Optional[str] = None) -> str:
    state = resolve_claim_state(handoff_path, repo_root=repo_root)
    return state.holder or ""


def _ledger_names(common_dir: Optional[Path]) -> Set[str]:
    """Names of handoffs with a claim-ledger entry; empty set when the ledger dir is unreadable.

    The ``Path("_")`` argument is a placeholder: only ``.parent`` (the ledger dir) is used.
    """
    if common_dir is None:
        return set()
    try:
        ledger_dir = handoff_claim_dir(common_dir, Path("_")).parent
        with os.scandir(ledger_dir) as it:
            return {entry.name for entry in it}
    except OSError:
        return set()


def list_stale_claim_handoffs(repo_root: Optional[str] = None) -> List[StaleClaimHandoff]:
    """Enumerate live handoffs claimed by a session that is NOT live.

    ``repo_root``: the repo whose ``state/handoffs/`` to scan — defaults to
    the current working directory when absent/empty (mirrors
    ``coordinator_core.session.claims.claim_artifact``'s own ``""``-means-cwd
    convention). Also passed as the ``cwd`` argument to ``session_live`` so the
    liveness lookup resolves the SAME repo's session hub, not the process's
    ambient cwd.

    Read-only: never mutates a handoff or any other artifact (see module
    docstring's BOUNDARY note). An unclaimed (open) handoff — no
    ``claimed_by``/``consumed_by`` at all — is silently excluded; it has no
    claimer to ask liveness about. A permission-denied ``state/handoffs/``
    scan degrades to an empty result (mirrors
    ``collect_live_handoff_paths``'s own documented OSError-on-scan-failure
    contract; callers get "nothing found" rather than a crash) — this module
    is a best-effort FACTS reporter, not a hard-failing gate.
    """
    root = Path(repo_root).resolve() if repo_root else Path(request_cwd.current())
    cwd_str = str(root)

    stale: List[StaleClaimHandoff] = []
    try:
        handoff_paths = collect_live_handoff_paths(root)
    except OSError:
        return stale

    try:
        common_dir: Optional[Path] = git_common_dir(root)
    except RuntimeError:
        common_dir = None
    ledger = _ledger_names(common_dir)
    mirror = handoff_claim_index.mirror_holders(
        [p for p in handoff_paths if p.name not in ledger],
        handoffs_dir=Path(record_homes.home_dir(str(root), "handoffs")),
        cache_path=handoff_claim_index.cache_path_for(common_dir) if common_dir else None,
    )

    for p in handoff_paths:
        if p.name in ledger:
            sid = _claimer_sid(str(p), repo_root=cwd_str)
        else:
            sid = mirror.get(p) or ""
        if not sid:
            continue
        if not session_live(sid, cwd_str):
            stale.append(StaleClaimHandoff(path=str(p), claimer_sid=sid))
    return stale
