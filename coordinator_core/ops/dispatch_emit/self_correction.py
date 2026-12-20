"""In-run halt self-correction: fix-leg contract, red-ownership split, progress rule.

Pure and stdlib-only. The `*_JS` strings mirror the Python reference and are spliced into the
composed ask script; the parity test pins both to one table of cases.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, NamedTuple

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_GAP_RULE

HALT_FIX_LABEL = "halt-fix"
HALT_REVERIFY_LABEL = "halt-reverify"
HALT_FIX_PHASE = "halt-fix"

#: Key on the review re-verify record listing node ids the run does not own.
FOREIGN_FIELD = "foreign"
#: Halt key: {phase: review|ledger, attempts, status: fixed|exhausted|no-progress|scope|blocked,
#: gaps, needs_paths, foreign}.
SELF_CORRECTION_FIELD = "self_correction"

NO_PROGRESS = "self-correction-no-progress"

#: Halt kinds of the red-fix leg's write-scope check: it wrote a path outside the run's declared writes, or the
#: `review.reverify.sample` read that measures its writes failed after one retry.
HALT_FIX_LEG_OUT_OF_SCOPE = "fix-leg-out-of-scope"
HALT_FIX_LEG_SCOPE_UNMEASURED = "fix-leg-scope-unmeasured"

HALT_FIX_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["DONE", "BLOCKED", "SCOPE"]},
        "paths": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
        "needs_paths": {"type": "array", "items": {"type": "string"}},
        "attribution": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "sha": {"type": "string"},
                "session": {"type": "string"},
            },
            "required": ["node_id", "sha", "session"],
            "additionalProperties": False,
        },
    },
    "required": ["status", "paths", "reason", "needs_paths"],
    "additionalProperties": False,
}

_STR_LIST = {"type": "array", "items": {"type": "string"}}

HALT_REVERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "test": {
            "type": "object",
            "properties": {
                "status_after": {"type": "string"},
                "failing": _STR_LIST,
                "failing_detail": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"node_id": {"type": "string"}, "message": {"type": "string"}},
                        "required": ["node_id", "message"],
                        "additionalProperties": False,
                    },
                },
                "pre_existing": _STR_LIST,
                "passed_alone": _STR_LIST,
                "passed_at_base": _STR_LIST,
                "reverted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"hunk": {"type": "string"}, "tests": _STR_LIST},
                        "required": ["tests"],
                        "additionalProperties": True,
                    },
                },
            },
            "required": ["status_after", "failing", "failing_detail", "pre_existing", "reverted"],
            "additionalProperties": False,
        },
        "slices": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "slice_id": {"type": "string"},
                    "findings": _STR_LIST,
                    "applied": {"type": "boolean"},
                },
                "required": ["slice_id", "findings", "applied"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["test", "slices"],
    "additionalProperties": False,
}


def notes_sentence(notes_path: str) -> str:
    """The revise-notes sentence for the two fix prompts: halt_fix_prompt here and ledger_recovery.ledger_fix_prompt."""
    return (
        f"The EM's revise notes for this run are in `{notes_path}` (one JSON object per line; "
        "skip retracted ones): read them first and treat each live note as a requirement."
    )


def halt_fix_prompt(gaps_var: str, slices_var: str, footprint_var: str, notes_path: str, routing_clause: str = "") -> str:
    """Instruction tail for the halt-fix leg.

    The three `_var` args are JS expressions spliced into a template literal; `notes_path` is literal text.
    `routing_clause` (the UE research routing line, empty outside a UE repo) is appended verbatim when set.
    """
    return (
        "The run is about to halt on gaps it can close itself. Close each one (each is still true; "
        "make it false): the failing test node ids with their first message line: ${"
        + gaps_var + "}; and the blocked slices' sidecar findings: ${" + slices_var + "}. "
        + HALT_GAP_RULE + " "
        "The ONLY paths you may edit: ${" + footprint_var + "}. "
        "Reproduce first with `python -m pytest <failing> -q`. "
        "Fix within the footprint and return DONE with every path written. "
        "Return SCOPE with `needs_paths` naming each path, rather than write outside the footprint, "
        "when closing a gap needs a path outside it or a direction call. "
        "Return BLOCKED with the reason when the failure is not caused by this run's change; "
        "when it is blocked on a path outside the footprint, name each such path in `needs_paths`. "
        "Never resolve a finding by deleting the requirement or reference it names, and never edit a "
        "test to delete its assertion. "
        + notes_sentence(notes_path) + " "
        "Commit nothing. Save captures under `scratch/halt-fix/<run-id>/`."
        + (f" {routing_clause}" if routing_clause else "")
    )


def _posix(p: Any) -> str:
    s = str(p).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _file_of(node_id: Any) -> str:
    return _posix(node_id).split("::", 1)[0]


_FINDING_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:[A-Za-z]:)?[A-Za-z0-9_./\\-]*[A-Za-z0-9_-]\.[A-Za-z][A-Za-z0-9]*):\d+"
)


_VERSION_STEM = re.compile(r"[0-9.]*")


def finding_files(message: Any) -> tuple[str, ...]:
    """Posix paths a failing_detail message names as `path:line`, in first-seen order, deduplicated.

    A token whose basename stem is only digits and dots (`3.11.rc1:2`) is a version, not a file.

    A bare basename is returned as written; `finding_owned` decides whether it is the run's.
    """
    seen: dict[str, None] = {}
    for m in _FINDING_RE.finditer(str(message or "")):
        p = _posix(m.group(1))
        if not _VERSION_STEM.fullmatch(p.rsplit("/", 1)[-1].rsplit(".", 1)[0]):
            seen.setdefault(p, None)
    return tuple(seen)


def finding_owned(path: str, own_paths: Iterable[str]) -> bool:
    """True iff a `finding_files` path is one of `own_paths`.

    Matches exactly, as a path suffix (an absolute path into the repo), or, for a bare filename,
    by basename against any own path.
    """
    f = _posix(path)
    for raw in own_paths or ():
        o = _posix(raw)
        if f == o or f.endswith("/" + o) or ("/" not in f and f == o.rsplit("/", 1)[-1]):
            return True
    return False


class RedSplit(NamedTuple):
    owned: tuple
    foreign: tuple
    unverified: tuple  # subset of `foreign`: outside the write set with no evidence either way


def classify_reds(
    failing: Iterable[str],
    own_paths: Iterable[str],
    *,
    caused: Iterable[str] | None = None,
    foreign: Iterable[str] | None = None,
    pre_existing: Iterable[str] | None = None,
    reverted: Iterable[Mapping[str, Any]] | None = None,
    passed_at_base: Iterable[str] | None = None,
    diff_named: Iterable[str] | None = None,
    foreign_red: Iterable[str] | None = None,
    detail: Mapping[str, str] | None = None,
) -> RedSplit:
    """Split failing node ids into the run's own and foreign reds.

    An id in `foreign_red` (the re-verify's evidenced outside-the-footprint culprit; a dict
    iterates its node ids) is foreign ahead of every owned rule except `reverted[].tests`, and is
    never `unverified`. Red at base is foreign even in the write set: an id in `pre_existing`, or (outside
    `own_paths`) absent from a non-empty `passed_at_base`, unless `reverted[].tests` lists it or
    `diff_named` does (only `pre_existing` outranks `diff_named`). Otherwise owned: the id's file is
    in `own_paths`, or it is in `reverted[].tests`, or in `caused` and not in `foreign`, or in
    `passed_at_base` and not in `pre_existing` (green at base, red with the diff), or in `diff_named`
    and not in `pre_existing` (its test names a symbol the run's diff changed). Everything else is
    foreign; `unverified` are the foreign ids that no list proves foreign. With `caused` and
    `reverted` both None only write-set membership counts.

    `detail` maps node id to its failure message. For an id not in `pre_existing`, not in
    `reverted[].tests`, whose message names files (`finding_files`): any file in `own_paths` makes it
    owned, ahead of `passed_at_base`, `caused` and `diff_named`; all files outside makes it foreign, never
    `unverified`. A message naming no file leaves the rules above untouched.
    """
    detail_s = {_posix(k): v for k, v in (detail or {}).items()}
    base_s = {_posix(i) for i in passed_at_base or ()}
    diff_s = {_posix(i) for i in diff_named or ()}
    own = {_posix(p) for p in own_paths or ()}
    caused_s = None if caused is None else {_posix(i) for i in caused}
    foreign_s = {_posix(i) for i in foreign or ()}
    pre_s = {_posix(i) for i in pre_existing or ()}
    fred_s = {_posix(i) for i in foreign_red or ()}
    reverted_s = None if reverted is None else {_posix(t) for r in reverted for t in (r.get("tests") or [])}
    owned, foreign_out, unverified = set(), set(), set()
    for raw in failing or ():
        nid = _posix(raw)
        in_reverted = reverted_s is not None and nid in reverted_s
        if nid in fred_s and not in_reverted:
            foreign_out.add(nid)
            continue
        named = () if in_reverted or nid in pre_s else tuple(
            f for f in finding_files(detail_s.get(nid)) if not finding_owned(f, [_file_of(nid)])
        )
        if named:
            (owned if any(finding_owned(f, own) for f in named) else foreign_out).add(nid)
            continue
        # A test the run itself added never ran at base, so absence from passed_at_base proves
        # nothing for an own-path id; only an explicit pre_existing entry does.
        red_at_base = not in_reverted and (
            nid in pre_s
            or (bool(base_s) and nid not in base_s and nid not in diff_s and _file_of(nid) not in own)
        )
        if red_at_base:
            foreign_out.add(nid)
            if nid not in foreign_s and nid not in pre_s:
                unverified.add(nid)
        elif _file_of(nid) in own or in_reverted:
            owned.add(nid)
        elif nid in base_s and nid not in pre_s:
            owned.add(nid)
        elif nid in diff_s and nid not in pre_s:
            owned.add(nid)
        elif caused_s is not None and nid in caused_s and nid not in foreign_s:
            owned.add(nid)
        else:
            foreign_out.add(nid)
            if nid not in foreign_s and nid not in pre_s:
                unverified.add(nid)
    return RedSplit(tuple(sorted(owned)), tuple(sorted(foreign_out)), tuple(sorted(unverified)))


def classify_flakes(test: Mapping[str, Any], run_id: str) -> tuple[list[str], list[dict]]:
    """Split `test["failing"]` into (remaining_failing, flakes).

    A flake is a failing id in `passed_alone` (green in a fresh-process rerun) and not in
    `pre_existing` (red at base); `passed_at_base` only adds evidence. Absent or non-list
    `passed_alone` never makes one. Ids are normalised as classify_reds does.
    """
    def ids(key: str) -> list[str]:
        v = test.get(key)
        return [_posix(i) for i in v] if isinstance(v, list) else []

    alone, base, pre = set(ids("passed_alone")), set(ids("passed_at_base")), set(ids("pre_existing"))
    detail = test.get("failing_detail")
    first: dict[str, str] = {}
    for d in detail if isinstance(detail, list) else []:
        if isinstance(d, Mapping) and d.get("node_id") is not None:
            first.setdefault(_posix(d["node_id"]), str(d.get("message") or "").split("\n", 1)[0])
    remaining: list[str] = []
    flakes: list[dict] = []
    for nid in ids("failing"):
        if nid in alone and nid not in pre:
            head = first.get(nid, "")
            flakes.append({
                "node_id": nid,
                "run": run_id,
                "evidence": (head + "; " if head else "")
                + "passed alone in a fresh process"
                + ("; passed at base" if nid in base else ""),
            })
        else:
            remaining.append(nid)
    return remaining, flakes


def progressed(before: Iterable[str], after: Iterable[str]) -> bool:
    """True iff at least one gap key in `before` is absent from `after`."""
    after_s = set(after or ())
    return any(k not in after_s for k in (before or ()))


CLASSIFY_REDS_JS = r"""
const findingFiles = (message) => {
  const px = (p) => { let s = String(p).replace(/\\/g, '/'); while (s.startsWith('./')) s = s.slice(2); return s; };
  const re = /(?<![A-Za-z0-9_./\\-])((?:[A-Za-z]:)?[A-Za-z0-9_./\\-]*[A-Za-z0-9_-]\.[A-Za-z][A-Za-z0-9]*):\d+/g;
  const seen = new Set();
  for (const m of String(message == null ? '' : message).matchAll(re)) {
    const p = px(m[1]);
    if (!/^[0-9.]*$/.test(p.split('/').pop().replace(/\.[^.]*$/, ''))) seen.add(p);
  }
  return [...seen];
};
const findingOwned = (path, ownPaths) => {
  const px = (p) => { let s = String(p).replace(/\\/g, '/'); while (s.startsWith('./')) s = s.slice(2); return s; };
  const f = px(path);
  return (ownPaths || []).some((raw) => {
    const o = px(raw);
    return f === o || f.endsWith('/' + o) || (!f.includes('/') && f === o.split('/').pop());
  });
};
const classifyReds = (failing, ownPaths, opts) => {
  const o = opts || {};
  const px = (p) => { let s = String(p).replace(/\\/g, '/'); while (s.startsWith('./')) s = s.slice(2); return s; };
  const detailS = new Map((o.detail instanceof Map ? [...o.detail.entries()] : Object.entries(o.detail || {})).map(([k, v]) => [px(k), v]));
  const own = new Set((ownPaths || []).map(px));
  const causedS = o.caused == null ? null : new Set(o.caused.map(px));
  const foreignS = new Set((o.foreign || []).map(px));
  const preS = new Set((o.pre_existing || []).map(px));
  const revertedS = o.reverted == null ? null : new Set(o.reverted.flatMap((r) => (r.tests || []).map(px)));
  const baseS = new Set((o.passed_at_base || []).map(px));
  const diffS = new Set((o.diff_named || []).map(px));
  const fredS = new Set((Array.isArray(o.foreign_red) ? o.foreign_red : Object.keys(o.foreign_red || {})).map(px));
  const owned = new Set(), foreign = new Set(), unverified = new Set();
  for (const raw of failing || []) {
    const id = px(raw);
    const inRev = revertedS !== null && revertedS.has(id);
    if (fredS.has(id) && !inRev) { foreign.add(id); continue; }
    const named = inRev || preS.has(id) ? [] : findingFiles(detailS.get(id)).filter((f) => !findingOwned(f, [id.split('::')[0]]));
    if (named.length > 0) {
      (named.some((f) => findingOwned(f, ownPaths)) ? owned : foreign).add(id);
      continue;
    }
    const redAtBase = !inRev && (preS.has(id) || (baseS.size > 0 && !baseS.has(id) && !diffS.has(id) && !own.has(id.split('::')[0])));
    if (redAtBase) {
      foreign.add(id);
      if (!foreignS.has(id) && !preS.has(id)) unverified.add(id);
    } else if (own.has(id.split('::')[0]) || inRev) owned.add(id);
    else if (baseS.has(id) && !preS.has(id)) owned.add(id);
    else if (diffS.has(id) && !preS.has(id)) owned.add(id);
    else if (causedS !== null && causedS.has(id) && !foreignS.has(id)) owned.add(id);
    else {
      foreign.add(id);
      if (!foreignS.has(id) && !preS.has(id)) unverified.add(id);
    }
  }
  const srt = (s) => [...s].sort();
  return { owned: srt(owned), foreign: srt(foreign), unverified: srt(unverified) };
};
"""

CLASSIFY_FLAKES_JS = r"""
const classifyFlakes = (rv, runId) => {
  const t = rv || {};
  const px = (p) => { let s = String(p).replace(/\\/g, '/'); while (s.startsWith('./')) s = s.slice(2); return s; };
  const ids = (k) => (Array.isArray(t[k]) ? t[k].map(px) : []);
  const alone = new Set(ids('passed_alone')), base = new Set(ids('passed_at_base')), pre = new Set(ids('pre_existing'));
  const first = new Map();
  for (const d of Array.isArray(t.failing_detail) ? t.failing_detail : []) {
    if (d && typeof d === 'object' && d.node_id != null && !first.has(px(d.node_id))) {
      first.set(px(d.node_id), String(d.message || '').split('\n')[0]);
    }
  }
  const remaining = [], flakes = [];
  for (const id of ids('failing')) {
    if (alone.has(id) && !pre.has(id)) {
      const head = first.get(id) || '';
      flakes.push({ node_id: id, run: runId, evidence: (head ? head + '; ' : '') + 'passed alone in a fresh process' + (base.has(id) ? '; passed at base' : '') });
    } else remaining.push(id);
  }
  return [remaining, flakes];
};
"""

PROGRESSED_JS = r"""
const progressed = (before, after) => {
  const a = new Set(after || []);
  return (before || []).some((k) => !a.has(k));
};
"""
