"""Shared JS blocks and helpers of the start scripts the submit hook writes after the EM process has emitted a run:
the twin check, the nested-halt fold, the stage loop and the chain hand-off return. No block here relays an op through
an agent: the EM's own process runs `dispatch.emit` and starts the run."""

from __future__ import annotations

from typing import Optional

# Shared by the stage loop and the fan launcher: one copy, so the twin check cannot drift.
TWIN_CHECK_JS = r"""// A refire recomposes `warp-<sizing stem>-<stamp>-<hex>` under a fresh stamp, so the twin the halted run staged names the same run under another stamp: the family is the id without its stamp.
function _runFamily(id) {
  const m = /^(warp-.+)-[0-9]{8}T[0-9]{6}-[0-9a-f]{6}$/.exec(id);
  return m ? m[1] : id;
}
// A stage reply that names its staged twin wins over a path derived from the handle sha, which a restage leaves stale. null: none named, or one named that is malformed or not this run's twin (the relayed path is a convenience; the caller derives the twin from the handle sha).
function _replyTwinRel(pending, stem) {
  const t = pending.twin_path;
  if (t === undefined || t === null) return null;
  if (typeof t !== 'string' || !t.startsWith(TWIN_PREFIX) || !t.endsWith(TWIN_SUFFIX)) return null;
  const shaAt = t.length - TWIN_SUFFIX.length - 64;
  const midAt = shaAt - TWIN_MIDDLE.length;
  if (midAt <= TWIN_PREFIX.length || t.slice(midAt, shaAt) !== TWIN_MIDDLE || !/^[0-9a-f]{64}$/.test(t.slice(shaAt, shaAt + 64))) return null;
  const own = t.slice(TWIN_PREFIX.length, midAt);
  return /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(own) && _runFamily(own) === _runFamily(stem) ? t : null;
}
"""


#: Fold a nested workflow's terminal refusal into the halt contract shared by both launchers.
NESTED_HALT_JS = """function _nestedHalt(result, leg) {
  if (!result || typeof result !== 'object') return null;
  const hb = result.halted_by;
  const halt = typeof hb?.halted === 'string' && hb.halted !== '' ? hb : null;
  const exits = [halt?.exit_code, result.exit_code].filter(Number.isInteger);
  const exitCode = exits.find((code) => code !== 0) ?? exits[0] ?? null;
  // Trap: an emit commits nothing; an emit reply naming a path (a script, or the L-sized hand-off doc) is no refusal.
  const emitted = (leg === 'emit' || leg === 'chain-emit') && typeof result.path === 'string'
    && result.path.replace(/["'\\s]/g, '') !== '' && exits.every((code) => code === 0);
  const commits = emitted ? [] : [halt?.committed, result.committed];
  const committed = commits.includes(false) ? false : commits.includes(true) ? true : null;
  if (!(exitCode !== null && exitCode !== 0) && committed !== false) return null;
  return {
    ...halt,
    leg: halt?.leg ?? leg, halted: halt?.halted ?? 'nested_refused', exit_code: exitCode, committed,
    reply: halt?.reply ?? result.reply ?? result.stderr ?? result.error ?? null,
  };
}
"""

# A failed start ends the run halted: the engine reads `halted_by` off the returned object, and a return without it reads as a completed run that did no work.
_HALT_JS = (
    """function _halted(r) {
  return { ...r, halted_by: { halted: r.error, reason: r.error } };
}
"""
    + NESTED_HALT_JS
)


# The start block of a direct-start script: the run was emitted by the EM's own process, so this script only starts it.
# Trap: a start script holds no workflow() reader of its own, so a stage_pending return is answered with the staged twin.
_STAGE_LOOP_JS = r"""const MAX_STAGE_ROUNDS = __MAX_ROUNDS__;
const TWIN_PREFIX = __TWIN_PREFIX__;
const TWIN_MIDDLE = __TWIN_MIDDLE__;
const TWIN_SUFFIX = __TWIN_SUFFIX__;
const RUN_SCRIPT_SUFFIX = __RUN_SCRIPT_SUFFIX__;
const START_ARGS = __START_ARGS__;
const LOOP_HOST_ARG = __LOOP_HOST_ARG__;
const PRE_READ_ARG = __PRE_READ_ARG__;
const READER_ROOT = __READER_ROOT__;
__VERIFY_REPLY_JS__
function _normPath(p) {
  const s = p.replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  return (s[0] === '/' || /^[A-Za-z]:\//.test(s)) ? s : REPO_ROOT + '/' + s.replace(/^\.\//, '');
}
""" + TWIN_CHECK_JS + r"""let _hostRootStarted = false;
async function _startLoop(firstPath) {
  let path = firstPath;
  let lastSha = null;
  // Trap: a staged twin this loop starts runs at depth 1 and cannot call workflow() for its stage reply; it defers the handle (`read_deferred`), and this loop reads it here and restarts the twin with the verified text. Run scripts get no flag.
  const preRead = {};
  if (typeof firstPath !== 'string' || !firstPath.endsWith('.mjs')) return { ok: false, error: 'refusing to start a non-script path: ' + String(firstPath) };
  for (let round = 0; round <= MAX_STAGE_ROUNDS; round++) {
    const callArgs = { ...(START_ARGS === null ? {} : START_ARGS) };
    if (path.indexOf('.staged-') !== -1) callArgs[LOOP_HOST_ARG] = true;
    if (Object.keys(preRead).length > 0) callArgs[PRE_READ_ARG] = { ...preRead };
    const result = round === 0 && !_hostRootStarted && typeof engineOp === 'function' && typeof engineOp.hostWorkflow === 'function'
      ? (_hostRootStarted = true, await engineOp.hostWorkflow(path))
      : await workflow({ scriptPath: path, args: callArgs });
    const pending = (result !== null && typeof result === 'object') ? result.__PENDING_KEY__ : null;
    if (!pending) return { ok: true, result: result };
    if (round >= MAX_STAGE_ROUNDS) return { ok: false, error: 'stage_pending after ' + MAX_STAGE_ROUNDS + ' stage rounds' };
    const base = _normPath(firstPath).split('/').pop();
    if (!base.endsWith(RUN_SCRIPT_SUFFIX) || base.length === RUN_SCRIPT_SUFFIX.length || base.indexOf('.staged-') !== -1) {
      return { ok: false, error: 'stage resume path is not a run script: ' + firstPath };
    }
    const stem = base.slice(0, base.length - RUN_SCRIPT_SUFFIX.length);
    const named = _replyTwinRel(pending, stem);
    let twinRel = named;
    if (named === null) {
      const sha = pending.handle && typeof pending.handle === 'object' ? pending.handle.sha256 : undefined;
      if (typeof sha !== 'string' || !/^[0-9a-f]{64}$/.test(sha)) return { ok: false, error: 'stage_pending handle sha256 is not 64 lowercase hex' };
      twinRel = TWIN_PREFIX + stem + TWIN_MIDDLE + sha + TWIN_SUFFIX;
    }
    if (path === REPO_ROOT + '/' + twinRel && pending.read_deferred === true) {
      const h = pending.handle;
      if (h === null || typeof h !== 'object' || typeof h.sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(h.sha256) || typeof h.bytes !== 'number' || !Number.isInteger(h.bytes) || h.bytes < 0) {
        return { ok: false, error: 'stage_pending handle is not a {path, sha256, bytes} handle' };
      }
      if (typeof preRead[h.sha256] === 'string') return { ok: false, error: 'stage_pending repeated for a handle already supplied' };
      const reader = REPO_ROOT + '/' + READER_ROOT + '/' + h.sha256 + '.js';
      let text;
      try {
        text = await workflow({ scriptPath: reader });
      } catch (e) {
        return { ok: false, error: 'stage reply sidecar does not match its handle: reader ' + reader + ' did not run: ' + String(e && e.message ? e.message : e) };
      }
      const bad = _verifyReplyText(text, h);
      if (bad !== null) return { ok: false, error: 'stage reply sidecar does not match its handle: reader ' + reader + ' returned a reply that fails verification: ' + bad };
      preRead[h.sha256] = text;
      continue;
    }
    if (lastSha === twinRel) return { ok: false, error: 'stage_pending repeated for a handle already supplied' };
    lastSha = twinRel;
    path = REPO_ROOT + '/' + twinRel;
  }
  return { ok: false, error: 'stage rounds exhausted' };
}
"""

# The hop a start script ends with; it needs ASK_RUN_ID and `first` (the run's `_startLoop` outcome).
# A chain hand-off is never emitted from inside a script (a workflow script holds no shell and no engine op): the result
# carries it back, and the EM's own process runs `dispatch.emit` and fires the chained run.
_CHAIN_FOLLOW_JS = r"""if (!first.ok) return _halted({ status: 'failed', run_id: ASK_RUN_ID, error: first.error });
const _firstHalt = _nestedHalt(first.result, 'start');
if (_firstHalt !== null) return { ...first.result, halted_by: _firstHalt };
const _firstHandoff = (first.result !== null && typeof first.result === 'object') ? first.result.__CHAIN_KEY__ : null;
if (_firstHandoff === null || typeof _firstHandoff !== 'object') return first.result;
const _handoffPath = (typeof _firstHandoff.path === 'string' && _firstHandoff.path !== '') ? _firstHandoff.path : null;
if (_handoffPath !== null) {
  return {
    ...first.result, status: 'chain_handoff', run_id: ASK_RUN_ID,
    chain_script_path: _handoffPath, chain_fire_args: _firstHandoff.fire_args || {},
    note: 'run ' + ASK_RUN_ID + ' ended with a chain hand-off whose chained run is already emitted at chain_script_path; fire it with Workflow({scriptPath: chain_script_path, args: chain_fire_args}); do not run dispatch.emit on the hand-off (it refuses params.path)',
  };
}
const { path: _hp, run_id: _hr, ok: _hk, error: _he, emit_error: _hx, fire_args: _hf, sizing: _hs, ..._chainEmitParams } = _firstHandoff;
return {
  ...first.result, status: 'chain_handoff', run_id: ASK_RUN_ID,
  chain_emit_params: _chainEmitParams,
  note: 'run ' + ASK_RUN_ID + ' ended with a chain hand-off whose chained run was not emitted' + (typeof _hx === 'string' && _hx !== '' ? ' (' + _hx + ')' : '') + '; run dispatch.emit with chain_emit_params as written (the hand-off with path, run_id, emit_error and sizing already stripped), then fire the path it returns with Workflow({scriptPath, args: fire_args})',
};
"""


def _stage_loop_values(start_args: Optional[dict] = None) -> dict:
    """The `_STAGE_LOOP_JS` placeholders; `start_args` rides every `workflow()` start the loop makes."""
    import json

    from coordinator_core.ops.dispatch_emit.fan_launcher import MAX_STAGE_ROUNDS, _twin_affixes
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX, STAGE_PENDING_KEY
    from coordinator_core.ops.dispatch_emit.reply_sidecar import LOOP_HOST_ARG, PRE_READ_ARG, READER_ROOT, VERIFY_REPLY_JS

    prefix, middle, suffix = _twin_affixes()
    return {
        "__LOOP_HOST_ARG__": json.dumps(LOOP_HOST_ARG),
        "__PRE_READ_ARG__": json.dumps(PRE_READ_ARG),
        "__READER_ROOT__": json.dumps(READER_ROOT),
        "__VERIFY_REPLY_JS__": VERIFY_REPLY_JS,
        "__MAX_ROUNDS__": str(MAX_STAGE_ROUNDS),
        "__TWIN_PREFIX__": json.dumps(prefix),
        "__TWIN_MIDDLE__": json.dumps(middle),
        "__TWIN_SUFFIX__": json.dumps(suffix),
        "__RUN_SCRIPT_SUFFIX__": json.dumps(RUN_SCRIPT_SUFFIX),
        "__START_ARGS__": json.dumps(start_args) if start_args else "null",
        "__PENDING_KEY__": STAGE_PENDING_KEY,
    }


def _brief_carry(params: dict) -> dict:
    """The EM-brief keys of `params` a chained run must receive unchanged: the brief (or its spill file) and its digest."""
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_DIGEST_PARAM

    return {k: params[k] for k in ("ask_brief", "ask_brief_file", EM_CONTEXT_DIGEST_PARAM) if params.get(k)}


def _chain_follow_values() -> dict:
    """The `_CHAIN_FOLLOW_JS` placeholder: the key a run's result carries its chain hand-off under."""
    from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

    return {"__CHAIN_KEY__": CHAIN_HANDOFF_KEY}
