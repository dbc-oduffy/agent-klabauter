"""XL/XXL planning-ceremony cut: tier overrides, once-per-run checkers, a staff-eng round cap and the JS shadow that applies them."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import emit as _emit
from coordinator_core.ops.dispatch_emit.small_ask_lane import S_PLAN_AUTHOR_MODEL

#: T-shirts the cut applies to; every other tier sees the inner agent unchanged.
XL_TSHIRTS = ("XL", "XXL")

#: Model per agent type on an XL/XXL run; each is strictly cheaper than the type's pin.
XL_TIER_OVERRIDES = {
    "coordinator:plan-author": S_PLAN_AUTHOR_MODEL,
    "coordinator:overengineering-reviewer": "sonnet",
}

#: Ask-level plan-author labels that keep the Opus pin (a re-plan after a failed review or ledger check).
OPUS_REPLAN_LABELS = (
    "plan-revise",
    "ledger-replan",
    "ledger-late",
    "writes-replan",
    "apply-rulings",
    "pull-split",
    "plan-apply-last-round",
)

#: Checker types that run once per run; the value is the label prefix of the initial check.
#: A `premise-recheck:` call after a plan revision is not that prefix and always reaches the agent.
ONCE_PER_RUN_LABEL_PREFIX = {
    "coordinator:premise-checker": "premise:",
    "coordinator:prior-art-checker": "prior-art:",
}
ONCE_PER_RUN_TYPES = tuple(ONCE_PER_RUN_LABEL_PREFIX)

#: Review rounds one baton gets from the staff-eng reviewer.
STAFF_ENG_ROUND_CAP = 1
STAFF_ENG_TYPE = "coordinator:staff-eng"
_STAFF_ENG_LABEL_PREFIX = "review:"

for _type, _model in XL_TIER_OVERRIDES.items():
    if not _emit.strictly_cheaper_model(_model, _emit._AGENT_MODELS.get(_type)):
        raise ImportError(f"xl_ceremony override {_model!r} is not strictly cheaper than the pin of {_type!r}")
if _emit._AGENT_MODELS.get(STAFF_ENG_TYPE) != "opus":
    raise ImportError(f"{STAFF_ENG_TYPE!r} must keep its opus pin on an XL run")


def agent_shadow_js(inner: str) -> str:
    """JS expression `(p, o) => ...` wrapping the agent function expression `inner` with the XL cut.

    Precondition: a script-level `_xlLegs` array and `_gate` exist at call time. State lives on
    `_xlLegs._s`, so the memo and the staff-eng count span every plan-blitz call of the run. Below
    XL/XXL the arrow is `inner` unchanged. Each call that reaches `inner` is pushed to `_xlLegs` as
    `{agentType, model, label}`; a memoised or capped call returns the earlier promise and is not.
    """
    j = json.dumps
    replan = "|".join(OPUS_REPLAN_LABELS)
    return (
        "((a) => (p, o) => { "
        "const t = String(_gate?.tshirt ?? '').toUpperCase(); "
        f"if (!{j(list(XL_TSHIRTS))}.includes(t)) return a(p, o); "
        "const k = o?.agentType, l = String(o?.label ?? ''), s = (_xlLegs._s ??= {}); "
        f"const m = {j(XL_TIER_OVERRIDES)}[k]; "
        f"if (m && !/^(?:{replan})(?::|$)/.test(l)) o = {{ ...o, model: m }}; "
        f"const u = {j(ONCE_PER_RUN_LABEL_PREFIX)}[k]; "
        "if (u && l.startsWith(u) && s[k]) return s[k]; "
        "let e; "
        f"if (k === {j(STAFF_ENG_TYPE)} && l.startsWith({j(_STAFF_ENG_LABEL_PREFIX)}) && l.split(':')[1]) {{ "
        "e = (s['b ' + l.split(':')[1]] ??= { n: 0 }); "
        f"if (e.n >= {STAFF_ENG_ROUND_CAP}) return e.r; e.n++; }} "
        "const r = a(p, o); "
        "_xlLegs.push({ agentType: k, model: o?.model ?? null, label: l }); "
        "if (u && l.startsWith(u)) s[k] = r; "
        "if (e) e.r ??= r; "
        "return r; "
        f"}})({inner})"
    )
