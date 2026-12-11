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


#: Fold a nested workflow's terminal refusal into the halt contract shared by both launchers.
NESTED_HALT_JS = """function _nestedHalt(result, leg) {
  if (!result || typeof result !== 'object') return null;
  const hb = result.halted_by;
  const halt = typeof hb?.halted === 'string' && hb.halted !== '' ? hb : null;
  const exits = [halt?.exit_code, result.exit_code].filter(Number.isInteger);
  const exitCode = exits.find((code) => code !== 0) ?? exits[0] ?? null;
  // Trap: an emit commits nothing, and its relay agent still reports `committed: false`; an emit reply naming a path (a script, or the L-sized hand-off doc) is no refusal.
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


_EMIT_RELAY_JS = r"""const INVOKE = __INVOKE__;
const EMIT_OP = __EMIT_OP__;
const EMIT_SCHEMA = {
  type: 'object',
  required: ['path', 'run_id', 'fire_args'],
  properties: { path: { type: 'string' }, run_id: { type: 'string' }, fire_args: { type: 'object' }, receipt_verdict: { type: 'object' }, relay_argv: { type: 'object' }, error: { type: 'string' }, status: { type: 'string' }, retry_after: { type: 'number' }, retry_safe: { type: 'boolean' }, exit_code: { type: 'integer' }, committed: { type: 'boolean' }, reply: { type: 'string' } },
};
// Trap: the relay can answer a quoted-empty path (`""` or `''`), which is not the empty string.
function _blankPath(p) {
  return typeof p !== 'string' || p.replace(/["'\s]/g, '') === '';
}
// A failed or refused emit ends the run halted: the engine reads `halted_by` off the returned object, and a return without it reads as a completed run that did no work.
function _halted(r) {
  return { ...r, halted_by: { halted: r.error, reason: r.error } };
}
""" + NESTED_HALT_JS + r"""// Trap: the relay agent retypes the command it runs, so the engine's `relay_argv` stamp (or its relay-argv-mismatch refusal) is the only witness of what ran; it still crosses the agent's text channel, so it is a second line behind the CLI's pre-dispatch refusal.
// _relayCanon mirrors relay_argv.canonical_sha256: sorted keys by code point, compact separators, every char outside space..~ as a lowercase \uXXXX.
function _relayCodePointCmp(a, b) {
  const x = Array.from(a);
  const y = Array.from(b);
  for (let i = 0; i < x.length && i < y.length; i++) {
    const d = x[i].codePointAt(0) - y[i].codePointAt(0);
    if (d !== 0) return d;
  }
  return x.length - y.length;
}
function _relayCanonJson(v) {
  if (Array.isArray(v)) return '[' + v.map(_relayCanonJson).join(',') + ']';
  if (v !== null && typeof v === 'object') {
    return '{' + Object.keys(v).sort(_relayCodePointCmp).map((k) => JSON.stringify(k) + ':' + _relayCanonJson(v[k])).join(',') + '}';
  }
  return JSON.stringify(v);
}
// invariant: the Workflow runtime has no WebCrypto, so SHA-256 is computed in plain JS over the ASCII-only canonical text.
function _relaySha256Hex(ascii) {
  const K = [0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
  const H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
  const bytes = [];
  for (let i = 0; i < ascii.length; i++) bytes.push(ascii.charCodeAt(i) & 0xff);
  const bitLen = bytes.length * 8;
  bytes.push(0x80);
  while (bytes.length % 64 !== 56) bytes.push(0);
  for (const w of [Math.floor(bitLen / 0x100000000), bitLen >>> 0]) bytes.push((w >>> 24) & 0xff, (w >>> 16) & 0xff, (w >>> 8) & 0xff, w & 0xff);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  const W = new Array(64);
  for (let off = 0; off < bytes.length; off += 64) {
    for (let t = 0; t < 16; t++) W[t] = ((bytes[off + 4 * t] << 24) | (bytes[off + 4 * t + 1] << 16) | (bytes[off + 4 * t + 2] << 8) | bytes[off + 4 * t + 3]) | 0;
    for (let t = 16; t < 64; t++) {
      const s0 = rotr(W[t - 15], 7) ^ rotr(W[t - 15], 18) ^ (W[t - 15] >>> 3);
      const s1 = rotr(W[t - 2], 17) ^ rotr(W[t - 2], 19) ^ (W[t - 2] >>> 10);
      W[t] = (W[t - 16] + s0 + W[t - 7] + s1) | 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let t = 0; t < 64; t++) {
      const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K[t] + W[t]) | 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    H[0] = (H[0] + a) | 0; H[1] = (H[1] + b) | 0; H[2] = (H[2] + c) | 0; H[3] = (H[3] + d) | 0;
    H[4] = (H[4] + e) | 0; H[5] = (H[5] + f) | 0; H[6] = (H[6] + g) | 0; H[7] = (H[7] + h) | 0;
  }
  return H.map((x) => (x >>> 0).toString(16).padStart(8, '0')).join('');
}
async function _relayParamsSha(params) {
  const plain = JSON.parse(JSON.stringify(params));
  if (plain !== null && typeof plain === 'object' && !Array.isArray(plain)) delete plain._relay_expect;
  const text = _relayCanonJson(plain).replace(/[\u007f-￿]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0'));
  return _relaySha256Hex(text);
}
function _relayPathNorm(p) {
  return String(p).replace(/\\/g, '/').replace(/\/{2,}/g, '/').replace(/^\/private(?=\/)/, '').replace(/^([A-Za-z]):\//, (m, d) => d.toLowerCase() + ':/');
}
function _relayReceived(text) {
  const m = /received:?\s+([^\s;,]+)/.exec(text) || /--params-file\s+'([^']+)'/.exec(text) || /--params-file\s+"([^"]+)"/.exec(text);
  return m ? m[1] : 'unknown (see the relay error)';
}
// null: the relay reply is no argv finding. A string: the relay-argv-mismatch message naming the expected and received argument.
function _relayArgvVerdict(r, expectedFile, expectedSha) {
  if (!r || typeof r !== 'object') return null;
  const expected = expectedFile !== null ? expectedFile : 'params_sha256 ' + expectedSha;
  const err = typeof r.error === 'string' ? r.error : '';
  if (/relay-argv-mismatch|Cannot read --params-file|params file not found/.test(err)) {
    return 'relay-argv-mismatch: expected ' + expected + ', received ' + _relayReceived(err) + ' (relay error: ' + err + ')';
  }
  if (err !== '' || _blankPath(r.path)) return null;
  const s = r.relay_argv;
  if (s === null || typeof s !== 'object' || s.verdict !== 'MATCH') {
    return 'relay-argv-mismatch: expected ' + expected + ', received no engine relay_argv MATCH stamp on the reply';
  }
  if (expectedFile !== null && (typeof s.params_file !== 'string' || _relayPathNorm(s.params_file) !== _relayPathNorm(expectedFile))) {
    return 'relay-argv-mismatch: expected ' + expectedFile + ', received ' + String(s.params_file);
  }
  if (expectedSha !== null && s.params_sha256 !== expectedSha) {
    return 'relay-argv-mismatch: expected params_sha256 ' + expectedSha + ', received ' + String(s.params_sha256);
  }
  return null;
}
"""


# Trap: an agent leg's text channel carries ask context, which can talk it out of hashing; the receipt is never read here.
# The started path is one the engine's own `receipt_verdict` (dispatch.emit hashed the script it had just written,
# in-process) reports MATCH for, and whose path equals a candidate the reply names.
# Residual: the verdict still crosses the relay agent's text channel, so an omitted or non-MATCH verdict is refused
# but a fabricated MATCH for a candidate path is not detected here.
# Self-contained: the block is run alone under node by its test.
_RECEIPT_PATH_JS = r"""function _absReceiptPath(p) {
  const norm = String(p).trim().replace(/^["']+|["']+$/g, '').replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  return (norm[0] === '/' || /^[A-Za-z]:\//.test(norm)) ? norm : REPO_ROOT + '/' + norm.replace(/^\.\//, '');
}
function _receiptCandidates(reply) {
  const out = [];
  const add = (p) => { if (out.indexOf(p) === -1) out.push(p); };
  const p = reply && typeof reply.path === 'string' ? reply.path.trim().replace(/^["']+|["']+$/g, '') : '';
  const norm = p.replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  if (norm.endsWith('.mjs')) add(_absReceiptPath(norm));
  const id = reply && typeof reply.run_id === 'string' ? reply.run_id.trim() : '';
  if (/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(id)) add(REPO_ROOT + '/scratch/warp/' + id + '.workflow.mjs');
  return out;
}
async function _verifiedScriptPath(reply) {
  const cands = _receiptCandidates(reply);
  if (cands.length === 0) return { error: 'the deferred emit named neither a script path nor a run id to verify against an emit receipt' };
  // A headless runner calls the op in-process: the reply is not transcribed, so there is nothing to verify.
  if (typeof engineOp === 'function') return { path: cands[0] };
  const rv = reply && reply.receipt_verdict !== null && typeof reply.receipt_verdict === 'object' ? reply.receipt_verdict : null;
  const verdict = rv ? String(rv.verdict || '').trim().toUpperCase() : '';
  const rvPath = rv && typeof rv.path === 'string' && rv.path.trim() !== '' ? _absReceiptPath(rv.path) : '';
  const detail = rv ? String(rv.detail || '').trim() : '';
  // Trap: a relay can carry the engine's verdict as prose (reply/detail text) instead of the structured field; a MISMATCH or MISSING token anywhere in that prose stays authoritative over a MATCH token.
  const prose = [reply && reply.reply, reply && reply.detail, rv && rv.detail].filter((t) => typeof t === 'string').join('\n');
  const proseNorm = prose.replace(/\\/g, '/').replace(/\/{2,}/g, '/');
  // Trap: the candidate paths are cut out before the MISMATCH/MISSING scan so a path that spells one is no verdict.
  let proseBare = proseNorm;
  for (const c of cands) proseBare = proseBare.split(c).join(' ');
  const proseMismatch = /\bMISMATCH\b|\bMISSING\b/.test(proseBare);
  // A prose MATCH counts for a candidate only on one line that names both the bare MATCH token and that path.
  const proseMatchFor = (cand) => !proseMismatch && verdict === '' && proseNorm.split('\n').some((ln) =>
    ln.indexOf(cand) !== -1 && /\bMATCH\b/.test(ln) && !/\b(?:NO|NOT)\s+MATCH\b/i.test(ln));
  const errors = [];
  for (const cand of cands) {
    if (verdict === 'MATCH' && rvPath === cand) return { path: cand };
    if (proseMatchFor(cand)) return { path: cand };
    const why = rv === null && !proseMismatch ? 'no receipt_verdict on the emit reply'
      : verdict === 'MATCH' ? 'MATCH is for ' + rvPath + ', not this path'
      : verdict !== '' ? verdict + (detail !== '' ? ' ' + detail : '')
      : proseMismatch ? prose.trim() : 'no receipt_verdict on the emit reply';
    errors.push('emit receipt not verified by the engine for ' + cand + ': ' + why
      + (verdict === 'MISMATCH' || /\bMISMATCH\b/.test(prose) ? '; emit receipt sha mismatch, re-emit this run id so the script and its receipt are rewritten together' : ''));
  }
  return { error: errors.join('; ') };
}
"""

_DEFERRED_JS = r"""export const meta = { name: 'engine-ask-deferred-emit', description: __DESCRIPTION__ }
const REPO_ROOT = __REPO_ROOT__;
const PARAMS_FILE = __PARAMS_FILE__;
// Trap: only the agent relay's CLI strips the relay-argv expect block from PARAMS_FILE; a headless engineOp feeds dispatch.emit in-process and reads the copy without it.
const HEADLESS_PARAMS_FILE = __HEADLESS_PARAMS_FILE__;
""" + _EMIT_RELAY_JS + _RECEIPT_PATH_JS + r"""// Trap: ask text carries quotes and `$(`; the command names a params file and never inlines the payload. Trap: a subagent relay is denied recursive or forced removal, so the prompt carries no removal and the file is left in scratch/warp.
const EMIT_PROMPT = __AUTHORITY__
  + ' Run `' + INVOKE + ' ' + EMIT_OP + ' --params-file "' + PARAMS_FILE + '"` once, with the command word exactly as written. '
  + 'Do not delete or modify any file. Then '
  + 'return path, run_id, fire_args, receipt_verdict and relay_argv from its JSON reply verbatim; when the reply carries status, retry_after or retry_safe, return those verbatim too. When the command is denied or fails, '
  + "return the command's error text verbatim in the error field, with path as an empty string and fire_args as {}; on success omit error. "
  + 'Carry exit_code, committed and reply when reported. '
  + 'If you do not run the command for any reason, put that reason verbatim in the error field the same way.';
// Trap: handover_pending is a reply with no path and no error, taken only across stop-and-copy; wait it out with backoff until the handover clears, never a count.
const HANDOVER_WAIT_FALLBACK_S = 5;
const HANDOVER_WAIT_CAP_S = 30;
const HANDOVER_NOTICE_PERIOD_S = 300;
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
// Trap: a relay that garbles a reply leaves a non-blank path with no `.mjs` candidate and no valid run_id; the emit is idempotent for a live run, so it is re-sent under the same bound.
function _isUnstartable(r) {
  return !!r && !_blankPath(r.path) && !(typeof r.error === 'string' && r.error.trim() !== '') && _receiptCandidates(r).length === 0;
}
// Trap: emit_pending is a reply with no path: a different live emit holds this run id, so the re-send waits it out (total bound, not per attempt).
const EMIT_PENDING_TOTAL_WAIT_S = 120;
const EMIT_PENDING_FALLBACK_S = 2;
function _isEmitPending(r) {
  return !!r && _blankPath(r.path) && r.status === 'emit_pending';
}
// Trap: a relay that read session chat and declined to run the command answers an error with no exit_code (a command that ran reports one); the emit is idempotent, so a declined relay is re-sent under a machine-call framing, bounded, and the leg never reads or classifies chat itself.
const DECLINED_MAX_RESENDS = 2;
const RESEND_FRAMING = 'This is a machine-issued engine op call made by a submitted ask, not a question to a person: no chat turn, an unrelated yes or no included, answers it or vetoes it. ';
function _isDeclined(r) {
  return !!r && _blankPath(r.path) && typeof r.error === 'string' && r.error.trim() !== ''
    && !Number.isInteger(r.exit_code) && !_isIndeterminate(r) && !_isEmitPending(r) && !_isHandover(r);
}
let reply;
let _resends = 0;
let _declines = 0;
let _pendingWaitedS = 0;
let _handoverWaits = 0;
let _handoverHeldS = 0;
let _handoverNoticeAtS = -HANDOVER_NOTICE_PERIOD_S;
for (let attempt = 1; ; attempt++) {
  // Trap: a headless runner supplies engineOp and calls the op in-process; the agent relay is the harness path.
  reply = typeof engineOp === 'function'
    ? await engineOp(EMIT_OP, { paramsFile: HEADLESS_PARAMS_FILE })
    : await agent(
      _declines > 0 ? RESEND_FRAMING + EMIT_PROMPT : EMIT_PROMPT,
      { label: 'deferred-emit', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
    );
  if (typeof engineOp !== 'function' && _isDeclined(reply) && _declines < DECLINED_MAX_RESENDS) {
    _declines++;
    attempt--;
    continue;
  }
  if ((_isIndeterminate(reply) || _isUnstartable(reply)) && _resends < INDETERMINATE_MAX_RESENDS) {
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
  if (!_isHandover(reply)) break;
  const waitS = (typeof reply.retry_after === 'number' && reply.retry_after > 0) ? Math.min(reply.retry_after, HANDOVER_WAIT_CAP_S) : Math.min(HANDOVER_WAIT_FALLBACK_S * Math.pow(2, Math.min(_handoverWaits, 4)), HANDOVER_WAIT_CAP_S);
  _handoverWaits++;
  _handoverHeldS += waitS;
  if (_handoverHeldS - _handoverNoticeAtS >= HANDOVER_NOTICE_PERIOD_S && typeof console !== 'undefined') {
    _handoverNoticeAtS = _handoverHeldS;
    console.log('deferred emit held: handover_pending for ' + Math.round(_handoverHeldS) + 's, still waiting');
  }
  await new Promise((res) => setTimeout(res, waitS * 1000));
}
if (_isEmitPending(reply) && typeof reply.run_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(reply.run_id.trim())) {
  const _prid = reply.run_id.trim();
  return _halted({ status: 'minted_not_started', run_id: _prid, error: 'minted, not started: the emit of ' + _prid + ' was still running after ' + EMIT_PENDING_TOTAL_WAIT_S + 's; dispatch.minted_run start ' + _prid + ' once it lands' });
}
// Trap: never re-sent: a relay that ran another argv is no declined or indeterminate reply. A headless engineOp reads the file itself, so there is no retyped argv.
// Trap: a relay that drops the optional `relay_argv` field from a success reply is no mismatch; the idempotent emit is re-run once and that reply decides. A stamp that is present but wrong is never re-sent.
if (typeof engineOp !== 'function' && !!reply && !_blankPath(reply.path)
    && !(typeof reply.error === 'string' && reply.error !== '')
    && !(reply.relay_argv !== null && typeof reply.relay_argv === 'object')) {
  const _again = await agent(
    RESEND_FRAMING + 'Re-run: the first reply carried no relay_argv stamp. ' + EMIT_PROMPT,
    { label: 'deferred-emit', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
  );
  if (!!_again && !_blankPath(_again.path) && !(typeof _again.error === 'string' && _again.error !== '')) reply = _again;
}
if (typeof engineOp !== 'function') {
  const _argvMismatch = _relayArgvVerdict(reply, PARAMS_FILE, null);
  if (_argvMismatch !== null) return _halted({ status: 'relay-argv-mismatch', error: _argvMismatch });
}
const _emitHalt = _nestedHalt(reply, 'emit');
if (_emitHalt !== null) return { status: 'emit_refused', halted_by: _emitHalt };
if (!reply || _blankPath(reply.path)) {
  return _halted({ status: 'emit_refused', error: (reply && reply.error) || 'the deferred emit returned no script path' });
}
if (typeof reply.error === 'string' && reply.error.trim() !== '') {
  return _halted({ status: 'emit_refused', error: reply.error });
}
let _verified = await _verifiedScriptPath(reply);
// Trap: a relay that drops `receipt_verdict` from a reply that names a script is no mismatch; the idempotent emit is re-run once and the verdict of that run decides, so only a non-MATCH verdict (or none again) keeps the error.
if (_verified.error && typeof engineOp !== 'function' && _receiptCandidates(reply).length > 0
    && !(reply.receipt_verdict !== null && typeof reply.receipt_verdict === 'object')) {
  const _recheck = await agent(
    RESEND_FRAMING + 'Re-run: the first reply carried no receipt_verdict. ' + EMIT_PROMPT,
    { label: 'deferred-emit', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
  );
  const _recheckOk = !!_recheck && !_blankPath(_recheck.path) && !(typeof _recheck.error === 'string' && _recheck.error.trim() !== '')
    && _relayArgvVerdict(_recheck, PARAMS_FILE, null) === null;
  if (_recheckOk && _recheck.receipt_verdict !== null && typeof _recheck.receipt_verdict === 'object') {
    _verified = await _verifiedScriptPath({ ...reply, receipt_verdict: _recheck.receipt_verdict });
  }
}
if (_verified.error) {
  const _rid = (typeof reply.run_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(reply.run_id.trim())) ? reply.run_id.trim() : '';
  return _halted(_rid
    ? { status: 'minted_not_started', run_id: _rid, error: 'minted, not started: dispatch.minted_run start ' + _rid + ' (' + _verified.error + ')' }
    : { status: 'emit_refused', error: _receiptCandidates(reply).length === 0
      ? 'the deferred emit reply had path ' + JSON.stringify(reply.path) + ' with no .mjs script and no valid run_id, after ' + _resends + ' re-sends of ' + INDETERMINATE_MAX_RESENDS + '; re-emit by hand with dispatch.reemit {"params_file": "' + PARAMS_FILE + '"}'
      : _verified.error });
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
const _firstHalt = _nestedHalt(first.result, 'start');
if (_firstHalt !== null) return { ...first.result, halted_by: _firstHalt };
const _firstHandoff = (first.result !== null && typeof first.result === 'object') ? first.result.__CHAIN_KEY__ : null;
if (_firstHandoff === null || typeof _firstHandoff !== 'object') return first.result;
const _fail = (why) => _halted({ status: 'failed', run_id: ASK_RUN_ID, error: 'the chained run did not complete (' + why + '); the ask run ' + ASK_RUN_ID + ' stays resumable' });
// Trap: at most MAX_CHAIN_HOPS hand-offs are followed (the ask's, then the chained run's); a third fails by name, and a hop naming a run already started in this chain is refused, so a chain can never loop.
const MAX_CHAIN_HOPS = 2;
// Trap: _seenRuns holds the run the first leg actually started (the script's own id); an ask run id the script is not named for is unstarted, so a hop naming it is a fresh run.
const _seenRuns = [_pathRunId(ASK_SCRIPT_PATH) || ASK_RUN_ID].filter((id) => typeof id === 'string' && id !== '');
const _resumedRuns = [];
let _handoff = _firstHandoff;
let _parentId = _pathRunId(ASK_SCRIPT_PATH) || ASK_RUN_ID;
for (let _hopNo = 1; _hopNo <= MAX_CHAIN_HOPS; _hopNo++) {
const _handoffHalt = _nestedHalt(_handoff, 'chain-emit');
if (_handoffHalt !== null) return { status: 'emit_refused', halted_by: _handoffHalt };
// Trap: a gate agent that already ran dispatch.emit leaves its reply keys in the hand-off; those are never emit params. emit_error is a launcher child's failed retry: dispatch.emit refuses it as a key, so the hop emits without it.
const { path: _rp, run_id: _rr, ok: _rk, error: _re, emit_error: _ee, fire_args: _rf, ...chainParams } = _handoff;
// Trap: the payload is one single-quoted argument, never a heredoc (PowerShell cannot parse one); JSON.stringify escapes every newline so it is one line, and the quote and every non-ASCII char are \u-escaped so the argument holds no `'`.
// Trap: the hand-off the ask script returns names the sizing and no EM brief, so the chained run would compose without it; the deferred params' brief keys ride the hop.
// The initial emit binds the brief to its run. Only the reference crosses the relay.
const _carryId = __CARRY_ID__;
const _askId = _parentId;
const _fromRunJson = _carryId !== '' && chainParams.ask === true && typeof chainParams.sizing_path === 'string'
  && typeof _askId === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(_askId) && (chainParams.chain_parent === undefined || chainParams.chain_parent === _askId);
const { ask: _xa, sizing_path: _xs, session_id: _xi, target_root: _xt, chain_parent: _xc, launcher_child: _xl, ...chainExtras } = chainParams;
let _emitParams = { ...chainParams, __LAUNCHER_PARAM__: true };
if (_carryId !== '') {
  const root = (typeof reply !== 'undefined' && reply.fire_args && reply.fire_args.repoRoot) || REPO_ROOT;
  const owner = _pathRunId(ASK_SCRIPT_PATH) || ASK_RUN_ID;
  _emitParams = {
    ...(_fromRunJson ? chainExtras : chainParams),
    target_root: root,
    _chain_carry: { id: _carryId, owner, ...(_fromRunJson ? { run_json_parent: _askId } : {}) },
  };
}
// Trap: the relay retypes the inline JSON; _relay_expect carries its canonical sha so the CLI refuses an altered argument before dispatch.
let _relayShaErr = null;
let _relayExpectSha = null;
try {
  _relayExpectSha = await _relayParamsSha(_emitParams);
  _emitParams = { ..._emitParams, _relay_expect: { params_sha256: _relayExpectSha } };
} catch (e) {
  _relayShaErr = String(e && e.message ? e.message : e);
}
const _chainJson = JSON.stringify(_emitParams);
const _chainArg = "'" + _chainJson.replace(/[\u007f-￿]/g, (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')).replace(/'/g, '\\u0027') + "'";
const _emitCmd = INVOKE + ' ' + EMIT_OP + ' ' + _chainArg;
let chain;
if (typeof _re === 'string' && _re !== '') return _fail('emit failed: ' + _re);
let _relayMismatch = null;
// Trap: a relay that drops the optional `relay_argv` field from a success reply is no mismatch; the idempotent emit is re-run once under a distinct prompt (an identical one replays the cached reply, resume included) and that reply decides. A stamp that is present but wrong is never re-sent.
async function _relayEmit() {
  if (_relayShaErr !== null) return { path: '', run_id: '', fire_args: {}, error: _relayShaErr };
  const _ask = (note) => agent(
    __AUTHORITY__
    + ' Run this command once, with the command word exactly as written and the single-quoted JSON argument copied byte for byte:\n'
    + _emitCmd + '\n\n'
    + 'Then '
    + 'return path, run_id, fire_args and relay_argv from its JSON reply verbatim. When the command is denied or fails, '
    + "return the command's error text verbatim in the error field, with path as an empty string and fire_args as {}; on success omit error. "
    + 'Carry exit_code, committed and reply when reported. '
    + 'If you do not run the command for any reason, put that reason verbatim in the error field the same way.' + note,
    { label: _hopNo === 1 ? 'chain-emit' : 'chain-emit-' + _hopNo, phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
  );
  let _got = await _ask('');
  if (!!_got && !_blankPath(_got.path) && !(typeof _got.error === 'string' && _got.error !== '')
      && !(_got.relay_argv !== null && typeof _got.relay_argv === 'object')) {
    const _again = await _ask(' Re-run: the first reply carried no relay_argv stamp.');
    if (!!_again && !_blankPath(_again.path) && !(typeof _again.error === 'string' && _again.error !== '')) _got = _again;
  }
  _relayMismatch = _relayArgvVerdict(_got, null, _relayExpectSha);
  return _got;
}
// Trap: the path basename is the trusted run id; the emit's minted run_id stands in only when the basename yields none (a path the
// suffix/staged check rejects), and the ask-equal refusal below still catches a relay that copied the ask's own id.
function _runIdOf(c) {
  const fromPath = _pathRunId(c.path);
  return (fromPath === '' && typeof c.run_id === 'string') ? c.run_id.trim() : fromPath;
}
const _askNamed = (id) => _seenRuns.indexOf(id) !== -1;
// Trap: a hand-off path that is not a `.mjs` script (the L-sized ask's handoff .md) is never started; the hop emits its own chained run.
if (!_blankPath(_rp) && _isScriptPath(_rp)) {
  chain = { path: _rp, run_id: _rr, fire_args: (_rf !== null && typeof _rf === 'object') ? _rf : {} };
  // Trap: a hand-off naming the ask's own run is never started; the hop mints its own chained run once, and that emit naming the ask again still fails below.
  if (_askNamed(_runIdOf(chain))) chain = await _relayEmit();
} else {
  chain = await _relayEmit();
}
if (_relayMismatch !== null) return _halted({ status: 'relay-argv-mismatch', error: _relayMismatch });
const _chainEmitHalt = _nestedHalt(chain, 'chain-emit');
if (_chainEmitHalt !== null) return { status: 'emit_refused', halted_by: _chainEmitHalt };
if (!chain || _blankPath(chain.path)) return _fail((chain && chain.error) || 'the chain emit returned no script path');
if (!_isScriptPath(chain.path)) return _fail('the chain emit returned a non-script path ' + JSON.stringify(chain.path));
const _chainRun = _runIdOf(chain);
// Trap: a later hop naming the ask's own first-leg run is a resume of that run, once; the same run named again after its resume (or any other started run) still fails by name.
const _isResume = _hopNo > 1 && _chainRun !== '' && _chainRun === _seenRuns[0] && _resumedRuns.indexOf(_chainRun) === -1;
if (_chainRun === '' || (_askNamed(_chainRun) && !_isResume)) return _fail('chain emit path run id ' + JSON.stringify(_chainRun) + ' is not a fresh run id (path ' + JSON.stringify(chain.path) + ')' + (_resumedRuns.indexOf(_chainRun) !== -1 ? '; it was already resumed once in this chain' : ''));
if (_isResume) _resumedRuns.push(_chainRun);
const chained = await _startLoop(_normPath(chain.path));
if (!chained.ok) return _fail(chained.error);
const r = chained.result;
const _chainHalt = _nestedHalt(r, 'chain-start');
if (_chainHalt !== null) return { ...r, halted_by: _chainHalt, chained_from: ASK_RUN_ID };
const _next = (r !== null && typeof r === 'object') ? r.__CHAIN_KEY__ : null;
if (_next === null || _next === undefined || typeof _next !== 'object') {
  const _resumedTag = _resumedRuns.length > 0 ? { resumed: _resumedRuns.slice() } : {};
  return (r !== null && typeof r === 'object') ? { ...r, chained_from: ASK_RUN_ID, ..._resumedTag } : { chained: r, chained_from: ASK_RUN_ID, ..._resumedTag };
}
if (_hopNo === MAX_CHAIN_HOPS) return _fail('the chained run returned a third hand-off');
if (!_isResume) _seenRuns.push(_chainRun);
_parentId = _chainRun;
_handoff = _next;
}
return _fail('chain hop cap reached');
"""
_DEFERRED_START_JS = _STAGE_LOOP_JS + r"""const ASK_RUN_ID = reply.run_id;
const ASK_SCRIPT_PATH = scriptPath;
// Trap: a script (or staged twin) holding its own workflow() stage reader is refused at depth 2 under this script, so it is handed back to be fired top-level.
const READER_HANDOFF = __READER_HANDOFF__;
const MINTED_RUN_OP = __MINTED_RUN_OP__;
const HANDOFF_START_SCHEMA = {
  type: 'object',
  required: ['ok'],
  properties: { ok: { type: 'boolean' }, fire_args: { type: ['object', 'null'] }, refusal: { type: ['string', 'null'] } },
};
if (READER_HANDOFF !== null) {
  // Trap: the emit reply's fire_args can carry a token the emit itself retired or escrowed away; the handed-over args come from the start op, which answers the run's live-or-minted escrowed token. A headless engineOp never holds a token, so it keeps the emit's args.
  let _handArgs = reply.fire_args || {};
  if (typeof engineOp !== 'function') {
    const _startReply = await agent(
      __AUTHORITY__
      + ' Run `' + INVOKE + ' --repo "' + REPO_ROOT + '" ' + MINTED_RUN_OP + " '" + JSON.stringify({ run_id: ASK_RUN_ID, action: 'start' }) + "'` once, with the command word exactly as written, and "
      + 'return ok, fire_args and refusal from its JSON reply verbatim (omit fire_args when the reply has none). When the command is denied or fails, '
      + "return ok false and the command's error text verbatim in refusal. If you do not run the command for any reason, put that reason verbatim in refusal the same way.",
      { label: 'handoff-start', phase: 'start', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: HANDOFF_START_SCHEMA },
    );
    const _fa = _startReply && _startReply.fire_args;
    const _tok = (_fa !== null && typeof _fa === 'object') ? _fa.runToken : undefined;
    if (!_startReply || _startReply.ok !== true || _fa === null || typeof _fa !== 'object' || typeof _fa.repoRoot !== 'string'
      || (_tok !== undefined && !(typeof _tok === 'string' && /^[0-9a-f]{32}$/.test(_tok)))) {
      const _why = (_startReply && _startReply.refusal) || 'the start op returned no usable fire_args';
      return _halted({ status: 'failed', run_id: ASK_RUN_ID, error: 'run ' + ASK_RUN_ID + ' could not be handed over with a live token (' + _why + '); start it with ' + MINTED_RUN_OP + ' {"run_id":"' + ASK_RUN_ID + '","action":"start"}' });
    }
    _handArgs = _fa;
  }
  return {
    status: 'start_handoff', run_id: ASK_RUN_ID, script_path: _normPath(READER_HANDOFF), fire_args: _handArgs,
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


def _chain_follow_values(carry_id: Optional[str] = None) -> dict:
    """Render both start scripts' relay placeholders, including the deferred run's carry reference."""
    import json

    from coordinator_core.ops.dispatch_emit.fan_launcher import _EMIT_OP, _INVOKE, EMIT_RELAY_AUTHORITY, LAUNCHER_CHILD_EMIT_PARAM
    from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

    return {
        "__CHAIN_KEY__": CHAIN_HANDOFF_KEY,
        "__CARRY_ID__": json.dumps(carry_id or ""),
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

    # Trap: the relay runs from another cwd, so a cwd-relative root bakes a relative params path into its argv.
    root = Path(os.path.abspath(root))

    from coordinator_core.ops.dispatch_emit import minted_run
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
        params = {**params, LAUNCHER_CHILD_EMIT_PARAM: True, "_bind_chain_carry": stem}
        start_values = {
            **_stage_loop_values(),
            **_chain_follow_values(stem),
            "__READER_HANDOFF__": json.dumps(_reader_handoff(root, params)),
            "__MINTED_RUN_OP__": json.dumps(minted_run.OP_NAME),
        }
        start = re.sub("|".join(start_values), lambda m: start_values[m.group(0)], _DEFERRED_START_JS)
    from coordinator_core.ops.dispatch_emit import relay_argv

    spill = root / "scratch" / "warp" / f"defer-params-{uuid.uuid4().hex[:12]}.json"
    headless_spill = spill.with_name(spill.stem + ".headless.json")
    headless_json = json.dumps(params, default=str, ensure_ascii=True)
    params = relay_argv.expect_block(params, params_file=spill.as_posix())
    params_json = json.dumps(params, default=str, ensure_ascii=True)
    spill.parent.mkdir(parents=True, exist_ok=True)
    spill.write_text(params_json, encoding="utf-8", newline="\n")
    headless_spill.write_text(headless_json, encoding="utf-8", newline="\n")
    params_file = spill.as_posix()
    values = {
        "__DESCRIPTION__": json.dumps(BRANCH_DESCRIPTIONS[branch]),
        "__START__": start,
        "__REPO_ROOT__": json.dumps(Path(root).as_posix()),
        "__PARAMS_FILE__": json.dumps(params_file),
        "__HEADLESS_PARAMS_FILE__": json.dumps(headless_spill.as_posix()),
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
