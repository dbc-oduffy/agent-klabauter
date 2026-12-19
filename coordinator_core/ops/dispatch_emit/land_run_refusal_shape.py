"""Normalise a ``dispatch.land_run`` reply so a refusal or halt always names its fact and its next."""

from __future__ import annotations


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _halted_by(source: object) -> dict:
    halted_by = source.get("halted_by") if isinstance(source, dict) else None
    return halted_by if isinstance(halted_by, dict) else {}


def _next_text(action: object) -> str:
    if isinstance(action, dict):
        return _text(action.get("call"))
    return _text(action)


def ensure_fact_and_next(reply: dict, params: dict | None = None) -> dict:
    """Return `reply` with a non-empty `fact` and a `next` (a string, or a typed ``{"none": why}``) when its
    `refused` or `halted` is a non-empty string; any other reply is returned unchanged.

    `fact` falls back through reply reason / detail / error, then `halted_by.reason` of the reply and of
    `params` (the caller's halt record), then a typed no-cause text. `next` falls back to the `next_action`
    of the reply or of `halted_by` (a dict action yields its `call` string; an empty `call` falls through to the typed none).
    """
    if not isinstance(reply, dict):
        return reply
    kind_key = next((k for k in ("refused", "halted") if _text(reply.get(k))), None)
    if kind_key is None:
        return reply
    kind = _text(reply[kind_key])
    out = dict(reply)

    if not _text(out.get("fact")):
        fact = ""
        for key in ("reason", "detail", "error"):
            fact = _text(reply.get(key))
            if fact:
                break
        if not fact:
            for src in (_halted_by(reply), _halted_by(params)):
                fact = _text(src.get("reason"))
                if fact:
                    break
        out["fact"] = fact or f"dispatch.land_run {kind_key}={kind} recorded no cause"

    nxt = out.get("next")
    if not ((isinstance(nxt, str) and nxt.strip()) or (isinstance(nxt, dict) and _text(nxt.get("none")))):
        text = ""
        for src in (reply, _halted_by(reply), _halted_by(params)):
            text = _next_text(src.get("next_action"))
            if text:
                break
        out["next"] = text or {"none": f"dispatch.land_run recorded no next action for {kind_key}={kind}"}
    return out
