"""Attest a finished reviewer dispatch: write the sidecar the close gate's readers already read.

``attest_dispatch`` is for the process that ran the reviewer and saw it finish. The sidecar carries a
``review_receipt`` stamped at the reviewer's start (a commit made during the review is not credited)
and a ``review_completion`` stamped at its end, spliced by ``provision_report`` so
``review_trail.receipt_credit`` and ``workstream_complete._compute_review_receipt_gate`` need no change.

Negative-spec:
    - No receipt for an agent type outside ``CLOSE_RECEIPT_REVIEWERS``, an ill-formed session id, an
      unreadable timestamp, or a body with no authored content.
    - Never overwrites: a second attestation of the same ``agent_id`` returns ``None``.
    - No CLI and no op: a receipt written by hand attests nothing.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

#: ``agent_id`` becomes a filename component, so it is held to a conservative shape.
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def attest_dispatch(
    repo_root: str | os.PathLike,
    *,
    session_id: str,
    agent_id: str,
    agent_type: str,
    started_at: str,
    finished_at: str,
    body: str,
) -> Optional[str]:
    """Write the attested review sidecar and return its path, or ``None`` when nothing may be attested.

    ``session_id`` is the parent session the review serves; ``started_at``/``finished_at`` are ISO-8601
    timestamps of the reviewer run (naive reads as UTC, ``finished_at`` not before ``started_at``);
    ``body`` is the reviewer's verdict and findings and must hold authored content. The file lands
    under ``<machinery share root>/<session_id>/`` and is created exclusively; it is never rewritten.
    """
    from coordinator_core.review_trail.receipt_credit import _parse_timestamp
    from coordinator_core.reviewer_vocabulary import CLOSE_RECEIPT_REVIEWERS, bare_agent_type
    from coordinator_core.session.machinery_paths import safe_session_id, share_dir
    from coordinator_core.subagent_sandbox import provision_report as pr
    from coordinator_core.subagent_sandbox.detect_unfilled_sidecar import is_unfilled_body

    if not safe_session_id(session_id) or not isinstance(agent_id, str) or not _AGENT_ID_RE.match(agent_id):
        return None
    bare = bare_agent_type(agent_type)
    if bare not in CLOSE_RECEIPT_REVIEWERS or not isinstance(body, str) or not body.strip():
        return None
    start = _parse_timestamp(started_at)
    end = _parse_timestamp(finished_at)
    if start is None or end is None or end < start:
        return None

    header = (
        "---\n"
        "status: complete\n"
        f"agent_type: {pr._yaml_quoted_scalar(agent_type)}\n"
        f"spawned_at: {pr._yaml_quoted_scalar(started_at)}\n"
        f"lead_session_id: {pr._yaml_quoted_scalar(session_id)}\n"
        "---\n\n"
    )
    header = pr._splice_review_receipt(header, session_id, agent_id, agent_type, started_at)
    header = pr._splice_review_completion(header, session_id, agent_id, agent_type, finished_at)
    text = f"{header}## Run Report\n\n{body.strip()}\n"
    if not _has_both_blocks(header) or is_unfilled_body(text):
        return None

    directory = Path(share_dir(os.fspath(repo_root), session_id))
    path = directory / f"{bare}.{agent_id}.md"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    except OSError:
        return None
    return str(path)


def _has_both_blocks(text: str) -> bool:
    return text.count("\nreview_receipt:\n") == 1 and text.count("\nreview_completion:\n") == 1
