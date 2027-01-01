// Usage: node --expose-internals scope_check.cjs <jobs file>; the jobs file holds [[script text, [name, ...]], ...].
// For each named top-level arrow: every free name it reads must resolve to the same declaration at the arrow and at each use.
// Prints one JSON list with, per job, name -> {declarations, uses, bad: [text]}. Exits 3 when node carries no parser.
let acorn; try { acorn = require('internal/deps/acorn/acorn/dist/acorn'); } catch { process.exit(3); }
const check = (src, names) => {
const wrap = 'async function __w(args, agent, log, phase, parallel, pipeline, workflow, budget){\n' + src.replace(/^export const meta/m, 'const meta') + '\n}';
const ast = acorn.parse(wrap, { ecmaVersion: 'latest', allowReturnOutsideFunction: true });
let id = 0; const refs = [];
const mk = (p, fn) => ({ id: ++id, p, fn, v: new Map() });
const pat = (n, f) => { if (!n) return; if (n.type === 'Identifier') f(n.name); else if (n.type === 'ObjectPattern') n.properties.forEach(q => pat(q.type === 'RestElement' ? q.argument : q.value, f)); else if (n.type === 'ArrayPattern') n.elements.forEach(e => pat(e, f)); else if (n.type === 'AssignmentPattern') pat(n.left, f); else if (n.type === 'RestElement') pat(n.argument, f); };
const decl = (s, n) => { if (!s.v.has(n)) s.v.set(n, n + '@' + s.id); };
function hoist(body, s) { for (const n of body) { if (n.type === 'VariableDeclaration' && n.kind !== 'var') n.declarations.forEach(d => pat(d.id, x => decl(s, x))); if (n.type === 'FunctionDeclaration' || n.type === 'ClassDeclaration') decl(s, n.id.name); } }
function walk(n, s, parent, key) {
  if (!n || typeof n !== 'object') return; if (Array.isArray(n)) { n.forEach(x => walk(x, s, parent, key)); return; }
  if (!n.type) return;
  if (n.type === 'Identifier') { if ((parent.type === 'MemberExpression' && key === 'property' && !parent.computed) || (parent.type === 'Property' && key === 'key' && !parent.computed) || parent.type === 'LabeledStatement' || parent.type === 'BreakStatement' || parent.type === 'ContinueStatement' || (parent.type === 'MethodDefinition' && key === 'key')) return; refs.push({ name: n.name, s, at: n.start }); return; }
  let t = s;
  if (/Function/.test(n.type)) { t = mk(s, n); n.params.forEach(p => pat(p, x => decl(t, x))); if (n.id && n.type === 'FunctionExpression') decl(t, n.id.name); n.__s = t; if (n.body.type === 'BlockStatement') hoist(n.body.body, t); n.params.forEach(p => walk(p, t, n, 'params')); if (n.body.type === 'BlockStatement') n.body.body.forEach(x => walk(x, t, n.body, 'body')); else walk(n.body, t, n, 'body'); return; }
  if (n.type === 'BlockStatement' || n.type === 'Program') { t = mk(s, n); hoist(n.body, t); }
  if (/^For/.test(n.type)) { t = mk(s, n); const d = n.init || n.left; if (d && d.type === 'VariableDeclaration') hoist([d], t); }
  if (n.type === 'SwitchStatement') { t = mk(s, n); n.cases.forEach(c => hoist(c.consequent, t)); }
  if (n.type === 'CatchClause') { t = mk(s, n); pat(n.param, x => decl(t, x)); }
  for (const k of Object.keys(n)) if (k !== 'type' && k !== '__s') walk(n[k], t, n, k);
}
const find = (s, n) => { for (; s; s = s.p) if (s.v.has(n)) return s.v.get(n); return null; };
const root = mk(null, null); walk(ast, root, null, null);
const out = {}; const decls = {}; (function f(n) { if (!n || typeof n !== 'object') return; if (Array.isArray(n)) return n.forEach(f); if (n.type === 'VariableDeclarator' && n.id.type === 'Identifier' && names.includes(n.id.name)) (decls[n.id.name] ||= []).push(n); for (const k of Object.keys(n)) if (k !== '__s') f(n[k]); })(ast);
for (const n of names) { const ds = decls[n] || []; if (ds.length !== 1) { out[n] = { declarations: ds.length, uses: 0, bad: [] }; continue; }
  const d = ds[0], inner = refs.filter(r => r.at >= d.init.start && r.at < d.init.end), free = new Map();
  const outer = d.init.__s ? d.init.__s.p : root;
  for (const r of inner) { const b = find(r.s, r.name), o = find(outer, r.name); if (b === o) free.set(r.name, o); }
  const uses = refs.filter(r => r.name === n && !(r.at >= d.start && r.at < d.end)); const bad = [];
  for (const u of uses) for (const [k, b] of free) { const at = find(u.s, k); if (at !== b) bad.push(`${k}: arrow sees ${b}, use at ${u.at} sees ${at}`); }
  out[n] = { declarations: 1, uses: uses.length, bad: [...new Set(bad)] }; }
return out; };
console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).map(([src, names]) => check(src, names))));
