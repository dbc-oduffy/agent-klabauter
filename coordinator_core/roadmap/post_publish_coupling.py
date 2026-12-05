"""Plan-gate coupling check: a pre-land row must not be gated on a post-publish witness."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Set

#: Kind carried by every finding ``coupling_findings`` returns.
KIND = "pre-land-gated-on-post-publish-witness"

_POST_PUBLISH_RE = re.compile(r"\b(?:after\s+publish|post-publish|installed\s+(?:witness|copy|build))\b", re.IGNORECASE)


def _is_em_row(row: Dict[str, Any]) -> bool:
    return row.get("em_run") is True or row.get("performer") == "em"


def _is_open(row: Dict[str, Any]) -> bool:
    return row.get("disposition", "open") == "open"


def _is_post_publish(row: Dict[str, Any]) -> bool:
    if not _is_em_row(row):
        return False
    text = " ".join(str(row.get(key) or "") for key in ("title", "body", "acceptance"))
    return _POST_PUBLISH_RE.search(text) is not None


def _edge_ids(row: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    edges = row.get("depends_on")
    for edge in edges if isinstance(edges, list) else []:
        target = edge.get("chunk") if isinstance(edge, dict) else edge
        if isinstance(target, str) and target:
            out.append(target)
    return out


def _reaches_post_publish(
    row_id: str, by_id: Dict[str, Dict[str, Any]], post: Set[str]
) -> Optional[str]:
    seen: Set[str] = set()
    stack = list(_edge_ids(by_id[row_id]))
    while stack:
        cur = stack.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        if cur in post:
            return cur
        if cur in by_id:
            stack.extend(_edge_ids(by_id[cur]))
    return None


def coupling_findings(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    """Findings for each open non-em row whose ``depends_on`` reaches (transitively) a
    post-publish em row, or whose ``acceptance`` names one by id. Pure: reads only ``rows``."""
    dict_rows = [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)]
    by_id = {r["id"]: r for r in dict_rows}
    post = {r["id"] for r in dict_rows if _is_post_publish(r)}
    if not post:
        return []
    findings: List[Dict[str, Any]] = []
    for row in dict_rows:
        if _is_em_row(row) or not _is_open(row):
            continue
        witness = _reaches_post_publish(row["id"], by_id, post)
        if witness is None:
            acceptance = str(row.get("acceptance") or "")
            witness = next(
                (p for p in sorted(post) if re.search(rf"(?<![\w-]){re.escape(p)}(?![\w-])", acceptance)),
                None,
            )
        if witness is None:
            continue
        findings.append({
            "kind": KIND,
            "row": row["id"],
            "witness": witness,
            "message": (
                f"pre-land row {row['id']} is gated on post-publish witness row {witness}, "
                f"which can only be produced after publish; move the witness check onto {witness} "
                f"and drop the {row['id']} -> {witness} dependency"
            ),
        })
    return findings
