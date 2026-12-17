"""The test-leg reds a run itself caused, shaped for one in-run worker re-ask."""

from __future__ import annotations

from typing import Iterable, Mapping, Optional

_MESSAGE_CAP = 500


def reask_payload(measured: Mapping, base_red: Iterable[str] = ()) -> Optional[dict]:
    """Return `{"nodes", "detail", "text"}` for failing node ids red neither in `measured["pre_existing"]` nor `base_red`.

    `nodes` keeps `failing` order; `detail` carries each node's `failing_detail` message ("" when absent,
    cut to 500 chars); `text` is the detail as one "node_id: message" line per node. None when no such id."""
    skip = {*(measured.get("pre_existing") or ()), *base_red}
    messages = {d["node_id"]: d.get("message") for d in (measured.get("failing_detail") or ())
                if isinstance(d, Mapping) and isinstance(d.get("node_id"), str)}
    nodes = list(dict.fromkeys(i for i in (measured.get("failing") or ()) if isinstance(i, str) and i not in skip))
    if not nodes:
        return None
    detail = [{"node_id": n, "message": str(messages.get(n) or "")[:_MESSAGE_CAP]} for n in nodes]
    return {"nodes": nodes, "detail": detail, "text": "\n".join(f"{d['node_id']}: {d['message']}" for d in detail)}
