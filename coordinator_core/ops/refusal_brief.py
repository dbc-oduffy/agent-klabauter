"""Project an engine refusal or halt reply to `{refused, fact, next, record}` (plus `committed`, `sha` when it landed) under `CEILING_BYTES`.

Pure and read-only: the full reply stays with the engine-internal consumers; this is the reader-facing cut.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from coordinator_core.session import record_homes

CEILING_BYTES = 400
_FACT_KEYS = ("fact", "reason", "detail", "error")
_NEXT_BUDGET = 200
_FACT_FLOOR = 90  # invariant: a long next step never squeezes the fact out
_RECORD_BUDGET = 90
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def size(obj: Any) -> int:
    """UTF-8 byte length of `obj` serialised compactly: the measure `CEILING_BYTES` bounds."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0].strip()


def _fit(text: str, budget: int) -> str:
    """`text` cut to at most `budget` JSON-serialised bytes: at a whole sentence when one fits, else at a word with an ellipsis."""
    def cost(s: str) -> int:
        return size(s) - 2

    if cost(text) <= budget:
        return text
    best = ""
    for match in _SENTENCE_END.finditer(text):
        head = text[: match.start()]
        if cost(head) > budget:
            break
        best = head
    if best:
        return best
    ellipsis = "…"
    room = budget - cost(ellipsis)
    cut = text[: max(room, 0)]
    while cost(cut) > room and cut:
        cut = cut[:-1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + ellipsis if cut else ""


fit = _fit


def _first_sentence(text: str) -> str:
    line = _first_line(text)
    match = _SENTENCE_END.search(line)
    return line[: match.start()] if match else line


def _refused(reply: dict) -> Optional[str]:
    halted_by = reply.get("halted_by")
    for value in (reply.get("refused"), reply.get("halted"), halted_by.get("halted") if isinstance(halted_by, dict) else None):
        if (text := _str(value)) is not None:
            return text
    fired = reply.get("fire")
    if isinstance(fired, dict) and (text := _str(fired.get("refused"))) is not None:
        return text
    if _str(reply.get("fire_error")) is not None:
        return "fire-error"
    return None


def _fact(reply: dict) -> str:
    halted_by = reply.get("halted_by")
    for source in (reply, halted_by if isinstance(halted_by, dict) else {}):
        for key in _FACT_KEYS:
            if (text := _str(source.get(key))) is not None:
                return _first_line(text)
    fired = reply.get("fire")
    for text in (_str(reply.get("fire_error")), _str(fired.get("reason")) if isinstance(fired, dict) else None):
        if text is not None:
            return _first_line(text)
    return f"halted {_refused(reply)}; the reply gave no reason" if _refused(reply) else ""


def stated_next(source: dict) -> Optional[tuple[str, bool]]:
    """`(text, is_call)` for the next action `source` names under `next`, else `next_action`, else None.

    Either key holds text (`is_call` False) or a dict carrying `call` or `fire` (True). A typed ``{"none": why}``
    names no action.
    """
    for key in ("next", "next_action"):
        action = source.get(key)
        if isinstance(action, dict):
            if (call := _str(action.get("call")) or _str(action.get("fire"))) is not None:
                return call, True
        elif (text := _str(action)) is not None:
            return text, False
    return None


def _next(reply: dict) -> Optional[str]:
    halted_by = reply.get("halted_by")
    for source in (reply, halted_by if isinstance(halted_by, dict) else {}):
        split = source.get("split")
        if isinstance(split, dict) and (parent_id := _str(split.get("parent_id"))) is not None:
            return f"dispatch.fire_next_sibling {json.dumps({'parent_id': parent_id}, separators=(',', ':'))}"
    sources = (reply, halted_by if isinstance(halted_by, dict) else {})
    for source in sources:
        if (found := stated_next(source)) is not None:
            text, is_call = found
            return _first_line(text) if is_call else _first_sentence(text)
    for source in sources:
        stated = source.get("next")
        if isinstance(stated, dict) and (why := _str(stated.get("none"))) is not None:
            return f"none: {_first_line(why)}"
    return None


def _record(reply: dict, record: Optional[str]) -> Optional[str]:
    if _str(record) is not None:
        return record
    halted_by = reply.get("halted_by")
    for source in (reply, halted_by if isinstance(halted_by, dict) else {}):
        for key in ("accountable_run", "run_id"):
            if (run_id := _str(source.get(key))) is not None:
                return f"{record_homes.home_rel('warp')}/{run_id}"
    return None


def brief(reply: dict, record: str | None = None) -> dict | None:
    """`{refused, fact, next, record}` for a refusal or halt `reply`, else None.

    A reply is a refusal when `refused`, `halted`, `halted_by.halted` or `fire.refused` is a non-empty string, or
    `fire_error` is non-empty; a list-valued `refused` (batch ops) is a result and yields None, and so does an
    `ok: true` `workflow.cancel` reply, whose `halted` names what the caller asked for. The result serialises to at most `CEILING_BYTES`.
    `fact` is never empty. A reply that landed a commit before it halted also carries `committed` and `sha`.
    """
    if not isinstance(reply, dict) or (refused := _refused(reply)) is None:
        return None
    if reply.get("ok") is True and refused == "cancelled" and "already_cancelled" in reply:
        return None
    nxt = _next(reply)
    path = _record(reply, record)
    out = {
        "refused": _fit(refused, 60),
        "fact": "",
        "next": None,
        "record": _fit(path, _RECORD_BUDGET) if path is not None else None,
    }
    if reply.get("committed") is True:
        out["committed"] = True
        if (sha := _str(reply.get("sha"))) is not None:
            out["sha"] = _fit(sha, 40)
    if nxt is not None:
        out["next"] = _fit(nxt, min(_NEXT_BUDGET, CEILING_BYTES - size(out) - _FACT_FLOOR))
    out["fact"] = _fit(_fact(reply), CEILING_BYTES - size(out))
    return out
