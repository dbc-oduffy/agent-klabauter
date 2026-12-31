// Plays seeded stub replies to an unsplit ask script and to its split form and prints one JSON report.
// argv: <cases.json> <seeds>. cases: {base: {top, kids}, split: {top, kids}}; kids: {child_rel: text}.
// The workflow() stand-in passes args and results through JSON, refuses nesting, and shadows eval and Function.
import crypto from 'node:crypto';
import fs from 'node:fs';

const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const PARAMS = ['agent', 'parallel', 'pipeline', 'phase', 'log', 'args', 'budget', 'workflow', 'eval', 'Function'];
const viaJson = (v) => (v === undefined ? undefined : JSON.parse(JSON.stringify(v)));
const compile = (t) => new AsyncFunction(...PARAMS, t.replace(/^export const meta/m, 'const meta'));
const hash = (s) => { let x = 2166136261; for (let i = 0; i < s.length; i++) { x ^= s.charCodeAt(i); x = Math.imul(x, 16777619); } return x >>> 0; };
const refuse = () => { throw new Error('eval and Function are refused on the host'); };
const readers = {};

const [casesPath, seeds] = process.argv.slice(2);
const cases = JSON.parse(fs.readFileSync(casesPath, 'utf8'));
const scripts = Object.fromEntries(Object.entries(cases).map(([k, c]) => [k, {
  top: compile(c.top), kids: Object.fromEntries(Object.entries(c.kids).map(([rel, t]) => [rel, compile(t)])),
}]));

function stageReply(rnd) {
  const n = 1 + Math.floor(rnd() * 3);
  const manifest = {
    rows: Array.from({ length: n }, (_, i) => ({
      id: 'r' + i, title: 'row ' + i, brief_path: `state/warp/run/briefs/r${i}.md`, agent_type: 'coordinator:executor', model: 'sonnet',
      wave: Math.floor(i / 2), writes: [`src/f${i}.py`], deps: i && rnd() < 0.4 ? ['r' + (i - 1)] : [],
    })),
    review_declared_paths: ['src/f0.py'], test_targets: rnd() < 0.7 ? ['tests/test_f0.py'] : [], doc_writes: rnd() < 0.3 ? ['docs/x.md'] : [],
    gated: [], owed: rnd() < 0.1 ? [{ id: 'r9', reason: 'em' }] : [], head_sha: 'b'.repeat(40), plan: 'docs/plans/2026-12/2026-12-20-x-abc123.md',
  };
  const text = JSON.stringify(manifest);
  const sha256 = crypto.createHash('sha256').update(text).digest('hex');
  readers[sha256] = text;
  return { manifest_handle: { path: 'state/warp/run/stage-reply.json', sha256, bytes: text.length } };
}

function text(key, rnd) {
  if (key === 'arm') return ['m_plus', 's', 'roadmap'][Math.floor(rnd() * 3)];
  if (/plan/.test(key)) return 'docs/plans/2026-12/2026-12-20-x-abc123.md';
  if (/sizing/.test(key)) return 'state/sizings/x.yaml';
  if (/sha|commit/.test(key)) return 'a'.repeat(40);
  if (/exec_status/.test(key)) return 'ran';
  if (/verdict/.test(key)) return rnd() < 0.8 ? 'OK' : 'BLOCKED';
  if (/status/.test(key)) return rnd() < 0.8 ? 'met' : 'not_met';
  if (/stderr|error|halt|reason|refus/.test(key)) return rnd() < 0.85 ? '' : 'why';
  if (/id$/.test(key)) return 'r' + Math.floor(rnd() * 4);
  return 'DONE: state/x.md';
}

function synth(s, rnd, key = '', depth = 0) {
  if (!s || depth > 7) return null;
  if (s.const !== undefined) return s.const;
  if (s.enum) return s.enum[Math.floor(rnd() * rnd() * s.enum.length)];
  const alt = s.anyOf || s.oneOf;
  if (alt) return synth(alt[Math.floor(rnd() * alt.length)], rnd, key, depth + 1);
  let t = s.type;
  if (Array.isArray(t)) t = rnd() < 0.7 ? t.find((x) => x !== 'null') : t[t.length - 1];
  if (s.properties || t === 'object') {
    const out = {}, required = new Set(s.required || []);
    for (const [k, v] of Object.entries(s.properties || {})) {
      if (!required.has(k) && rnd() >= (/halt|refus|error|reject/.test(k) ? 0.05 : 0.6)) continue;
      out[k] = k === 'stage_reply' ? stageReply(rnd) : synth(v, rnd, k, depth + 1);
    }
    return out;
  }
  if (t === 'array') return Array.from({ length: Math.floor(rnd() * 3) }, () => synth(s.items || { type: 'string' }, rnd, key.replace(/s$/, ''), depth + 1));
  if (t === 'integer' || t === 'number') return /exit/.test(key) ? (rnd() < 0.95 ? 0 : 1) : Math.floor(rnd() * 3);
  if (t === 'boolean') return rnd() < (/unclear|refus|error|stale|halt|block/.test(key) ? 0.05 : 0.6);
  return t === 'null' ? null : text(key, rnd);
}

async function play(which, seed, crashChild = false) {
  const args = crashChild || hash(seed + 'token') % 4 ? { runToken: 'a1b2c3d4'.repeat(4) } : {};
  const { top, kids } = scripts[which];
  const calls = [], nested = [], seen = {};
  const agent = async (prompt, opts = {}) => {
    if (calls.length > 400) throw new Error('call limit');
    calls.push(opts.label + '|' + prompt);
    const key = opts.label + '|' + hash(prompt);
    seen[key] = (seen[key] || 0) + 1;
    let r = hash(seed + key + seen[key]);
    const rnd = () => { r = (Math.imul(r, 1664525) + 1013904223) >>> 0; return r / 4294967296; };
    if (rnd() < 0.03 && !crashChild) throw new Error('stub agent down');  // the crash case has its one fault: the child
    if (rnd() < 0.03) return null;
    if (!opts.schema) return rnd() < 0.85 ? 'DONE: state/x.md' : 'BLOCKED: nope';
    return synth(opts.schema, rnd);
  };
  const parallel = async (fns) => Promise.all(fns.map((f) => Promise.resolve().then(f).catch(() => null)));
  const pipeline = async (items, ...stages) => Promise.all(items.map(async (x, i) => {
    let v = x;
    try { for (const s of stages) v = await s(v, x, i); return v; } catch { return null; }
  }));
  const exec = (fn, args, inChild) => fn(agent, parallel, pipeline, () => {}, () => {}, args, { total: null, spent: () => 0, remaining: () => Infinity },
    async (ref, childArgs) => {
      if (inChild) { nested.push(ref.scriptPath); throw new Error('nesting is limited to one level'); }
      const reader = /stage-readers\/([0-9a-f]{64})\.js$/.exec(ref.scriptPath);
      if (reader && readers[reader[1]]) return readers[reader[1]];
      const rel = Object.keys(kids).find((k) => ref.scriptPath.endsWith(k));
      if (!rel) throw new Error('no such script ' + ref.scriptPath);
      if (crashChild) throw new Error('child exploded');
      return viaJson(await exec(kids[rel], viaJson(childArgs), true));
    }, refuse, refuse);
  let ret;
  try { ret = JSON.stringify(await exec(top, args, false)); } catch (e) { ret = 'THROW ' + e.message; }
  return { calls, ret, nested };
}

// Where the unsplit script dies of a throw, the split run makes the same calls, then returns that error as a recorded halt.
function recordedCrash(a, b) {
  if (!a.ret.startsWith('THROW ') || b.ret.startsWith('THROW ')) return false;
  const halted = JSON.parse(b.ret).halted_by;
  const extra = b.calls.slice(a.calls.length);
  return JSON.stringify(b.calls.slice(0, a.calls.length)) === JSON.stringify(a.calls) && extra.every((c) => c.startsWith('halt-commit|'))
    && halted?.halted === 'run_failed' && halted.reason.includes(a.ret.slice(6));
}

function firstDifference(a, b, at = '') {
  if (JSON.stringify(a) === JSON.stringify(b)) return null;
  if (typeof a === 'string' && typeof b === 'string') {
    let i = 0;
    while (a[i] === b[i]) i++;
    return [`${at}@${i}`, a.slice(Math.max(0, i - 120), i + 200), b.slice(Math.max(0, i - 120), i + 200)];
  }
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return [at, JSON.stringify(a)?.slice(0, 300), JSON.stringify(b)?.slice(0, 300)];
  for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) { const d = firstDifference(a[k], b[k], at + '.' + k); if (d) return d; }
  return [at, 'key order'];
}

const report = { labels: {}, differ: [], restaged: 0, evidence_lost: 0, recorded_crashes: 0, foreign_nested: [] };
for (let s = 0; s < Number(seeds); s++) {
  const a = await play('base', 's' + s), b = await play('split', 's' + s);
  for (const c of a.calls) { const l = c.split('|')[0].replace(/[0-9]+/g, '#'); report.labels[l] = (report.labels[l] || 0) + 1; }
  report.evidence_lost += a.calls.filter((c) => c.includes('Worker-reply evidence unavailable')).length;
  report.foreign_nested.push(...b.nested.filter((p) => !/\/scratch\/stage-readers\/[0-9a-f]{64}\.js$/.test(p)));
  if (JSON.stringify(a.calls) === JSON.stringify(b.calls) && a.ret === b.ret) continue;
  if (b.nested.length) { report.restaged++; continue; }
  if (recordedCrash(a, b)) { report.recorded_crashes++; continue; }
  const threw = [a, b].some((r) => r.ret.startsWith('THROW '));
  report.differ.push({ seed: s, call: firstDifference(a.calls, b.calls), ret: threw ? [a.ret.slice(0, 300), b.ret.slice(0, 300)] : firstDifference(JSON.parse(a.ret), JSON.parse(b.ret)) });
}
const crash = await play('split', 's0', true);
report.crash_calls = crash.calls.slice(-1);
report.crash = crash.ret.startsWith('THROW') ? crash.ret : JSON.parse(crash.ret);
report.differ_count = report.differ.length;
report.differ = report.differ.slice(0, 5);
console.log(JSON.stringify(report));
