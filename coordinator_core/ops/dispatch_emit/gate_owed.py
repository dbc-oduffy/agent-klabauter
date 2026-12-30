"""The gate-owed marker contract: one line, three kinds, shared by every reader.

``needs-dependent`` names a later row (``gate-blocker: needs-dependent: <row id> <why>``)
whose run the PARTIAL row's live test waits on; only that row is released.

A red test node that a later row of the same plan owns (its writes or body name the node) is
booked ``outside-footprint`` with ``owed to later row <id>`` leading the detail: the row's
dependents release and the node stays in ``_gateOwed`` for the end-of-run test leg.

An executor whose build gate was its only miss ends its reply with
``gate-blocker: <kind>: <detail>`` beneath the status line. The emitted row runner
(``GATE_OWED_JS_RE``, against the JSON-stringified reply) and terminal_commit's regrade
(``match``, against the report file) read the same line; neither keys on prose.

Leaf module: stdlib only.
"""

from __future__ import annotations

import re
from typing import Optional

KIND_OUTSIDE_FOOTPRINT = "outside-footprint"
KIND_GUARD_DENIED = "guard-denied"
KIND_NEEDS_DEPENDENT = "needs-dependent"
KINDS = (KIND_OUTSIDE_FOOTPRINT, KIND_GUARD_DENIED, KIND_NEEDS_DEPENDENT)

GATE_OWED_VAR = "_gateOwed"

_KIND_ALT = "|".join(re.escape(k) for k in KINDS)


def report_line(kind: str, detail: str) -> str:
    """The canonical marker line. ``kind`` must be one of ``KINDS``."""
    if kind not in KINDS:
        raise ValueError(f"unknown gate-owed kind: {kind!r}")
    return f"gate-blocker: {kind}: {detail}"


GATE_OWED_RE = re.compile(
    r"^[ \t>#-]*[*_`]{0,2}gate-blocker[*_`]{0,2}[ \t]*:[ \t]*[*_`]{0,2}[ \t]*"
    rf"(?P<kind>{_KIND_ALT})\b(?P<rest>[^\n]*)",
    re.IGNORECASE | re.MULTILINE,
)

# Group 1 is the kind, group 2 the rest of the line. Line start is emit's
# ``_LINE_START_JS`` shape: the stringified reply's first line or a (possibly escaped) newline.
GATE_OWED_JS_RE = (
    r'/(?:^"?|\n|\\n)(?:[ >#-]|\\t)*[*_`]{0,2}gate-blocker[*_`]{0,2}(?:[ ]|\\t)*:(?:[ ]|\\t)*[*_`]{0,2}'
    rf'(?:[ ]|\\t)*({_KIND_ALT})\b((?:[^"\\\n]|\\[^n])*)/i'
)


def match(text: str, kind: Optional[str] = None) -> Optional[tuple]:
    """First marker line in ``text`` as ``(kind, rest)`` with ``kind`` lowercased, else
    ``None``. A ``kind`` argument skips lines of any other kind."""
    for m in GATE_OWED_RE.finditer(text):
        found = m.group("kind").lower()
        if kind is None or found == kind:
            return found, m.group("rest")
    return None


LATER_ROW_OWNED_DETAIL = "owed to later row"

#: The guard name a live check carries: no command was denied, so no deny text is owed.
LIVE_WITNESS_GUARD = "live-witness"

_GUARD_DENIED_DETAIL_RE = re.compile(
    r"^[ \t]*:?[ \t]*(?P<command>\S.*?)[ \t]+\((?P<guard>[A-Za-z0-9_.-]+)\)[ \t]*(?::[ \t]*(?P<deny>\S.*?))?[ \t]*$"
)

# JS twin of ``_GUARD_DENIED_DETAIL_RE`` for the emitted row runner; groups: command, guard, deny.
GUARD_DENIED_JS_RE = (
    r"/^\s*:?\s*(\S.*?)\s+\(([A-Za-z0-9_.-]+)\)\s*(?::\s*(\S.*?))?\s*$/"
)


def guard_denied_detail(command: str, guard: str, deny_text: str) -> str:
    """The detail of a complete guard-denied marker: ``<command> (<guard>): <deny text>``, the deny
    text collapsed to one line."""
    deny = " ".join(str(deny_text).split())
    return f"{' '.join(str(command).split())} ({guard}): {deny}"


def parse_guard_denied(rest: str) -> Optional[dict]:
    """Split a guard-denied marker's ``rest`` (the text after the kind) into
    ``{"command", "guard", "deny_text", "complete"}``, else ``None`` when it names no ``(<guard>)``.
    A marker without deny text (the legacy target-only form) is booked but ``complete`` is False;
    a ``live-witness`` check denied nothing, so it is complete without one."""
    m = _GUARD_DENIED_DETAIL_RE.match(rest or "")
    if not m:
        return None
    deny = m.group("deny") or ""
    guard = m.group("guard")
    return {
        "command": m.group("command"),
        "guard": guard,
        "deny_text": deny,
        "complete": bool(deny) or guard.lower() == LIVE_WITNESS_GUARD,
    }


#: JS twin of ``parse_guard_denied`` over a booked ``gate-blocker: guard-denied: ...`` value: the
#: record the typed halt carries so a run names what was denied.
GUARD_DENIAL_OF_JS = (
    f"  const _GUARD_DENIED_DETAIL_RE = {GUARD_DENIED_JS_RE};\n"
    "  function _guardDenialOf(owed) {\n"
    "    const m = /^gate-blocker: guard-denied:(.*)$/.exec(String(owed || ''));\n"
    "    if (!m) return null;\n"
    "    const d = _GUARD_DENIED_DETAIL_RE.exec(m[1].replace(/\\\\\"/g, '\"'));\n"
    "    if (!d) return { line: String(owed), complete: false };\n"
    f"    return {{ line: String(owed), command: d[1], guard: d[2], deny_text: d[3] || '', "
    f"complete: !!d[3] || d[2].toLowerCase() === '{LIVE_WITNESS_GUARD}' }};\n"
    "  }\n"
    "  function _guardDenialsOwed() {\n"
    f"    const out = {{}};\n"
    f"    for (const i of Object.keys({GATE_OWED_VAR})) {{ const g = _guardDenialOf({GATE_OWED_VAR}[i]); if (g) out[i] = g; }}\n"
    "    return out;\n"
    "  }\n"
)


#: A whole `test_*` word under `LATER_OWNER_JS`'s own boundaries.
_TEST_WORD = re.compile(r"(?<![a-z0-9_])test_[a-z0-9_]+")


def owner_seed(rows, row_plans) -> dict:
    """``{row id: {"i": spine position, "p": plan path, "t": test names}}`` for the
    emitted row gate's later-row ownership lookup. ``t`` holds the distinct whole ``test_*`` words of the row's
    lowercased writes and body, all the lookup ever searches it for. ``rows`` are spine-ordered; ``row_plans`` maps
    a row id to its source plan, absent for a single-plan run."""
    seed: dict = {}
    for i, row in enumerate(rows):
        writes = getattr(row, "writes", None)
        parts = [str(w) for w in writes] if isinstance(writes, (list, tuple)) else []
        parts.extend(str(w) for w in (getattr(row, "writes_under", None) or ()))
        parts.append(str(getattr(row, "body", "") or ""))
        seed[row.id] = {"i": i, "p": (row_plans or {}).get(row.id) or "", "t": " ".join(dict.fromkeys(_TEST_WORD.findall("\n".join(parts).lower())))}
    return seed


# JS twin of the ownership rule. A node is later-owned only when every `test_*` token on the
# red line is named by some row, and every row naming it sits after `id` in the same plan.
LATER_OWNER_JS = (
    "  function _laterOwnerOf(line, id) {\n"
    "    const me = _rowOwn[id];\n"
    "    if (!me) return null;\n"
    "    const toks = [...new Set((String(line).match(/test_[a-z0-9_]+/gi) || []).map((x) => x.toLowerCase()))];\n"
    "    if (!toks.length) return null;\n"
    "    let owner = null;\n"
    "    for (const tk of toks) {\n"
    "      const re = new RegExp('(?<![a-z0-9_])' + tk + '(?![a-z0-9_])');\n"
    "      const named = Object.keys(_rowOwn).filter((r) => re.test(_rowOwn[r].t));\n"
    "      if (!named.length || named.some((r) => r === id || _rowOwn[r].i < me.i || _rowOwn[r].p !== me.p)) return null;\n"
    "      const first = named.sort((a, b) => _rowOwn[a].i - _rowOwn[b].i)[0];\n"
    "      if (!owner || _rowOwn[first].i > _rowOwn[owner].i) owner = first;\n"
    "    }\n"
    "    return owner;\n"
    "  }\n"
    "  function _laterOwned(owed, id) {\n"
    "    const m = owed ? /^gate-blocker: outside-footprint:\\s*([\\s\\S]*)$/.exec(owed) : null;\n"
    "    if (!m || !id) return owed;\n"
    "    const o = _laterOwnerOf(m[1], id);\n"
    f"    return o ? 'gate-blocker: outside-footprint: {LATER_ROW_OWNED_DETAIL} ' + o + ': ' + m[1] : owed;\n"
    "  }\n"
    "  function _laterOwnedRedOf(t, id) {\n"
    "    if (!id || !_DEP_PARTIAL_RE.test(t) || _INSCOPE_RED_RE.test(t)) return null;\n"
    "    const l = String(t).split(/\\\\n|\\n/).map((x) => x.replace(/^[\\s\\\"]+/, '')).find((x) => /\\b(?:fail\\w*|red|errors?)\\b/i.test(x) && /test_[a-z0-9_]+/i.test(x));\n"
    "    if (!l) return null;\n"
    "    const d = l.replace(/[\\s\\\"}\\]\\\\]+$/, '').slice(0, 300);\n"
    "    const o = _laterOwnerOf(d, id);\n"
    f"    return o ? 'gate-blocker: outside-footprint: {LATER_ROW_OWNED_DETAIL} ' + o + ': ' + d : null;\n"
    "  }\n"
)
