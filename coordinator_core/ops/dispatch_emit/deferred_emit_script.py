"""The deferred-emit workflow script: renders a run script that emits one `dispatch.emit` params set through an
op-relay agent, then follows the launcher chain hand-off and answers every `stage_pending` with the staged twin.

Shared by the submit hook (a premint deferral, an emit that outran its budget, a fan child) and the EM-facing re-emit op."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Optional

# The emit-relay constants and helper shared by the deferred and direct-start scripts, which both relay a chain emit.
# Shared by the deferred-emit stage loop and the fan launcher: one copy, so the twin check cannot drift.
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


_EMIT_RELAY_JS = r"""const INVOKE = __INVOKE__;
const EMIT_OP = __EMIT_OP__;
const EMIT_SCHEMA = {
  type: 'object',
  required: ['path', 'run_id', 'fire_args'],
  properties: { path: { type: 'string' }, run_id: { type: 'string' }, fire_args: { type: 'object' }, error: { type: 'string' }, status: { type: 'string' }, retry_after: { type: 'number' }, retry_safe: { type: 'boolean' } },
};
// Trap: the relay can answer a quoted-empty path (`""` or `''`), which is not the empty string.
function _blankPath(p) {
  return typeof p !== 'string' || p.replace(/["'\s]/g, '') === '';
}
// A failed or refused emit ends the run halted: the engine reads `halted_by` off the returned object, and a return without it reads as a completed run that did no work.
function _halted(r) {
  return { ...r, halted_by: { halted: r.error, reason: r.error } };
}
"""


# Trap: a workflow script has no filesystem, so the receipt is read through a read-only relay; the started path is one
# whose `<script>.emitted.json` sha equals the script's own bytes, never the relay's word for where the script is.
# The command compares the two digests itself and prints MATCH or a MISMATCH line: the relay classifies one printed token and
# never copies a 64-hex digest, so a match cannot be lost to a mis-copy.
# Self-contained: the block is run alone under node by its test.
_RECEIPT_PATH_JS = r"""const RECEIPT_CHECK_ATTEMPTS = 3;
const RECEIPT_RETRY_WAIT_MS = 1000;
const RECEIPT_SCHEMA = {
  type: 'object',
  required: ['found'],
  properties: { found: { type: 'boolean' }, verdict: { type: 'string', enum: ['MATCH', 'MISMATCH'] }, detail: { type: 'string' }, error: { type: 'string' } },
};
function _receiptCandidates(reply) {
  const out = [];
  const add = (p) => { if (out.indexOf(p) === -1) out.push(p); };
  const p = reply && typeof reply.path === 'string' ? reply.path.trim().replace(/^["']+|["']+$/g, '') : '';
  const norm = p.replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  if (norm.endsWith('.mjs')) add((norm[0] === '/' || /^[A-Za-z]:\//.test(norm)) ? norm : REPO_ROOT + '/' + norm.replace(/^\.\//, ''));
  const id = reply && typeof reply.run_id === 'string' ? reply.run_id.trim() : '';
  if (/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(id)) add(REPO_ROOT + '/scratch/warp/' + id + '.workflow.mjs');
  return out;
}
async function _verifiedScriptPath(reply) {
  const cands = _receiptCandidates(reply);
  if (cands.length === 0) return { error: 'the deferred emit named neither a script path nor a run id to verify against an emit receipt' };
  // A headless runner calls the op in-process: the reply is not transcribed, so there is nothing to verify.
  if (typeof engineOp === 'function') return { path: cands[0] };
  const errors = [];
  for (const cand of cands) {
    // Trap: a re-sent emit under a stalled engine can still be writing the script and its receipt when the first read lands, so the two reads disagree for a moment; a mismatch is re-read before it is believed, and one that persists is refused.
    let verdict = '';
    for (let attempt = 1; attempt <= RECEIPT_CHECK_ATTEMPTS; attempt++) {
      if (attempt > 1) await new Promise((res) => setTimeout(res, RECEIPT_RETRY_WAIT_MS));
      const r = await agent(
        __AUTHORITY__
        // Trap: the receipt also carries em_brief.sha256 ahead of the top-level key, so the key path is read by the command, never chosen by the relay.
        + ' Run `python3 -c "import hashlib,json,sys; p=sys.argv[1]; r=str(json.load(open(p + \'.emitted.json\', encoding=\'utf-8\'))[\'sha256\']).strip().lower(); s=hashlib.sha256(open(p, \'rb\').read()).hexdigest(); print(\'MATCH\' if r == s else \'MISMATCH receipt sha256 \' + r + \' != script sha256 \' + s)" "' + cand + '"` (`python` in place of `python3` on Windows). Do not delete or modify any file. Then '
        + 'return found true with verdict MATCH when the line it printed is exactly MATCH, else verdict MISMATCH with the printed line verbatim in detail. '
        + 'When either file is missing or unreadable, return found false and the error text verbatim in the error field.',
        { label: 'receipt-check', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: RECEIPT_SCHEMA },
      );
      if (!r || r.found !== true) { verdict = 'no emit receipt for ' + cand + (r && r.error ? ' (' + r.error + ')' : ''); break; }
      if (String(r.verdict || '').trim().toUpperCase() !== 'MATCH') { verdict = 'emit receipt sha mismatch for ' + cand + ': ' + (String(r.detail || '').trim() || 'the receipt check did not report MATCH') + '; re-emit this run id so the script and its receipt are rewritten together'; continue; }
      verdict = '';
      break;
    }
    if (verdict === '') return { path: cand };
    errors.push(verdict);
  }
  return { error: errors.join('; ') };
}
"""

_DEFERRED_JS = r"""export const meta = { name: 'engine-ask-deferred-emit', description: __DESCRIPTION__ }
const REPO_ROOT = __REPO_ROOT__;
const PARAMS_FILE = __PARAMS_FILE__;
""" + _EMIT_RELAY_JS + _RECEIPT_PATH_JS + r"""// Trap: ask text carries quotes and `$(`; the command names a params file and never inlines the payload. Trap: a subagent relay is denied recursive or forced removal, so the prompt carries no removal and the file is left in scratch/warp.
const EMIT_PROMPT = __AUTHORITY__
  + ' Run `' + INVOKE + ' ' + EMIT_OP + ' --params-file "' + PARAMS_FILE + '"` once, with the command word exactly as written. '
  + 'Do not delete or modify any file. Then '
  + 'return path, run_id and fire_args from its JSON reply verbatim; when the reply carries status, retry_after or retry_safe, return those verbatim too. When the command is denied or fails, '
  + "return the command's error text verbatim in the error field, with path as an empty string and fire_args as {}; on success omit error. "
  + 'If you do not run the command for any reason, put that reason verbatim in the error field the same way.';
// Trap: handover_pending is a reply with no path and no error, taken only across stop-and-copy; wait it out, bounded.
const HANDOVER_MAX_ATTEMPTS = 3;
const HANDOVER_WAIT_FALLBACK_S = 5;
const HANDOVER_WAIT_CAP_S = 30;
function _isHandover(r) {
  return !!r && _blankPath(r.path) && (r.status === 'handover_pending' || (typeof r.error === 'string' && r.error.indexOf('handover_pending') !== -1));
}
// Trap: a -32004 reply means the warm client timed out while the engine may have finished the mint and the script write; its
// error text names the re-send, which a live run holding the same ask or sizing answers with that run, never a second mint.
const INDETERMINATE_MAX_RESENDS = 2;
// Trap: a retry_safe reply (staged-prompt-write-indeterminate) carries a non-blank path, so the blank-path gate must not apply to it; error text alone never qualifies.
function _isIndeterminate(r) {
  if (!!r && r.retry_safe === true) return true;
  return !!r && _blankPath(r.path) && typeof r.error === 'string'
    && (r.error.indexOf('-32004') !== -1 || r.error.indexOf('warm dispatch indeterminate') !== -1 || r.error.indexOf('resend_returns_existing_run') !== -1);
}
// Trap: emit_pending is a reply with no path: a different live emit holds this run id, so the re-send waits it out (total bound, not per attempt).
const EMIT_PENDING_TOTAL_WAIT_S = 120;
const EMIT_PENDING_FALLBACK_S = 2;
function _isEmitPending(r) {
  return !!r && _blankPath(r.path) && r.status === 'emit_pending';
}
let reply;
let _resends = 0;
let _pendingWaitedS = 0;
for (let attempt = 1; attempt <= HANDOVER_MAX_ATTEMPTS; attempt++) {
  // Trap: a headless runner supplies engineOp and calls the op in-process; the agent relay is the harness path.
  reply = typeof engineOp === 'function'
    ? await engineOp(EMIT_OP, { paramsFile: PARAMS_FILE })
    : await agent(
      EMIT_PROMPT,
      { label: 'deferred-emit', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
    );
  if (_isIndeterminate(reply) && _resends < INDETERMINATE_MAX_RESENDS) {
    _resends++;
    attempt--;
    continue;
  }
  if (_isEmitPending(reply) && _pendingWaitedS < EMIT_PENDING_TOTAL_WAIT_S) {
    const pendS = (typeof reply.retry_after === 'number' && reply.retry_after > 0) ? Math.min(reply.retry_after, HANDOVER_WAIT_CAP_S) : EMIT_PENDING_FALLBACK_S;
    _pendingWaitedS += pendS;
    await new Promise((res) => setTimeout(res, pendS * 1000));
    attempt--;
    continue;
  }
  if (!_isHandover(reply) || attempt === HANDOVER_MAX_ATTEMPTS) break;
  const waitS = (typeof reply.retry_after === 'number' && reply.retry_after > 0) ? Math.min(reply.retry_after, HANDOVER_WAIT_CAP_S) : HANDOVER_WAIT_FALLBACK_S;
  await new Promise((res) => setTimeout(res, waitS * 1000));
}
if (_isEmitPending(reply) && typeof reply.run_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(reply.run_id.trim())) {
  const _prid = reply.run_id.trim();
  return _halted({ status: 'minted_not_started', run_id: _prid, error: 'minted, not started: the emit of ' + _prid + ' was still running after ' + EMIT_PENDING_TOTAL_WAIT_S + 's; dispatch.minted_run start ' + _prid + ' once it lands' });
}
if (!reply || _blankPath(reply.path)) {
  return _halted({ status: 'emit_refused', error: (reply && reply.error) || (_isHandover(reply) ? 'handover_pending persisted across ' + HANDOVER_MAX_ATTEMPTS + ' emit attempts' : 'the deferred emit returned no script path') });
}
if (typeof reply.error === 'string' && reply.error.trim() !== '') {
  return _halted({ status: 'emit_refused', error: reply.error });
}
const _verified = await _verifiedScriptPath(reply);
if (_verified.error) {
  const _rid = (typeof reply.run_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(reply.run_id.trim())) ? reply.run_id.trim() : '';
  return _halted(_rid
    ? { status: 'minted_not_started', run_id: _rid, error: 'minted, not started: dispatch.minted_run start ' + _rid + ' (' + _verified.error + ')' }
    : { status: 'emit_refused', error: _verified.error });
}
const scriptPath = _verified.path;
__START__
"""


# The start block of a deferred script run at depth 1: the ask is emitted as a launcher child, so an M+ ask hands its
# chain back (CHAIN_HANDOFF_KEY) instead of calling workflow() from depth 2, and this script starts the chained run.
# Trap: a launcher-child script holds no workflow() reader, so a stage_pending return is answered with the staged twin.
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

# The chain hop both start scripts share; it needs ASK_RUN_ID, ASK_SCRIPT_PATH and `first` (the ask run's `_startLoop` outcome).
_CHAIN_FOLLOW_JS = r"""// Trap: a relaying agent mis-copies run_id (the ask's own id); the script path's basename is the run id, so never read the relayed one.
function _pathRunId(p) {
  const b = p.replace(/\\/g, '/').split('/').pop();
  return (b.endsWith(RUN_SCRIPT_SUFFIX) && b.indexOf('.staged-') === -1) ? b.slice(0, b.length - RUN_SCRIPT_SUFFIX.length) : '';
}
function _isScriptPath(p) {
  return typeof p === 'string' && p.trim().replace(/["']+$/, '').endsWith('.mjs');
}
if (!first.ok) return _halted({ status: 'failed', run_id: ASK_RUN_ID, error: first.error });
const handoff = (first.result !== null && typeof first.result === 'object') ? first.result.__CHAIN_KEY__ : null;
if (handoff === null || typeof handoff !== 'object') return first.result;
// Trap: one hop only. A gate agent that already ran dispatch.emit leaves its reply keys in the hand-off; those are never emit params. emit_error is a launcher child's failed retry: dispatch.emit refuses it as a key, so the hop emits without it.
const { path: _rp, run_id: _rr, ok: _rk, error: _re, emit_error: _ee, fire_args: _rf, ...chainParams } = handoff;
const _fail = (why) => _halted({ status: 'failed', run_id: ASK_RUN_ID, error: 'the chained run did not complete (' + why + '); the ask run ' + ASK_RUN_ID + ' stays resumable' });
// Trap: the payload is one single-quoted argument, never a heredoc (PowerShell cannot parse one); JSON.stringify escapes every newline so it is one line, and the quote and every non-ASCII char are \u-escaped so the argument holds no `'`.
// Trap: the hand-off the ask script returns names the sizing and no EM brief, so the chained run would compose without it; the deferred params' brief keys ride the hop.
// Trap: an LLM retypes a 64-hex digest wrongly, so the brief keys never enter the relay's prompt: the emitting script wrote them, with the launcher flag, session_id and target_root, to _carryFile, and the fixed command merges that file over the hand-off.
// Trap: sizing_path and chain_parent exist only after the ask run returns and a workflow script has no filesystem, so the fixed command reads them from the ask run's own run.json (sizing_rel) and a run-id argument, never from the JSON argument.
const _carryFile = __CARRY_FILE__;
const _askId = _pathRunId(ASK_SCRIPT_PATH) || ASK_RUN_ID;
const _fromRunJson = _carryFile !== '' && chainParams.ask === true && typeof chainParams.sizing_path === 'string'
  && typeof _askId === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(_askId) && (chainParams.chain_parent === undefined || chainParams.chain_parent === _askId);
const { ask: _xa, sizing_path: _xs, session_id: _xi, target_root: _xt, chain_parent: _xc, launcher_child: _xl, ...chainExtras } = chainParams;
const _chainJson = JSON.stringify(_fromRunJson ? chainExtras : (_carryFile !== '' ? chainParams : { ...chainParams, __LAUNCHER_PARAM__: true }));
// Trap: warp_home in the carry file serves only the run.json join; a hand-off with no ask/sizing_path (a research sizing) takes this merge, and dispatch.emit refuses the key.
const _mergePy = "import json,sys; d=json.loads(sys.argv[2]); c=json.load(open(sys.argv[1], encoding='utf-8')); c.pop('warp_home', None); d.update(c); print(json.dumps(d))";
const _runJsonPy = "import json,os,sys; c=json.load(open(sys.argv[1], encoding='utf-8')); d=json.loads(sys.argv[3]); r=json.load(open(os.path.join(c.pop('warp_home'), sys.argv[2], 'run.json'), encoding='utf-8')); d.update(ask=True, sizing_path=r['sizing_rel'], chain_parent=sys.argv[2]); d.update(c); print(json.dumps(d))";
const _chainArg = "'" + _chainJson.replace(/[\u007f-￿]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')).replace(/'/g, '\\u0027') + "'";
const _emitTail = ' | ' + INVOKE + ' ' + EMIT_OP + ' --params-file -';
const _emitCmd = _fromRunJson
  ? __PYTHON__ + ' -c "' + _runJsonPy + '" "' + _carryFile + '" "' + _askId + '" ' + _chainArg + _emitTail
  : (_carryFile !== ''
    ? __PYTHON__ + ' -c "' + _mergePy + '" "' + _carryFile + '" ' + _chainArg + _emitTail
    : INVOKE + ' ' + EMIT_OP + ' ' + _chainArg);
let chain;
if (typeof _re === 'string' && _re !== '') return _fail('emit failed: ' + _re);
function _relayEmit() {
  return agent(
    __AUTHORITY__
    + ' Run this command once, with the command word exactly as written and the single-quoted JSON argument copied byte for byte:\n'
    + _emitCmd + '\n\n'
    + 'Then '
    + 'return path, run_id and fire_args from its JSON reply verbatim. When the command is denied or fails, '
    + "return the command's error text verbatim in the error field, with path as an empty string and fire_args as {}; on success omit error. "
    + 'If you do not run the command for any reason, put that reason verbatim in the error field the same way.',
    { label: 'chain-emit', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
  );
}
// Trap: the path basename is the trusted run id; the emit's minted run_id stands in only when the basename yields none (a path the
// suffix/staged check rejects), and the ask-equal refusal below still catches a relay that copied the ask's own id.
function _runIdOf(c) {
  const fromPath = _pathRunId(c.path);
  return (fromPath === '' && typeof c.run_id === 'string') ? c.run_id.trim() : fromPath;
}
const _askNamed = (id) => id === ASK_RUN_ID || id === _pathRunId(ASK_SCRIPT_PATH);
// Trap: a hand-off path that is not a `.mjs` script (the L-sized ask's handoff .md) is never started; the hop emits its own chained run.
if (!_blankPath(_rp) && _isScriptPath(_rp)) {
  chain = { path: _rp, run_id: _rr, fire_args: (_rf !== null && typeof _rf === 'object') ? _rf : {} };
  // Trap: a hand-off naming the ask's own run is never started; the hop mints its own chained run once, and that emit naming the ask again still fails below.
  if (_askNamed(_runIdOf(chain))) chain = await _relayEmit();
} else {
  chain = await _relayEmit();
}
if (!chain || _blankPath(chain.path)) return _fail((chain && chain.error) || 'the chain emit returned no script path');
if (!_isScriptPath(chain.path)) return _fail('the chain emit returned a non-script path ' + JSON.stringify(chain.path));
const _chainRun = _runIdOf(chain);
if (_chainRun === '' || _askNamed(_chainRun)) return _fail('chain emit path run id ' + JSON.stringify(_chainRun) + ' is not a fresh run id (path ' + JSON.stringify(chain.path) + ')');
const chained = await _startLoop(_normPath(chain.path));
if (!chained.ok) return _fail(chained.error);
const r = chained.result;
if (r !== null && typeof r === 'object' && r.__CHAIN_KEY__) return _fail('the chained run returned a second hand-off');
return (r !== null && typeof r === 'object') ? { ...r, chained_from: ASK_RUN_ID } : { chained: r, chained_from: ASK_RUN_ID };
"""
_DEFERRED_START_JS = _STAGE_LOOP_JS + r"""const ASK_RUN_ID = reply.run_id;
const ASK_SCRIPT_PATH = scriptPath;
// Trap: a script (or staged twin) holding its own workflow() stage reader is refused at depth 2 under this script, so it is handed back to be fired top-level.
const READER_HANDOFF = __READER_HANDOFF__;
if (READER_HANDOFF !== null) {
  return {
    status: 'start_handoff', run_id: ASK_RUN_ID, script_path: _normPath(READER_HANDOFF), fire_args: reply.fire_args || {},
    note: 'run ' + ASK_RUN_ID + ' holds its own stage reader, which cannot run below this script; fire it top-level with Workflow({scriptPath: script_path, args: fire_args})',
  };
}
const first = await _startLoop(ASK_SCRIPT_PATH);
""" + _CHAIN_FOLLOW_JS


#: Longest inline `ask_brief` a deferred script re-types through its relay agent; a longer one rides a repo file.
#: Trap: the relay agent re-types inline params and can mangle a key (seen: `ask_brief_placeholder`); the bar stays low to shrink that surface.
DEFERRED_BRIEF_INLINE_MAX = 200

def _spill_long_brief(root: Path, params: dict) -> dict:
    """`params` with an inline `ask_brief` past `DEFERRED_BRIEF_INLINE_MAX` moved to `scratch/warp/` as `ask_brief_file`,
    so the relay's copied command stays short. Trap: a relay re-typing a long brief mangles the params keys."""
    brief = params.get("ask_brief")
    if not isinstance(brief, str) or len(brief) <= DEFERRED_BRIEF_INLINE_MAX or params.get("ask_brief_file"):
        return params
    spill = root / "scratch" / "warp" / f"defer-brief-{uuid.uuid4().hex[:12]}.md"
    spill.parent.mkdir(parents=True, exist_ok=True)
    spill.write_text(brief, encoding="utf-8", newline="\n")
    return {**{k: v for k, v in params.items() if k != "ask_brief"}, "ask_brief_file": spill.relative_to(root).as_posix()}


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


def _chain_follow_values(carry_file: Optional[str] = None) -> dict:
    """The `_CHAIN_FOLLOW_JS` and `_EMIT_RELAY_JS` placeholders shared by both start scripts; the brief keys, launcher flag and
    target_root ride the chain hop through `carry_file` (a JSON file the writing script made), never through the relay agent's prompt."""
    import json

    from coordinator_core.ops.dispatch_emit.fan_launcher import _EMIT_OP, _INVOKE, EMIT_RELAY_AUTHORITY, LAUNCHER_CHILD_EMIT_PARAM
    from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

    return {
        "__CHAIN_KEY__": CHAIN_HANDOFF_KEY,
        "__CARRY_FILE__": json.dumps(carry_file or ""),
        "__PYTHON__": json.dumps("python" if os.name == "nt" else "python3"),
        "__LAUNCHER_PARAM__": LAUNCHER_CHILD_EMIT_PARAM,
        "__AUTHORITY__": json.dumps(EMIT_RELAY_AUTHORITY),
        "__INVOKE__": json.dumps(_INVOKE),
        "__EMIT_OP__": json.dumps(_EMIT_OP),
    }


#: The launcher meta description per deferral branch, shown to the EM as the workflow's title.
BRANCH_DESCRIPTIONS = {
    "premint": "Emits and starts one submission whose run id the hook minted; the emit runs here by design",
    "overrun": "Emits and starts one submission whose emit outran the hook budget",
    "fan_child": "Emits and starts one fan child; the launcher defers each child's emit",
    "reemit": "Re-emits and starts one submission by hand through dispatch.reemit",
}


def _deferral_branch(params: dict, branch: Optional[str]) -> str:
    """The deferral branch of `params`: `branch` when the caller names it, else read from the params themselves.
    Trap: params cannot tell a re-emit from an unminted overrun, so only the re-emit op passes `branch`."""
    from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM

    if branch is not None:
        return branch
    if params.get(LAUNCHER_CHILD_EMIT_PARAM) is True:
        return "fan_child"
    return "premint" if params.get("preminted_run_id") else "overrun"


def _reader_handoff(root: Path, params: dict) -> Optional[str]:
    """Repo-relative script of the preminted run that already holds a `workflow()` reader (see `minted_run.reader_script_rel`), else None.
    Trap: a workflow script has no filesystem, so the decision is taken here and baked in; a run emitted fresh as a launcher child holds none."""
    from coordinator_core.ops.dispatch_emit import minted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    run_id = params.get("preminted_run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        return None
    return minted_run.reader_script_rel(root, run_id, f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}")


def write_deferred_script(root: Path, params: dict, *, branch: Optional[str] = None) -> Path:
    """A script under `scratch/warp/` that re-runs `dispatch.emit(params)` through an op-relay agent and starts what it emits.

    `branch` (a `BRANCH_DESCRIPTIONS` key) picks the launcher's meta description; None derives it from `params`."""
    import json

    branch = _deferral_branch(params, branch)
    if branch not in BRANCH_DESCRIPTIONS:
        raise ValueError(f"unknown deferral branch {branch!r}")

    from coordinator_core.ops.dispatch_emit.fan_launcher import (
        _EMIT_OP, _INVOKE, DEFERRED_EMIT_KEY, EMIT_RELAY_AUTHORITY, LAUNCHER_CHILD_EMIT_PARAM,
    )

    # A launcher starts this script as its child, and a child cannot call workflow(): it hands the emit back instead.
    # Trap: the relay runs `dispatch.emit` over the CLI, which is repo-unkeyed; the in-hook emit got the root
    # in-process, so a raw ask carries none and the CLI emit refuses "requires repo_root or target_root".
    if not params.get("target_root"):
        params = {**params, "target_root": Path(root).as_posix()}
    params = _spill_long_brief(root, params)
    stem = f"defer-{uuid.uuid4().hex[:12]}"
    if params.get(LAUNCHER_CHILD_EMIT_PARAM) is True:
        start = f"return {{ {DEFERRED_EMIT_KEY}: {{ path: scriptPath, run_id: reply.run_id, fire_args: reply.fire_args || {{}} }} }};"
    else:
        params = {**params, LAUNCHER_CHILD_EMIT_PARAM: True}
        # warp_home comes from record_homes so the relay's fixed command never hand-builds a state/<kind> join.
        from coordinator_core.session import record_homes

        carry = {**_brief_carry(params), LAUNCHER_CHILD_EMIT_PARAM: True, "target_root": params["target_root"],
                 "warp_home": Path(record_homes.home_dir(params["target_root"], "warp")).as_posix()}
        if isinstance(params.get("session_id"), str) and params["session_id"]:
            carry["session_id"] = params["session_id"]
        carry_path = root / "scratch" / "warp" / f"{stem}.carry.json"
        carry_path.parent.mkdir(parents=True, exist_ok=True)
        carry_path.write_text(json.dumps(carry, ensure_ascii=True), encoding="utf-8", newline="\n")
        carry_file = carry_path.as_posix()
        start_values = {
            **_stage_loop_values(),
            **_chain_follow_values(carry_file),
            "__READER_HANDOFF__": json.dumps(_reader_handoff(root, params)),
        }
        start = re.sub("|".join(start_values), lambda m: start_values[m.group(0)], _DEFERRED_START_JS)
    params_json = json.dumps(params, default=str, ensure_ascii=True)
    spill = root / "scratch" / "warp" / f"defer-params-{uuid.uuid4().hex[:12]}.json"
    spill.parent.mkdir(parents=True, exist_ok=True)
    spill.write_text(params_json, encoding="utf-8", newline="\n")
    params_file = spill.as_posix()
    values = {
        "__DESCRIPTION__": json.dumps(BRANCH_DESCRIPTIONS[branch]),
        "__START__": start,
        "__REPO_ROOT__": json.dumps(Path(root).as_posix()),
        "__PARAMS_FILE__": json.dumps(params_file),
        "__INVOKE__": json.dumps(_INVOKE),
        "__EMIT_OP__": json.dumps(_EMIT_OP),
        "__AUTHORITY__": json.dumps(EMIT_RELAY_AUTHORITY),
    }
    script = root / "scratch" / "warp" / f"{stem}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    body = re.sub("|".join(values), lambda m: values[m.group(0)], _DEFERRED_JS)
    # Encoded once and written raw, so the receipt hashes what landed without a read-back.
    script_bytes = body.encode("utf-8")
    script.write_bytes(script_bytes)
    from coordinator_core.ops.workflow_fire.receipt import write_fire_receipt

    write_fire_receipt(script, script_bytes=script_bytes)
    return script
