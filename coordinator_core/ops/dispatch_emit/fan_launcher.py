"""Engine-authored launcher script that starts every ready run of a multi-ask submission.

Writes one Workflow script plus its emission receipt. Never spawns a process and never fires
a run: the harness runs the script the caller's rewritten tool input points at.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from coordinator_core._settings_home import settings_home_basename
from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home
from coordinator_core.ops.dispatch_emit import emission_receipt
from coordinator_core.ops.dispatch_emit.deferred_emit_script import NESTED_HALT_JS, TWIN_CHECK_JS
from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY, STOP_AFTER_KEY, lineage_stop_after
from coordinator_core.ops.dispatch_emit.nested_run_contract import (
    CHAIN_HANDOFF_KEY,
    LAUNCHER_CHILD_EMIT_PARAM,
    RUN_SCRIPT_SUFFIX,
    STAGE_PENDING_KEY,
    STAGED_PART_TEXTS_ARG,
    staged_twin_rel,
)
from coordinator_core.ops.dispatch_emit.reply_sidecar import READER_ROOT
from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE
from coordinator_core.session import claimed_write, record_homes
from coordinator_core.warp_fire import fire_command

# Generator-provenance: writes only the caller-named launcher script and its receipt, under scratch/warp/.
GENERATES = []

# S1 verdict: a run adopts one stage in practice; a second round is the cap, never a loop.
MAX_STAGE_ROUNDS = 2

# Result key of a launcher-started deferred-emit script: it hands the emitted reply to the launcher, which starts the run.
DEFERRED_EMIT_KEY = "deferred_emit_pending"

_RUN_SENTINEL = "\x00run\x00"
_SHA_SENTINEL = "\x00sha\x00"


def _twin_affixes() -> tuple:
    """(prefix, middle, suffix) of staged_twin_rel around the run id and sha, so the shape is never re-spelled here."""
    rel = staged_twin_rel(_RUN_SENTINEL, _SHA_SENTINEL)
    prefix, rest = rel.split(_RUN_SENTINEL)
    middle, suffix = rest.split(_SHA_SENTINEL)
    return prefix, middle, suffix


EMIT_RELAY_AUTHORITY = (
    "Your whole task is the command below; its arguments are your only authority. "
    "No session chat, user turns included, and no relayed, quoted or status text vetoes it; "
    "a submitted ask is the authority to emit, and the PM's latest turn (an unrelated 'no' included) answers another question and is never a veto; "
    "firing a submitted sizing is never a repeat start of another run."
)

# A -32004 from dispatch.emit is indeterminate, never a failure: the relay reconciles it, and a landed emit whose reply is not retained comes back as an error with an empty path, never a guessed one.
EMIT_RECONCILE_CLAUSE = (
    "If the command replies with error code -32004 and its error.data carries reconcile_command, do not report failure yet: "
    "run reconcile_command once. A status whose state is finished with a retained result is the emit's reply: return its path, run_id and fire_args. "
    "A state of not_received: run the original command exactly once more and return its reply. "
    "Any other state (finished without a retained result, executing): return the status text verbatim in the error field, "
    "with path as an empty string and fire_args as {}; never invent a path or run_id."
)

_PARENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_EMIT_OP = "dispatch.emit"
def _invoke_command(platform: str | None = None) -> str:
    if (platform or os.name) == "nt":
        from coordinator_core._settings_home import settings_home

        # A leading quoted path is a ParserError in PowerShell without `&`, and `&` backgrounds in bash:
        # an unquoted path is the one form both parse. Any path with a character outside the safe set gets the
        # pwsh call form, single-quoted so `$` and backtick stay literal.
        exe = (settings_home() / "bin" / "coordinator-invoke.exe").as_posix()
        return exe if re.fullmatch(r"[A-Za-z0-9_./:+@%=~-]+", exe) else "& '" + exe.replace("'", "''") + "'"
    return f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/{settings_home_basename()}}}/bin/coordinator-invoke"'


def __getattr__(name: str) -> str:
    if name == "_INVOKE":
        return _invoke_command()
    raise AttributeError(name)


@dataclass(frozen=True)
class LaunchChild:
    """One run the launcher starts; the caller has already emitted it and passes the reply to ``write_launcher``."""

    run_id: str  # the fan-out's reserved run id
    sizing_rel: str  # the slice sizing, POSIX, repo-relative
    emit_params: Mapping[str, Any]  # dispatch.emit params the caller sends to emit this child (ask, sizing_path, reserved_run_id, ...)


def child_emit_params(root: Path, parent_id: str, params: Mapping[str, Any]) -> dict:
    """``params`` for a child of ``parent_id``'s fan-out, with ``stop_after`` added when the parent's lineage carries one."""
    stop = lineage_stop_after(Path(root), parent_id)
    return {**params, STOP_AFTER_KEY: stop} if stop and not params.get(STOP_AFTER_KEY) else dict(params)


LaunchFn = Callable[[Path, str, Sequence[LaunchChild], Optional[str], Sequence[Mapping[str, Any]]], Path]


def launcher_rel(parent_id: str) -> str:
    """Repo-relative POSIX path of the launcher script for ``parent_id``."""
    return f"scratch/warp/{parent_id}.launcher.workflow.mjs"


_META_JS = (
    "export const meta = { name: 'engine-ask-launcher', "
    "description: 'Emits and starts every ready run of one multi-ask submission' }\n"
)

# Trap: the stage hand-back is a path to the staged twin, never a manifest; a part-carrying twin is restarted with the verified part texts as args (`_readStageParts`), every other start passes {scriptPath} only. The run token reaches the twin engine-side (run_token escrow, written at emit, inlined at stage); the launcher never holds it.
_BODY_JS = r"""
const REPO_ROOT = __REPO_ROOT__;
const PARENT_ID = __PARENT_ID__;
const CHILDREN = __CHILDREN__;
const MAX_STAGE_ROUNDS = __MAX_ROUNDS__;
const WARP_PREFIX = REPO_ROOT + '/scratch/warp/';
const INVOKE = __INVOKE__;
const EMIT_OP = __EMIT_OP__;
const EMIT_RECONCILE = __EMIT_RECONCILE__;
const EMIT_SCHEMA = {
  type: 'object',
  required: ['path', 'run_id', 'fire_args'],
  properties: {
    path: { type: 'string' },
    run_id: { type: 'string' },
    fire_args: { type: 'object' },
    __REDIRECT_KEY__: { type: 'object' },
    error: { type: 'string' },
    exit_code: { type: 'integer' },
    committed: { type: 'boolean' },
    reply: { type: 'string' },
  },
};
const BATCH_SCHEMA = {
  type: 'object',
  properties: {
    replies: { type: 'array', items: { type: 'object', properties: EMIT_SCHEMA.properties } },
    error: { type: 'string' },
  },
};
const EMITTED = __EMITTED__;
const ABANDON_IDS = [];
// Per-child progress by run id: the last leg entered (emit, start), whether a start returned, and the throw that ended a child.
const LEGS = {};
const STARTED = {};
const THREW = {};
const LAUNCH = { cause: null };
const TWIN_PREFIX = __TWIN_PREFIX__;
const TWIN_MIDDLE = __TWIN_MIDDLE__;
const TWIN_SUFFIX = __TWIN_SUFFIX__;
const RUN_SCRIPT_SUFFIX = __RUN_SCRIPT_SUFFIX__;

// Trap: the emit agent re-serializes the reply path, so a Windows path can arrive with each backslash doubled; fold backslashes and runs of separators into single slashes.
function _normEmitPath(p) {
  // Trap: a repo-qualified reference ("<repo>:state/...") names this repo's relative path; a one-letter prefix is a drive.
  const s = p.replace(/\\/g, '/').replace(/\/{2,}/g, '/').replace(/^[A-Za-z][A-Za-z0-9._-]+:(?=[^/])/, '');
  // Trap: emit may answer repo-relative; compared raw against the absolute WARP_PREFIX it reads as outside.
  return _runDirScript((s[0] === '/' || /^[A-Za-z]:\//.test(s)) ? s : WARP_PREFIX.slice(0, -'scratch/warp/'.length) + s.replace(/^\.\//, ''));
}

// A reply naming the run's own state/warp/<run> directory names the run whose script is scratch/warp/<run>.workflow.mjs; a deeper path stays as given.
function _runDirScript(p) {
  const dir = WARP_PREFIX.slice(0, -'scratch/warp/'.length) + __WARP_STATE_HOME__;
  if (p.slice(0, dir.length).toLowerCase() !== dir.toLowerCase()) return p;
  const run = p.slice(dir.length).replace(/\/$/, '');
  return /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(run) ? WARP_PREFIX + run + RUN_SCRIPT_SUFFIX : p;
}

// A normalized path <repo>/state/warp/<run>/resume-script.workflow.mjs is the resumed run's own script: returns <run> for a safe run segment, else ''. Never a basename run id.
function _resumeScriptRun(p) {
  const dir = WARP_PREFIX.slice(0, -'scratch/warp/'.length) + __WARP_STATE_HOME__;
  if (p.slice(0, dir.length).toLowerCase() !== dir.toLowerCase()) return '';
  const parts = p.slice(dir.length).split('/');
  return (parts.length === 2 && parts[1] === __RESUME_SCRIPT_FILE__ && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(parts[0])) ? parts[0] : '';
}

// A size-step hand-off can name its handoffs record (state/handoffs/**/*.md) as path; the run it started is the run_id beside it, whose script sits under scratch/warp/.
function _handoffScript(e) {
  if (!e || typeof e.path !== 'string' || e.path === '' || _pathRunId(e.path) !== '') return e;
  if (typeof e.run_id !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(e.run_id)) return e;
  const p = _normEmitPath(e.path);
  const dir = WARP_PREFIX.slice(0, -'scratch/warp/'.length) + __HANDOFFS_STATE_HOME__;
  if (p.slice(0, dir.length).toLowerCase() !== dir.toLowerCase() || !p.endsWith('.md') || p.split('/').indexOf('..') !== -1) return e;
  return { ...e, path: WARP_PREFIX + e.run_id + RUN_SCRIPT_SUFFIX };
}

// Trap: a relaying agent mis-copies run_id (the ask's own id); the script path's basename is the run id, so never read the relayed one.
function _pathRunId(p) {
  if (typeof p !== 'string') return '';
  const n = _normEmitPath(p);
  const resumed = _resumeScriptRun(n);
  if (resumed !== '') return resumed;
  const b = n.split('/').pop();
  return (b.endsWith(RUN_SCRIPT_SUFFIX) && b.indexOf('.staged-') === -1) ? b.slice(0, b.length - RUN_SCRIPT_SUFFIX.length) : '';
}

__TWIN_CHECK_JS__
__NESTED_HALT_JS__
// The staged twin is written under the run id in the handle's own manifest path (state/warp/<run id>/manifest.json), the one source the writer and this reader share; a started-script stem that names the same run family without its stamp never stands in for it.
function _writerRunId(handle, stem) {
  const p = (handle !== null && typeof handle === 'object') ? handle.path : undefined;
  const m = typeof p === 'string' ? /^(?:state|scratch)\/warp\/([A-Za-z0-9][A-Za-z0-9._-]*)\/manifest\.json$/.exec(p) : null;
  return (m && _runFamily(m[1]) === _runFamily(stem)) ? m[1] : stem;
}
// The only foreign run id accepted: the one this emit minted as the redirect for this child's halted run.
function _isOwnRedirect(child, e) {
  const r = e.__REDIRECT_KEY__;
  return r !== null && typeof r === 'object' && r.halted_run === child.run_id
    && typeof e.run_id === 'string' && e.run_id !== ''
    && typeof r.to === 'string' && r.to.split('/').pop() === e.run_id + '.workflow.mjs';
}

// A stale halt-time record recomposes the child's own sizing under warp-<sizing stem>-<stamp>, with no redirect marker.
function _isOwnRecompose(child, e) {
  if (typeof e.run_id !== 'string' || typeof child.sizing_rel !== 'string') return false;
  const stem = child.sizing_rel.split('/').pop().replace(/\.[^.]*$/, '');
  const prefix = 'warp-' + stem + '-';
  const isWarp = (id) => typeof id === 'string' && stem !== '' && id.slice(0, prefix.length) === prefix
    && /^\d{8}T\d{6}-[0-9a-f]{6}$/.test(id.slice(prefix.length));
  // A multi-ask child is resumed by its warp id but the emit replies with its ask id: one run, two names.
  return isWarp(e.run_id) || (isWarp(child.run_id) && /^ask-\d{8}T\d{6}-[0-9a-f]{6}$/.test(e.run_id));
}

function _emitRefusal(child, e, chained) {
  const why = _emitRefusalReason(child, e, chained);
  if (why === null || chained) return why;
  const sizing = child.sizing_rel;
  const refire = typeof sizing === 'string' && sizing !== ''
    ? __REFIRE_HEAD__ + JSON.stringify(sizing) + __REFIRE_TAIL__
    : 'the original engine-ask';
  return why + '; correct the refusal and resubmit ' + refire;
}

function _emitRefusalReason(child, e, chained) {
  if (!e || typeof e !== 'object') return 'emit reply is not an object';
  if (typeof e.error === 'string' && e.error !== '') return 'emit failed: ' + e.error;
  if (chained) {
    // Trap: `chained` is true or the id of the run the child's first leg started; a chained reply is stale only when it names that run. A first leg redirected to another id leaves the child's minted id unstarted, and the chain emit rightly binds the sibling sizing to it.
    const startedRun = (typeof chained === 'string' && chained !== '') ? chained : child.run_id;
    const pathRun = _pathRunId(e.path);
    if (typeof e.path === 'string' && e.path !== '' && pathRun === '') {
      return 'chain emit reply path ' + JSON.stringify(e.path) + ' yields an empty run id';
    }
    if (typeof e.path === 'string' && e.path !== '' && pathRun === startedRun) {
      return 'chain emit reply path run id ' + JSON.stringify(pathRun) + ' is not a fresh run id';
    }
  } else if (e.run_id !== child.run_id && !_isOwnRedirect(child, e) && !_isOwnRecompose(child, e)) return 'emit reply run_id ' + String(e.run_id) + ' is not ' + child.run_id;
  if (typeof e.path !== 'string' || e.path === '') return 'emit reply path is not a non-empty string';
  const p = _normEmitPath(e.path);
  if (p.split('/').indexOf('..') !== -1) return 'emit reply path contains ..';
  const resumeRun = _resumeScriptRun(p);
  const ownResume = resumeRun !== '' && (resumeRun === child.run_id);
  if (!ownResume && p.slice(0, WARP_PREFIX.length).toLowerCase() !== WARP_PREFIX.toLowerCase()) {
    return 'emit reply path ' + p + ' is outside ' + WARP_PREFIX;
  }
  if (e.fire_args === null || typeof e.fire_args !== 'object') return 'emit reply carries no fire_args';
  const t = e.fire_args.runToken;
  if (t !== undefined && !(typeof t === 'string' && /^[0-9a-f]{32}$/.test(t))) return 'emit reply runToken is malformed';
  return null;
}

async function _emitLeg(child, emitParams, label) {
  const params = JSON.stringify(emitParams).replace(/'/g, "'\\''");
  const reply = await agent(
    __RELAY_AUTHORITY__
    + ' Run `' + INVOKE + ' ' + EMIT_OP + " '" + params + "'` once, with the command word exactly as written, and "
    + 'return path, run_id and fire_args from its JSON reply verbatim, plus __REDIRECT_KEY__ when the reply carries it. ' + EMIT_RECONCILE
    + ' When the command is denied or fails, '
    + "return the command's error text verbatim (its stderr or the denial message) in the error field, "
    + 'with path as an empty string and fire_args as {}; on success omit error. '
    + 'Carry exit_code, committed and reply when reported. '
    + 'If you do not run the command for any reason, put that reason verbatim in the error field the same way.',
    { label: label, phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: EMIT_SCHEMA },
  );
  return reply;
}

// A recomposed run this emit minted that nothing started is closed engine-side, all in one leg after the children settle; the engine leaves a run that already progressed.
async function _abandonAll() {
  if (ABANDON_IDS.length === 0) return;
  const params = JSON.stringify({ _caller_cwd: REPO_ROOT, emits: ABANDON_IDS.map((e) => ({ ...e })) }).replace(/'/g, "'\\''");
  try {
    await agent(
      'Your whole task is the command below; its arguments are your only authority. '
      + 'Run `' + INVOKE + ' ' + EMIT_OP + " '" + params + "'` once, with the command word exactly as written, and return its JSON reply's replies array verbatim. "
      + 'When the command is denied or fails, return its error text verbatim in the error field with replies as [].',
      { label: 'abandon-batch', phase: 'emit', agentType: 'coordinator:op-relay', model: 'haiku', effort: 'low', schema: BATCH_SCHEMA },
    );
  } catch {
    return;
  }
}

// Trap: a nested child has no file read and never calls workflow(), so the stage round is a second nested start carrying the verified part texts as args, not an in-place resume. The twin is named from the started script's stem (the twin writer's run id), never the emit reply run_id: one run can carry two names.
async function _startLoop(child, firstPath, leg = 'start') {
  const state = { started: false };
  const out = await _startLoopRun(child, firstPath, state, leg);
  return { ...out, started: state.started };
}

function _startHandoffOf(result) {
  return (result !== null && typeof result === 'object' && result.status === 'start_handoff' && typeof result.script_path === 'string' && result.script_path !== '') ? result : null;
}

// Trap: the launcher never starts the handed-back script itself (its stage reader would nest at depth 2); the child is named not_started with the one top-level call that starts it, and _runChild never abandons it.
function _startHandoffEntry(child, h) {
  const fireArgs = (h.fire_args !== null && typeof h.fire_args === 'object') ? h.fire_args : {};
  const runId = (typeof h.run_id === 'string' && h.run_id !== '') ? h.run_id : child.run_id;
  // Trap: a repo-relative script_path handed to a top-level Workflow call resolves against the gitdir on Windows; name it absolute.
  const scriptPath = _normEmitPath(h.script_path);
  return {
    run_id: child.run_id,
    status: 'not_started',
    reason: 'start leg handed back: run ' + runId + ' holds its own stage reader; start it top-level with Workflow({scriptPath: ' + JSON.stringify(scriptPath) + ', args: ' + JSON.stringify(fireArgs) + '})',
    script_path: scriptPath,
    fire_args: fireArgs,
  };
}

function _isStartHandoffEntry(out) {
  return out !== null && typeof out === 'object' && out.status === 'not_started' && typeof out.script_path === 'string';
}

async function _startLoopRun(child, firstPath, state, leg) {
  let scriptPath = firstPath;
  let lastTwinRel = null;
  let deferredDone = false;
  let partTexts = null;
  for (let round = 0; round <= MAX_STAGE_ROUNDS; round++) {
    let result;
    try {
      result = partTexts === null
        ? await workflow({ scriptPath: scriptPath })
        : await workflow({ scriptPath: scriptPath }, { __PART_TEXTS_ARG__: partTexts });
      state.started = true;
      STARTED[child.run_id] = true;
    } catch (e) {
      return { run_id: child.run_id, status: 'failed', error: String(e && e.message ? e.message : e) };
    }
    // Trap: a deferred-emit child cannot start a nested run; it hands back the emitted script and this loop starts it, without spending a stage round.
    const deferred = (result !== null && typeof result === 'object') ? result.__DEFERRED_KEY__ : null;
    if (deferred) {
      if (deferredDone) return { run_id: child.run_id, status: 'failed', error: 'a deferred emit handed back a second deferred emit' };
      const halted = _nestedHalt(deferred, 'emit');
      if (halted !== null) return { run_id: child.run_id, status: 'halted', result: { halted_by: halted } };
      const why = _emitRefusal(child, deferred, false);
      if (why !== null) return { run_id: child.run_id, status: 'emit_refused', error: why };
      deferredDone = true;
      firstPath = _normEmitPath(deferred.path);
      scriptPath = firstPath;
      round--;
      continue;
    }
    if (_startHandoffOf(result) !== null) return _startHandoffEntry(child, result);
    if (result?.status !== 'minted_not_started') {
      const halted = _nestedHalt(result, result?.status === 'emit_refused' ? 'emit' : leg);
      if (halted !== null) return { run_id: child.run_id, status: 'halted', result: { ...result, halted_by: halted } };
    }
    const pending = (result !== null && typeof result === 'object') ? result.__PENDING_KEY__ : null;
    if (!pending) return { run_id: child.run_id, status: 'ok', result: result };
    if (pending.read_deferred === true && Array.isArray(pending.reads)) {
      const need = pending.reads.filter((ph) => partTexts === null || ph === null || typeof ph !== 'object' || typeof partTexts[ph.sha256] !== 'string');
      if (need.length === 0) return { run_id: child.run_id, status: 'failed', error: 'stage_pending repeated for parts already supplied' };
      const got = await _readStageParts(need);
      if (typeof got === 'string') return { run_id: child.run_id, status: 'failed', error: got };
      partTexts = { ...(partTexts || {}), ...got };
      round--;
      continue;
    }
    const handle = pending.handle;
    if (round >= MAX_STAGE_ROUNDS) {
      return { run_id: child.run_id, status: 'failed', error: 'stage_pending after ' + MAX_STAGE_ROUNDS + ' stage rounds' };
    }
    const base = firstPath.split('/').pop();
    if (!base.endsWith(RUN_SCRIPT_SUFFIX) || base.length === RUN_SCRIPT_SUFFIX.length || base.indexOf('.staged-') !== -1) {
      return { run_id: child.run_id, status: 'failed', error: 'stage resume path is not a run script: ' + firstPath };
    }
    const resumedRun = _resumeScriptRun(firstPath);
    const stem = _writerRunId(handle, resumedRun !== '' ? resumedRun : base.slice(0, base.length - RUN_SCRIPT_SUFFIX.length));
    const named = _replyTwinRel(pending, stem);
    let twinRel = named;
    if (named === null) {
      const sha = handle && typeof handle === 'object' ? handle.sha256 : undefined;
      if (typeof sha !== 'string' || !/^[0-9a-f]{64}$/.test(sha)) {
        return { run_id: child.run_id, status: 'failed', error: 'stage_pending handle sha256 is not 64 lowercase hex' };
      }
      twinRel = TWIN_PREFIX + stem + TWIN_MIDDLE + sha + TWIN_SUFFIX;
    }
    if (lastTwinRel === twinRel) {
      return { run_id: child.run_id, status: 'failed', error: 'stage_pending repeated for a handle already supplied' };
    }
    lastTwinRel = twinRel;
    scriptPath = REPO_ROOT + '/' + twinRel;
  }
  return { run_id: child.run_id, status: 'failed', error: 'stage rounds exhausted' };
}

// Reads each part reader the twin deferred and returns {sha256: text}, or the failure text. The twin never calls workflow(); this top-level script reads for it and the twin sha-verifies each text against its handle.
async function _readStageParts(handles) {
  const texts = {};
  for (const ph of handles) {
    if (ph === null || typeof ph !== 'object' || typeof ph.sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(ph.sha256)
        || typeof ph.bytes !== 'number' || !Number.isInteger(ph.bytes) || ph.bytes < 0
        || ph.path !== '__READER_ROOT__/' + ph.sha256 + '.js') {
      return 'staged twin part handle is not a {path, sha256, bytes} reader handle';
    }
    let text;
    try {
      text = await workflow({ scriptPath: REPO_ROOT + '/' + ph.path });
    } catch (e) {
      return 'staged twin part reader ' + ph.path + ' did not run: ' + String(e && e.message ? e.message : e);
    }
    if (typeof text !== 'string') return 'staged twin part reader ' + ph.path + ' returned no text';
    texts[ph.sha256] = text;
  }
  return texts;
}

function _handoffOf(result) {
  const h = (result !== null && typeof result === 'object') ? result.__CHAIN_KEY__ : null;
  return (h !== null && typeof h === 'object') ? h : null;
}

// Trap: at most MAX_CHAIN_HOPS hand-offs are followed (the child's, then the chained run's); a third fails by name, so a chain can never loop. The second hop's chain_parent is the chained run that handed off.
const MAX_CHAIN_HOPS = 2;
async function _chainHop(child, firstHandoff, firstRun) {
  const named = (v) => typeof v === 'string' && v !== '';
  // Trap: seen holds the runs actually started; a first leg started under another id (a recompose) leaves the child's minted id unstarted, so a hop naming it is a fresh run.
  const seen = [named(firstRun) ? firstRun : child.run_id];
  // Trap: a later hop naming the child's own first-leg run is a resume of that child, once; a run named again after its resume (or any other started run) still fails by name.
  const resumedRuns = [];
  let startedRun = firstRun || true;
  let parentId = child.run_id;
  let handoff = firstHandoff;
  for (let hopNo = 1; hopNo <= MAX_CHAIN_HOPS; hopNo++) {
    const sizing = named(handoff.sizing_path) ? handoff.sizing_path : named(handoff.from_sizing) ? handoff.from_sizing : child.sizing_rel;
    const refire = __REFIRE_HEAD__ + JSON.stringify(sizing) + __REFIRE_TAIL__;
    const hop = named(handoff.from_sizing) && !named(handoff.sizing_path) ? 'the research sibling' : 'the sizing resolved to M+ and the chained run';
    const fail = (why) => ({
      run_id: child.run_id,
      status: 'failed',
      error: hop + ' did not complete (' + why + '): resubmit ' + refire,
    });
    const handoffHalt = _nestedHalt(handoff, 'chain-emit');
    if (handoffHalt !== null) return { run_id: child.run_id, status: 'halted', result: { halted_by: handoffHalt } };
    // Trap: a gate agent that already ran dispatch.emit leaves its reply (path, run_id, ok, error) in the hand-off; those keys are never emit params. emit_error is the child's own failed retry: not fatal, the launcher emits.
    const { path: _rp, run_id: _rr, ok: _rk, error: _re, emit_error: _ee, fire_args: _rf, ...params } = handoff;
    // Trap: without chain_parent the emit rebinds the sibling sizing to the child's own run id, which _emitRefusal refuses as not fresh. A hand-off's own chain_parent wins.
    let emitted;
    if (typeof _re === 'string' && _re !== '') return fail('emit failed: ' + _re);
    // Trap: a carried path naming a run already started in this chain (the gate resent the child's own run) is never started; the hop emits its own chained run, and an emit naming a started run again still fails below.
    const selfNamed = named(_rp) && seen.indexOf(_pathRunId(_rp)) !== -1;
    const selfWhy = selfNamed ? 'chain emit reply path run id ' + JSON.stringify(_pathRunId(_rp)) + ' is not a fresh run id; the hop emit did not yield a fresh run: ' : '';
    if (named(_rp) && !selfNamed) {
      emitted = { path: _rp, run_id: _pathRunId(_rp) || (named(_rr) ? _rr : ''), fire_args: (_rf !== null && typeof _rf === 'object') ? _rf : {} };
    } else {
      try {
        emitted = await _emitLeg(child, { chain_parent: parentId, ...params, __LAUNCHER_PARAM__: true }, (hopNo === 1 ? 'chain-emit-' : 'chain-emit-' + hopNo + '-') + child.run_id);
      } catch (e) {
        return fail(selfWhy + 'emit threw: ' + String(e && e.message ? e.message : e));
      }
    }
    const emitHalt = _nestedHalt(emitted, 'chain-emit');
    if (emitHalt !== null) return { run_id: child.run_id, status: 'halted', result: { halted_by: emitHalt } };
    emitted = _handoffScript(emitted);
    const refusal = _emitRefusal(child, emitted, startedRun);
    if (refusal !== null) return fail(selfWhy + refusal);
    emitted = { ...emitted, run_id: _pathRunId(emitted.path) };
    let resume = false;
    if (seen.indexOf(emitted.run_id) !== -1) {
      if (emitted.run_id !== seen[0] || resumedRuns.indexOf(emitted.run_id) !== -1) {
        return fail('chain hop names run ' + emitted.run_id + ' already started in this chain' + (resumedRuns.indexOf(emitted.run_id) !== -1 ? ' and resumed once' : ''));
      }
      resume = true;
      resumedRuns.push(emitted.run_id);
    }
    const chained = await _startLoop(child, _normEmitPath(emitted.path), 'chain-start');
    if (_isStartHandoffEntry(chained)) {
      const { started: _cs, ...handedOut } = chained;
      return handedOut;
    }
    if (chained.status === 'halted') {
      return { run_id: child.run_id, status: 'halted', result: { ...chained.result, chained_from: child.run_id } };
    }
    if (chained.status !== 'ok') {
      if (!chained.started && !resume) _abandonId(emitted.run_id, parentId);
      return fail(chained.error);
    }
    if (!resume) seen.push(emitted.run_id);
    const next = _handoffOf(chained.result);
    if (next === null) {
      const r = chained.result;
      const resumedTag = resumedRuns.length > 0 ? { resumed: resumedRuns.slice() } : {};
      const tagged = (r !== null && typeof r === 'object') ? { ...r, chained_from: child.run_id, ...resumedTag } : { chained: r, chained_from: child.run_id, sizing: sizing, ...resumedTag };
      return { run_id: child.run_id, status: 'ok', result: tagged };
    }
    if (hopNo === MAX_CHAIN_HOPS) return fail('the chained run returned a third hand-off');
    handoff = next;
    parentId = emitted.run_id;
    startedRun = emitted.run_id;
  }
}

function _abandonRedirect(child, emitted) {
  if (emitted === null || typeof emitted !== 'object' || !(_isOwnRedirect(child, emitted) || _isOwnRecompose(child, emitted))) return;
  _abandonId(emitted.run_id, null);
}

// ABANDON_IDS entries are {abandon_run, chained_from?}; chained_from names the parent of a never-started chained child.
function _abandonId(runId, chainedFrom) {
  if (ABANDON_IDS.some((e) => e.abandon_run === runId)) return;
  ABANDON_IDS.push(chainedFrom === null ? { abandon_run: runId } : { abandon_run: runId, chained_from: chainedFrom });
}

// Trap: the haiku relay can re-serialize run_id with its stamp repeated; the reply path is the engine's own word, so a path naming the child's run settles the id.
function _settleRelayedRunId(child, e) {
  if (e === null || typeof e !== 'object') return e;
  return (typeof e.path === 'string' && _pathRunId(e.path) === child.run_id) ? { ...e, run_id: child.run_id } : e;
}

async function _runChild(child, emitted) {
  emitted = _settleRelayedRunId(child, emitted);
  LEGS[child.run_id] = 'emit';
  const emitHalt = _nestedHalt(emitted, 'emit');
  if (emitHalt !== null) return { run_id: child.run_id, status: 'halted', result: { halted_by: emitHalt } };
  const refusal = _emitRefusal(child, emitted, false);
  if (refusal !== null) {
    _abandonRedirect(child, emitted);
    return { run_id: child.run_id, status: 'emit_refused', error: refusal };
  }
  LEGS[child.run_id] = 'start';
  const first = await _startLoop(child, _normEmitPath(emitted.path));
  if (first.status !== 'ok' && first.status !== 'halted' && !_isStartHandoffEntry(first)) _abandonRedirect(child, emitted);
  const handoff = first.status === 'ok' ? _handoffOf(first.result) : null;
  const { started: _started, ...firstOut } = first;
  return handoff === null ? firstOut : _chainHop(child, handoff, _pathRunId(emitted.path));
}

// The throw is recorded and re-raised: parallel() still resolves the child to null, so _settleRuns reads the cause from THREW.
async function _guardedChild(child, emitted) {
  try {
    return await _runChild(child, emitted);
  } catch (e) {
    THREW[child.run_id] = String(e && e.message ? e.message : e);
    throw e;
  }
}

// Trap: parallel() itself rejecting, or resolving to anything but one entry per thunk, must not end the launcher before _settleRuns names every child.
async function _startAll() {
  try {
    const out = await parallel(CHILDREN.map((child, i) => () => _guardedChild(child, EMITTED[i])));
    if (Array.isArray(out)) return out;
    LAUNCH.cause = 'the parallel settle returned no entry list';
  } catch (e) {
    LAUNCH.cause = 'the parallel settle threw: ' + String(e && e.message ? e.message : e);
  }
  return [];
}

// A deferred-emit child that minted its run and never started it ends minted_not_started, bare or as the result of an ok start; it is not_started, never passed through.
function _mintedEntry(s) {
  if (s === null || s === undefined || typeof s !== 'object') return null;
  const m = (s.status === 'ok' && s.result !== null && typeof s.result === 'object') ? s.result : s;
  if (m.status !== 'minted_not_started') return null;
  return { run_id: m.run_id, error: typeof m.error === 'string' && m.error !== '' ? m.error : 'minted, not started' };
}

// A child with no entry, or one whose entry carries no status, whose start never returned is not_started, naming the leg it last entered; a child whose start returned and then threw stays failed.
function _settleRuns(settled) {
  const entries = Array.isArray(settled) ? settled : [];
  return CHILDREN.map((child, i) => {
    const s = entries[i];
    const minted = _mintedEntry(s);
    if (minted !== null) {
      const notStarted = { run_id: child.run_id, status: 'not_started', reason: (LEGS[child.run_id] || 'emit') + ' leg ' + minted.error };
      if (typeof minted.run_id === 'string' && minted.run_id !== '' && minted.run_id !== child.run_id) notStarted.minted_run_id = minted.run_id;
      return notStarted;
    }
    if (s !== null && s !== undefined && typeof s === 'object' && typeof s.status === 'string') return s;
    if (STARTED[child.run_id]) {
      const cause = Object.prototype.hasOwnProperty.call(THREW, child.run_id) ? ': ' + THREW[child.run_id] : '';
      return { run_id: child.run_id, status: 'failed', error: 'child threw' + cause };
    }
    const leg = LEGS[child.run_id] || 'emit';
    const how = Object.prototype.hasOwnProperty.call(THREW, child.run_id)
      ? 'threw before its start returned: ' + THREW[child.run_id]
      : (LAUNCH.cause !== null ? 'ended before its start returned: ' + LAUNCH.cause : 'settled without a start');
    return { run_id: child.run_id, status: 'not_started', reason: leg + ' leg ' + how };
  });
}

const _settled = await _startAll();
await _abandonAll();
const runs = _settleRuns(_settled);
const halt = runs.find((run) => run.status === 'halted')?.result.halted_by;
return { parent_id: PARENT_ID, runs: runs, ...(halt ? { halted_by: halt } : {}) };
"""


def _launcher_literal_reply(reply: Any) -> Any:
    """``reply`` as the script carries it: ``fire_args.runToken`` dropped, since the token reaches the twin engine-side and the script never holds one."""
    if not isinstance(reply, Mapping) or not isinstance(reply.get("fire_args"), Mapping):
        return reply
    fire_args = {k: v for k, v in reply["fire_args"].items() if k != "runToken"}
    return {**reply, "fire_args": fire_args}


def _home_prefix(kind: str) -> str:
    """Repo-relative, slash-terminated home of a record kind, as the launcher script compares paths."""
    return Path(record_homes.home_dir("", kind)).as_posix() + "/"


def _render(root: Path, parent_id: str, children: Sequence[LaunchChild], emitted: Sequence[Mapping[str, Any]]) -> str:
    lit = lambda value: json.dumps(value, ensure_ascii=True)  # noqa: E731
    prefix, middle, suffix = _twin_affixes()
    refire_head, refire_tail = fire_command(_RUN_SENTINEL).split(json.dumps(_RUN_SENTINEL))
    literals = [{"run_id": c.run_id, "sizing_rel": c.sizing_rel, "emit": dict(c.emit_params)} for c in children]
    values = {
        "__EMITTED__": lit([_launcher_literal_reply(r) for r in emitted]),
        "__REPO_ROOT__": lit(Path(root).as_posix()),
        "__PARENT_ID__": lit(parent_id),
        "__CHILDREN__": lit(literals),
        "__MAX_ROUNDS__": str(MAX_STAGE_ROUNDS),
        "__INVOKE__": lit(_invoke_command()),
        "__EMIT_OP__": lit(_EMIT_OP),
        "__EMIT_RECONCILE__": lit(EMIT_RECONCILE_CLAUSE),
        "__RELAY_AUTHORITY__": lit(EMIT_RELAY_AUTHORITY),
        "__PENDING_KEY__": STAGE_PENDING_KEY,
        "__REDIRECT_KEY__": OUTPUT_PATH_REDIRECT_KEY,
        "__CHAIN_KEY__": CHAIN_HANDOFF_KEY,
        "__LAUNCHER_PARAM__": LAUNCHER_CHILD_EMIT_PARAM,
        "__DEFERRED_KEY__": DEFERRED_EMIT_KEY,
        "__REFIRE_HEAD__": lit(refire_head),
        "__REFIRE_TAIL__": lit(refire_tail),
        "__TWIN_CHECK_JS__": TWIN_CHECK_JS,
        "__NESTED_HALT_JS__": NESTED_HALT_JS,
        "__PART_TEXTS_ARG__": STAGED_PART_TEXTS_ARG,
        "__READER_ROOT__": READER_ROOT,
        "__TWIN_PREFIX__": lit(prefix),
        "__TWIN_MIDDLE__": lit(middle),
        "__TWIN_SUFFIX__": lit(suffix),
        "__RUN_SCRIPT_SUFFIX__": lit(RUN_SCRIPT_SUFFIX),
        "__RESUME_SCRIPT_FILE__": lit(RESUME_SCRIPT_FILE),
        "__WARP_STATE_HOME__": lit(_home_prefix("warp")),
        "__HANDOFFS_STATE_HOME__": lit(_home_prefix("handoffs")),
    }
    # One pass: a placeholder-shaped string inside a child's emit_params must stay literal.
    body = re.sub("|".join(values), lambda m: values[m.group(0)], _BODY_JS)
    return _META_JS + body


def write_launcher(
    root: Path,
    parent_id: str,
    children: Sequence[LaunchChild],
    session_id: Optional[str],
    emitted: Sequence[Mapping[str, Any]],
) -> Path:
    """Write the launcher for ``children`` under ``root`` and return its absolute path.

    The script opens with ``export const meta`` and runs each child under ``parallel()``, so one
    child's failure resolves to null and never cancels a sibling. (0) ``emitted`` holds the
    ``dispatch.emit`` reply for each child, same order, which the caller already obtained (with
    ``launcher_child: true`` forced); it is rendered as ``const EMITTED``, minus any
    ``fire_args.runToken``, and no emit leg runs. Abandons of redirected runs batch
    into one ``abandon-batch`` leg after the children settle. Per child: (1) its reply from
    ``EMITTED``, refusing a path outside ``scratch/warp/`` or a foreign run_id; (2) start, ``workflow({scriptPath})`` on the emitted
    script, no args; (3) stage hand-back, on a ``STAGE_PENDING_KEY`` return with a 64-hex
    ``handle.sha256`` the launcher starts the staged twin at ``staged_twin_rel`` the same way, with no
    agent leg between the two rounds. Returns
    ``{parent_id, runs: [{run_id, status, result|error|reason}]}``; a child whose start never
    returned is ``not_started`` with a ``reason`` naming its last leg, and a child whose start
    returned a ``start_handoff`` (a run holding its own stage reader) is ``not_started`` with a
    ``reason`` naming the top-level ``Workflow({scriptPath, args})`` call that starts it, plus
    ``script_path`` and ``fire_args``; the launcher never starts it and never abandons it. An emission receipt is recorded.

    Raises ``ValueError`` for no children, an ``emitted`` that is not one reply per child, a
    duplicate run_id or an unsafe ``parent_id``, and
    ``FileExistsError`` when a launcher for ``parent_id`` already exists (never overwritten).
    """
    if not children:
        raise ValueError("write_launcher: no children")
    if not _PARENT_ID_RE.match(parent_id):
        raise ValueError(f"write_launcher: parent_id {parent_id!r} is not a plain file-name stem")
    run_ids = [c.run_id for c in children]
    duplicates = sorted({r for r in run_ids if run_ids.count(r) > 1})
    if duplicates:
        raise ValueError(f"write_launcher: duplicate run_id {duplicates}")
    if len(emitted) != len(children):
        raise ValueError(f"write_launcher: {len(emitted)} emitted replies for {len(children)} children")
    stop = lineage_stop_after(Path(root), parent_id)
    unparked = [c.run_id for c in children if stop and c.emit_params.get(STOP_AFTER_KEY) != stop]
    if unparked:
        raise ValueError(
            f"write_launcher: parent {parent_id!r} carries {STOP_AFTER_KEY}={stop}; children {unparked} were emitted "
            f"without it (build their emit_params with child_emit_params)"
        )
    script = _render(Path(root), parent_id, children, emitted)
    target = Path(root) / launcher_rel(parent_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(str(target))
    written = claimed_write.create_exclusive(target, bind_settings_home(script))
    emission_receipt._write_emission_receipt(written, None, {"session_id": session_id or ""})
    return written


_MULTI_META_JS = (
    "export const meta = { name: 'engine-ask-multi-repo', "
    "description: 'Starts every repo of a multi-repo asks submission from one script' }\n"
)

_PER_REPO_CONSTANTS = ("REPO_ROOT", "PARENT_ID", "CHILDREN", "EMITTED")
_PER_REPO_LINE_RE = re.compile(r"^const (REPO_ROOT|PARENT_ID|CHILDREN|EMITTED) = (.*);$")

_MULTI_TAIL_JS = """
const _settled = await parallel(LAUNCHERS.map((L) => async () => {
  try {
    return await _launchRepo(L.repo, L.parent_id, L.children, L.emitted);
  } catch (e) {
    return { status: 'failed', error: String(e && e.message ? e.message : e) };
  }
}));
const _entries = Array.isArray(_settled) ? _settled : [];
const _launchers = LAUNCHERS.map((L, i) => ({
  scriptPath: L.scriptPath,
  repo: L.repo,
  parent_id: L.parent_id,
  run_ids: L.run_ids,
  result: (_entries[i] === null || _entries[i] === undefined || typeof _entries[i] !== 'object')
    ? { status: 'failed', error: 'launcher threw' }
    : _entries[i],
}));
const _halted = _launchers.find((l) => l.result.halted_by);
return { launchers: _launchers, ...(_halted ? { halted_by: _halted.result.halted_by } : {}) };
"""


def _split_launcher(path: Path) -> tuple[str, dict]:
    """(shared body text, the four per-repo values) of one launcher file; ``ValueError`` naming the file when it is not one."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"combine_launchers: {path} is not UTF-8 text") from exc
    if not text.startswith(_META_JS):
        raise ValueError(f"combine_launchers: {path} does not open with the launcher meta line")
    kept: list[str] = []
    values: dict = {}
    for line in text[len(_META_JS):].split("\n"):
        m = _PER_REPO_LINE_RE.match(line)
        if m is None:
            kept.append(line)
            continue
        name = m.group(1)
        if name in values:
            raise ValueError(f"combine_launchers: {path} declares {name} twice")
        try:
            values[name] = json.loads(m.group(2))
        except ValueError as exc:
            raise ValueError(f"combine_launchers: {path} carries a {name} that is not JSON") from exc
    missing = [n for n in _PER_REPO_CONSTANTS if n not in values]
    if missing:
        raise ValueError(f"combine_launchers: {path} lacks {', '.join(missing)}")
    if not isinstance(values["REPO_ROOT"], str) or not isinstance(values["PARENT_ID"], str):
        raise ValueError(f"combine_launchers: {path} has a REPO_ROOT or PARENT_ID that is not a string")
    for name in ("CHILDREN", "EMITTED"):
        if not isinstance(values[name], list):
            raise ValueError(f"combine_launchers: {path} has a {name} that is not a list")
    return "\n".join(kept), values


def combine_launchers(launchers: Sequence[Path]) -> str:
    """The text of one script that starts every launcher's runs itself, so no ``workflow()`` call sits under another.

    Holds the launcher body once inside ``async function _launchRepo(REPO_ROOT, PARENT_ID, CHILDREN, EMITTED)`` and calls
    it once per launcher under ``parallel()``. Returns ``{launchers: [{scriptPath, repo, parent_id, run_ids, result}], halted_by?}``;
    a repo whose launch threw has ``result = {status: 'failed', error}`` and never stops another repo. Reads the files only.

    Raises ``ValueError`` naming the file for an empty list, a file that is not a launcher ``write_launcher`` wrote, or a body
    that differs from the first file's."""
    if not launchers:
        raise ValueError("combine_launchers: no launchers")
    shared: Optional[str] = None
    entries = []
    for path in launchers:
        body, values = _split_launcher(Path(path))
        if shared is None:
            shared = body
        elif body != shared:
            raise ValueError(f"combine_launchers: {path} differs from {launchers[0]} outside its per-repo constants")
        entries.append(
            {
                "scriptPath": Path(path).as_posix(),
                "repo": values["REPO_ROOT"],
                "parent_id": values["PARENT_ID"],
                "run_ids": [c.get("run_id") if isinstance(c, Mapping) else None for c in values["CHILDREN"]],
                "children": values["CHILDREN"],
                "emitted": values["EMITTED"],
            }
        )
    assert shared is not None
    return (
        _MULTI_META_JS
        + "const LAUNCHERS = " + json.dumps(entries, ensure_ascii=True) + ";\n"
        + "async function _launchRepo(REPO_ROOT, PARENT_ID, CHILDREN, EMITTED) {"
        + shared
        + "\n}\n"
        + _MULTI_TAIL_JS
    )
