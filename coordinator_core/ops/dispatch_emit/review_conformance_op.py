"""Resolve brief-conformance rows against their bound final-tree verdict."""
from pathlib import Path

from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, verdict_supersession


@register_op("dispatch.review_conformance")
def _handler(params: dict, repo_root: Path | None = None) -> dict:
    """Read-only final-tree decision for brief-conformance rows of a named run."""
    session, record_stem, rows = (params.get(key) for key in ("session_id", "record_stem", "rows"))
    result = {"verified": False}
    if (repo_root is None or not isinstance(session, str) or not safe_id(session)
            or not isinstance(record_stem, str) or not safe_id(record_stem)
            or not record_stem.endswith(".review-wave-bookkeeping")
            or not isinstance(rows, list) or not rows
            or any(not isinstance(row, str) or not row for row in rows)):
        return result
    root = Path(repo_root).resolve()
    share = root / ".coordinator-local" / "subagent-share" / session
    record = share / f"{record_stem}.md"
    if contained_path(record, [root]) != record:
        return result
    fm = verdict_supersession._frontmatter(record) or {}
    stems = fm.get("integrated_from")
    if not isinstance(stems, list):
        return result
    requested = set(rows)
    met, paths = peer_hunk_gate._final_tree_met_rows(root, record.relative_to(root).as_posix(), fm.get("plan_id"))
    if not requested <= met:
        return result
    verified = set()
    for stem in stems:
        if not isinstance(stem, str) or not safe_id(stem):
            return result
        reviewer = share / f"{stem}.md"
        if contained_path(reviewer, [root]) != reviewer:
            return result
        try:
            findings = peer_hunk_gate._unmet_conformance(reviewer.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return result
        for label, named in findings:
            if label not in requested:
                continue
            path = peer_hunk_gate._norm(named)
            if path not in paths or not peer_hunk_gate._edited_since_review(root, fm.get("prep_sidecar"), path):
                return result
            verified.add(label)
    return {"verified": verified == requested}
