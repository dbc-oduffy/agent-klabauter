"""Normalise a ``dispatch.land_run`` reply so a refusal or halt always names its fact and its next."""

from __future__ import annotations

from coordinator_core.ops.refusal_brief import stated_next


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _halted_by(source: object) -> dict:
    halted_by = source.get("halted_by") if isinstance(source, dict) else None
    return halted_by if isinstance(halted_by, dict) else {}


def ensure_fact_and_next(reply: dict, params: dict | None = None) -> dict:
    """Return `reply` with a non-empty `fact` and a `next` when its `refused` or `halted` is a non-empty
    string; any other reply is returned unchanged.

    `fact` falls back through reply reason / detail / error, then `halted_by.reason` of the reply and of
    `params` (the caller's halt record), then a typed no-cause text. A reply's own `next` naming an action
    (a string, or a dict with `call` or `fire`) is kept. Otherwise `next` becomes the first action text that
    `stated_next` finds on the reply, its `halted_by`, then the caller's `halted_by`. With none anywhere the
    reply's own non-empty `next` is kept, else `next` is a typed ``{"none": why}``.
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

    own = out.get("next")
    if stated_next({"next": own}) is not None:
        return out
    for src in (reply, _halted_by(reply), _halted_by(params)):
        if (found := stated_next(src)) is not None:
            out["next"] = found[0]
            return out
    if not (_text(own) or (isinstance(own, dict) and own)):
        out["next"] = {"none": f"dispatch.land_run recorded no next action for {kind_key}={kind}"}
    return out
