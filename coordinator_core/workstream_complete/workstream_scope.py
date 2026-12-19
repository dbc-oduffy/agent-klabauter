"""Classify the session's own commits by workstream.

`scope_history(history, deliverable_id=, coded_refs=, claimed=)` splits the session's non-merge commits
into own, out of workstream and unattributed, and returns the history filtered to the own set when a
workstream is identified. An unresolved history returns verdict `unresolved` with the history unchanged,
never empty lists that read as "no commits". With no id, no coded ref and no `claimed`, the whole session
stays in scope: verdict `session`, or `ambiguous` when it holds two or more deliverables.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence, Union

from coordinator_core.workstream_complete.session_history import SessionCommit, SessionHistory

_MIN_REF_LEN = 7

VERDICT_SCOPED = "scoped"
VERDICT_SESSION = "session"
VERDICT_AMBIGUOUS = "ambiguous"
VERDICT_UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class WorkstreamScope:
    """`history` is filtered to `own` only when `verdict == "scoped"`; otherwise it is the input, unchanged.

    `own`, `out_of_workstream` and `unattributed` are SessionCommit tuples (merges in none); they are
    empty for `session`, `ambiguous` and `unresolved`. `unknown_claims` are `claimed` refs that matched no
    own commit of the session, or matched more than one.
    """

    history: SessionHistory
    verdict: str
    own: tuple[SessionCommit, ...]
    out_of_workstream: tuple[SessionCommit, ...]
    unattributed: tuple[SessionCommit, ...]
    unknown_claims: tuple[str, ...]


def _match(commits: Sequence[SessionCommit], ref: str) -> list[SessionCommit]:
    ref = ref.strip().lower()
    if len(ref) < _MIN_REF_LEN:
        return []
    return [c for c in commits if c.sha.startswith(ref)]


def _ref_text(ref: Union[str, Sequence[str]]) -> str:
    if isinstance(ref, str):
        return ref
    return str(ref[-1]) if ref else ""


def scope_history(
    history: SessionHistory,
    *,
    deliverable_id: str = "",
    coded_refs: Iterable[Union[str, Sequence[str]]] = (),
    claimed: Optional[Sequence[str]] = None,
) -> WorkstreamScope:
    """Classify `history.own` by workstream; `claimed=None` means `--commits` was not passed.

    `coded_refs` takes shas or `(chunk_id, sha)` pairs; a ref matching nothing, or ambiguously, is
    ignored. A `claimed` ref is matched by prefix of at least 7 characters; a miss goes to
    `unknown_claims`.
    """
    if not history.resolved:
        return WorkstreamScope(history, VERDICT_UNRESOLVED, (), (), (), ())

    candidates = [c for c in history.own if not c.is_merge]
    deliverable_id = (deliverable_id or "").strip()

    named: set[str] = set()
    unknown: list[str] = []
    for ref in claimed or ():
        hits = _match(candidates, str(ref))
        if len(hits) == 1:
            named.add(hits[0].sha)
        else:
            unknown.append(str(ref))
    for raw in coded_refs:
        hits = _match(candidates, _ref_text(raw))
        if len(hits) == 1:
            named.add(hits[0].sha)

    identified = bool(deliverable_id) or claimed is not None or bool(named)
    if not identified:
        ids = {c.deliverable_id for c in candidates if c.deliverable_id}
        verdict = VERDICT_AMBIGUOUS if len(ids) >= 2 else VERDICT_SESSION
        return WorkstreamScope(history, verdict, (), (), (), tuple(unknown))

    own: list[SessionCommit] = []
    out: list[SessionCommit] = []
    unattributed: list[SessionCommit] = []
    for c in candidates:
        if c.sha in named or (deliverable_id and c.deliverable_id == deliverable_id):
            own.append(c)
        elif c.deliverable_id:
            out.append(c)
        else:
            unattributed.append(c)
    scoped = dataclasses.replace(history, workstream_shas=frozenset(c.sha for c in own))
    return WorkstreamScope(scoped, VERDICT_SCOPED, tuple(own), tuple(out), tuple(unattributed), tuple(unknown))
