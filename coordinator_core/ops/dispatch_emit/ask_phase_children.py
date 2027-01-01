"""Phase-child manifest and the parent/child args contract for a split ask script.

`split` turns phase groups into one thin parent script plus one child script per group. The parent
holds the caller's prelude, a phase manifest and the single shared driver (`driver_js`); each child
holds one group's stage body. Every top-level script that runs the ask embeds `driver_js()`
unchanged, so whichever script is top-level (the parent, the M+ leg, the fan launcher, the deferred
script) runs the children itself. Composition stays pure: nothing here touches disk.

Args contract: the driver starts each child with `workflow({ scriptPath }, args)`, where `args` is
the JSON object of the child's `carried_in` keys read from the running state (the manifest's
`prelude_args`, the caller's `args`, then each earlier child's `carried_out`). A child returns JSON
text of its `carried_out` keys (one missing is undefined); the driver parses it and merges it into the state.

Trap: `args` is the second positional argument; an `args:` key inside the first argument reaches the child as
`null` (probe wf_ad120ff7-a74), so every child refuses to start on a non-object `args`. A child never calls
`workflow()` (nesting is one level deep), so a child needing a staged part
gets its text through a `carried_in` key the parent read for it. A child body must not redeclare a
`carried_in` name and must declare every `carried_out` name at its top level.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home
from coordinator_core.ops.dispatch_emit.js_helper_prune import declared_names

#: Directory under the record dir that holds phase children.
PHASES_DIR = "phases"
#: Manifest and state key naming the repo root the driver resolves child paths against.
REPO_ROOT_KEY = "repo_root"
#: Largest child the split writes; the runner caps one script at 524288 bytes and a child keeps headroom.
ASK_CHILD_CEILING_BYTES = 262144

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_IDENT = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DRIVE = re.compile(r"[A-Za-z]:")
_CHILD_REL = re.compile(
    r"(?:[A-Za-z0-9._-]+/)+" + PHASES_DIR + r"/[a-z0-9][a-z0-9-]*\.phase-[0-9a-f]{64}\.workflow\.mjs"
)


@dataclass(frozen=True)
class PhaseGroup:
    """One phase group: ``body_js`` is the child's stage code.

    ``carried_in`` names the state keys the child receives as JS locals; ``carried_out`` names the
    top-level locals the child returns for later children.
    """

    name: str
    body_js: str
    carried_in: tuple[str, ...] = ()
    carried_out: tuple[str, ...] = ()


def child_rel(record_dir: str, name: str, sha256: str) -> str:
    """Repo-relative POSIX path of the child ``name`` whose script text has ``sha256``."""
    return f"{record_dir}/{PHASES_DIR}/{name}.phase-{sha256}.workflow.mjs"


def _check_record_dir(record_dir: str) -> None:
    parts = record_dir.split("/")
    if (
        not record_dir
        or "\\" in record_dir
        or record_dir.startswith("/")
        or _DRIVE.match(record_dir)
        or any(p in ("", ".", "..") for p in parts)
    ):
        raise ValueError(f"record_dir must be a repo-relative POSIX path, got {record_dir!r}")


def _check_groups(groups: Iterable[PhaseGroup], prelude_args: Mapping[str, object] | None) -> None:
    seen: set[str] = set()
    available = set(prelude_args) if prelude_args is not None else None
    for g in groups:
        if not _NAME.fullmatch(g.name):
            raise ValueError(f"phase group name {g.name!r} is not lowercase kebab")
        if g.name in seen:
            raise ValueError(f"duplicate phase group {g.name!r}")
        seen.add(g.name)
        for key in (*g.carried_in, *g.carried_out):
            if not _IDENT.fullmatch(key):
                raise ValueError(f"phase group {g.name!r}: {key!r} is not a JS identifier")
        if len(set(g.carried_out)) != len(g.carried_out) or len(set(g.carried_in)) != len(g.carried_in):
            raise ValueError(f"phase group {g.name!r}: a carried key is repeated")
        declared = declared_names(g.body_js)
        redeclared = [k for k in g.carried_in if k in declared]
        if redeclared:
            raise ValueError(f"phase group {g.name!r} redeclares carried-in {redeclared}")
        undeclared = [k for k in g.carried_out if k not in declared and k not in g.carried_in]
        if undeclared:
            raise ValueError(f"phase group {g.name!r} does not declare carried-out {undeclared} at its top level")
        if available is not None:
            missing = [k for k in g.carried_in if k not in available]
            if missing:
                raise ValueError(f"phase group {g.name!r} carries in {missing}, which no prelude arg or earlier group supplies")
            available.update(g.carried_out)


def child_js(group: PhaseGroup) -> str:
    """The child script text: carried-in locals, the group's body, then a JSON return of its carried-out keys."""
    head = f"export const meta = {{ name: 'ask-phase-{group.name}', description: 'Ask phase child {group.name}' }};\n"
    take = (
        f"if (args === null || typeof args !== 'object') throw new Error('ask-phase-{group.name} started without its args');\n"
        f"let {{ {', '.join(group.carried_in)} }} = _phaseTake(args);\n"
        if group.carried_in
        else ""
    )
    give = "return JSON.stringify(await _phaseCross({ " + ", ".join(group.carried_out) + " }));\n"
    return head + _CROSS_JS + _TAKE_JS + take + group.body_js.rstrip("\n") + "\n" + give


def build_manifest(
    groups: Iterable[PhaseGroup],
    record_dir: str,
    prelude_args: Mapping[str, object] | None = None,
    deliver: Callable[[str], str] = bind_settings_home,
) -> tuple[dict[str, object], dict[str, str]]:
    """The phase manifest ``{children: [{rel, sha, carried_in, carried_out}], prelude_args}`` and ``{rel: child text}``."""
    groups = list(groups)
    _check_record_dir(record_dir)
    _check_groups(groups, prelude_args)
    children: list[dict[str, object]] = []
    files: dict[str, str] = {}
    for g in groups:
        text = deliver(child_js(g))  # the whole child: its args and return lines hold the carried names' spelling
        if len(text.encode("utf-8")) > ASK_CHILD_CEILING_BYTES:
            raise ValueError(f"phase child {g.name!r} exceeds {ASK_CHILD_CEILING_BYTES} bytes; split the group")
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rel = child_rel(record_dir, g.name, sha)
        if rel in files:
            raise ValueError(f"duplicate child path {rel!r}")
        children.append({"rel": rel, "sha": sha, "carried_in": list(g.carried_in), "carried_out": list(g.carried_out)})
        files[rel] = text
    return {"children": children, "prelude_args": dict(prelude_args or {})}, files


# JSON writes `{}` for a promise (the row map holds one per row; a leg may be joined a phase later), so each boundary sends a
# promise's outcome and the next child makes it a promise again. What JSON still cannot carry is refused by name.
_CROSS_JS = """async function _phaseCross(state) {
  const settle = (p) => p.then((value) => ({ _phasePromise: { value } }), (e) => ({ _phasePromise: { error: String((e && e.message) || e), name: (e && e.name) || 'Error' } }));
  const sent = {};
  for (const [key, given] of Object.entries(state)) {
    let value = given && typeof given.then === 'function' ? await settle(given) : given;
    if (value && typeof value === 'object' && Object.values(value).some((v) => v && typeof v.then === 'function')) {
      value = Array.isArray(value) ? value.slice() : Object.assign({}, value);
      for (const k of Object.keys(value)) if (value[k] && typeof value[k].then === 'function') value[k] = await settle(value[k]);
    }
    JSON.stringify(value, (_k, v) => {
      if (typeof v === 'function' || v instanceof Set || v instanceof Map || v instanceof RegExp || v instanceof Error || (v && typeof v.then === 'function')) throw new Error('phase state ' + key + ' holds a value JSON cannot carry');
      return v;
    });
    sent[key] = value;
  }
  return sent;
}
"""

_TAKE_JS = """function _phaseTake(state) {
  const revive = (v) => {
    const s = v && typeof v === 'object' ? v._phasePromise : null;
    if (!s) return v;
    if (!('error' in s)) return Promise.resolve(s.value);
    const failed = Promise.reject(Object.assign(new Error(s.error), { name: s.name }));
    failed.catch(() => {});
    return failed;
  };
  const taken = {};
  for (const [key, value] of Object.entries(state)) {
    taken[key] = revive(value);
    if (taken[key] === value && value && typeof value === 'object') for (const k of Object.keys(value)) value[k] = revive(value[k]);
  }
  return taken;
}
"""

_DRIVER_JS = _CROSS_JS + r"""
// Runs each phase child in order at this script's depth; every child gets only its carried_in keys and returns JSON text of its carried_out keys.
async function _runPhaseChildren(manifest, args) {
  const state = Object.assign({}, manifest.prelude_args, args && typeof args === 'object' ? args : {});
  const root = state.__REPO_ROOT_KEY__;
  if (typeof root !== 'string' || root === '') throw new Error('phase manifest: state.__REPO_ROOT_KEY__ is missing');
  for (const child of manifest.children) {
    if (!/^__CHILD_REL_RE__$/.test(child.rel) || child.rel.indexOf('..') !== -1 || child.rel.indexOf('.phase-' + child.sha + '.') === -1) {
      throw new Error('phase child path is not a sha-named repo-relative POSIX path: ' + child.rel);
    }
    const childArgs = {};
    for (const key of child.carried_in) {
      if (!(key in state)) throw new Error('phase child ' + child.rel + ' needs ' + key + ', which no earlier phase returned');
      childArgs[key] = state[key];
    }
    const text = await workflow({ scriptPath: root + '/' + child.rel }, await _phaseCross(childArgs));
    let out;
    try {
      out = JSON.parse(text);
    } catch (e) {
      throw new Error('phase child ' + child.rel + ' returned non-JSON text');
    }
    if (out === null || typeof out !== 'object' || Array.isArray(out)) throw new Error('phase child ' + child.rel + ' returned no JSON object');
    if (!child.carried_out.some((key) => key in out)) throw new Error('phase child ' + child.rel + ' returned none of its carried_out keys');
    // JSON drops a key whose value is undefined, so a missing key is that value.
    for (const key of child.carried_out) state[key] = out[key];
  }
  return state;
}
""".replace("__REPO_ROOT_KEY__", REPO_ROOT_KEY).replace("__CHILD_REL_RE__", _CHILD_REL.pattern.replace("/", r"\/"))


def driver_js() -> str:
    """The one shared ``_runPhaseChildren(manifest, args)`` JS driver; every top-level script embeds these bytes."""
    return _DRIVER_JS


def split(
    parent_prelude: str,
    groups: Iterable[PhaseGroup],
    record_dir: str,
    prelude_args: Mapping[str, object] | None = None,
    deliver: Callable[[str], str] = bind_settings_home,
) -> tuple[str, dict[str, str]]:
    """``(parent_js, {child_rel: child_js})``: the parent holds ``parent_prelude``, the manifest and the driver, no stage body.

    ``record_dir`` is the run's repo-relative POSIX record dir; children land under ``<record_dir>/phases/``.
    ``prelude_args`` seeds the state (run id, repo root, ledger refs) and, when given, bounds what each group may carry in.
    The parent's final state is the script's return value.
    """
    manifest, files = build_manifest(groups, record_dir, prelude_args, deliver)
    manifest_js = "const _PHASE_MANIFEST = " + json.dumps(manifest, ensure_ascii=True, separators=(",", ":")) + ";\n"
    parent = (
        parent_prelude.rstrip("\n")
        + "\n"
        + manifest_js
        + driver_js()
        + "return JSON.stringify(await _runPhaseChildren(_PHASE_MANIFEST, args));\n"
    )
    return parent, files
