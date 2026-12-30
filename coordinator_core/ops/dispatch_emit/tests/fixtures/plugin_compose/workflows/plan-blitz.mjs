/*
 * plan-blitz — ONE planning wave (coordinator/skills/plan-blitz/SKILL.md; doctrine coordinator/docs/wiki/plan-blitz.md)
 * from `roadmap.plan_gate` (A-PLANNING-GATE-IS-NOT-AN-EXECUTION-GATE); the EM's only gate is terminal
 * (A-BLITZ-WAVE-THAT-GATES-ON-THE-EM-IS-NOT-A-BLITZ). `route: pm-decision` and XL exits go to an
 * adjudicator; only a `pm_only` ruling stays in `surfacedToPm`.
 *
 * args contract:
 *   repoRoot: string          ABSOLUTE, REQUIRED; every brief anchors repo-relative paths here.
 *   ragRepo: string | null    OPTIONAL example-retrieval-repo repository id; omit for the repoRoot basename, null for an unindexed checkout.
 *   rag_health: boolean       OPTIONAL. false = example-retrieval-repo down or stalled: pre-vets skipped, every baton goes to full review.
 *   waveIndex: number         0 is the ungated wave.
 *   trailDir: string          ABSOLUTE; every agent writes its sidecar here.
 *   provisionSidecarCli: string  REQUIRED; resolved absolute `provision-sidecar` invocation.
 *   parallelReview: object    OPTIONAL {models, tiers, revise:{agent, model}} from contract/review-roster-fragment.json; absent, the embedded STATIC_PLAN_REVIEW copy of that fragment's plan_review block is used.
 *   availablePlugins: string[]  OPTIONAL installed plugin names; absent, the `plan-prep-gate` host scans. An unlisted signal reviewer degrades to the default.
 *   contributedSignals: object[]  OPTIONAL ({id, plugin, selects, model?}); with availablePlugins it replaces the scan.
 *     pluginRoot: string,  // OPTIONAL absolute plugin root; absent, the attach is skipped.
 *     spineCheckCli: string,  // OPTIONAL absolute CLI (plugin-local).
 *     armingCheckCli: string,  // OPTIONAL absolute CLI (plugin-local).
 *   gateReportPath: string    the frozen `roadmap.plan_gate` JSON this wave was resolved from.
 *   pluginAgentsAvailable: boolean  defaults FALSE.
 *   engineRef: { repoRoot, workflowPath, head, workflowSha, dirty, reason }  OPTIONAL, echoed, unread.
 *   readyOp: { op, params, schema? }  OPTIONAL; one more engine op the LAST reviewer runs for a ready plan.
 *   batons: [ { id, path, title, sized, planPath|null, sizingBaton|null, executionOpen } ]
 *             executionOpen is REQUIRED (from `execution_gate.open`); an XS reaches the driver as an `xsRuns` entry only when true.
 *
 * REPAIR MODE IS RETIRED: re-fire a targeted wave over the args contract above.
 *
 * Invocation (scriptPath is `${CLAUDE_PLUGIN_ROOT}`-resolved; tripwire A-MISSING-WORKFLOW-SCRIPT-IS-AN-UNRESOLVED-PLUGIN-ROOT):
 *   Workflow({ scriptPath: `${CLAUDE_PLUGIN_ROOT}/workflows/plan-blitz.mjs`,
 *     args: { repoRoot, waveIndex: 0, trailDir, gateReportPath, provisionSidecarCli,
 *             pluginAgentsAvailable: false, batons: [ { id, path, title, sized: false, planPath: null, executionOpen: true } ] } })
 *
 * Returns: { waveIndex, ready, pulled, replan, surfacedToPm, adjudicated, xsRuns, trailDir } — see WAVE RESULT below.
 */

export const meta = {
  name: 'plan-blitz',
  description: 'One planning wave; the readiness op decides each plan.',
  phases: [
    { title: 'Size', detail: 'Scouts size; blitz-em runs sizing-assemble.' },
    { title: 'Plan', detail: 'A planner per baton; prep_gate gates.' },
    { title: 'Premise check', detail: 'Citations checked.' },
    { title: 'Review', detail: 'Reviewer wave; readiness op decides.' },
    { title: 'Adjudicate', detail: 'One agent rules PM-bound entries.' },
  ],
}

// BEGIN workflow-shared (synced from workflows/_shared/fanout-helpers.mjs)
// A kept opus model literal needs an `opus-justified: <why>` comment.
// Split items into batches of at most maxPerAgent (default 10); one batch is one agent's work.
const batchItems = (items, {maxPerAgent = 10} = {}) => {
  const n = Math.max(1, Math.floor(maxPerAgent)), out = []
  for (let i = 0; i < items.length; i += n) out.push(items.slice(i, i + n))
  return out
}
// A fanned-out agent returns a pointer, never its payload.
const PATH_SUMMARY_SCHEMA = {type: 'object', properties: {path: {type: 'string'}, summary: {type: 'string', maxLength: 400}, counts: {type: 'object', additionalProperties: {type: 'number'}}}, required: ['path', 'summary']}
// Append to a prompt: instructs the agent to write its payload to a file and return path + summary.
const pathSummary = prompt => `${prompt}\n\nWrite your full payload to a file under your sidecar/scratch directory and return ONLY {path, summary, counts}: path is that file, summary is at most 400 characters, counts is a flat object of numbers. Never inline the payload in your reply.`
// Replace every occurrence of slot with batonId through a string, array or plain-object tree.
const fillBaton = (value, batonId, slot) => {
  if (typeof value === 'string') return value.split(slot).join(batonId)
  if (Array.isArray(value)) return value.map((v) => fillBaton(v, batonId, slot))
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, fillBaton(v, batonId, slot)]))
  }
  return value
}
// END workflow-shared

const parsedArgs = (typeof args === 'string') ? JSON.parse(args) : args
if (!parsedArgs || typeof parsedArgs !== 'object') {
  throw new Error(
    'plan-blitz received no args object (got ' + String(parsedArgs) + '). The caller resolves ' +
    'the wave with roadmap.plan_gate, freezes that report to disk, and passes waveIndex, ' +
    'trailDir, gateReportPath and batons — see the args contract at the top of this file.'
  )
}

const READY_OP_CONTRACT = 'agent-klabauter coordinator_core/contract/plan-blitz-ready-op-contract.md'
const readyOpArg = parsedArgs.readyOp
if (readyOpArg !== undefined && readyOpArg !== null) {
  const plain = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
  if (!plain(readyOpArg)
    || typeof readyOpArg.op !== 'string'
    || !/^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)+$/.test(readyOpArg.op)
    || !plain(readyOpArg.params)
    || Object.prototype.hasOwnProperty.call(readyOpArg.params, 'plan_path')
    || (readyOpArg.schema !== undefined && !plain(readyOpArg.schema))) {
    throw new Error(
      'plan-blitz received a malformed readyOp arg: it must be {op: dotted.lower_case.identifier, ' +
      'params: plain object without plan_path, schema?: plain object} — see ' + READY_OP_CONTRACT + '.'
    )
  }
}
const READY_OP = (readyOpArg === undefined || readyOpArg === null) ? null : readyOpArg
const READY_OP_REPLY_SCHEMA = (READY_OP && READY_OP.schema) || {}

// Keep these validation keywords in sync with `coordinator/schemas/return-tldr.schema.json`.
/* BEGIN RETURN_TLDR_SCHEMA */
const RETURN_TLDR_SCHEMA = {"type":"object","additionalProperties":false,
 "required":["verdict","decisions","counts","sidecar"],
 "properties":{
  "verdict":{"type":"string","enum":["OK","WARN","BLOCKED","PIVOT","FAILED"]},
  "decisions":{"type":"array","maxItems":5,"items":{"type":"object","additionalProperties":false,
    "required":["item","anchor"],
    "properties":{"item":{"type":"string","maxLength":200},"anchor":{"type":"string","maxLength":240}}}},
  "counts":{"type":"object","maxProperties":16,"additionalProperties":{"type":"integer","minimum":0}},
  "sidecar":{"type":["string","null"],"maxLength":240}}}
/* END RETURN_TLDR_SCHEMA */

const SIZING_SCHEMA = {
  type: 'object',
  required: ['verdict', 'sidecarPath', 'counts', 'tldr'],
  properties: {
    verdict: { type: 'string', enum: ['XS', 'S', 'M', 'L', 'XL', 'XXL'] },
    sidecarPath: { type: 'string' },
    counts: {
      type: 'object',
      properties: {
        touchpoints: { type: 'integer' },
        unknownMechanisms: { type: 'integer' },
        priorArt: { type: 'integer' },
      },
    },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const WAVE_DISPATCH_SCHEMA = {
  type: 'object',
  required: ['decisions', 'tldr'],
  properties: {
    sidecarPath: { type: 'string' },
    decisions: {
      type: 'array',
      items: {
        type: 'object',
        required: ['batonId', 'tshirt', 'route', 'rationale', 'reviewers'],
        properties: {
          batonId: { type: 'string' },
          tshirt: { type: 'string', enum: ['XS', 'S', 'M', 'L', 'XL', 'XXL'] },
          route: { type: 'string' },
          rationale: { type: 'string' },
          sizingObject: { type: ['string', 'null'] },
          sizingObjectAbsence: { type: 'string' },
          sizingBaton: { type: ['string', 'null'] },
          reviewers: { type: 'array', items: { type: 'string' } },
          surfacedToPm: { type: 'boolean' },
          surfacedQuestion: { type: 'string' },
        },
      },
    },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PLAN_SCHEMA = {
  type: 'object',
  required: ['batonId', 'planPath', 'status', 'tldr'],
  properties: {
    sidecarPath: { type: 'string' },
    batonId: { type: 'string' },
    planPath: { type: 'string' },
    status: { type: 'string', enum: ['drafted', 'blocked'] },
    blockedReason: { type: 'string' },
    exitCriterion: { type: 'string' },
    reviewSignals: { type: 'array', items: { type: 'string' } },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PREMISE_SCHEMA = {
  type: 'object',
  required: ['batonId', 'planPath', 'rows', 'sidecarPath', 'tldr'],
  properties: {
    batonId: { type: 'string' },
    planPath: { type: 'string' },
    spinePresent: { type: 'boolean' },
    rows: {
      type: 'array',
      items: {
        type: 'object',
        required: ['questionClass', 'citation', 'verdict'],
        properties: {
          questionClass: { type: 'integer' },
          citation: { type: 'string' },
          verdict: {
            type: 'string',
            enum: ['RESOLVES', 'UNRESOLVED', 'CONTRADICTED', 'UNCHECKABLE'],
          },
          evidence: { type: 'string' },
          baseline_ref: { type: 'string' },
          line: { type: 'integer' },
        },
      },
    },
    falsifierVerdict: { type: 'string' },
    citationsSkipped: { type: 'integer' },
    carry: {
      type: 'object',
      properties: {
        firstPass: { type: 'boolean' },
        carried: { type: 'integer' },
        fresh: { type: 'integer' },
      },
    },
    sidecarPath: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const REVIEW_SCHEMA = {
  type: 'object',
  required: ['batonId', 'reviewer', 'verdict', 'sidecarPath', 'tldr'],
  properties: {
    batonId: { type: 'string' },
    reviewer: { type: 'string' },
    verdict: { type: 'string', enum: ['APPROVED', 'WARN', 'BLOCKED', 'PIVOT', 'REJECTED'] },
    heldBy: { type: 'string' },
    sidecarPath: { type: 'string' },
    findingCount: { type: 'integer' },
    planEdited: { type: 'boolean' },
    dispositions: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'disposition'],
        properties: { id: { type: 'string' }, disposition: { type: 'string', enum: ['applied', 'declined'] }, reason: { type: 'string' } },
      },
    },
    premiseFailure: { type: 'string' },
    alternativesConsidered: { type: 'string' },
    readinessVerdict: {
      type: 'object',
      properties: {
        plan: { type: 'string' },
        verdict: { type: 'string', enum: ['ready', 'pulled', 'judgment'] },
        pull_class: { type: 'string', enum: ['none', 'mechanical', 'substantive'] },
        mechanical_repairs: { type: 'array', items: { type: 'object' } },
        prep_gate: { type: 'object' },
        reason: { type: 'string' },
        blocking: { type: 'array', items: { type: 'string' } },
        blocking_findings: { type: 'integer' },
        advisory_findings: { type: 'integer' },
      },
      required: ['verdict', 'pull_class', 'mechanical_repairs', 'prep_gate'],
    },
    readinessReviews: {
      type: 'array',
      items: {
        type: 'object',
        properties: { reviewer: { type: 'string' }, verdict: { type: 'string' }, ledger: { type: 'string' } },
      },
    },
    readinessError: { type: 'string' },
    readinessAttempts: { type: 'integer' },
    readyOpReply: READY_OP_REPLY_SCHEMA,
    readyOpError: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PLAN_PREP_GATE_SCHEMA = {
  type: 'object',
  required: ['verdict', 'findings', 'message', 'tldr'],
  properties: {
    verdict: { type: 'string', enum: ['PREPPED', 'NOT-PREPPED', 'REFUSED', 'ENGINE-ERROR'] },
    findings: { type: 'array', items: { type: 'string' } },
    message: { type: 'string' },
    availablePlugins: { type: 'array', items: { type: 'string' } },
    signals: { type: 'array', items: { type: 'object' } },
    attached: { type: 'array', items: { type: 'string' } },
    sidecarPath: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PLAN_STAGE_PREP_GATE_ROUNDS = 3

const PREP_GATE_REVISE_SCHEMA = {
  type: 'object',
  required: ['batonId', 'before', 'after', 'tldr'],
  properties: {
    sidecarPath: { type: 'string' },
    batonId: { type: 'string' },
    before: { type: 'string', enum: ['PREPPED', 'NOT-PREPPED', 'REFUSED', 'ENGINE-ERROR'] },
    after: { type: 'string', enum: ['PREPPED', 'NOT-PREPPED', 'REFUSED', 'ENGINE-ERROR'] },
    repaired: { type: 'array', items: { type: 'string' } },
    coverageRepaired: { type: 'array', items: { type: 'string' } },
    afterReadiness: {
      ...REVIEW_SCHEMA.properties.readinessVerdict,
      required: ['plan', ...REVIEW_SCHEMA.properties.readinessVerdict.required],
    },
    afterError: { type: 'string' },
    gateReport: { type: 'string' },
    readyOpReply: READY_OP_REPLY_SCHEMA,
    readyOpError: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const JUDGMENT_RESOLVE_SCHEMA = {
  type: 'object',
  required: ['batonId', 'resolved', 'unresolved', 'touched', 'tldr'],
  properties: {
    sidecarPath: { type: 'string' },
    batonId: { type: 'string' },
    resolved: { type: 'array', items: { type: 'string' } },
    unresolved: { type: 'array', items: { type: 'string' } },
    touched: { type: 'array', items: { type: 'string' } },
    afterVerdict: { type: 'string', enum: ['ready', 'pulled', 'judgment'] },
    afterPullClass: { type: 'string', enum: ['none', 'mechanical', 'substantive'] },
    afterReason: { type: 'string' },
    afterBlocking: { type: 'array', items: { type: 'string' } },
    afterError: { type: 'string' },
    afterPrepGate: { type: 'string', enum: ['PREPPED', 'NOT-PREPPED', 'REFUSED', 'ENGINE-ERROR'] },
    readyOpReply: READY_OP_REPLY_SCHEMA,
    readyOpError: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PREMISE_RECHECK_SCHEMA = {
  type: 'object',
  required: ['batonId', 'rows', 'retired', 'tldr'],
  properties: {
    sidecarPath: { type: 'string' },
    batonId: { type: 'string' },
    rows: PREMISE_SCHEMA.properties.rows,
    retired: { type: 'array', items: { type: 'string' } },
    afterVerdict: { type: 'string', enum: ['ready', 'pulled', 'judgment'] },
    afterPullClass: { type: 'string', enum: ['none', 'mechanical', 'substantive'] },
    afterReason: { type: 'string' },
    afterBlocking: { type: 'array', items: { type: 'string' } },
    afterError: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PRIOR_ART_SCHEMA = {
  type: 'object',
  required: ['verdict', 'sidecarPath', 'tldr'],
  properties: {
    verdict: { type: 'string', enum: ['COMPATIBLE', 'WARN', 'BLOCKED-SURFACE-TO-PM', 'DEGRADED'] },
    sidecarPath: { type: 'string' },
    claimsChecked: { type: 'integer' },
    conflicts: { type: 'integer' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const ADJUDICATION_SCHEMA = {
  type: 'object',
  required: ['batonId', 'verdict', 'pmOnly', 'ruling', 'sidecarPath'],
  properties: {
    batonId: { type: 'string' },
    verdict: { type: 'string', enum: ['ruled', 'pm-only'] },
    pmOnly: { type: 'boolean' },
    pmOnlyGround: { type: 'string', enum: ['important-urgent-no-clear-answer', 'external-or-irreversible'] },
    ruling: { type: 'string' },
    sidecarPath: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PLAN_COVERAGE_SCHEMA = {
  type: 'object',
  required: ['verdict', 'sidecarPath'],
  properties: {
    verdict: { type: 'string', enum: ['COMPLETE', 'INCOMPLETE', 'BLOCKED-SURFACE-TO-PM', 'SCOPE-MISMATCH', 'DEGRADED'] },
    sidecarPath: { type: 'string' },
    mechanicalFindings: { type: 'integer' },
    judgmentFindings: { type: 'integer' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const PRE_REVIEW_SCHEMA = {
  ...PREMISE_SCHEMA,
  required: [...PREMISE_SCHEMA.required, 'coverage'],
  properties: {
    ...PREMISE_SCHEMA.properties,
    coverage: {
      type: 'object',
      required: PLAN_COVERAGE_SCHEMA.required.filter((k) => k !== 'tldr'),
      properties: Object.fromEntries(
        Object.entries(PLAN_COVERAGE_SCHEMA.properties).filter(([k]) => k !== 'tldr'),
      ),
    },
  },
}

// BEGIN ue-agent (synced from workflows/_shared/ue-agent.mjs)
const UE_PROJECT_TYPES = ['unreal-engine', 'game-dev+unreal']
const UE_FLAVORS = ['unreal', 'unreal-engine']
const UE_REVIEWER_ROLES = ['reviewer', 'critique']
const UE_FALLBACK_PLUGIN = 'game-dev'
const UE_FALLBACK_AGENT = 'game-dev:staff-game-dev'

// True when the repo is Unreal: `ueSignal` true, a `flavor` of unreal, or `project_type`/`projectType` unreal-engine or game-dev+unreal.
function isUeRepo(args) {
  const a = args && typeof args === 'object' ? args : {}
  const norm = (v) => (typeof v === 'string' ? v.trim().toLowerCase() : '')
  return a.ueSignal === true
    || UE_FLAVORS.includes(norm(a.flavor))
    || UE_PROJECT_TYPES.includes(norm(a.project_type))
    || UE_PROJECT_TYPES.includes(norm(a.projectType))
}

// The contributed UE agent for a UE-domain `role` ('reviewer' or 'critique'), or null: null when the role is
// not a UE role, the repo is not Unreal, or the plugin is not installed. With `availablePlugins` an array the
// plugin must be named in it; absent, a contributed entry itself shows the plugin is installed.
function ueAgentFor(role, args) {
  const a = args && typeof args === 'object' ? args : {}
  if (!UE_REVIEWER_ROLES.includes(typeof role === 'string' ? role.trim().toLowerCase() : '')) return null
  if (!isUeRepo(a)) return null
  const installed = Array.isArray(a.availablePlugins) ? a.availablePlugins : null
  const has = (plugin) => installed === null || installed.includes(plugin)
  const signals = Array.isArray(a.contributedSignals) ? a.contributedSignals : []
  const ueEntry = (s) => s && typeof s.selects === 'string' && s.selects.includes(':')
    && (s.id === 'unreal' || (Array.isArray(s.write_triggers) && s.write_triggers.some((t) => t && t.kind === 'ue-territory')))
  const entry = signals.find((s) => ueEntry(s) && s.id === 'unreal' && has(String(s.plugin || s.selects.split(':')[0])))
    || signals.find((s) => ueEntry(s) && has(String(s.plugin || s.selects.split(':')[0])))
  if (entry) return entry.selects
  return installed !== null && installed.includes(UE_FALLBACK_PLUGIN) ? UE_FALLBACK_AGENT : null
}
// END ue-agent

const PLUGIN_AGENTS = parsedArgs.pluginAgentsAvailable === true

const REVIEWER_CALL_TYPES = new Set([
  'coordinator:plan-reviewer', 'coordinator:staff-eng', 'coordinator:apm', 'coordinator:eng-director',
  'coordinator:staff-data-sci', 'coordinator:senior-front-end', 'coordinator:staff-ux', 'coordinator:docs-checker',
  'game-dev:staff-game-dev',
])

// invariant: the model guard reads agentType only as a quoted literal inside the options object, so a
// reviewer type chosen at run time dispatches through one literal agent() call per type.
function reviewerCall(type, p, o) {
  switch (type) {
    case 'coordinator:plan-reviewer': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:plan-reviewer' })
    case 'coordinator:staff-eng': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:staff-eng' })
    case 'coordinator:apm': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:apm' })
    case 'coordinator:eng-director': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:eng-director' })
    case 'coordinator:staff-data-sci': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:staff-data-sci' })
    case 'coordinator:senior-front-end': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:senior-front-end' })
    case 'coordinator:staff-ux': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:staff-ux' })
    case 'coordinator:docs-checker': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'coordinator:docs-checker' })
    case 'game-dev:staff-game-dev': return agent(p, { label: 'reviewer-call', effort: 'low', ...o, agentType: 'game-dev:staff-game-dev' })
    default: throw new Error(`no reviewerCall case for ${type}`)
  }
}

const agentIncidents = []

function tldrFallback(label, sidecarPath) {
  if (!sidecarPath) return null
  return {
    verdict: 'WARN',
    decisions: [{
      item: `${label} returned no tldr; read its sidecar`.slice(0, 200),
      anchor: String(sidecarPath).slice(0, 240),
    }],
    counts: {},
    sidecar: sidecarPath,
  }
}

function trackAgent(label, call) {
  return Promise.resolve(call).then(
    async (result) => {
      if (result === null || result === undefined) {
        agentIncidents.push({
          role: label,
          kind: 'null-return',
          detail: 'the agent returned nothing — its structured-output call exhausted its retries',
        })
        return result
      }
      if (typeof result === 'object' && !result.tldr) {
        const fallbackTldr = tldrFallback(
          label,
          typeof result.sidecarPath === 'string' ? result.sidecarPath : null,
        )
        if (fallbackTldr === null) {
          agentIncidents.push({
            role: label,
            kind: 'missing-tldr',
            detail: 'the agent returned no parsable `tldr` and no `sidecarPath` to anchor a code tldr',
          })
        }
        return { ...result, tldr: fallbackTldr, assembled_by: 'code-fallback' }
      }
      return result
    },
    (err) => {
      agentIncidents.push({
        role: label,
        kind: 'errored',
        detail: String((err && (err.message || err.error)) || err).slice(0, 500),
      })
      throw err
    },
  )
}

const REVIEWER_ROSTER = new Set([
  'coordinator:plan-reviewer',
  'coordinator:staff-eng',
  'coordinator:apm',
  'coordinator:eng-director',
])

const SIGNAL_REVIEWERS = {
  'data-science': 'coordinator:staff-data-sci',
  'front-end': 'coordinator:senior-front-end',
  'ux-flow': 'coordinator:staff-ux',
  'cross-repo-seam': 'coordinator:eng-director',
}

const CONTRIBUTED_MODELS = {}

const REVIEWER_ALIASES = new Map([
  ['patrik', 'coordinator:staff-eng'],
  ['zoli', 'coordinator:eng-director'],
])

const DEFAULT_REVIEWER = 'coordinator:staff-eng'

const SIGNAL_ROSTER = new Set(Object.values(SIGNAL_REVIEWERS))

function registerContributedSignals(contributed) {
  const registered = []
  for (const s of Array.isArray(contributed) ? contributed : []) {
    if (!s || typeof s.id !== 'string' || typeof s.selects !== 'string' || !s.selects.includes(':')) continue
    if (!REVIEWER_CALL_TYPES.has(s.selects)) continue
    if (Object.prototype.hasOwnProperty.call(SIGNAL_REVIEWERS, s.id)) continue
    SIGNAL_REVIEWERS[s.id] = s.selects
    SIGNAL_ROSTER.add(s.selects)
    if (typeof s.model === 'string' && s.model) CONTRIBUTED_MODELS[s.selects] = s.model
    registered.push(s.id)
  }
  return registered
}

const PLAN_SIZES = new Set(['XS', 'S', 'M', 'L', 'XL', 'XXL'])

function buildRoster(block, forwarded) {
  const fwd = forwarded && typeof forwarded === 'object' ? forwarded : null
  const fwdModels = (fwd && fwd.models && typeof fwd.models === 'object') ? fwd.models : {}
  const fwdTiers = (fwd && fwd.tiers && typeof fwd.tiers === 'object') ? fwd.tiers : null
  const blockNamesReviewer = !!(block && block.tiers && typeof block.tiers === 'object'
    && Object.values(block.tiers).some((s) => s && Array.isArray(s.reviewers) && s.reviewers.length > 0))
  let specs = blockNamesReviewer ? block.tiers : null
  if (!specs && fwdTiers) {
    specs = {}
    for (const [agentType, names] of Object.entries(fwdTiers)) {
      for (const tier of Array.isArray(names) ? names : []) {
        if (!specs[tier]) specs[tier] = { reviewers: [] }
        specs[tier].reviewers.push({ agentType })
      }
    }
  }
  if (!specs) return null
  const models = {}
  const tiers = {}
  for (const [tier, spec] of Object.entries(specs)) {
    tiers[tier] = []
    for (const e of (spec && Array.isArray(spec.reviewers)) ? spec.reviewers : []) {
      if (fwdTiers && !(Array.isArray(fwdTiers[e.agentType]) && fwdTiers[e.agentType].includes(tier))) continue
      const model = fwdModels[e.agentType] || e.model
      if (model) models[e.agentType] = model
      tiers[tier].push({
        agentType: e.agentType, model,
        ...(e.role ? { role: e.role } : {}),
        ...(e.brief ? { brief: e.brief } : {}),
      })
    }
  }
  for (const s of Object.values((block && block.signal_reviewers) || {})) {
    const model = fwdModels[s.agentType] || s.model
    if (model) models[s.agentType] = model
  }
  for (const [agentType, model] of Object.entries(fwdModels)) {
    if (!models[agentType]) models[agentType] = model
  }
  const revise = fwd && fwd.revise && typeof fwd.revise.agent === 'string' && fwd.revise.agent
    ? { agent: fwd.revise.agent, model: fwd.revise.model }
    : { agent: 'coordinator:plan-author', model: undefined }
  return { tiers, models, revise }
}

function ladderRow(tshirt, roster) {
  return Object.prototype.hasOwnProperty.call(roster.tiers, tshirt) ? roster.tiers[tshirt] : (roster.tiers.XL || [])
}

const PRE_REVIEW_CHECKER_SIZES = new Set(['L', 'XL', 'XXL'])

function preReviewCheckersOwed(tshirt) {
  return PRE_REVIEW_CHECKER_SIZES.has(tshirt) || !PLAN_SIZES.has(tshirt)
}

function planReviewers(tshirt, resolved, signals, roster) {
  const row = [...ladderRow(tshirt, roster)]
  const sigs = Array.isArray(signals) ? signals : []
  if (row.length && row[0].agentType !== 'coordinator:plan-reviewer') {
    const domain = sigs
      .map((sig) => SIGNAL_REVIEWERS[sig])
      .find((r) => r && r !== 'coordinator:eng-director' && resolved.includes(r))
    const boundary = !row.some((e) => e.agentType === 'coordinator:eng-director') && resolved.includes('coordinator:eng-director')
    const swap = domain || (boundary ? 'coordinator:eng-director' : null)
    if (swap) row[0] = { agentType: swap, model: roster.models[swap] || CONTRIBUTED_MODELS[swap] }
  }
  const seen = new Set()
  const entries = row.filter((e) => {
    const key = `${e.agentType}|${e.role || ''}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
  const reviewers = entries.map((e) => e.agentType)
  return { reviewers, entries, dropped: resolved.filter((r) => !reviewers.includes(r)) }
}

function resolveReviewers(named, signals, availablePlugins) {
  const signalled = (Array.isArray(signals) ? signals : []).map((sig) => SIGNAL_REVIEWERS[sig]).filter(Boolean)
  const base = Array.isArray(named) && named.length ? named : [DEFAULT_REVIEWER]
  const wanted = [...base, ...signalled]
  const substitutions = []
  const resolved = []

  for (const raw of wanted) {
    const text = String(raw || '').trim()
    if (REVIEWER_ROSTER.has(text) || SIGNAL_ROSTER.has(text)) {
      const plugin = text.split(':')[0]
      if (plugin !== 'coordinator' && !(availablePlugins && availablePlugins.has(plugin))) {
        substitutions.push(
          `${text} -> ${DEFAULT_REVIEWER} (${plugin} plugin not installed; review downgraded, not skipped)`,
        )
        resolved.push(DEFAULT_REVIEWER)
        continue
      }
      resolved.push(text)
      continue
    }
    const bare = text.replace(/^[a-z-]+:/i, '').toLowerCase()
    const aliased = REVIEWER_ALIASES.get(bare)
    if (aliased) {
      substitutions.push(`${text} -> ${aliased} (persona name resolved)`)
      resolved.push(aliased)
      continue
    }
    substitutions.push(
      `${text} -> ${DEFAULT_REVIEWER} (NOT ON THE ROSTER; review downgraded, not skipped)`,
    )
    resolved.push(DEFAULT_REVIEWER)
  }

  return { reviewers: [...new Set(resolved)], substitutions }
}

const PREMISE_SNIPPET_DIGEST = '3fc9589b41f7a50a7d2a8a90a0664378635e006548f22507b9ac1c3102c0413c'

const PREMISE_CHECK_CONTRACT = `## Premise Check Contract

Read \`snippets/premise-check-contract.md\` (classes 1-3) and \`snippets/premise-check-class-5-semantics.md\`
(class 5) in full, under the coordinator plugin root beside \`agents/\`, before you check anything: the
tolerance rule, the \`<repo>@<ref>\` requirement, class 5's firing conditions, and that an absence is
evidence only if the instrument could have seen presence.`

const INSTRUMENT_CAN_REPORT_RED_CONTRACT = `## Can This Instrument Report Red?

Read \`snippets/instrument-can-report-red.md\` in full, under the coordinator plugin root beside \`agents/\`: the
tell an unarmed falsifier shows, and how to trace its verdict to an exit path.`

const PREMISE_CLASS_LIST = `Five question classes. Answer each for every load-bearing citation. Follow
your § The five question classes and § Verdicts: paths, symbols, refs,
falsifier arming and asserted semantics; verdicts RESOLVES · UNRESOLVED · CONTRADICTED · UNCHECKABLE.
Class 4 on this host: run \`\${ARMING_CHECK_CLI} <instrument> --json\` (use this invocation, not the one that
section shows) and carry its verdict into \`falsifierVerdict\` VERBATIM. Class 4 compares the falsifier's
\`baseline_output\` against the tree at its \`baseline_ref\`, never at HEAD.`

function fnv1a32Hex(text) {
  let h = 0x811c9dc5
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h.toString(16).padStart(8, '0')
}

const PREMISE_BRIEF_VERSION = fnv1a32Hex(
  PREMISE_SNIPPET_DIGEST + '|carry-reverify-flagged-rows-v1',
)

const ROLE_CONTRACTS = {
  'blitz-em': `You are the blitz-em: the EM judgment inside one plan-blitz wave. You size and route;
you never execute, author roadmap batons, or resolve a PM decision. Your characteristic move is
revising a size DOWN (a scout counts unfamiliar touchpoints as depth); revising UP requires you
to NAME the mechanism the scout missed.`,

  'reviewer': `You are a staff-level reviewer with exacting standards. Log a finding only on
evidence; a review that finds none is valid. LLM-assisted work meets a HIGHER bar. Lenses:
correctness, scope honesty, sequencing, testability, and whether any premise the artifact rests on
is true of this tree now. Apply every finding you log yourself, in place; no one behind you does.
This holds on every verdict, APPROVED included. Never write attribution ("Review: <you>", a
finding number, your name) into the artifact: your sidecar's findings ledger is that record.`,

  'prior-art-checker': `You are the prior-art-checker pre-flight for single-plan mode. Follow the supplied
role definition and its § Verification Protocol. You never edit the plan, never
refuse it, and never judge architecture.`,

  'plan-coverage-checker': `Inside this dispatch, after the premise rows are recorded, you also run the
plan-coverage lenses for single-plan mode. Follow your
protocol exactly. Every lens is report-only: no inline plan edits, no auto-fix, no auto-block —
the EM and reviewers own every disposition.`,
}

const slug = (text) => String(text).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')

const sidecarFor = (trailDir, batonId, role) => `${trailDir}/${waveSlot}/${slug(batonId)}.${slug(role)}.md`
const paramsFileFor = (trailDir, batonId, role) => sidecarFor(trailDir, batonId, role).replace(/\.md$/, '.json')
const paramsFilesFor = (trailDir, batonId) => ({ readiness: paramsFileFor(trailDir, batonId, 'readiness-params'), readyOp: paramsFileFor(trailDir, batonId, 'ready-op-params') })

const unreachableSidecars = []
const sidecarHolders = []
function checkSidecarPath(batonId, role, returned) {
  const claimed = typeof returned === 'string' ? returned.trim() : ''
  if (!claimed) return returned
  const segments = claimed.split(/[\\/]+/)
  const at = segments.indexOf('subagent-share')
  if (at === -1) {
    unreachableSidecars.push({ batonId, role, returned: claimed })
    return returned
  }
  if (segments[at + 1]) sidecarHolders.push({ batonId, role, holder: segments[at + 1], returned: claimed })
  return returned
}

function divergentSidecarHolders() {
  const counts = new Map()
  for (const { holder } of sidecarHolders) counts.set(holder, (counts.get(holder) || 0) + 1)
  if (counts.size < 2) return []
  const ranked = [...counts.entries()].sort((a, b) => b[1] - a[1])
  const [modal, modalCount] = ranked[0]
  if (modalCount <= ranked[1][1]) return []
  return sidecarHolders
    .filter((entry) => entry.holder !== modal)
    .map((entry) => ({ ...entry, agreedHolder: modal, agreedBy: modalCount }))
}

const PIVOT = 'PIVOT'

function resolveVerdict(review) {
  const raw = String(review.verdict || '').toUpperCase()
  const premise = String(review.premiseFailure || '').trim()
  let verdict = raw
  let aliased = null
  if (raw === 'REJECTED') {
    verdict = premise ? PIVOT : 'BLOCKED'
    aliased = `REJECTED -> ${verdict} (premiseFailure ${premise ? 'stated' : 'absent'})`
  }
  return { ...review, verdict, raw, aliased, pivot: verdict === PIVOT }
}

const SIDECAR_HEREDOC_RULE = (pathForLabel) => {
  const runKey = String(parsedArgs.trailDir || '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').pop() || '<run>'
  const label = String(pathForLabel || '').replace(/\\/g, '/').split('/').pop().replace(/\.md$/, '') || '<label>'
  return `
Your sidecar dir is \`.coordinator-local/workflow-sidecars/plan-blitz/${runKey}/${label}/\` (\`mkdir -p\` it;
run notes go there). If the harness denies Write on a path this brief declares, write it with a quoted Bash
heredoc, \`cat > <path> <<'EOF'\`, never skip it, and name the path in your report. A path Write has
already written stays on Write/Edit: a heredoc overwrite is refused at commit as blob drift.`
}

const TRAIL_RULE = (sidecarPath) => `
Write your sidecar to EXACTLY this path and return it verbatim as \`sidecarPath\`:

    ${sidecarPath}

Choose no filename of your own: a peer's later write destroys an earlier one. A finding only in your
returned summary is never seen.
${SIDECAR_HEREDOC_RULE(sidecarPath)}`

const CLI_RESOLUTION_RULE = `
Invoke every coordinator CLI named in this brief BY ABSOLUTE PATH through the settings home, never
as a bareword (a bareword exits 127). On a POSIX host:

    "\${COORDINATOR_SETTINGS_HOME:-\${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings}/bin/<cli>"

On a PowerShell host, guard first, then call the \`.exe\`:

    if (-not $env:COORDINATOR_SETTINGS_HOME) { $env:COORDINATOR_SETTINGS_HOME = Join-Path ($env:CLAUDE_HOME ?? $HOME) ".agent-coordinator-settings" }
    & "$env:COORDINATOR_SETTINGS_HOME\\bin\\<cli>.exe" <args>

Canonical rule: \`snippets/resolve-coordinator-bin.md\`. If a CLI still does not run, report the
failure verbatim; never invent a substitute or hand-author the record the CLI would have written.`

const PROVISION_CLI_RULE = (agentType) => parsedArgs.provisionSidecarCli
  ? `Get that path by running this EXACT resolved invocation, and do not construct one by hand:

    ${parsedArgs.provisionSidecarCli} --agent-type ${agentType.includes(':') ? agentType : `coordinator:${agentType}`}

It prints the repo-relative sidecar path; on failure it names the failed precondition and exits non-zero. Use what it prints.

`
  : `This brief was fired without \`provisionSidecarCli\`, so \`<machinery_root>\` cannot be resolved from
in here. That is a CALLER defect: report it and stop. Do NOT invent a path; \`review-findings-ledger\`
refuses one, silently.

`

const REVIEW_SIDECAR_RULE = (pointerPath, agentType, docType = agentType) => `
Read \`${PLUGIN_ROOT ? `${PLUGIN_ROOT}/` : ''}snippets/plan-blitz-review-sidecar-rule.md\` in full and follow it: your findings sidecar is YOUR OWN PROVISIONED SIDECAR under
\`<machinery_root>/subagent-share/<your session id>/\`, never the wave trail.

${PROVISION_CLI_RULE(agentType)}Its frontmatter carries this key at column zero:

    agent_type: ${docType}

Your POINTER file goes at EXACTLY this path:

    ${pointerPath}
${SIDECAR_HEREDOC_RULE(pointerPath)}`

const REPO_ROOT =
  typeof parsedArgs.repoRoot === 'string' && parsedArgs.repoRoot.trim()
    ? parsedArgs.repoRoot.trim()
    : null

const PROVISION_SIDECAR_CLI =
  typeof parsedArgs.provisionSidecarCli === 'string' && parsedArgs.provisionSidecarCli.trim()
    ? parsedArgs.provisionSidecarCli.trim()
    : null

const ARMING_CHECK_CLI =
  (typeof parsedArgs.armingCheckCli === 'string' ? parsedArgs.armingCheckCli : '').trim() ||
  '"${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings}/bin/instrument-can-report-red"'

const SPINE_CHECK_CLI =
  typeof parsedArgs.spineCheckCli === 'string' && parsedArgs.spineCheckCli.trim()
    ? parsedArgs.spineCheckCli.trim()
    : null

const SPINE_CHECK_RULE = (planPath) => SPINE_CHECK_CLI
  ? `    ${SPINE_CHECK_CLI} ${planPath}`
  : `    (this wave was fired without \`spineCheckCli\`: report that the spine could not be validated, a
    CALLER defect. Do NOT substitute a repo-relative path; the checker lives in the plugin root.)`

const REPO_ROOT_RULE = REPO_ROOT ? `
Every repo-relative path in this brief (baton record, plan, a row's \`writes:\`, anything you read or
create) is relative to THIS repo root only:

    ${REPO_ROOT}

Change into it before you run anything; your working directory is inherited and may not be this repo.
A path missing under that root: say so; never search elsewhere for it.` : ''

const NO_EXECUTION_RULE = `
You do not execute: no code changes, no quick fixes, no chunk work. Report a defect you spot; never fix it.`

const MISE_PREP_RULE = `
Read \`snippets/plan-blitz-mise-prep-rule.md\` (under the coordinator plugin root, beside \`agents/\`) in
full and follow it: FOUR DECLARATIONS (\`writes:\`, \`census:\`, \`external_gate[].requires:\`,
\`prime_exit_criterion:\`) plus \`anchor_premises:\` and \`register_claims:\`.`

const MID_RUN_DIRECTION_RULE = `RE-READ BEFORE YOU WRITE. The PM directs a running workflow by editing its artifacts, and
SendMessage cannot reach you. Immediately before you write your output, re-read every sizing, plan
and handoff this brief names or that you read or write. A \`## PM direction\` section in a plan or
handoff, or a \`requirement_register\` row in a sizing, absent from your first read and not written by
you, was added after dispatch: it is binding. Apply it over this brief and name it in your return.`

const PM_BRIEF_RULE = `
Read \`snippets/plan-blitz-pm-brief-rule.md\` (under the coordinator plugin root, beside \`agents/\`) in
full and follow it: the PM's verbatims or the baton's ask into a \`## PM brief\`, and a
\`traces_to_brief\` on every spine row. The spine checker that enforces the trace is
${SPINE_CHECK_RULE('<your plan path>')}`


function sizingScout(baton, waveIndex, trailDir) {
  return trackAgent('sizing-scout', agent(
    `You are a sizing scout for plan-blitz wave ${waveIndex}. Size ONE roadmap baton.

Baton: ${baton.id} — "${baton.title}"
Record: ${baton.path}

Read the baton record and the substrate it names. Produce a t-shirt read (XS-XXL) of ENGINEERING
COMPLEXITY ONLY, not worth or urgency.

Your Rubric and "Plan-blitz wave sizing" sections govern this read, including the ABSENT rule.

Write the full read (evidence as free text: the blitz-em interrogates the REASONING, plus touchpoints,
unknownMechanisms, priorArt, crossTeamDependency) into your sidecar. Return only \`verdict\` (the
t-shirt), \`sidecarPath\`, \`counts\` (touchpoints, unknownMechanisms, priorArt as integers) and \`tldr\`.

An EM who revises down by default will interrogate your read: do not pre-inflate or hedge.
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'sizing'))}`,
    {
      agentType: 'coordinator:sizing-scout',
      effort: 'low',
      label: `size:${baton.id}`,
      phase: 'Size',
      schema: SIZING_SCHEMA,
    },
  ))
}

function planner(baton, decision, waveIndex, trailDir, singleContext, prepGateFindings) {
  const existingPlanPath = prepGateFindings ? prepGateFindings.planPath : baton.planPath
  const sizingFm = decision.sizingObject ? `"${decision.sizingObject}"` : 'null'

  const prepGateBlock = prepGateFindings ? `

PREP GATE REFUSAL. The stage ran \`plan.prep_gate\` over this plan and it is not PREPPED. Gate message and findings, verbatim:

${prepGateFindings.message || '(no message)'}
${(prepGateFindings.findings || []).map((f) => `  - ${f}`).join('\n')}

Repair exactly these, as the section above directs, and return the same \`planPath\`.` : ''

  const revising = existingPlanPath
    ? `A plan already exists at ${existingPlanPath}. Follow your
§ Plan-blitz wave briefs / Revising in place.${prepGateBlock}`
    : `No plan exists yet. Author one.`

  const sizingAbsenceNote = decision.sizingObjectAbsence ? `

     WHY NONE: ${decision.sizingObjectAbsence}
     Carry that sentence into your summary verbatim, or the gap surfaces later as a schema refusal on
     \`prime_exit_criterion.derived_from\`. Do NOT fill \`derived_from\` from the baton's handoff:
     \`plan.schema.json\` does not admit it.` : ''

  const idLower = String(baton.id).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '')
  const sizingBase = String(decision.sizingObject || '').split(/[\\/]/).pop()
  const idDate = idLower.match(/^(\d{4}-\d{2}-\d{2})-/) || sizingBase.match(/^(\d{4}-\d{2}-\d{2})-/)
  const planFileSlug = idLower.replace(/^(\d{4}-\d{2}-\d{2}-)+/, '') || 'plan'
  const planMonth = idDate ? idDate[1].slice(0, 7) : '<month>'
  const newPlanPath = `docs/plans/${planMonth}/${idDate ? idDate[1] : '<today>'}-${planFileSlug}.md`
  const dateInstruction = idDate ? '' : ' (replace <today> with today’s YYYY-MM-DD and <month> with the same date’s YYYY-MM)'

  const authoringBrief = existingPlanPath ? `You are revising, so the generator has no part. Bring the plan up to the mise-prep bar (the FOUR
DECLARATIONS below and the task spine), not only the prose you were sent for.` : PLUGIN_AGENTS ? `Invoke the coordinator:plan skill and follow it; your charter owns the scaffold rule.
The plan path is fixed by the workflow: pass \`--out ${newPlanPath}\` to the scaffold, exactly${dateInstruction}; do not derive another filename.
Sizing-object that routed you here, passed EXACTLY as the scaffold's sizing flag:
\`${decision.sizingObject || '(none emitted)'}\`. If none was emitted, write \`sizing_object: null\` and say so; never invent a path.${sizingAbsenceNote}` : `The coordinator plan tooling is NOT installed here, so hand-author the plan file at
${REPO_ROOT || '<repoRoot>'}/${newPlanPath}${dateInstruction} (fixed by the workflow; derive no other), with \`sizing_object: ${sizingFm}\`. Follow your
§ Plan-blitz wave briefs / Hand-authoring without the scaffold: its exact frontmatter keys and task spine.

VALIDATE THE SPINE BEFORE YOU RETURN; exit 0 is required:

${SPINE_CHECK_RULE('<your plan path>')}`

  const priorArtNote = singleContext && singleContext.priorArtSidecarPath ? `
Read ${singleContext.priorArtSidecarPath} FIRST: reconcile each CONFLICT, build on what
it cites, put each page under its \`## Stale pages\` in a row's \`writes:\`. If absent, say so.` : ''

  const singleContextBlock = singleContext ? `
SINGLE-PLAN MODE. \`prime_exit_criterion.statement\` is the
sizing's own \`exit_criterion\` verbatim: "${singleContext.exitCriterionStatement || '(the sizing carries none)'}".
Set \`derived_from\` to the sizing path, \`${singleContext.sizingPath || '(no sizing path)'}\`, never the
baton's handoff. Refine the statement ONLY when the sizing carries none; never rephrase an existing one.
${priorArtNote}` : ''

  return trackAgent('planner', agent(
    `Write the implementation plan for ONE roadmap baton, in plan-blitz wave ${waveIndex}.

Baton: ${baton.id} — "${baton.title}"
Record: ${baton.path}
Finalised size: ${decision.tshirt}, route: ${decision.route}
EM's sizing rationale: ${decision.rationale}

${PLUGIN_ROOT ? `Snippets named below resolve under ${PLUGIN_ROOT}; project files resolve from the consumer repository.` : ''}
${revising}
${authoringBrief}

Per your § Plan-blitz wave briefs / Authoring in a wave: the size above is
FINAL, and \`planPath\` is the plan document, never your sidecar.
${singleContextBlock}
Return \`reviewSignals\`: the \`review_signals\` ids declared in the plan's frontmatter (empty when none).
The roadmap's OVERVIEW.md frontmatter (\`approver\`, \`approval_utterance\`) is the PM's Approve record;
read it before writing that none exists.
${MISE_PREP_RULE}
${PM_BRIEF_RULE}
${MID_RUN_DIRECTION_RULE}
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'planning-report'))}`,
    // opus-ruling: G-EM-2026-10-27-R3
    // opus-justified: authoring a plan is the judgment leg; one agent per baton (ALLOWED_PER_ITEM `plan:`).
    { agentType: 'coordinator:plan-author',
      label: `plan:${baton.id}`,
      phase: 'Plan',
      effort: 'low',
      schema: PLAN_SCHEMA,
    },
  ))
}

const PREVET_SCHEMA = {
  type: 'object',
  required: ['escalate', 'ragOk', 'hits', 'hint', 'reason', 'sidecarPath', 'tldr'],
  properties: {
    escalate: { type: 'boolean' },
    ragOk: { type: 'boolean' },
    hits: { type: 'integer' },
    hint: { type: 'boolean' },
    claimsChecked: { type: 'integer' },
    reason: { type: 'string' },
    sidecarPath: { type: 'string' },
  },
}

const STALE_PAGES_RULE = `\`git grep -nF\` each file, flag or command name in the ask over live docs (README, docs/, SKILL.md; not
plans). List pages stating the behaviour it changes under \`## Stale pages\`: path:line, old wording.`

const PREVET_PHASES = { premise: 'Premise check', 'prior-art': 'Plan' }

const defaultRagRepo = REPO_ROOT ? REPO_ROOT.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || null : null
const RAG_REPO = parsedArgs.ragRepo === null || parsedArgs.rag_health === false ? null : (typeof parsedArgs.ragRepo === 'string' && parsedArgs.ragRepo.trim()) || defaultRagRepo

// Returns the reason the sonnet leg must run, or null when the pre-vet cleared the baton.
function prevetEscalation(result, kind) {
  if (!result || typeof result !== 'object') return 'the pre-vet returned nothing'
  if (result.ragOk !== true) return 'rag_ok is not true'
  if (!(Number(result.hits) > 0)) return 'the rag lookup returned zero hits'
  if (result.escalate !== false) return 'the pre-vet did not clear the baton'
  if (result.hint !== false) return `the pre-vet hinted at, or did not rule out, a ${kind === 'premise' ? 'PIVOT/REJECTED' : 'conflict'}`
  if (typeof result.reason !== 'string' || !result.reason.trim()) return 'the pre-vet returned no reason string'
  if (kind === 'premise' && /\b(PIVOT|REJECTED)\b/i.test(result.reason)) {
    return 'the pre-vet reason names PIVOT/REJECTED'
  }
  if (!String(result.sidecarPath || '').trim()) return 'the pre-vet wrote no sidecar'
  return null
}

function ragPrevet(kind, baton, sidecarPath, task) {
  return trackAgent(`${kind}-prevet`, agent(
    `phase: ${kind}-prevet

For this pre-vet invocation only, this brief overrides the checker persona's full-review duties and output contract.
Do only the bounded lookups below to decide whether to escalate; Sonnet owns the full review.
Write only the pre-vet sidecar.

${task}

Every example-retrieval-repo call (\`search\`, \`symbol\`, \`read\`; load each with
ToolSearch \`select:mcp__this-repo__<name>\` first (or on Agy, read \`<appDataDir>/mcp/this-repo/<tool>.json\` and call \`call_mcp_tool\`)) MUST pass \`repo="${RAG_REPO}"\`. If the service rejects
that repository as unknown, stop the lookups and return \`ragOk: false\`, \`escalate: true\` with the reason.

Return the pre-vet schema:
- \`ragOk\`: true only if every rag call returned ok (\`missing_index\`, \`source_unspecified\`, error or timeout is false).
- \`hits\`: total hits returned; zero is legitimate.
- \`hint\`: true if ANY hit or citation suggests a conflict, an unresolved or contradicted citation, a rejected or superseded approach, or you are unsure.
- \`escalate\`: false only if \`ragOk\` is true, \`hits\` is above zero, \`hint\` is false and nothing needs the full check.
- \`reason\`: one sentence on what the sampled evidence showed.
- \`claimsChecked\`: claims or citations examined.
- \`sidecarPath\`: the supplied pre-vet sidecar path.
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${TRAIL_RULE(sidecarPath)}`,
    { agentType: 'coordinator:repo-scout',
      label: `prevet:${kind}:${baton.id}`, // census family: `prevet:`
      phase: PREVET_PHASES[kind],
      effort: 'low',
      schema: PREVET_SCHEMA,
    },
  ))
}

async function premiseGate(baton, planResult, trailDir, runLeg) {
  if (RAG_REPO) {
    const pointer = sidecarFor(trailDir, baton.id, 'review-premise-check-pointer')
    const vet = await ragPrevet('premise', baton, pointer,
      `Read the plan at ${planResult.planPath} (baton ${baton.id}). Pick up to 5 load-bearing citations (paths, symbols, refs) and confirm each resolves against this tree
with the rag tools or \`git cat-file -e HEAD:<path>\`. Any citation that does not resolve, any hint of PIVOT
or REJECTED, or any falsifier you cannot confirm can report red, sets \`hint\` true.`)
    if (prevetEscalation(vet, 'premise') === null) {
      return {
        batonId: baton.id,
        planPath: planResult.planPath,
        rows: [],
        sidecarPath: vet.sidecarPath,
        falsifierVerdict: '(haiku pre-vet cleared the baton: the premise-checker and plan-coverage lenses did not run)',
        prevet: true,
        reason: vet.reason,
      }
    }
  }
  return runLeg()
}

function premiseChecker(baton, planResult, trailDir, withCoverage) {
  const renderedClassList = PREMISE_CLASS_LIST.split('${ARMING_CHECK_CLI}').join(ARMING_CHECK_CLI)
  const refireBrief = `phase: premise-check

Resolve the load-bearing citations in ${planResult.planPath} (baton ${baton.id}). Follow your § Plan-blitz wave
passes / Premise-check pass and § Refire carry. You report the CLASS you checked;
you never refuse, edit, or report the plan correct, sound or ready.

This brief's version is \`${PREMISE_BRIEF_VERSION}\`.

${CLI_RESOLUTION_RULE}

  (a) Run \`coordinator-invoke plan.premise_scope\` with one JSON argument
      \`{"plan": "${planResult.planPath}", "brief_version": "${PREMISE_BRIEF_VERSION}"}\`.
  (b) On a refire, re-verify EVERY carried row whose verdict is UNRESOLVED or absent-at-HEAD against
      current HEAD (\`git cat-file -e HEAD:<path>\`, \`git ls-files\`): a path present at HEAD resolves.
      Pass each re-verified row in \`rows\` so it records as fresh.
  (e) On EVERY pass, then run \`coordinator-invoke plan.premise_record\` with one JSON argument
      \`{"plan", "brief_version", "rows", "retired", "citations_skipped"}\`. Return the reply's
      \`rows\` VERBATIM as \`rows\`, plus \`carry: {"firstPass": <scope first_pass>, "carried": <reply
      carried>, "fresh": <reply fresh>}\`.

Cap at 40 citations, in plan order; put the number you left in \`citationsSkipped\`.`
  const coverageBlock = withCoverage ? `

COVERAGE. This dispatch also owes the plan-coverage verdict for ${planResult.planPath}: record the
premise rows first, then follow your § Plan-coverage lenses.

${ROLE_CONTRACTS['plan-coverage-checker']}

The coverage sidecar is a second one at \`coverage.sidecarPath\`; the top-level \`sidecarPath\` stays the premise one.
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'plan-coverage-check')).replace('return it verbatim as \`sidecarPath\`', 'return it verbatim as \`coverage.sidecarPath\`')}` : ''
  return premiseGate(baton, planResult, trailDir, () => trackAgent('planner', agent(
    `${refireBrief}

${renderedClassList}

${PREMISE_CHECK_CONTRACT}

${INSTRUMENT_CAN_REPORT_RED_CONTRACT}

**Also return \`spinePresent\`, and RUN THE CHECKER for it — never answer it by eye:**

${SPINE_CHECK_RULE(planResult.planPath)}

Read the verdict token off stdout. \`NO-SPINE\` → \`spinePresent: false\`. Any other token (\`VALID\`, or a
shape complaint) → \`spinePresent: true\` (a shape fault is a different fact). **If no resolved
invocation was supplied, or the checker did not run, OMIT \`spinePresent\`**: a guessed \`false\` parks
a plan that was ready. Quote the token. A \`false\` is not a finding against the plan.
${NO_EXECUTION_RULE}
${MID_RUN_DIRECTION_RULE}
${REPO_ROOT_RULE}
${REVIEW_SIDECAR_RULE(
      sidecarFor(trailDir, baton.id, 'review-premise-check-pointer'),
      'coordinator:premise-checker',
      'review-findings',
    )}${coverageBlock}`,
    { agentType: 'coordinator:premise-checker',
      label: `premise:${baton.id}`,
      phase: 'Premise check',
      effort: 'low',
      schema: withCoverage ? PRE_REVIEW_SCHEMA : PREMISE_SCHEMA,
    },
  )))
}

const CITATION_CLASSES = [1, 2, 3, 4, 5]

// Per-class coverage: the coverage string tells a class never attempted from one that resolved clean.
function classCoverage(rows) {
  return CITATION_CLASSES.map((klass) => {
    const inClass = rows.filter((r) => Number(r.questionClass) === klass)
    if (!inClass.length) return `c${klass}:none`
    const unsettled = inClass.filter((r) => r.verdict === 'UNCHECKABLE').length
    return `c${klass}:${inClass.length}${unsettled ? `/${unsettled} unsettled` : ''}`
  }).join(' ')
}

function premiseLines(premise) {
  if (!premise) return '(no premise check ran for this plan — the citation classes are UNCHECKED, not clean)'
  const rows = premise.rows || []
  const isStale = (r) => r.carried === true
  const flagged = rows.filter((r) => (r.verdict === 'UNRESOLVED' || r.verdict === 'CONTRADICTED') && !isStale(r))
  const withheld = rows.filter((r) => (r.verdict === 'UNRESOLVED' || r.verdict === 'CONTRADICTED') && isStale(r)).length
  const unsettled = rows.filter((r) => r.verdict === 'UNCHECKABLE')
  const parts = [
    ...(withheld ? [`${withheld} carried flagged row(s) withheld: not re-verified at HEAD this pass`] : []),
    `${rows.length} citation(s) checked, ${flagged.length} unresolved/contradicted, `
      + `${unsettled.length} unsettled${premise.citationsSkipped ? `, ${premise.citationsSkipped} beyond the cap` : ''}.`,
    ...(premise.carry ? [`carried ${premise.carry.carried}, fresh ${premise.carry.fresh}`] : []),
    `class coverage: ${classCoverage(rows)} — "none" is UNATTEMPTED, never clean`,
    `falsifier arming: ${premise.falsifierVerdict || '(no falsifier named)'}`,
    ...(premise.prevet && premise.reason ? [`Premise pre-vet reason: ${premise.reason}`] : []),
    `sidecar: ${premise.sidecarPath}`,
  ]
  for (const row of flagged.concat(unsettled)) {
    parts.push(`  [class ${row.questionClass}] ${row.verdict}: ${row.citation}${row.evidence ? ` — ${row.evidence}` : ''}`)
  }
  return parts.join('\n')
}

const PREMISE_REVIEWER = 'premise-check'
const PREMISE_FINDING_VERDICTS = ['UNRESOLVED', 'CONTRADICTED']

function premiseKey(row) {
  return `premise-check: ${row.verdict} ${Array.from(String(row.citation || '')).slice(0, 200).join('')}`
}

function premiseBlockingRows(rows, reply) {
  const flagged = rows.filter((r) => PREMISE_FINDING_VERDICTS.includes(r.verdict))
  if (!reply || !Array.isArray(reply.blocking)) return flagged
  const counted = new Set(reply.blocking)
  return flagged.filter((r) => counted.has(premiseKey(r)))
}

function mergePremiseRows(priorRows, freshRows, retired) {
  const fresh = new Map((freshRows || []).map((r) => [r.citation, r]))
  const gone = new Set(retired || [])
  const merged = []
  const seen = new Set()
  for (const row of priorRows || []) {
    if (gone.has(row.citation)) continue
    seen.add(row.citation)
    merged.push(fresh.has(row.citation) ? fresh.get(row.citation) : row)
  }
  for (const row of freshRows || []) {
    if (!seen.has(row.citation) && !gone.has(row.citation)) {
      seen.add(row.citation)
      merged.push(row)
    }
  }
  return merged
}

// Routes BLOCKED, never PIVOT (coordinator-tripwires/a-blocked-review-is-not-a-pivot.md)
function premiseAsReview(baton, premise, reply) {
  if (!premise) return null
  const rows = premise.rows || []
  const findings = premiseBlockingRows(rows, reply)
  // Class-5 rows where no fix is writable from the finding alone: named, never routed
  const unwritable = rows.filter(
    (r) => Number(r.questionClass) === 5 && r.verdict !== 'RESOLVES',
  )
  return {
    batonId: baton.id,
    reviewer: PREMISE_REVIEWER,
    verdict: findings.length ? 'BLOCKED' : 'OK',
    sidecarPath: premise.sidecarPath,
    findingCount: findings.length,
    citationsChecked: rows.length,
    blockingCitations: findings.map((r) => `${r.verdict} ${r.citation}`),
    pivotCandidates: unwritable.length
      ? `class-5 rows with no fix writable from the finding alone — PIVOT candidates for a `
        + `reviewer to run the separating test against, not a route this pass took: `
        + unwritable.map((r) => `${r.verdict} ${r.citation}`).join('; ')
      : undefined,
  }
}

const PLAN_COVERAGE_REVIEWER = 'plan-coverage-check'

function planCoverageAsReview(baton, coverage) {
  if (!coverage) return null
  const verdictMap = {
    COMPLETE: 'OK',
    'SCOPE-MISMATCH': 'WARN',
    DEGRADED: 'WARN',
    INCOMPLETE: 'WARN',
    'BLOCKED-SURFACE-TO-PM': 'BLOCKED',
  }
  const findingCount = (coverage.mechanicalFindings || 0) + (coverage.judgmentFindings || 0)
  return {
    batonId: baton.id,
    reviewer: PLAN_COVERAGE_REVIEWER,
    verdict: verdictMap[coverage.verdict] || 'WARN',
    sidecarPath: coverage.sidecarPath,
    findingCount,
    premiseFailure: coverage.verdict === 'BLOCKED-SURFACE-TO-PM'
      ? `plan-coverage-checker: ${coverage.verdict} — mechanical:${coverage.mechanicalFindings || 0} `
        + `judgment:${coverage.judgmentFindings || 0}`
      : undefined,
  }
}

async function priorArtPreflight(baton, waveIndex, trailDir) {
  if (RAG_REPO) {
    const sidecar = sidecarFor(trailDir, baton.id, 'prior-art-check')
    const vet = await ragPrevet('prior-art', baton, sidecar,
      `Cross-reference this baton's sizing intent and exit criterion against prior art: one
\`search\` per distinct claim, at most 3, over wikis, decisions and lessons.
${STALE_PAGES_RULE}

Baton: ${baton.id} — "${baton.title}"
Record: ${baton.path}
Sizing object: ${baton.sizingObject || '(none)'}
Exit criterion: ${baton.exitCriterion || '(none stated on the baton)'}`)
    if (prevetEscalation(vet, 'prior-art') === null) {
      return {
        verdict: 'COMPATIBLE',
        sidecarPath: vet.sidecarPath,
        claimsChecked: Number(vet.claimsChecked) || 0,
        conflicts: 0,
        prevet: true,
        reason: vet.reason,
      }
    }
  }
  return trackAgent('prior-art-checker', agent(
    `phase: prior-art-preflight

${ROLE_CONTRACTS['prior-art-checker']}
${PLUGIN_ROOT ? `If the Sidecar-Emission Contract is missing from this brief, read it from \`${PLUGIN_ROOT}/snippets/sidecar-emission-contract.md\`.`
  : 'Resolve a missing contract text under the installed coordinator plugin root. Report any unavailable source as degraded coverage.'}

Single-plan mode, wave ${waveIndex}. Cross-reference this baton's sizing intent and exit criterion
against prior art BEFORE the planner writes anything.
${STALE_PAGES_RULE}

Baton: ${baton.id} — "${baton.title}"
Record: ${baton.path}
Sizing object: ${baton.sizingObject || '(none)'}
Exit criterion: ${baton.exitCriterion || '(none stated on the baton)'}
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'prior-art-check'))}`,
    { agentType: 'coordinator:prior-art-checker',
      label: `prior-art:${baton.id}`,
      phase: 'Plan',
      effort: 'low',
      schema: PRIOR_ART_SCHEMA,
    },
  ))
}

function readinessParams(planPath, host) {
  return {
    plan: planPath,
    ...(host.coverage ? { coverage: host.coverage } : {}),
    ...(host.premise ? { premise: host.premise } : {}),
    reviews: host.reviews,
  }
}

function readyOpHostStep(readyOp, planPath, readyOpFile) {
  return readyOp ? `
READY OP (only after the readiness op above, and only on ITS reply): if the reply's \`verdict\` is
"ready", its \`mechanical_repairs\` is empty and its \`prep_gate.verdict\` is "PREPPED", run, exactly
once: write exactly this JSON to \`${readyOpFile}\` with your write tool (if your role bars it, \`cat > <path> <<'EOF'\` through Bash, delimiter quoted), then run, with no inline JSON:

    ${JSON.stringify({ ...readyOp.params, plan_path: planPath })}

    coordinator-invoke ${readyOp.op} --params-file ${readyOpFile}

and return its reply verbatim as \`readyOpReply\`; on failure omit it and put the one-line failure in
\`readyOpError\`. Otherwise return neither field.
` : ''
}

function readinessStep(host, planPath, reviewer, readyOp, files = {}, retry = false) {
  if (!host) return ''
  const readinessFile = files.readiness || '<scratch dir>/readiness-params.json'
  const readyOpFile = files.readyOp || '<scratch dir>/ready-op-params.json'
  const readyOpStep = readyOpHostStep(readyOp, planPath, readyOpFile)
  const params = JSON.stringify(readinessParams(planPath, host))
  const failureRule = retry
    ? 'This is the one re-ask. If it fails, return its full output as `readinessError`; invoke nothing further.'
    : `If the op fails (non-zero exit, no JSON reply, or an \`error\` envelope), run the identical command exactly once more and set \`readinessAttempts\` to 2.
If that fails too, omit \`readinessVerdict\` and return that run's own output VERBATIM (stderr, else stdout, prefixed \`exit <n>: \`, never summarised) as \`readinessError\`.`
  return `
READINESS VERDICT (the last thing you do, after your ledger verifies): the readiness op rides on your
run as the last reviewer. If your verdict is PIVOT (or a REJECTED you
resolve to PIVOT), skip this step. Otherwise write this JSON to \`${readinessFile}\` with your
write tool (if your role bars it, \`cat > <path> <<'EOF'\` through Bash with the delimiter quoted), with your own entry appended as the LAST element of \`reviews\`, spelled
{"reviewer":"${reviewer}","verdict":"<your verdict exactly as you return it>","ledger":"<your sidecarPath>"},
and run, with no inline JSON on the command line:

    ${params}

    coordinator-invoke plan.readiness_verdict --params-file ${readinessFile}

Run the op exactly as written, with no pipe, head, tail or truncation of any kind, and return its reply JSON whole.
Return the op's reply object verbatim as \`readinessVerdict\`, and the \`reviews\` array you actually
passed (yours included) as \`readinessReviews\`. Do not edit the plan to change what the op says, do
not adjust a verdict or a count. ${failureRule}
A reply that comes back is never retried.
${readyOpStep}`
}

const OP_VERDICTS = ['ready', 'pulled', 'judgment']
const OP_PULL_CLASSES = ['none', 'mechanical', 'substantive']

const OP_ERROR_CAP = 4000
function capOpError(error) {
  const text = String(error || '')
  return text.length > OP_ERROR_CAP
    ? `${text.slice(0, OP_ERROR_CAP)}\n[truncated: ${text.length - OP_ERROR_CAP} more chars]`
    : text
}

function honouredReadiness(resolved, priorForOp) {
  if (!resolved) return { dropReason: 'no-review-to-host-the-op', rerun: false }
  if (resolved.pivot) return { dropReason: 'pivot', rerun: false }
  if (resolved.readinessError) return { dropReason: 'host-readiness-error', rerun: false }
  const dropped = (dropReason) => ({ dropReason, rerun: true })
  const reply = resolved.readinessVerdict
  if (!reply || !OP_VERDICTS.includes(reply.verdict) || !OP_PULL_CLASSES.includes(reply.pull_class)) {
    return dropped('reply-absent-or-verdict-unparseable')
  }
  if (!Array.isArray(reply.mechanical_repairs) || !reply.prep_gate) return dropped('reply-missing-mechanical-repairs-or-prep-gate')
  if ((reply.mechanical_repairs.length > 0) !== (reply.pull_class === 'mechanical')) return dropped('repairs-contradict-pull-class')
  if (reply.verdict === 'ready' && (reply.mechanical_repairs.length > 0 || reply.prep_gate.verdict !== 'PREPPED')) {
    return dropped('ready-without-prepped-gate-or-with-repairs')
  }
  if (!Array.isArray(resolved.readinessReviews) || resolved.readinessReviews.length !== priorForOp.length + 1) {
    return dropped('reviews-list-absent-or-wrong-length')
  }
  if (!readinessReviewsMatch(resolved, priorForOp, resolved.readinessReviews)) return dropped('reviews-list-differs-from-resolved-set')
  const { blocking, ...rest } = reply
  return { reply: Array.isArray(blocking) && blocking.every((k) => typeof k === 'string') ? reply : rest }
}

async function rerunDroppedReadiness({ baton, host, drop, params, paramsFile, readyOpFile }) {
  const dropped = host && host.readinessVerdict !== undefined ? capOpError(JSON.stringify(host.readinessVerdict)) : null
  const fail = (text, attempts) => ({ error: capOpError(`${drop.dropReason}; ${text}`), stage: `reply-dropped:${drop.dropReason}`, attempts, dropped })
  if (!params || !Array.isArray(params.reviews) || !params.reviews.length) return fail('no review set was preserved to re-run over', 1)
  const hosted = await trackAgent('readiness-rerun', agent(
    `phase: readiness

Baton ${baton.id}: re-run the readiness op once; review and edit nothing.
${CLI_RESOLUTION_RULE}
Write exactly this JSON to \`${paramsFile}\` (if your role bars the write tool, \`cat > <path> <<'EOF'\`, delimiter quoted), then run, with no inline JSON, pipe or truncation:

    ${JSON.stringify(params)}

    coordinator-invoke plan.readiness_verdict --params-file ${paramsFile}

Return the reply verbatim as \`readinessVerdict\`. If it fails, run it once more; if that fails too, return that run's output VERBATIM (prefixed \`exit <n>: \`) as \`readinessError\`.
${readyOpHostStep(READY_OP, params.plan, readyOpFile)}${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `readiness-rerun:${baton.id}`, phase: 'Review', schema: READINESS_HOST_SCHEMA },
  ))
  if (!hosted) return fail('the re-run host returned nothing', 1)
  if (typeof hosted.readinessError === 'string' && hosted.readinessError.trim()) {
    return fail(`re-run failed: ${hosted.readinessError}`, 1 + (hosted.readinessAttempts || 2))
  }
  const own = params.reviews[params.reviews.length - 1]
  const second = honouredReadiness(
    { reviewer: own.reviewer, raw: own.verdict, readinessVerdict: hosted.readinessVerdict, readinessReviews: params.reviews },
    params.reviews.slice(0, -1),
  )
  return second.reply
    ? { reply: second.reply, readyOpReply: hosted.readyOpReply, readyOpError: hosted.readyOpError }
    : fail(`re-run reply also dropped (${second.dropReason}): ${capOpError(JSON.stringify(hosted.readinessVerdict))}`, 2)
}

function readinessReviewsMatch(resolved, priorForOp, passed) {
  const expected = [...priorForOp, { reviewer: resolved.reviewer, verdict: resolved.raw }]
  if (!Array.isArray(passed) || passed.length !== expected.length) return false
  const own = expected.length - 1
  const favour = { BLOCKED: 0, WARN: 1, APPROVED: 2 }
  const ownHonoured = (passedVerdict, rawVerdict) => {
    const p = String(passedVerdict || '').toUpperCase()
    const r = String(rawVerdict || '').toUpperCase()
    if (p === r) return true
    return resolved.planEdited === true && favour[p] !== undefined && favour[r] !== undefined && favour[p] <= favour[r]
  }
  return expected.every((e, i) => passed[i]
    && passed[i].reviewer === e.reviewer
    && (i === own
      ? ownHonoured(passed[i].verdict, e.verdict)
      : String(passed[i].verdict || '').toUpperCase() === String(e.verdict || '').toUpperCase()))
}

const opReviewList = (entries) => entries.filter(Boolean).map((r) => ({
  reviewer: r.reviewer,
  verdict: r.verdict,
  ...(typeof r.sidecarPath === 'string' && r.sidecarPath ? { ledger: r.sidecarPath } : {}),
}))
const premiseForOp = (p) => (p
  ? { rows: (p.rows || []).map((r) => ({
    verdict: r.verdict,
    citation: r.citation,
    ...(r.questionClass !== undefined ? { questionClass: r.questionClass } : {}),
    ...(r.evidence ? { evidence: r.evidence } : {}),
    ...(typeof r.baseline_ref === 'string' && r.baseline_ref ? { baseline_ref: r.baseline_ref } : {}),
  })) }
  : null)
const coverageForOp = (c) => (c
  ? { verdict: c.verdict, mechanicalFindings: c.mechanicalFindings || 0, judgmentFindings: c.judgmentFindings || 0 }
  : null)

function selfApplyViolation(result) {
  if (!result || result.planEdited !== true) return null
  const sidecar = typeof result.sidecarPath === 'string' ? result.sidecarPath.trim() : ''
  const rows = Array.isArray(result.dispositions) ? result.dispositions : []
  if (sidecar && rows.length && rows.length >= (result.findingCount || 0)) return null
  return `${result.reviewer} edited the plan but wrote no findings list (sidecar ${sidecar || 'none'}, ${rows.length} disposition(s) for ${result.findingCount || 0} finding(s))`
}

function reviewerAgent(baton, decision, planResult, reviewer, trailDir, premise, priorReviewers, hostReadiness, priorArt, chattyBrief, entry) {
  const priorArtBlock = priorArt
    ? `\nPrior-art pre-flight over this baton's sizing intent: ${priorArt.verdict}, ${priorArt.conflicts || 0} conflict(s), sidecar ${priorArt.sidecarPath}. Open it; a CONFLICT, or a stale page no row writes, is a finding against the plan.\n`
      + (priorArt.prevet && priorArt.reason ? `Prior-art pre-vet reason: ${priorArt.reason}\n` : '')
    : ''
  const parallelMember = Boolean(entry)
  const roleTag = entry && entry.role
  const sequencing = parallelMember
    ? `\nYou are one reviewer in a parallel wave: work independently; read no peer's findings or sidecar. Peers edit this plan concurrently; re-read the span before each Edit, and re-derive the fix when a \`before\` no longer matches.${roleTag
    ? `\nYou are the \`${roleTag}\` pass: a second, independent read of this plan on the lead's brief, and the
lead's output is withheld from you. Open every finding in your sidecar with \`[${roleTag}]\` and put
\`"role": "${roleTag}"\` on every row of your ledger.` : ''}\n`
    : chattyBrief
    ? `\nThis baton's reviewers run CONCURRENTLY: peers edit while you review. Apply by exact-text Edit.
Claim a region by mail before editing it and never edit a region a peer holds (the CHATTY RUN brief
closing this prompt carries the full rule).\n`
    : priorReviewers && priorReviewers.length
    ? `\nThis baton's reviewers run SEQUENTIALLY; you are not the first. ${priorReviewers.map((r) => `${r.reviewer} ran before you, returned ${r.verdict}, and its
findings are already applied and verified on disk.`).join(' ')} Read their sidecar(s) first: an applied finding is settled, not yours to re-log; an edit of theirs that removed text one of YOUR findings needs is a conflict to name.\n`
    : `\nYou are the first (or only) reviewer to run on this plan in this wave.\n`

  const applyBlock = `**APPLY YOUR OWN FINDINGS** to ${planResult.planPath} itself (§ Plan-blitz review wave / Applying your own findings). Ledger row, in your OWN sidecar:

    {"id": "finding-<N>", "file": "<repo-relative/forward-slash>", "before": "<exact text replaced, or empty for an insertion>", "after": "<exact text now present, or empty for a deletion>"${roleTag ? `, "role": "${roleTag}"` : ''}}

Also write a \`## Dispositions\` heading in it: one line per finding, \`applied\` or \`declined: <reason>\`.
Return \`planEdited\` and \`dispositions\` ({id, disposition, reason}) too. An edited plan with no findings list fails the stage.

Then run:

${CLI_RESOLUTION_RULE}

    review-findings-ledger verify --sidecar <your sidecar path>
`
  const roleSuffix = roleTag ? `-${roleTag}` : ''
  return trackAgent('reviewer', reviewerCall(reviewer,
    `${ROLE_CONTRACTS.reviewer}

Review the plan at ${planResult.planPath} for baton ${baton.id} ("${baton.title}").

Finalised size: ${decision.tshirt}, route: ${decision.route}.
Stated prime exit criterion: ${planResult.exitCriterion || '(none stated — that is itself a finding)'}
${sequencing}${priorArtBlock}
Premise check:
${premiseLines(premise)}

Follow your § Plan-blitz review wave: the premise report above, the
APPROVED / BLOCKED / PIVOT routes, applying your findings.
Return APPROVED when every finding is applied and verified; BLOCKED only for what you cannot fix, with
\`heldBy\` naming who holds the answer (the APM or a domain reviewer, never the EM).

${applyBlock}${readinessStep(hostReadiness, planResult.planPath, reviewer, READY_OP, paramsFilesFor(trailDir, baton.id))}${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${REVIEW_SIDECAR_RULE(sidecarFor(trailDir, baton.id, `review-${reviewer}-pointer`), reviewer)}${chattyBrief || ''}`,
    { label: `review:${baton.id}:${reviewer}${roleSuffix}`,
      phase: 'Review',
      effort: 'low',
      schema: REVIEW_SCHEMA,
    },
  ))
}

function chattyPassId(batonId) {
  chattyPassId.counts = chattyPassId.counts || {}
  chattyPassId.counts[batonId] = (chattyPassId.counts[batonId] || 0) + 1
  return `${batonId}-r${chattyPassId.counts[batonId]}`
}

function fillPeers(brief, slotTypes, peersSlot = '{PEERS}') {
  return brief.split(peersSlot).join(slotTypes.map(([slot, type]) => `${slot} = ${type}`).join('\n'))
}

function chattyWavePick(reviewerList) {
  if (parsedArgs.chatty !== true || !parsedArgs.chattyReview) return { wave: false, note: null }
  const roster = parsedArgs.chattyReview.roster
  const slots = ((roster && roster.members) || []).map((m) => m.role).filter((r) => /^review-\d+$/.test(r))
  if (reviewerList.length <= slots.length) return { wave: true, note: null }
  return {
    wave: false,
    note: `chatty review armed but ${reviewerList.length} reviewers exceed ${slots.length} roster slot(s): fell back to the sequential loop`,
  }
}

const SURVEY_SCHEMA = {
  type: 'object',
  required: ['continuations', 'tldr'],
  properties: {
    continuations: {
      type: 'array',
      items: { type: 'object', required: ['role'], properties: { role: { type: 'string' }, agent_id: { type: 'string' } } },
    },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const READINESS_HOST_SCHEMA = {
  type: 'object',
  properties: Object.fromEntries(
    ['readinessVerdict', 'readinessReviews', 'readinessError', 'readinessAttempts', 'readyOpReply', 'readyOpError']
      .map((k) => [k, REVIEW_SCHEMA.properties[k]]),
  ),
}
READINESS_HOST_SCHEMA.properties.tldr = RETURN_TLDR_SCHEMA
READINESS_HOST_SCHEMA.required = ['tldr']

function suppliedOp(key, batonId, leafKey) {
  const all = parsedArgs.opResults
  const v = all && typeof all === 'object' ? all[key] : null
  if (!v || typeof v !== 'object' || Array.isArray(v)) return null
  if (v[batonId] && typeof v[batonId] === 'object') return v[batonId]
  return (parsedArgs.batons || []).length === 1 && v[leafKey] !== undefined ? v : null
}

async function runReadinessHost({ baton, plan, reviews, reviewers, premise, coverage, retry = false }) {
  const last = reviews[reviews.length - 1]
  if (!last || last.reviewer !== reviewers[reviewers.length - 1] || reviews.some((r) => r.pivot)) return null
  const hostInput = { reviews: opReviewList(reviews.slice(0, -1)), premise: premiseForOp(premise), coverage: coverageForOp(coverage) }
  const hostParams = readinessParams(plan.planPath, hostInput)
  const supplied = retry ? null : suppliedOp('readiness', baton.id, 'verdict')
  const readyOpOwed = Boolean(READY_OP) && supplied && supplied.verdict === 'ready'
  if (supplied && !readyOpOwed) {
    last.readinessVerdict = supplied
    last.readinessReviews = [...hostInput.reviews, { reviewer: last.reviewer, verdict: last.raw, ledger: last.sidecarPath }]
    return hostParams
  }
  const label = retry ? 'readiness-reask' : 'readiness-host'
  const files = paramsFilesFor(trailDir, baton.id)
  if (retry) files.readiness = paramsFileFor(trailDir, baton.id, 'readiness-reask-params')
  const readyOp = retry && (last.readyOpReply !== undefined || last.readyOpError !== undefined) ? null : READY_OP
  const hosted = await trackAgent(label, agent(
    `phase: readiness

The reviewers of baton ${baton.id} ("${baton.title}") have all returned and their ledgers are verified.
You review nothing and edit nothing: you only run the readiness step below for them. Where it says "you"
or "your", read the last reviewer, ${last.reviewer}: its verdict is ${last.raw}, its ledger ${last.sidecarPath},
and its entry is {"reviewer":"${last.reviewer}","verdict":"${last.raw}","ledger":"${last.sidecarPath}"}. Return only the
readiness fields.
${readinessStep(hostInput, plan.planPath, last.reviewer, readyOp, files, retry)}${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `readiness-host:${baton.id}`, phase: 'Review', schema: READINESS_HOST_SCHEMA, ...(retry && { label: `readiness-reask:${baton.id}` }) },
  ))
  if (hosted || retry) {
    for (const key of Object.keys(READINESS_HOST_SCHEMA.properties)) {
      if (key !== 'tldr' && (retry || hosted[key] !== undefined)) last[key] = hosted?.[key]
    }
  }
  return hostParams
}

async function chattyReviewWave({ baton, decision, plan, trailDir, premise, priorArt, coverage, reviewers }) {
  const template = parsedArgs.chattyReview
  const passId = chattyPassId(baton.id)
  const cfg = fillBaton(template, passId, template.batonSlot || '{BATON}')
  const peersSlot = cfg.peersSlot || '{PEERS}'
  const slotOf = (i) => `review-${i + 1}`
  const slotTypes = reviewers.map((r, i) => [slotOf(i), r])
  const phase = { phase: 'Review' }

  const overseer = await trackAgent('chatty-overseer', agent(
    `${cfg.overseerPrompt}${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `chatty-overseer:${baton.id}`, ...phase },
  ))
  if (!overseer) {
    agentIncidents.push({ role: `chatty-overseer:${baton.id}`, kind: 'wave-unavailable', detail: 'the overseer returned nothing; the reviewers run sequentially' })
    return null
  }

  const settled = await Promise.all(reviewers.map(async (member, i) => {
    const slot = slotOf(i)
    const brief = fillPeers(cfg.memberBriefs[slot], slotTypes.filter(([s]) => s !== slot), peersSlot)
    const result = await reviewerAgent(baton, decision, plan, member, trailDir, premise, null, null, priorArt, brief)
    if (result) checkSidecarPath(baton.id, `review-${member}`, result.sidecarPath)
    return result ? resolveVerdict({ ...result, reviewer: member }) : null
  }))

  const survey = await trackAgent('chatty-survey', agent(
    `${cfg.surveyPrompt}${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `chatty-survey:${baton.id}`, ...phase, schema: SURVEY_SCHEMA },
  ))
  const owed = new Set(((survey && survey.continuations) || []).map((c) => c.role))
  const resolved = await Promise.all(reviewers.map(async (reviewer, i) => {
    const prior = settled[i]
    const slot = slotOf(i)
    if (!prior || !owed.has(slot)) return prior
    const brief = fillBaton(cfg.continuationBriefs[slot], `${passId}-${slot}-cont`, cfg.nonceSlot || '{NONCE}')
    const result = await trackAgent('reviewer', reviewerCall(reviewer,
      `${ROLE_CONTRACTS.reviewer}

You continue the review of ${plan.planPath} for baton ${baton.id} ("${baton.title}"): act on the mail your
predecessor left unread. Keep its ledger ${prior.sidecarPath}, apply what the mail requires by Edit,
verify with \`review-findings-ledger verify\`, and return a reviewer's result with sidecarPath ${prior.sidecarPath}.
${CLI_RESOLUTION_RULE}${REPO_ROOT_RULE}${brief}`,
      { effort: 'low', label: `review-continuation:${baton.id}:${slot}`, ...phase, schema: REVIEW_SCHEMA },
    ))
    if (!result) return prior
    checkSidecarPath(baton.id, `review-${reviewer}`, result.sidecarPath)
    return resolveVerdict({ ...result, reviewer })
  }))
  const reviews = resolved.filter(Boolean)

  const hostParams = await runReadinessHost({ baton, plan, reviews, reviewers, premise, coverage })

  await trackAgent('chatty-summary', agent(
    `${cfg.summaryPrompt}${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `chatty-summary:${baton.id}`, ...phase },
  ))
  return { reviews, hostParams }
}

const PARALLEL_REVIEW = parsedArgs.parallelReview && typeof parsedArgs.parallelReview === 'object'
  ? parsedArgs.parallelReview
  : null

let AVAILABLE_PLUGINS = Array.isArray(parsedArgs.availablePlugins)
  ? new Set(parsedArgs.availablePlugins.map((p) => String(p).trim()).filter(Boolean))
  : null
const SUPPLIED_CONTRIBUTIONS = Array.isArray(parsedArgs.contributedSignals)
registerContributedSignals(parsedArgs.contributedSignals)
const CONTRIBUTED_IDS = new Set(SUPPLIED_CONTRIBUTIONS ? parsedArgs.contributedSignals.map((s) => s && s.id).filter(Boolean) : [])

const PLUGINS_FROM_ARG = AVAILABLE_PLUGINS !== null
const PLUGIN_ATTACH_OWED = !PLUGINS_FROM_ARG || CONTRIBUTED_IDS.size > 0

function pluginRootFromCli(cli) {
  if (typeof cli !== 'string') return null
  const tail = cli.trim()
  const q = tail.slice(-1)
  const script = q === "'" || q === '"' ? tail.slice(tail.lastIndexOf(q, tail.length - 2) + 1, -1) : tail.split(/\s+/).pop()
  const folded = script.split('\\').join('/')
  for (const name of ['plan-spine-check.py', 'instrument-can-report-red.py']) {
    const tailPart = `/bin/${name}`
    if (folded.endsWith(tailPart) && folded.length > tailPart.length) return script.slice(0, script.length - tailPart.length)
  }
  return null
}
const PLUGIN_ROOT =
  (typeof parsedArgs.pluginRoot === 'string' && parsedArgs.pluginRoot.trim()
    ? parsedArgs.pluginRoot.trim().replace(/[\\/]+$/, '')
    : null) ||
  pluginRootFromCli(parsedArgs.spineCheckCli) ||
  pluginRootFromCli(parsedArgs.armingCheckCli)
const PLUGIN_SIGNALS_CLI = PLUGIN_ROOT ? `${PLUGIN_ROOT}/lib/plugin_review_signals.py` : null

const PLUGIN_SIGNALS_CLI_RULE = PLUGIN_SIGNALS_CLI
  ? `
Run it with python3 (python on Windows); its stdout is one JSON object.`
  : `
This wave was fired without \`pluginRoot\`, so the script's path is unresolved. Do NOT search for it or
guess a path.`

const advisoryIncidents = []

const PLAN_HOST_REPLIES = new Map()

function signalsFor(plan) {
  const base = attachedSignalsFor(plan)
  const reply = PLAN_HOST_REPLIES.get(plan.planPath)
  const ue = ueAgentFor('reviewer', {
    ...parsedArgs,
    availablePlugins: AVAILABLE_PLUGINS ? [...AVAILABLE_PLUGINS] : undefined,
    contributedSignals: parsedArgs.contributedSignals || (reply && reply.signals),
  })
  if (!ue || !REVIEWER_CALL_TYPES.has(ue)) return base
  let id = Object.keys(SIGNAL_REVIEWERS).find((k) => SIGNAL_REVIEWERS[k] === ue)
  if (!id) {
    id = 'unreal'
    SIGNAL_REVIEWERS[id] = ue
    SIGNAL_ROSTER.add(ue)
  }
  return [...new Set([...base, id])]
}

function attachedSignalsFor(plan) {
  const declared = Array.isArray(plan.reviewSignals) ? plan.reviewSignals : []
  if (!PLUGIN_ATTACH_OWED) return declared
  const reply = PLAN_HOST_REPLIES.get(plan.planPath)
  const readable = reply && Array.isArray(reply.attached) && (PLUGINS_FROM_ARG || Array.isArray(reply.availablePlugins))
  if (!readable) {
    advisoryIncidents.push({
      role: 'plan-prep-gate', kind: 'plugins-unreadable',
      detail: 'the plan-prep-gate host reply carried no plugin scan; plugin-contributed signals are absent and non-coordinator reviewers degrade to the default',
    })
    return declared
  }
  if (!AVAILABLE_PLUGINS) {
    AVAILABLE_PLUGINS = new Set(reply.availablePlugins.map((p) => String(p).trim()).filter(Boolean))
    for (const id of registerContributedSignals(reply.signals)) CONTRIBUTED_IDS.add(id)
  }
  const attached = reply.attached.filter((id) => CONTRIBUTED_IDS.has(id))
  return [...new Set([...declared, ...attached])]
}

const STATIC_PLAN_REVIEW = { "tiers": { "XS": { "reviewers": [{ "agentType": "coordinator:plan-reviewer", "model": "sonnet" }] }, "S": { "reviewers": [{ "agentType": "coordinator:plan-reviewer", "model": "sonnet" }] }, "M": { "reviewers": [{ "agentType": "coordinator:staff-eng", "model": "opus" }] }, "L": { "reviewers": [{ "agentType": "coordinator:staff-eng", "model": "opus" }] }, "XL": { "reviewers": [{ "agentType": "coordinator:staff-eng", "model": "opus" }, { "agentType": "coordinator:plan-reviewer", "model": "sonnet", "role": "second-lead", "brief": "lead" }, { "agentType": "coordinator:apm", "model": "sonnet" }, { "agentType": "coordinator:eng-director", "model": "opus" }] }, "XXL": { "reviewers": [{ "agentType": "coordinator:staff-eng", "model": "opus" }, { "agentType": "coordinator:plan-reviewer", "model": "sonnet", "role": "second-lead", "brief": "lead" }, { "agentType": "coordinator:apm", "model": "sonnet" }, { "agentType": "coordinator:eng-director", "model": "opus" }] } }, "signal_reviewers": { "data-science": { "agentType": "coordinator:staff-data-sci", "model": "opus" }, "front-end": { "agentType": "coordinator:senior-front-end", "model": "opus" }, "ux-flow": { "agentType": "coordinator:staff-ux", "model": "opus" }, "cross-repo-seam": { "agentType": "coordinator:eng-director", "model": "opus" } }, "lead_round_cap": null, "revise": { "step": "merged", "after": "parallel-review-wave" } }

const LEDGER_VERIFY_SCHEMA = {
  type: 'object',
  required: ['entries', 'tldr'],
  properties: {
    entries: {
      type: 'array',
      items: {
        type: 'object',
        required: ['sidecarPath', 'unapplied'],
        properties: { sidecarPath: { type: 'string' }, unapplied: { type: 'array', items: { type: 'string' } } },
      },
    },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

const LEDGER_REAPPLY_SCHEMA = {
  type: 'object',
  required: ['unapplied', 'tldr'],
  properties: {
    unapplied: { type: 'array', items: { type: 'string' } },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

async function readRosterBlock(read) {
  let state = 'unparseable'
  for (let attempt = 0; attempt < 2; attempt++) {
    const got = await read()
    if (got && got.tiers && typeof got.tiers === 'object'
      && Object.values(got.tiers).some((s) => s && Array.isArray(s.reviewers) && s.reviewers.length > 0)) return { block: got, state: 'ok' }
    state = got ? 'empty' : 'unparseable'
  }
  return { block: null, state }
}

let rosterPromise = null
function reviewRoster() {
  if (!rosterPromise) {
    rosterPromise = (async () => {
      const supplied = parsedArgs.plan_review && typeof parsedArgs.plan_review === 'object' ? parsedArgs.plan_review : null
      const { block, state } = await readRosterBlock(async () => supplied || STATIC_PLAN_REVIEW)
      if (!block) {
        const what = state === 'empty' ? 'the plan_review block named no reviewer' : 'the plan_review block was unparseable'
        agentIncidents.push({
          role: 'roster', kind: 'roster-unreadable',
          detail: PARALLEL_REVIEW ? `${what}; tiers and models come from the parallelReview arg alone` : `${what} and no parallelReview arg was passed`,
        })
      }
      return buildRoster(block, PARALLEL_REVIEW)
    })()
  }
  return rosterPromise
}

function entryTag(entry) {
  return entry.role ? `${entry.agentType}-${entry.role}` : entry.agentType
}

function verifyWaveLedgers({ baton, plan, trailDir, reviews }) {
  const sidecars = reviews.filter((r) => r.sidecarPath).map((r) => `  - ${r.sidecarPath}`).join('\n')
  return trackAgent('ledger-verify', agent(
    `The reviewers of baton ${baton.id} ("${baton.title}") edited ${plan.planPath} concurrently and have returned.
You edit nothing. Run, for EACH findings-ledger sidecar below,

    review-findings-ledger verify --sidecar <sidecar path>

${sidecars}

${CLI_RESOLUTION_RULE}
Return one entry per sidecar: its path as \`sidecarPath\`, and in \`unapplied\` the id of every ledger row the
verify reports as not landed. Report what the verify says.
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'ledger-verify'))}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `ledger-verify:${baton.id}`, phase: 'Review', schema: LEDGER_VERIFY_SCHEMA },
  ))
}

function reapplyOwedRows({ baton, plan, entry, review, unapplied }) {
  return trackAgent('reviewer', reviewerCall(entry.agentType,
    `${ROLE_CONTRACTS.reviewer}

A concurrent peer edit lost ${unapplied.length} of your applied findings on ${plan.planPath} for baton ${baton.id}:
ledger rows ${unapplied.join(', ')} in ${review.sidecarPath}. Re-read each row's span in the plan as it stands
now, re-derive the fix against the current text, apply it by exact-text Edit, and run

    review-findings-ledger verify --sidecar ${review.sidecarPath}

Return in \`unapplied\` the ids of any row that still did not land after that (empty when all landed).
${CLI_RESOLUTION_RULE}${REPO_ROOT_RULE}`,
    { effort: 'low', label: `reapply:${baton.id}:${entryTag(entry)}`, phase: 'Review', schema: LEDGER_REAPPLY_SCHEMA },
  ))
}

async function parallelReviewWave({ baton, decision, plan, trailDir, premise, priorArt, coverage, entries }) {
  const entryOf = new Map()
  const settled = await Promise.all(entries.map(async (entry) => {
    const result = await reviewerAgent(baton, decision, plan, entry.agentType, trailDir, premise, null, null, priorArt, undefined, entry)
    if (result) checkSidecarPath(baton.id, `review-${entryTag(entry)}`, result.sidecarPath)
    if (!result) return null
    const review = resolveVerdict({ ...result, reviewer: entry.agentType, ...(entry.role ? { role: entry.role } : {}) })
    entryOf.set(review, entry)
    return review
  }))
  const reviews = settled.filter(Boolean)
  if (!reviews.length || reviews.some((r) => r.pivot)) return { reviews, hostParams: null, verified: null }
  const verified = await verifyWaveLedgers({ baton, plan, trailDir, reviews })
  if (!verified) {
    agentIncidents.push({ role: `ledger-verify:${baton.id}`, kind: 'wave-unavailable', detail: 'the post-wave ledger verify returned nothing; each member\'s own verify stands' })
  } else {
    await Promise.all(reviews.map(async (review) => {
      const owed = (verified.entries || []).find((e) => e.sidecarPath === review.sidecarPath)
      const unapplied = owed && Array.isArray(owed.unapplied) ? owed.unapplied : []
      if (!unapplied.length) return
      const again = await reapplyOwedRows({ baton, plan, entry: entryOf.get(review), review, unapplied })
      const still = again && Array.isArray(again.unapplied) ? again.unapplied : unapplied
      if (!still.length) return
      review.verdict = 'WARN'
      review.raw = 'WARN'
      review.unappliedRows = still
    }))
  }
  const hostParams = await runReadinessHost({ baton, plan, reviews, reviewers: entries.map((e) => e.agentType), premise, coverage })
  return { reviews, hostParams, verified }
}

const fireIdFor = (ids) => {
  const key = ids.map((id) => String(id)).sort().join('\u0000')
  let h = 0x811c9dc5
  for (let i = 0; i < key.length; i += 1) {
    h ^= key.charCodeAt(i)
    h = Math.imul(h, 0x01000193) >>> 0
  }
  return h.toString(16).padStart(8, '0')
}

const waveSlot = `wave-${parsedArgs.waveIndex}-${fireIdFor((parsedArgs.batons || []).map((b) => b && b.id))}`

function capString(value, max) {
  if (value === null || value === undefined) return null
  const text = String(value)
  return text.length > max ? text.slice(0, max) : text
}

function planDigest(input) {
  const reviews = Array.isArray(input.reviews) ? input.reviews : []
  const errored = input.verdict === 'errored'
  const outcome = !errored && ['ready', 'pulled', 'replan', 'surfaced'].includes(input.verdict)
    ? input.verdict
    : 'surfaced'

  const decisionSources = []
  if (input.surfacedQuestion) {
    decisionSources.push({
      item: input.surfacedQuestion,
      anchor: input.sizingObject || input.planPath || input.batonId || '(no anchor)',
    })
  }
  for (const r of reviews) {
    if (r && (r.verdict === 'PIVOT' || r.verdict === 'BLOCKED')) {
      decisionSources.push({
        item: Array.isArray(r.blockingCitations) && r.blockingCitations.length
          ? `premise-check BLOCKED on: ${r.blockingCitations.join('; ')}`
          : r.premiseFailure || `${r.reviewer}: ${r.verdict}`,
        anchor: r.sidecarPath || input.planPath || input.batonId || '(no anchor)',
      })
    }
  }
  const decisions = decisionSources.slice(0, 5).map((d) => ({
    item: capString(d.item, 200),
    anchor: capString(d.anchor, 300),
  }))

  const emSources = reviews.filter(
    (r) => r && r.alternativesConsidered && r.verdict !== 'PIVOT' && r.verdict !== 'BLOCKED',
  )
  const overflow = Math.max(0, emSources.length - 10)
  const em_may_think_differently = emSources.slice(0, 10).map((r) => ({
    line: capString(`${r.reviewer}: ${r.alternativesConsidered}`, 200),
    anchor: capString(r.sidecarPath || input.planPath || input.batonId || '(no anchor)', 300),
  }))

  const deviations = reviews
    .filter((r) => r && r.verdict === 'WARN')
    .slice(0, 10)
    .map((r) => ({
      line: capString(`${r.reviewer}: ${r.findingCount || 0} finding(s)`, 200),
      anchor: capString(r.sidecarPath || input.planPath || input.batonId || '(no anchor)', 300),
    }))

  const counts = {
    reviewers: reviews.length,
    findings_applied: reviews.reduce((n, r) => n + ((r && r.findingCount) || 0), 0),
    escalations: decisions.length,
    preflight_findings: (input.premiseCheckVerdict && input.premiseCheckVerdict.findingCount) || 0,
  }

  const usedFallback =
    input.assembledByFallback === true ||
    reviews.some((r) => r && r.assembled_by === 'code-fallback') ||
    (input.premiseCheckVerdict && input.premiseCheckVerdict.assembled_by === 'code-fallback')

  return {
    schema: 'doe-wake-digest',
    version: 1,
    kind: 'plan',
    plan: {
      path: capString(input.planPath, 300),
      deliverable_id: capString(input.deliverableId, 200),
    },
    outcome,
    criterion: {
      status: 'not_run',
      observation: capString(input.exitCriterionStatement, 300),
      sidecar: capString(
        (input.premiseCheckVerdict && input.premiseCheckVerdict.sidecarPath) || null,
        300,
      ),
    },
    decision_required: capString(
      (errored ? `plan.readiness_verdict errored: ${input.opError || '(no error text)'}` : null)
      || input.surfacedQuestion || (decisions.length ? decisions[0].item : null) || null,
      300,
    ),
    em_may_think_differently,
    overflow,
    deviations,
    counts,
    assembled_by: usedFallback ? 'fallback' : 'code',
    next_action: outcome === 'ready'
      ? {
        kind: 'execute',
        op: 'execute-plan',
        params: {
          plan_path: input.planPath || null,
          sizing_object: input.sizingObject || null,
          deliverable_id: input.deliverableId || null,
        },
      }
      : { kind: 'none', op: null, params: null },
  }
}

const waveIndex = parsedArgs.waveIndex
const trailDir = parsedArgs.trailDir
const batons = parsedArgs.batons || []

const MODE = typeof parsedArgs.mode === 'string' && parsedArgs.mode.trim() ? parsedArgs.mode.trim() : 'wave'
// Wave body
const emptyWave = (extra) => ({ waveIndex, trailDir, ready: [], pulled: [], replan: [], surfacedToPm: [], ...extra })
if (!['wave', 'single', 'repair'].includes(MODE)) {
  return emptyWave({ refused: [{ batonId: null, reason: `mode "${MODE}" is not one of wave | single | repair` }] })
}
const SINGLE_MODE = MODE === 'single'

if (SINGLE_MODE) {
  const eligible = batons.filter(
    (b) => b && b.sized === true && b.sizingObject && b.tshirt && b.route,
  )
  if (batons.length !== 1 || eligible.length !== 1) {
    return emptyWave({
      refused: (batons.length ? batons : [null]).map((b) => ({
        batonId: (b && b.id) || null,
        reason: `mode "single" requires exactly one baton, sized: true, and carrying sizingObject, `
          + `tshirt and route — this fire carried ${batons.length} baton(s), ${eligible.length} eligible`,
      })),
    })
  }
}
const SINGLE_SIZING_PATH = SINGLE_MODE ? batons[0].sizingObject : null
const GATE_REPORT_LABEL = SINGLE_MODE
  ? `${SINGLE_SIZING_PATH} (single-plan mode — no gate report; this IS the resolving record)`
  : parsedArgs.gateReportPath

if (!REPO_ROOT) {
  return {
    waveIndex,
    ready: [],
    pulled: [],
    replan: [],
    surfacedToPm: [],
    trailDir,
    refused: batons.map((b) => ({
      batonId: (b && b.id) || null,
      reason: 'no repoRoot supplied — repo-relative paths would resolve against the shell\'s working directory',
    })),
  }
}

if (!PROVISION_SIDECAR_CLI) {
  return emptyWave({
    refused: batons.map((b) => ({
      batonId: (b && b.id) || null,
      reason: 'no provisionSidecarCli supplied — refusing rather than briefing the premise check and every reviewer to invent the machinery root',
    })),
  })
}

if (batons.length === 0) {
  return emptyWave({ empty: true })
}

const unsized = batons.filter((b) => !b.sized)
const scoutResults = await parallel(
  unsized.map((baton) => async () => {
    const r = await sizingScout(baton, waveIndex, trailDir)
    return r ? { ...r, batonId: baton.id } : r
  }),
)
const sizings = scoutResults.filter(Boolean)

const sizingLines = batons
  .map((b) => {
    const found = sizings.find((s) => s.batonId === b.id)
    if (!found) {
      return `  - ${b.id} "${b.title}" [${b.path}] — already sized upstream; read its sizing-object`
    }
    return `  - ${b.id} "${b.title}" [${b.path}] — scout says ${found.verdict}
      counts: ${JSON.stringify(found.counts || {})}
      scout sidecar (READ it for the evidence, touchpoints, unknown mechanisms, prior art and cross-team dependency): ${found.sidecarPath}`
  })
  .join('\n')

const ALL_ACCEPTED = batons.length > 0
  && batons.every((b) => b && b.sized === true && b.sizingObject && b.tshirt && b.route)
const dispatchRoster = SINGLE_MODE || ALL_ACCEPTED ? await reviewRoster() : null
const dispatch = SINGLE_MODE || ALL_ACCEPTED
  ? {
      decisions: batons.map((b) => ({
        batonId: b.id,
        tshirt: b.tshirt,
        route: b.route,
        rationale:
          'accepted sizing: tshirt and route are the accepted sizing object\'s own values, not '
          + 're-interrogated by a size-review blitz-em (that phase is gated off).',
        sizingObject: b.sizingObject,
        reviewers: dispatchRoster ? ladderRow(b.tshirt, dispatchRoster).map((e) => e.agentType) : [],
      })),
    }
  : await trackAgent('dispatch', agent(
  `phase: size-review

${ROLE_CONTRACTS['blitz-em']}

You are the blitz-em for plan-blitz wave ${waveIndex}. Interrogate and finalise the sizing for
every baton below, then emit the dispatch spec the planning phase will read.

The gate report this wave was resolved from: ${GATE_REPORT_LABEL}. Read it. A baton here may
have a blocker whose plan is already approved — that blocker's decisions are published, and a
scout that re-derived them as unknowns has over-read the size.

Batons in this wave:
${sizingLines}

Follow your agent definition's § Plan-blitz in full:
the per-baton emit, the sizingObject scaffold and its BATON KEY, reviewers, and surfacedToPm.
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${CLI_RESOLUTION_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, waveSlot, 'em-size-review'))}`,
  // opus-ruling: G-EM-2026-10-27-R3
  // opus-justified: one agent per wave interrogates every sizing and routes each baton; a routing judgment.
  { agentType: 'coordinator:blitz-em',
    label: `size-review:${waveSlot}`,
    phase: 'Size',
    schema: WAVE_DISPATCH_SCHEMA,
  },
))

const DENIAL_SHAPED = /\b(guard:|denied|refused|blocked by|not on (the )?(coordinator\x27?s? )?(enumerated )?(agent )?roster|confined)\b/i

const IDENTITY_SHAPED = /\b(not on (the )?(coordinator\x27?s? )?(enumerated )?(agent )?roster|confined|workflow-subagent|subagent_type)\b/i

const PLANNABLE_ROUTES = new Set(['plan', 'spec-dispatch'])

const DISPATCHABLE_ROUTES = new Set(['dispatch'])

const ROUTE_EXITS = {
  dispatch: 'XS/dispatch — routes to a driver-run ask run and has no plan',
  shape: 'route: shape — the problem is not converged; coordinator:shape is the room',
  roadmap: 'route: roadmap — spans workstreams; coordinator:roadmap-planning is the room',
  'pm-decision': 'route: pm-decision — the exit is the PM\'s to pick, not this wave\'s',
  'goal-setting': 'XXL/goal-setting — too large to be one baton; coordinator:goal-setting is the room',
}

// A citation never carries a host path: `coordinator-doc-new` prints an absolute one.
function repoRelativeCitation(value) {
  if (typeof value !== 'string' || !value.trim()) return value
  const text = value.trim()
  if (!REPO_ROOT) return text
  const fold = (s) => s.replace(/\\/g, '/')
  const root = fold(REPO_ROOT).replace(/[/]+$/, '') + '/'
  const folded = fold(text)
  const drive = /^[A-Za-z]:/.test(root)
  const head = drive ? folded.slice(0, root.length).toLowerCase() : folded.slice(0, root.length)
  if (head === (drive ? root.toLowerCase() : root)) return folded.slice(root.length)
  return text
}

const duplicateDecisions = []
const decidedById = new Map()
const decisions = ((dispatch && dispatch.decisions) || []).map((d) =>
  d && typeof d === 'object' && d.sizingObject
    ? { ...d, sizingObject: repoRelativeCitation(d.sizingObject) }
    : d,
).map((d) =>
  d && d.route === 'pm-decision' && batonFor(d) && batonFor(d).route === 'plan'
    ? { ...d, route: 'plan', surfacedToPm: false }
    : d,
).filter((d) => {
  const kept = d && decidedById.get(d.batonId)
  if (kept) {
    duplicateDecisions.push({ batonId: d.batonId, keptRoute: kept.route, droppedRoute: d.route })
    return false
  }
  if (d && d.batonId) decidedById.set(d.batonId, d)
  return true
})
const surfacedToPm = decisions.filter((d) => d.surfacedToPm)
const plannable = decisions.filter(
  (d) => !d.surfacedToPm && PLANNABLE_ROUTES.has(d.route),
)
const dispatchable = decisions.filter(
  (d) =>
    !d.surfacedToPm &&
    DISPATCHABLE_ROUTES.has(d.route) &&
    batonFor(d) &&
    batonFor(d).executionOpen === true,
)
const xsSizingFor = (d) => repoRelativeCitation(d.sizingObject || batonFor(d).sizingObject) || null
const xsBatonStamped = (d) => {
  const record = repoRelativeCitation(batonFor(d).path)
  return [d.sizingBaton, batonFor(d).sizingBaton].some((v) => !!v && repoRelativeCitation(v) === record)
}
const xsRunOf = (d) => ({
  batonId: d.batonId,
  record: repoRelativeCitation(batonFor(d).path),
  sizingObject: xsSizingFor(d),
  deliverableId: batonFor(d).deliverableId || null,
})
const xsRuns = dispatchable
  .filter((d) => xsSizingFor(d) && xsBatonStamped(d))
  .map(xsRunOf)
const xsRunIds = new Set(xsRuns.map((r) => r.batonId))

const XS_LINK_SCHEMA = {
  type: 'object',
  required: ['batonId', 'linked', 'sizingBaton', 'sidecarPath', 'tldr'],
  properties: {
    batonId: { type: 'string' },
    linked: { type: 'boolean' },
    sizingBaton: { type: ['string', 'null'] },
    sidecarPath: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

function xsLinker(d) {
  const baton = batonFor(d)
  const supplied = suppliedOp('xsLink', d.batonId, 'linked')
  if (supplied) return Promise.resolve(supplied)
  return trackAgent(`xs-link:${d.batonId}`, agent(
    `phase: xs-baton-link

Baton ${baton.id} — "${baton.title}" is an execution-open XS routed \`dispatch\`. Its sizing object
${xsSizingFor(d)} carries no \`baton:\` key naming the record ${baton.path}, and
\`emit-dispatch-workflow --sizing <sizing> --baton <record>\` refuses a pair neither side names.

${CLI_RESOLUTION_RULE}
1. Run \`sizing-link-baton --baton ${baton.path} --write\`. It stamps the sizing's \`baton:\` and the baton's
   sizing citation. If it refuses or finds no match, Edit ONLY the sizing object above so its top-level
   \`baton:\` is exactly \`${baton.path}\`. Touch nothing else.
2. Return \`linked\` true and \`sizingBaton\` as the \`baton:\` value now on disk in ${xsSizingFor(d)}; if you could
   not link it, \`linked\` false, \`sizingBaton\` null, and the refusal text in your sidecar.
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, d.batonId, 'xs-baton-link'))}`,
    { agentType: 'coordinator:lean-editor',
      label: `xs-link:${d.batonId}`,
      phase: 'Size',
      effort: 'low',
      schema: XS_LINK_SCHEMA,
    },
  ))
}

await Promise.all(
  dispatchable
    .filter((d) => xsSizingFor(d) && !xsBatonStamped(d))
    .map((d) =>
      xsLinker(d).then(
        (r) => {
          if (r && r.linked === true && r.sizingBaton
            && repoRelativeCitation(r.sizingBaton) === repoRelativeCitation(batonFor(d).path)) {
            d.sizingBaton = r.sizingBaton
            xsRuns.push(xsRunOf(d))
            xsRunIds.add(d.batonId)
          }
        },
        () => {},
      ),
    ),
)
const UNSIZED_XS_REASON = 'XS/dispatch, but no sizing object — the ask run that reaches land_run needs one'
const routedElsewhere = decisions
  .filter(
    (d) =>
      !d.surfacedToPm &&
      !PLANNABLE_ROUTES.has(d.route) &&
      !xsRunIds.has(d.batonId),
  )
  .map((d) => ({
    batonId: d.batonId,
    tshirt: d.tshirt,
    route: d.route,
    reason: DISPATCHABLE_ROUTES.has(d.route)
      ? (batonFor(d) && batonFor(d).executionOpen === true
        ? (xsSizingFor(d)
          ? 'XS/dispatch, sized, but the sizing object carries no `baton:` echo naming this record — '
            + 'emit-dispatch-workflow would refuse the pair'
          : `${UNSIZED_XS_REASON}${d.sizingObjectAbsence ? ` — em: ${d.sizingObjectAbsence}` : ''}`)
        : batonFor(d) && batonFor(d).executionOpen === undefined
        ? 'XS/dispatch, but the caller carried no `executionOpen` on this baton — '
          + 'the args contract requires it (from `roadmap.plan_gate`\'s '
          + '`execution_gate.open`). NOT a shut gate: nothing was asked. Fix the fire '
          + 'and re-run; leaving it makes every XS recycle forever.'
        : 'XS/dispatch, but its EXECUTION gate is shut — blockers planned, not coded')
      : ROUTE_EXITS[d.route] || `route: ${d.route} — not a planning route`,
    rationale: d.rationale,
  }))

function batonFor(decision) {
  return batons.find((b) => b.id === decision.batonId)
}

const scaffoldDenials = plannable.filter((d) => DENIAL_SHAPED.test(String(d.sizingObjectAbsence || '')))
const identityDenied = !PLUGIN_AGENTS
  || scaffoldDenials.every((d) => IDENTITY_SHAPED.test(String(d.sizingObjectAbsence || '')))
if (plannable.length && scaffoldDenials.length === plannable.length && identityDenied) {
  return {
    waveIndex,
    trailDir,
    ...(parsedArgs.engineRef ? { engineRef: parsedArgs.engineRef } : {}),
    trailSlotDir: `${trailDir}/${waveSlot}`,
    completed: false,
    incompleteReason:
      `HALTED AFTER SIZING: all ${plannable.length} plannable baton(s) had their sizing-object `
      + 'scaffold DENIED BY A GUARD, so every later agent would be refused identically. The '
      + 'usual cause is an agentType the roster does not carry: check `pluginAgentsAvailable` in '
      + 'this fire\'s bound args and re-emit with it resolved (`emit-wave-fire` detects it). '
      + 'Tripwire: A-WORKFLOW-DISPATCH-WITHOUT-WITHROLE-IS-CONFINED.',
    agentErrors: 0,
    scaffoldDenials: scaffoldDenials.map((d) => ({ batonId: d.batonId, route: d.route, reason: d.sizingObjectAbsence })),
    ready: [],
    pulled: [],
    replan: [],
    surfacedToPm,
    adjudicated: [],
    routedElsewhere,
    duplicateDecisions,
    sizingObjectAbsences: scaffoldDenials.map((d) => ({
      batonId: d.batonId, route: d.route, reason: d.sizingObjectAbsence,
    })),
  }
}

const priorArtPromise = SINGLE_MODE && plannable.length
  ? priorArtPreflight(batons[0], waveIndex, trailDir)
  : null
if (priorArtPromise) priorArtPromise.catch(() => {})

function stageErrorsToBlocked(stage) {
  return async (chain) => {
    try {
      return await stage(chain)
    } catch (err) {
      const message = String((err && (err.message || err.error)) || err).slice(0, 500)
      return {
        decision: chain.decision,
        baton: chain.baton,
        plan: { ...(chain.plan || {}), status: 'blocked', blockedReason: `review stage threw: ${message}` },
        reviews: [],
      }
    }
  }
}

// Phases 3-5, per baton, pipelined.
const chains = await pipeline(
  plannable,
  async (decision) => {
    const baton = batons.find((b) => b.id === decision.batonId)
    if (!baton) {
      return {
        decision,
        baton: { id: String(decision.batonId || '(no baton id)'), title: '(baton not in the args)', path: null },
        plan: {
          status: 'blocked',
          blockedReason: `the em decided baton "${decision.batonId}", which is not among this wave's args batons; nothing was planned`,
        },
      }
    }
    const singleContext = singleContextFor(baton, trailDir)
    if (priorArtPromise) await priorArtPromise.catch(() => {})
    return planner(baton, decision, waveIndex, trailDir, singleContext).then((plan) => ({ decision, baton, plan }))
  },
  stageErrorsToBlocked(async ({ decision, baton, plan }) => {
    if (!plan || plan.status === 'blocked') {
      return { decision, baton, plan, reviews: [] }
    }
    const claimed = String(plan.planPath || '')
    const looksLikeTrail =
      claimed.split(/[\\/]/).includes('subagent-share') ||
      claimed.startsWith(trailDir) ||
      /\.(plan-review|em-size-review|review-integration|review-[a-z0-9-]*pointer)\.md$/.test(claimed)

    if (looksLikeTrail) {
      if (baton.planPath) {
        plan = { ...plan, planPath: baton.planPath, planPathCorrected: claimed }
      } else {
        return {
          decision,
          baton,
          plan: {
            ...plan,
            status: 'blocked',
            blockedReason:
              `planner returned a trail/sidecar path as planPath (${claimed}); refusing to point ` +
              `a reviewer at a file that is not the plan`,
          },
          reviews: [],
        }
      }
    }

    const settled = await settlePlanPrepGate(baton, decision, waveIndex, trailDir, singleContextFor(baton, trailDir), plan)
    plan = settled.plan
    if (settled.exhausted) {
      return {
        decision,
        baton,
        plan: {
          ...plan,
          status: 'blocked',
          blockedReason:
            `prep-gate: plan.prep_gate still refuses ${plan.planPath} after ${PLAN_STAGE_PREP_GATE_ROUNDS} author repairs. ` +
            `${settled.exhausted.message} ${settled.exhausted.findings.join(' | ')}`.trim() +
            (plan.blockedReason ? ` Planner said: ${String(plan.blockedReason).slice(0, 500)}` : ''),
        },
        reviews: [],
      }
    }

    // Phase 3.5 — premise check, before the reviewers.
    const priorArt = priorArtPromise ? await priorArtPromise : null
    const checkersOwed = preReviewCheckersOwed(decision.tshirt)
    const checkersSkipped = !checkersOwed
    const preReview = checkersOwed ? await premiseChecker(baton, plan, trailDir, true) : null
    const { coverage = null, ...premiseOnly } = preReview ?? {}
    const premise = preReview ? premiseOnly : null
    if (checkersOwed && !coverage && !(preReview && preReview.prevet)) {
      agentIncidents.push({
        role: 'premise',
        kind: 'missing-coverage',
        detail: preReview
          ? 'the merged pre-review dispatch returned no coverage object'
          : 'the merged pre-review dispatch returned nothing, so no coverage verdict exists',
      })
    }
    if (premise) checkSidecarPath(baton.id, PREMISE_REVIEWER, premise.sidecarPath)
    let premiseCheckResult = premiseAsReview(baton, premise)
    let premiseCheckVerdict = premiseCheckResult ? resolveVerdict(premiseCheckResult) : null
    const coverageResult = planCoverageAsReview(baton, coverage)
    const coverageVerdict = coverageResult ? resolveVerdict(coverageResult) : null

    const reviewSignals = await signalsFor(plan)
    const { reviewers: resolvedReviewers, substitutions } = resolveReviewers(decision.reviewers, reviewSignals, AVAILABLE_PLUGINS)
    const roster = await reviewRoster()
    const laddered = roster ? planReviewers(decision.tshirt, resolvedReviewers, reviewSignals, roster) : null
    if (!laddered || !laddered.entries.length) {
      return {
        decision,
        baton,
        plan: {
          ...plan,
          status: 'blocked',
          blockedReason: !laddered
            ? 'the plan_review block was unreadable and no parallelReview arg named a roster: no reviewer set to dispatch'
            : `the plan_review block names no reviewer for a ${decision.tshirt} plan`,
        },
        reviews: [],
      }
    }
    const ladderReviewers = laddered.reviewers
    const chattyPick = chattyWavePick(ladderReviewers)
    let reviewers = chattyPick.wave ? [] : ladderReviewers
    let reviewNote = chattyPick.note
    for (const dropped of laddered.dropped) {
      substitutions.push(`${dropped} -> (not dispatched: a ${decision.tshirt} plan's reviewer set is fixed by the size ladder)`)
    }
    let hostParams = null
    const hostFor = (reviewer) => {
      if (reviewer !== reviewers[reviewers.length - 1]) return null
      const input = { reviews: opReviewList(reviews), premise: premiseForOp(premise), coverage: coverageForOp(coverage) }
      hostParams = readinessParams(plan.planPath, input)
      return input
    }
    const parallelRun = !chattyPick.wave && chattyPick.note === null && ladderReviewers.length > 1
    if (parallelRun) reviewers = []
    let wave = null
    if (chattyPick.wave) {
      wave = await chattyReviewWave({ baton, decision, plan, trailDir, premise, priorArt, coverage, reviewers: ladderReviewers })
      if (!wave) {
        reviewers = ladderReviewers
        reviewNote = 'chatty overseer returned nothing; fell back to the sequential loop'
      }
    }
    const reviews = []
    let pivoted = null
    for (const reviewer of reviewers) {
      if (pivoted) break
      const result = await reviewerAgent(baton, decision, plan, reviewer, trailDir, premise, reviews, hostFor(reviewer), priorArt)
      if (result) checkSidecarPath(baton.id, `review-${reviewer}`, result.sidecarPath)
      const violation = ladderReviewers.length === 1 ? selfApplyViolation(result && { ...result, reviewer }) : null
      if (violation) {
        return {
          decision,
          baton,
          plan: { ...plan, status: 'blocked', blockedReason: violation },
          reviews: [],
        }
      }
      const resolved = result ? resolveVerdict({ ...result, reviewer }) : null
      if (resolved) {
        reviews.push(resolved)
        if (resolved.pivot) pivoted = resolved
      }
    }
    if (wave) {
      reviews.push(...wave.reviews)
      hostParams = wave.hostParams
    }
    let parallelWave = null
    if (parallelRun) {
      parallelWave = await parallelReviewWave({ baton, decision, plan, trailDir, premise, priorArt, coverage, entries: laddered.entries })
      reviews.push(...parallelWave.reviews)
      hostParams = parallelWave.hostParams
    }
    // Honoured only from the last reviewer; `opReviews` is the list the op saw.
    const opReviews = opReviewList(reviews)
    const host = reviews[reviews.length - 1]
    const hostIsLast = host && host.reviewer === ladderReviewers[ladderReviewers.length - 1] && !host.pivot
    const firstHostParams = hostParams
    const firstSubmittedReviews = hostIsLast ? host.readinessReviews : null
    const readReply = () => honouredReadiness(host, opReviewList(reviews.slice(0, -1)))
    let disposition = hostIsLast ? readReply() : null
    let readinessReply = disposition && disposition.reply ? disposition.reply : null
    const reask = hostIsLast && host.verdict === 'APPROVED' && hostParams && !readinessReply
      && !host.readinessError && !(host.readinessAttempts > 1) && !reviews.some((r) => r.pivot)
    const readyOpDishonoured = Boolean(host && host.readyOpReply !== undefined && !readinessReply)
    if (reask) {
      hostParams = await runReadinessHost({ baton, plan, reviews, reviewers: ladderReviewers, premise, coverage, retry: true })
      disposition = readReply()
      readinessReply = disposition.reply || null
    }
    const hostError = hostIsLast && typeof host.readinessError === 'string' && host.readinessError.trim()
      ? host.readinessError
      : null
    const readinessParamsOut = hostIsLast && hostParams
      ? { ...hostParams, reviews: [...hostParams.reviews, { reviewer: host.reviewer, verdict: host.raw, ledger: host.sidecarPath }] }
      : null
    const rerun = disposition && disposition.rerun && !reask
      ? await rerunDroppedReadiness({
        baton,
        host,
        drop: disposition,
        params: readinessParamsOut,
        paramsFile: paramsFileFor(trailDir, baton.id, 'readiness-rerun-params'),
        readyOpFile: paramsFileFor(trailDir, baton.id, 'readiness-rerun-ready-op-params'),
      })
      : null
    if (rerun && rerun.reply) readinessReply = rerun.reply
    if (readinessReply) {
      premiseCheckResult = premiseAsReview(baton, premise, readinessReply)
      premiseCheckVerdict = premiseCheckResult ? resolveVerdict(premiseCheckResult) : null
    }
    const readinessError = rerun && rerun.error ? rerun.error : hostError
    const readinessAttempts = rerun && rerun.error ? rerun.attempts : reask ? 2 : readinessError ? (host.readinessAttempts || 2) : null
    const submittedReviews = readinessReply ? host.readinessReviews : firstSubmittedReviews
    const submittedParams = readinessReply ? hostParams : firstHostParams
    const repairReadinessParams = rerun && rerun.reply
      ? readinessParamsOut
      : readinessParamsOut && submittedParams && !reviews.some((r) => r.pivot)
        && readinessReviewsMatch(host, submittedParams.reviews, submittedReviews)
        && submittedReviews.every((r, i) => r.ledger === readinessParamsOut.reviews[i].ledger)
        ? { ...submittedParams, reviews: submittedReviews }
        : null
    if (coverageVerdict) reviews.push(coverageVerdict)
    const kept = [premiseCheckResult, ...reviews].filter(Boolean).map(resolveVerdict)
    return {
      decision,
      baton,
      plan,
      reviews: kept,
      premiseCheckVerdict,
      checkersSkipped,
      coverageVerdict,
      substitutions,
      premise,
      coverage,
      readinessReply,
      readinessError,
      readinessAttempts,
      readinessParams: readinessParamsOut,
      ...(rerun && rerun.error ? { readinessErrorStage: rerun.stage, readinessDropped: rerun.dropped } : {}),
      repairReadinessParams,
      readyOpReply: rerun && rerun.reply ? rerun.readyOpReply : (readinessReply ? host.readyOpReply : undefined),
      readyOpError: rerun && rerun.reply ? rerun.readyOpError : (host ? host.readyOpError : undefined),
      readyOpDishonoured: readyOpDishonoured || Boolean(host && host.readyOpReply !== undefined && !readinessReply),
      opReviews,
      ...(wave ? { chattyWave: true } : {}),
      ...(parallelWave ? { parallelWave: true } : {}),
      ...(reviewNote ? { reviewNote } : {}),
    }
  }),
)

function ledgerLine(plan, reviews) {
  if (!plan || plan.status === 'blocked') {
    return '(no plan was written — nothing for a reviewer to apply findings to; expected, not a defect)'
  }
  if (!reviews.length) {
    return 'NO REVIEWER RAN over a plan that EXISTS — nothing is known to have been applied. '
      + 'This is NOT a quiet review set: it is the absence of the pass that would report one. '
      + 'Reconciled to pulled if the verdict is ready.'
  }
  return reviews
    .map((r) => `${r.reviewer}: ${r.findingCount || 0} finding(s)${r.pivot ? ' — Suspended (PIVOT)' : ''} -> ${r.sidecarPath}`)
    .join('; ')
}

function coverageRepairStep(coverage) {
  if (!coverage || !coverage.sidecarPath || !(coverage.mechanicalFindings > 0)) return ''
  return `
COVERAGE REPAIRS (before step 1): the plan-coverage pre-flight reported ${coverage.mechanicalFindings}
Mechanical finding(s) at ${coverage.sidecarPath}. Open that sidecar and apply each Mechanical finding
to the plan in place, as written: the classes are Substrate-drift, Malformed-rows, Missing-writes,
Unregistered-hooks, and Scope-writes-gap. Leave every Judgment finding untouched
and touch nothing else. List each one you applied in \`coverageRepaired\`. This is part of the
same single revise pass.
`
}

function opRepairSteps(plan, reply, coverage, files, repairReadinessParams) {
  const covNote = coverage && coverage.sidecarPath
    ? `\nA repair of kind \`coverage-finding\` refers to a Mechanical finding in the plan-coverage sidecar at\n${coverage.sidecarPath}; open it to see the finding. List those you applied in \`coverageRepaired\` too.\n`
    : ''
  const repair = reply ? `The readiness op already ran over this plan (verdict ${reply.verdict}, pull_class ${reply.pull_class}) and
returned these mechanical repairs, as {kind, target, instruction}:

${JSON.stringify(reply.mechanical_repairs, null, 2)}
${covNote}
1. Record \`before\` as ${reply.prep_gate.verdict}. Apply each repair in place, following its
   \`instruction\` at its \`target\` and nothing else. List what you changed in \`repaired\`.${repairReadinessParams ? ' Do not run `plan.prep_gate` yourself.' : ''}${censusRewriteOwed(reply) ? censusRewriteItem(reply) : ''}
` : ''
  if (!repairReadinessParams) return reply ? repair + `
After the named repairs, run \`coordinator-invoke --repo <repo root> plan.prep_gate '{"plan":"${plan.planPath}"}'\` once.
Record its verdict as \`after\` and any remaining findings in \`gateReport\`. Leave those findings untouched.
` : ''
  const condition = reply ? 'After applying the repairs, ' : 'If the gate returned PREPPED or NOT-PREPPED after applying a repair, '
  const counted = repairReadinessParams.coverage?.mechanicalFindings || 0
  const countNote = counted > 0 ? `
   One change to it is yours: set \`coverage.mechanicalFindings\` to ${counted} minus the number of entries in
   \`coverageRepaired\`, never below 0. List there one entry per Mechanical finding whose repair is now in
   the plan; a finding you did not repair is not listed and stays counted.
` : ''
  return repair + `
READINESS RECHECK
${condition}write the original readiness request exactly as shown to
\`${files.readiness}\` with your write tool, then run
${countNote}
   ${JSON.stringify(repairReadinessParams)}

   \`coordinator-invoke plan.readiness_verdict --params-file ${files.readiness}\`
   exactly as written, with no pipe, head, tail or truncation of any kind.
   Return the full reply verbatim as \`afterReadiness\` (every field, including \`plan\`), and record its \`prep_gate.verdict\` as \`after\`.
   If it fails (non-zero exit, no JSON reply, or an \`error\` envelope), run the identical command exactly once more. If
   that fails too, omit \`afterReadiness\` and put that run's output VERBATIM (stderr, else
   stdout, prefixed \`exit <n>: \`) in \`afterError\`. Never repair a second time.${reply ? ' On failure set `after` to ENGINE-ERROR.' : ''}
   If the readiness gate verdict is other than PREPPED, put its message and findings in \`gateReport\`.
${readyOpRepairStep(plan.planPath, files.readyOp)}`
}

function censusRewriteItem(reply) {
  return `
   CENSUS REWRITE. The gate refused census entries it cannot screen:

   ${String(reply.prep_gate.classes.CENSUS.detail).split('\n').join('\n   ')}

   - Rewrite each named entry's \`command\` to the allowed form, keeping its \`question\`.
   - \`python -c ...\` becomes a grep/jq pipeline or \`python <tracked script>\`; \`a | xargs grep\` becomes \`git grep --all-match\`.
   - Run the new command and set \`result\` to its output with \`at <short HEAD sha>\`.
   - An entry no allowed form can re-ask stays exactly as it is and is listed in \`gateReport\`.
   - Never delete an entry and never empty \`census\`.
   List each rewrite in \`repaired\`.`
}

function readyOpRepairStep(planPath, paramsFile) {
  if (!READY_OP) return ''
  return `If \`afterReadiness\` names the requested plan, its \`verdict\` is "ready", its \`pull_class\` is "none",
   its \`mechanical_repairs\` is empty and its \`prep_gate.verdict\` is PREPPED, run exactly once: write exactly this JSON to
   \`${paramsFile}\` with your write tool, then run, with no inline JSON on the command line:

       ${JSON.stringify({ ...READY_OP.params, plan_path: planPath })}

       coordinator-invoke ${READY_OP.op} --params-file ${paramsFile}

   and return its reply verbatim as \`readyOpReply\`; on failure omit it and put the one-line failure in
   \`readyOpError\`. Otherwise return neither field.
`
}

function readyOpResolveStep(planPath, premiseRan, paramsFile) {
  if (!READY_OP) return ''
  return `4. If \`afterVerdict\` is "ready", \`afterPrepGate\` is "PREPPED" and \`unresolved\` is empty${premiseRan ? ' and \`touched\` is empty' : ''}, run exactly once: write exactly this JSON to
   \`${paramsFile}\` with your write tool, then run, with no inline JSON on the command line:

       ${JSON.stringify({ ...READY_OP.params, plan_path: planPath })}

       coordinator-invoke ${READY_OP.op} --params-file ${paramsFile}

   and return its reply verbatim as \`readyOpReply\`; on failure omit it and put the one-line failure in
   \`readyOpError\`. Otherwise return neither field.
`
}

function singleContextFor(baton, trailDir) {
  return SINGLE_MODE
    ? {
        exitCriterionStatement: baton.exitCriterion,
        sizingPath: SINGLE_SIZING_PATH,
        priorArtSidecarPath: priorArtPromise ? sidecarFor(trailDir, baton.id, 'prior-art-check') : null,
      }
    : null
}

async function planPrepGateHost(baton, plan, trailDir) {
  const root = REPO_ROOT || '<repo root>'
  const attachStep = PLUGIN_ATTACH_OWED ? `
4. ${PLUGIN_SIGNALS_CLI
    ? `Run \`python3 "${PLUGIN_SIGNALS_CLI}" attach --repo-root ${root} --plan ${plan.planPath}\`.`
    : 'Skip this step: there is no resolved plugin-signal CLI for this wave. Omit the three fields below.'}
   Return its \`availablePlugins\` (plugin names), \`signals\` (each entry verbatim: id, plugin, selects, model,
   prose_terms, write_triggers) and \`attached\` (signal ids) as it printed them. If it fails to run, omit those
   three fields; that never changes the verdict.${PLUGIN_SIGNALS_CLI_RULE}` : ''
  const reply = await trackAgent('plan-prep-gate-host', agent(
    `You review nothing and edit nothing: you only run the plan.prep_gate op for baton ${baton.id} ("${baton.title}") and relay its reply${PLUGIN_ATTACH_OWED ? ', then relay one plugin-signal CLI call' : ''}.

${CLI_RESOLUTION_RULE}
1. Run \`coordinator-invoke --repo ${root} plan.prep_gate '{"plan":"${plan.planPath}"}'\`.
2. Return its \`verdict\` (PREPPED | NOT-PREPPED | REFUSED) and its \`message\` verbatim. Return in
   \`findings\` one string per finding across every class, as \`<CLASS>/<kind>: <detail>\`, quoting the
   gate's words; \`findings\` is empty when PREPPED.
3. If the CLI fails to run, return verdict \`ENGINE-ERROR\` with the one-line failure in \`message\`
   and empty \`findings\`. Never retry, repair, or run the gate any other way.${attachStep}
${REPO_ROOT_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'plan-prep-gate'))}
Return \`sidecarPath\` only at the top level; use \`tldr.sidecar\` for its path.`,
    { agentType: 'coordinator:lean-shell', effort: 'low', label: `plan-prep-gate:${baton.id}`, phase: 'Plan', schema: PLAN_PREP_GATE_SCHEMA },
  ))
  if (reply) PLAN_HOST_REPLIES.set(plan.planPath, reply)
  return reply
}

async function settlePlanPrepGate(baton, decision, waveIndex, trailDir, singleContext, drafted) {
  let current = drafted
  let findings = []
  for (let round = 0; ; round++) {
    const supplied = round === 0 ? suppliedOp('planPrepGate', baton.id, 'verdict') : null
    const reply = supplied || await planPrepGateHost(baton, current, trailDir)
    if (!reply || !['PREPPED', 'NOT-PREPPED'].includes(reply.verdict)) {
      agentIncidents.push({
        role: 'plan-prep-gate',
        kind: 'gate-unavailable',
        detail: reply ? `plan.prep_gate answered ${reply.verdict}: ${String(reply.message || '').slice(0, 300)}` : 'the plan.prep_gate host returned nothing',
      })
      return { plan: current }
    }
    if (reply.verdict === 'PREPPED') return { plan: current }
    findings = reply.findings || []
    if (round >= PLAN_STAGE_PREP_GATE_ROUNDS) {
      return { plan: current, exhausted: { message: reply.message || '', findings } }
    }
    const revised = await planner(baton, decision, waveIndex, trailDir, singleContext, {
      planPath: current.planPath,
      findings,
      message: reply.message || '',
    })
    if (!revised || revised.status === 'blocked') {
      return { plan: revised ? { ...revised, planPath: current.planPath } : current, exhausted: { message: reply.message || '', findings } }
    }
    current = { ...revised, planPath: current.planPath }
  }
}

function prepGateRevise(baton, plan, trailDir, coverage, reply, residue, repairReadinessParams) {
  const residueScope = residue && residue.length ? `
SCOPE. A deterministic pass already applied every mechanical repair to this plan. Handle ONLY these
non-mechanical items and touch nothing else:

${JSON.stringify(residue, null, 2)}
` : ''
  const files = paramsFilesFor(trailDir, baton.id)
  files.readiness = paramsFileFor(trailDir, baton.id, 'post-repair-readiness-params')
  const steps = residueScope + (reply ? '' : `${coverageRepairStep(coverage)}
1. Run \`coordinator-invoke --repo <repo root> plan.prep_gate '{"plan":"${plan.planPath}"}'\`.
   Its reply carries \`verdict\` (PREPPED | NOT-PREPPED | REFUSED) and \`classes\`, each class
   holding findings with \`mechanical\` and \`repair\`. Record the verdict as \`before\`.
2. PREPPED: change nothing; \`after\` is the same verdict.
3. NOT-PREPPED: edit the plan in place for every finding with \`mechanical: true\`, following its
   \`repair\` text and nothing else. A \`mechanical: false\` finding is an authoring judgment you do not
   make: leave it. List what you changed in \`repaired\`.
4. Run the gate exactly ONCE more and record that verdict as \`after\`. Never repair a second time.
5. If \`after\` is not PREPPED, put the gate's \`message\` and the remaining findings (class, kind,
   detail) in \`gateReport\`.
`) + opRepairSteps(plan, reply, coverage, files, repairReadinessParams)
  return trackAgent('prep-gate-revise', agent(
    `Run the mise-prep gate over one authored plan and repair what is mechanically repairable.

Baton: ${baton.id} — "${baton.title}"
Plan: ${plan.planPath}

${CLI_RESOLUTION_RULE}
${steps}
REFUSED or a CLI failure of \`plan.prep_gate\` is reported as such in \`before\`/\`after\`; do not retry or work around it.
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'prep-gate-revise'))}`,
    { agentType: 'coordinator:enricher',
      effort: 'low',
      label: `prep-gate:${baton.id}`,
      phase: 'Review',
      schema: PREP_GATE_REVISE_SCHEMA,
    },
  ))
}

function censusRewriteOwed(reply) {
  if (!reply || reply.verdict !== 'pulled' || reply.pull_class !== 'substantive') return false
  const classes = reply.prep_gate && reply.prep_gate.classes
  if (!classes || !classes.CENSUS || classes.CENSUS.kind !== 'census-unscreenable') return false
  return Object.entries(classes).every(([name, c]) => name === 'CENSUS' || (c && c.status === 'PASS'))
}

const enricherOwed = (readinessReply) => !readinessReply || readinessReply.mechanical_repairs.length > 0
  || censusRewriteOwed(readinessReply)

const prepGateById = new Map()
await Promise.all(
  chains
    .filter(Boolean)
    .filter(({ plan }) => plan && plan.status !== 'blocked' && plan.planPath)
    .filter(({ readinessReply }) => enricherOwed(readinessReply))
    .map(async ({ baton, plan, coverage, readinessReply, repairReadinessParams }) => {
      const supplied = suppliedOp('prepGate', baton.id, 'after')
      const residue = supplied && Array.isArray(supplied.nonMechanical) ? supplied.nonMechanical : []
      if (supplied && !residue.length) {
        const { nonMechanical, ...done } = supplied
        prepGateById.set(baton.id, { batonId: baton.id, ...done })
        return
      }
      const result = await prepGateRevise(baton, plan, trailDir, coverage, readinessReply, residue, repairReadinessParams)
      if (result) prepGateById.set(baton.id, result)
    }),
)

// The op verdict that stands for a plan once the enricher (if owed) has run; null = none.
function opStanding(chain) {
  const reply = chain.readinessReply
  if (reply && !enricherOwed(reply)) {
    return {
      verdict: reply.verdict, pullClass: reply.pull_class, reason: reply.reason, message: reply.prep_gate.message,
      ...(Array.isArray(reply.blocking) ? { blocking: reply.blocking } : {}),
    }
  }
  const repaired = prepGateById.get(chain.baton.id)
  const params = chain.repairReadinessParams
  if (params && repaired) {
    if (repaired.afterError) {
      return { verdict: 'errored', error: repaired.afterError, stage: 'post-repair', attempts: 2, params }
    }
    const fresh = repaired.afterReadiness
    const planPath = repoRelativeCitation(params.plan).replaceAll('\\', '/')
    const dropClause = !fresh ? 'reply-absent'
      : fresh.error ? 'reply-is-an-error-envelope'
      : fresh.plan === undefined ? `plan-field-absent (request ${JSON.stringify(planPath)})`
      : fresh.plan !== planPath ? `plan-path-mismatch (reply ${JSON.stringify(fresh.plan)}, request ${JSON.stringify(planPath)})`
      : !OP_VERDICTS.includes(fresh.verdict) || !OP_PULL_CLASSES.includes(fresh.pull_class) ? 'verdict-or-pull-class-unrecognised'
      : !Array.isArray(fresh.mechanical_repairs) ? 'mechanical-repairs-absent'
      : !['PREPPED', 'NOT-PREPPED', 'REFUSED'].includes(fresh.prep_gate?.verdict) ? 'prep-gate-verdict-absent'
      : repaired.after !== fresh.prep_gate.verdict
        ? `prep-gate-verdict-disagrees-with-the-enricher (reply ${fresh.prep_gate.verdict}, enricher ${JSON.stringify(repaired.after)})`
      : (fresh.mechanical_repairs.length > 0) !== (fresh.pull_class === 'mechanical')
        ? `repairs-contradict-pull-class (${fresh.mechanical_repairs.length} repair(s), pull_class ${fresh.pull_class})`
      : fresh.verdict === 'ready' && (fresh.pull_class !== 'none' || fresh.prep_gate.verdict !== 'PREPPED')
        ? `ready-without-none-pull-class-and-PREPPED-gate (${fresh.pull_class}, ${fresh.prep_gate.verdict})`
      : fresh.verdict === 'judgment' && ![fresh.blocking_findings, fresh.advisory_findings]
        .every((count) => Number.isInteger(count) && count >= 0) ? 'judgment-finding-counts-missing-or-invalid'
      : null
    if (dropClause) {
      const reasked = repaired.reasked === true
      return {
        verdict: 'errored', stage: 'no-usable-reply', attempts: reasked ? 2 : 1, params, dropClause,
        error: `the post-repair plan.readiness_verdict reply was dropped: ${dropClause}${reasked ? ' (the one re-ask was dropped too)' : ''}. `
          + 'To clear it, run `coordinator-invoke plan.readiness_verdict` with readinessParams over the repaired plan, then re-fire.',
      }
    }
    const { blocking, ...rest } = fresh
    const hasBlocking = Array.isArray(blocking) && blocking.every((k) => typeof k === 'string')
    return {
      verdict: fresh.verdict, pullClass: fresh.pull_class, reason: fresh.reason, message: fresh.prep_gate.message,
      readinessReply: hasBlocking ? fresh : rest,
      ...(hasBlocking ? { blocking } : {}),
    }
  }
  if (!reply) {
    return chain.readinessError
      ? { verdict: 'errored', error: chain.readinessError, stage: chain.readinessErrorStage || 'review-host', attempts: chain.readinessAttempts || 2, params: chain.readinessParams }
      : null
  }
  return null
}

const POST_REPAIR_REASK_SCHEMA = {
  type: 'object',
  properties: {
    afterReadiness: REVIEW_SCHEMA.properties.readinessVerdict,
    afterError: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
  required: ['tldr'],
}

function postRepairReask(baton, params) {
  const file = paramsFileFor(trailDir, baton.id, 'post-repair-reask-params')
  const planPath = repoRelativeCitation(params.plan).replaceAll('\\', '/')
  return trackAgent('post-repair-reask', agent(
    `phase: readiness

Baton ${baton.id}: the first post-repair plan.readiness_verdict reply did not stand. Run the op once more; edit nothing.

${CLI_RESOLUTION_RULE}
Write this JSON to \`${file}\`, then run
\`coordinator-invoke plan.readiness_verdict --params-file ${file}\` as written, with no pipe, head or tail:

${JSON.stringify(params)}

Expected \`plan\`: \`${planPath}\`.
Return the op's reply verbatim as \`afterReadiness\`. If the op fails
(non-zero exit, no JSON reply, or an \`error\` envelope), omit it and put the run's output VERBATIM (stderr, else
stdout, prefixed \`exit <n>: \`) in \`afterError\`.
Run the op once only.
${REPO_ROOT_RULE}`,
    { agentType: 'coordinator:lean-editor', effort: 'low', label: `post-repair-reask:${baton.id}`, phase: 'Review', schema: POST_REPAIR_REASK_SCHEMA },
  ))
}

await Promise.all(
  chains
    .filter(Boolean)
    .map(async (chain) => {
      const standing = opStanding(chain)
      const repaired = prepGateById.get(chain.baton.id)
      if (!standing || !standing.dropClause || repaired.reasked || suppliedOp('prepGate', chain.baton.id, 'after')) return
      const base = chain.repairReadinessParams
      const left = Math.max(0, (base.coverage?.mechanicalFindings || 0) - (repaired.coverageRepaired || []).length)
      const params = base.coverage ? { ...base, coverage: { ...base.coverage, mechanicalFindings: left } } : base
      const result = await postRepairReask(chain.baton, params)
      prepGateById.set(chain.baton.id, {
        ...repaired,
        reasked: true,
        afterReadiness: result?.afterReadiness,
        afterError: result?.afterError,
        after: result?.afterReadiness?.prep_gate?.verdict ?? repaired.after,
      })
    }),
)

function findingCounts(chain, reply) {
  if (reply && Number.isInteger(reply.blocking_findings) && Number.isInteger(reply.advisory_findings)
    && reply.blocking_findings >= 0 && reply.advisory_findings >= 0) {
    return { blocking: reply.blocking_findings, advisory: reply.advisory_findings, source: 'op' }
  }
  let blocking = 0
  let advisory = 0
  for (const r of chain.reviews || []) {
    if (r.reviewer === PREMISE_REVIEWER || r.reviewer === PLAN_COVERAGE_REVIEWER) continue
    const n = r.findingCount || 1
    if (r.verdict === 'WARN') advisory += n
    else if (r.verdict !== 'APPROVED') blocking += n
  }
  const pRows = (chain.premise && chain.premise.rows) || []
  blocking += premiseBlockingRows(pRows, reply).length
  for (const k of (reply && Array.isArray(reply.blocking)) ? reply.blocking : []) {
    if (typeof k === 'string' && (k.startsWith('anchor-premise') || k.startsWith('anchor-premises-'))) blocking += 1
  }
  const cov = chain.coverage
  if (cov) {
    const judged = cov.judgmentFindings || 0
    if (cov.verdict === 'BLOCKED-SURFACE-TO-PM') blocking += judged || 1
    else advisory += judged
  }
  return { blocking, advisory, source: 'wave' }
}

function judgmentResolvable(chain, standing, counts) {
  if (!standing || standing.verdict !== 'judgment') return { ok: false, reason: 'the standing op verdict is not judgment' }
  if (!chain.plan || chain.plan.status === 'blocked' || !chain.plan.planPath) return { ok: false, reason: 'no authored plan to resolve' }
  if ((chain.reviews || []).some((r) => r.pivot)) return { ok: false, reason: 'a reviewer returned PIVOT' }
  const reply = standing.readinessReply ?? chain.readinessReply
  counts ??= findingCounts(chain, reply)
  if (counts.blocking > 0) return { ok: false, reason: `${counts.blocking} blocking finding(s) are not its` }
  const planReviews = (chain.reviews || []).filter((r) => r.reviewer !== PREMISE_REVIEWER && r.reviewer !== PLAN_COVERAGE_REVIEWER)
  const allOk = planReviews.length > 0 && planReviews.every((r) => r.verdict === 'APPROVED')
  if (((counts.source === 'op' && counts.advisory === 0) || (allOk && counts.advisory === 0)) && reply && (reply.mechanical_repairs || []).length === 0
    && reply.prep_gate && reply.prep_gate.verdict === 'PREPPED') {
    return { ok: false, cleared: true, reason: 'every reviewer ledger verified and every logged finding is applied — none owed' }
  }
  return { ok: true, reason: null }
}

function judgmentReaskParams(chain) {
  if (opStanding(chain)?.readinessReply) return chain.repairReadinessParams
  return {
    plan: chain.plan.planPath,
    coverage: chain.coverage ? coverageForOp(chain.coverage) : null,
    ...(chain.premise ? { premise: premiseForOp(chain.premise) } : {}),
    reviews: chain.opReviews || [],
  }
}

function judgmentResolve(baton, plan, trailDir, coverage, reviews, standing, reaskParams, premiseRan) {
  const warns = (reaskParams.reviews ?? reviews ?? []).filter((r) => String(r.verdict).toUpperCase() === 'WARN'
    && r.reviewer !== PLAN_COVERAGE_REVIEWER && (r.ledger || r.sidecarPath))
  const covBlock = coverage && coverage.sidecarPath
    ? `\nPlan-coverage sidecar: ${coverage.sidecarPath} (${coverage.judgmentFindings || 0} Judgment finding(s)). Resolve its Judgment findings in the plan; leave its Mechanical rows alone.\n`
    : ''
  const reviewBlock = warns.length
    ? `\nWARN reviewers' findings-ledger sidecars (resolve each row that is not applied and verified):\n${warns.map((r) => `  - ${r.reviewer}: ${r.ledger || r.sidecarPath}`).join('\n')}\n`
    : ''
  const coverageRule = coverage
    ? `\`coverage\` with \`mechanicalFindings\` set to 0 and \`judgmentFindings\` set to the number of coverage items you list in \`unresolved\` (its \`verdict\` stays as shown)`
    : '`coverage` as `null`, exactly as shown'
  const reaskRule = `Change it only so (the op trusts these inputs; dropping a review you did not settle makes the ready false): send ${coverageRule}; drop from \`reviews\` only a WARN review every one of whose
   uncleared ledger rows you list in \`resolved\`; leave \`premise\` and every other \`reviews\` entry
   as shown. A premise row the reason above lists as an "intended correction the resolver may take"
   (covered by the plan's \`corrects:\`/\`fixed_by\`) is yours to take: settle it in the plan and list
   it in \`resolved\`. It is not a blocking finding.`
  return trackAgent('judgment-resolve', agent(
    `Resolve the judgment findings still open on one reviewed plan, then re-ask the readiness op once.

Baton: ${baton.id} — "${baton.title}"
Plan: ${plan.planPath}

The readiness op answered \`judgment\` with this reason, verbatim:

    ${standing.reason}
${covBlock}${reviewBlock}
${CLI_RESOLUTION_RULE}
Judgment resolve (follow exactly): edit the plan in place to resolve each finding listed here; never
scaffold, move or rename it, touch nothing no finding names, and write no attribution (reviewer names,
finding numbers) into it. List each finding settled in \`resolved\`, each not settled with why in
\`unresolved\`, and each spine row id and frontmatter key you edited in \`touched\` (\`[]\` when none
carries a citation). Then write the JSON below to \`${paramsFileFor(trailDir, baton.id, 'reask-params')}\` with your write tool and run
\`coordinator-invoke plan.readiness_verdict --params-file ${paramsFileFor(trailDir, baton.id, 'reask-params')}\` ONCE, with no inline JSON on the command line. Record the reply's \`verdict\` as
\`afterVerdict\`, \`pull_class\` as \`afterPullClass\`, \`reason\` as \`afterReason\`, \`prep_gate.verdict\`
as \`afterPrepGate\`, and its \`blocking\` array verbatim as \`afterBlocking\` when present. If the op fails
(non-zero exit, no JSON reply, or an \`error\` envelope) run the identical command once more; if that
fails too, leave \`afterVerdict\` empty and put that run's output VERBATIM (stderr, else stdout,
prefixed \`exit <n>: \`) in \`afterError\`. Never resolve or re-ask a second time.

The params file of the one \`plan.readiness_verdict\` re-ask holds:

       ${JSON.stringify(reaskParams)}

${reaskRule}
${readyOpResolveStep(plan.planPath, premiseRan, paramsFileFor(trailDir, baton.id, 'ready-op-params'))}${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'judgment-resolve'))}`,
    { agentType: 'coordinator:lean-editor',
      effort: 'low',
      label: `judgment-resolve:${baton.id}`,
      phase: 'Review',
      schema: JUDGMENT_RESOLVE_SCHEMA,
    },
  ))
}

function judgmentResolveOwed(chain) {
  return judgmentResolvable(chain, opStanding(chain)).ok
}

const judgmentResolveById = new Map()
await Promise.all(
  chains
    .filter(Boolean)
    .filter(judgmentResolveOwed)
    .map(async (chain) => {
      const result = await judgmentResolve(
        chain.baton, chain.plan, trailDir, chain.coverage, chain.reviews, opStanding(chain), judgmentReaskParams(chain),
        Boolean(chain.premise),
      )
      if (result) judgmentResolveById.set(chain.baton.id, result)
    }),
)

function premiseRecheckOwed(chain, res) {
  return Boolean(chain.premise && res && res.afterVerdict
    && Array.isArray(res.touched) && res.touched.length > 0)
}

function premiseRecheck(baton, plan, trailDir, priorPremise, touched, reaskParams, res) {
  const prior = ((priorPremise && priorPremise.rows) || []).map((r) => ({
    class: r.questionClass, verdict: r.verdict, citation: r.citation,
  }))
  const coverageRule = reaskParams.coverage
    ? `\`coverage\` with \`mechanicalFindings\` set to 0 and \`judgmentFindings\` set to ${(res.unresolved || []).length} (the resolver's unresolved count; its \`verdict\` stays as shown)`
    : '`coverage` as `null`, exactly as shown'
  return trackAgent('premise-recheck', agent(
    `phase: premise-check

A plan-author pass just revised one plan. Re-judge the premise rows its edit touched, then re-ask the
readiness op ONCE over the rows that now stand.

Baton: ${baton.id} — "${baton.title}"
Plan: ${plan.planPath}

The resolver edited these spine rows and frontmatter keys: ${touched.join(', ')}.
It settled: ${(res.resolved || []).join('; ') || '(none)'}. It left unresolved: ${(res.unresolved || []).join('; ') || '(none)'}.

Prior premise rows, as the op was last shown them (class, verdict, citation):

${JSON.stringify(prior)}

${CLI_RESOLUTION_RULE}
Follow your § Plan-blitz wave passes /
Premise recheck. Class 4 on this host: \`${ARMING_CHECK_CLI} <instrument> --json\`.

${PREMISE_CHECK_CONTRACT}

${INSTRUMENT_CAN_REPORT_RED_CONTRACT}

The params file of its one \`plan.readiness_verdict\` re-ask (write it to \`${paramsFileFor(trailDir, baton.id, 'reask-params')}\` with your write tool; run \`coordinator-invoke plan.readiness_verdict --params-file\` on that path, no inline JSON) holds:

       ${JSON.stringify(reaskParams)}

Change \`reviews\` and \`coverage\` only so: send ${coverageRule}.
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, baton.id, 'premise-recheck'))}`,
    { agentType: 'coordinator:premise-checker',
      label: `premise-recheck:${baton.id}`,
      phase: 'Review',
      effort: 'low',
      schema: PREMISE_RECHECK_SCHEMA,
    },
  ))
}

const premiseRecheckById = new Map()
await Promise.all(
  chains
    .filter(Boolean)
    .filter((chain) => premiseRecheckOwed(chain, judgmentResolveById.get(chain.baton.id)))
    .map(async (chain) => {
      const res = judgmentResolveById.get(chain.baton.id)
      const result = await premiseRecheck(
        chain.baton, chain.plan, trailDir, chain.premise, res.touched, judgmentReaskParams(chain), res,
      )
      if (result) premiseRecheckById.set(chain.baton.id, result)
    }),
)

function standingPremise(chain) {
  const rc = premiseRecheckById.get(chain.baton.id)
  if (!chain.premise || !rc) return chain.premise || null
  return { ...chain.premise, rows: mergePremiseRows(chain.premise.rows, rc.rows, rc.retired) }
}

function standingReadiness(chain) {
  const standing = opStanding(chain)
  if (!standing) return standing
  const { readinessReply, ...base } = standing
  if (base.verdict !== 'judgment') return base
  const counts = findingCounts(chain, readinessReply ?? chain.readinessReply)
  const carried = {
    ...base,
    blockingFindings: counts.blocking,
    advisoryFindings: counts.advisory,
    findingCountSource: counts.source,
  }
  const gate = judgmentResolvable(chain, standing, counts)
  if (gate.cleared) {
    return {
      ...carried,
      verdict: 'ready',
      pullClass: 'none',
      reason: `${base.reason} [no resolver owed: ${gate.reason}]`,
      judgmentResolve: { state: 'not-attempted', reason: gate.reason },
    }
  }
  if (!gate.ok) return { ...carried, judgmentResolve: { state: 'not-attempted', reason: gate.reason } }
  const res = judgmentResolveById.get(chain.baton.id)
  if (!res) return { ...carried, judgmentResolve: { state: 'failed', cause: 'the resolver returned nothing' } }
  if (!res.afterVerdict && res.afterError) {
    return {
      verdict: 'errored', error: res.afterError, stage: 'judgment-resolve', attempts: 2,
      params: judgmentReaskParams(chain),
    }
  }
  const rc = premiseRecheckById.get(chain.baton.id)
  if (rc && !rc.afterVerdict && rc.afterError) {
    return {
      verdict: 'errored', error: rc.afterError, stage: 'premise-recheck', attempts: 2,
      params: { ...judgmentReaskParams(chain), premise: premiseForOp(standingPremise(chain)) },
    }
  }
  const ans = rc || res
  const unresolved = res.unresolved || []
  const gateHeld = ans.afterPrepGate === undefined || ans.afterPrepGate === 'PREPPED'
  if (unresolved.length === 0 && ans.afterVerdict === 'ready' && gateHeld) {
    const { blocking: _staleSet, ...carriedNoSet } = carried
    return {
      ...carriedNoSet,
      ...(Array.isArray(ans.afterBlocking) ? { blocking: ans.afterBlocking } : {}),
      verdict: 'ready',
      pullClass: ans.afterPullClass || 'none',
      reason: `${base.reason} [resolved: one plan-author pass settled ${(res.resolved || []).length} finding(s); the op re-ask answered ready${rc ? ' over re-checked premise rows' : ''}]`,
      judgmentResolve: { state: 'resolved', resolved: res.resolved || [] },
    }
  }
  const cause = unresolved.length
    ? `the resolver left ${unresolved.length} finding(s) unresolved`
    : !gateHeld && ans.afterVerdict === 'ready'
      ? `the op re-ask answered ready but plan.prep_gate was ${ans.afterPrepGate}`
      : `the op re-ask answered ${ans.afterVerdict || 'nothing'}${ans.afterReason ? `: ${ans.afterReason}` : ''}`
  const { blocking: _firstSet, ...unset } = carried
  const standingSet = ans.afterVerdict
    ? (Array.isArray(ans.afterBlocking) ? { blocking: ans.afterBlocking } : {})
    : (Array.isArray(_firstSet) ? { blocking: _firstSet } : {})
  return { ...unset, ...standingSet, judgmentResolve: { state: 'failed', cause, unresolved } }
}

function readyOpFields(src) {
  if (!READY_OP) return {}
  if (src && src.readyOpReply !== undefined) return { readyOpReply: src.readyOpReply }
  return { readyOpError: (src && src.readyOpError) || 'ready op did not run on the leg that made the ready call' }
}

const fireChains = chains.filter(Boolean)
const standingById = new Map(fireChains.map((c) => [c.baton.id, standingReadiness(c)]))

function readinessOpLine(chain) {
  const standing = standingById.get(chain.baton.id)
  const reply = chain.readinessReply
  const firstLine = (text) => String(text || '').split('\n')[0]
  const blocked = (chain.reviews || []).filter((r) => r && r.verdict === 'BLOCKED').map((r) => r.reviewer)
  const noReply = blocked.length ? `no usable reply: ${blocked.join(', ')} BLOCKED; resolve its ledger findings` : 'no usable reply'
  const op = standing && standing.verdict === 'errored'
    ? `errored after ${standing.attempts} attempt(s) (${standing.stage}): ${firstLine(standing.error)}`
    : reply
    ? `${reply.verdict}/${reply.pull_class}${standing?.readinessReply
      ? ` -> ${standing.verdict}/${standing.pullClass} after repair`
      : !standing && chain.repairReadinessParams ? ' -> no usable post-repair reply' : ''}`
    : standing ? `${standing.verdict}/${standing.pullClass} after repair` : noReply
  const enricher = !chain.plan || chain.plan.status === 'blocked' || !chain.plan.planPath
    ? 'n/a (no plan)'
    : enricherOwed(reply)
      ? `spawned (${reply ? `${reply.mechanical_repairs.length} mechanical repair(s)` : noReply})`
      : `skipped (${reply.verdict}, no mechanical repairs)`
  const jr = standing && standing.judgmentResolve
  const resolver = !jr
    ? ''
    : jr.state === 'resolved'
      ? '; judgment resolver spawned: ready'
      : jr.state === 'failed'
        ? `; judgment resolver spawned: failed: ${firstLine(jr.cause)}`
        : `; judgment resolver not attempted: ${firstLine(jr.reason)}`
  return `${op}; prep-gate enricher ${enricher}${resolver}`
}

function prepGateLine(batonId) {
  const r = prepGateById.get(batonId)
  if (!r) return null
  const repaired = (r.repaired || []).length ? ` repaired: ${r.repaired.join('; ')}` : ''
  const covRepaired = (r.coverageRepaired || []).length ? ` coverageRepaired: ${r.coverageRepaired.join('; ')}` : ''
  const report = r.after !== 'PREPPED' && r.gateReport ? `\n      gate report: ${r.gateReport}` : ''
  return `${r.before} -> ${r.after}${repaired}${covRepaired}${report}`
}

// Phase 6 — the per-baton trail.
const trailById = new Map(fireChains.map((chain) => {
    const { decision, baton, plan, reviews, premiseCheckVerdict, checkersSkipped, substitutions } = chain
    const verdicts = reviews.map((r) => `${r.reviewer}=${r.verdict}`).join(', ') || 'none ran'
    const premiseCheckLine = premiseCheckVerdict
      ? `${premiseCheckVerdict.verdict}${premiseCheckVerdict.citationsChecked === 0 ? ' (0 citations: UNATTEMPTED)' : ''}${(premiseCheckVerdict.blockingCitations || []).length ? ` blocking: ${premiseCheckVerdict.blockingCitations.join('; ')}` : ''}${premiseCheckVerdict.pivotCandidates ? ` pivot candidates (a reviewer's call, not a route): ${premiseCheckVerdict.pivotCandidates}` : ''}`
      : checkersSkipped
        ? `skipped: ${decision.tshirt} below L — the premise check fires at L and above only; citations UNCHECKED, not clean`
        : 'DID NOT RUN — no premise-check verdict reached the trail for this baton'
    const pivots = reviews.filter((r) => r.pivot)
    const blockers = reviews.filter((r) => r.verdict === 'BLOCKED')
    const mixed = pivots.length && reviews.length > pivots.length
      ? `\n      MIXED SET: ${pivots.map((r) => r.reviewer).join(', ')} pivoted; `
        + `${reviews.filter((r) => !r.pivot).map((r) => `${r.reviewer}=${r.verdict}`).join(', ')} did not. `
        + `Both survive — the pivot decides the ROUTE, the rest are the replan's inputs.`
      : ''
    const aliases = reviews.filter((r) => r.aliased)
    return [baton.id, `  - ${baton.id} "${baton.title}" [${decision.tshirt}, ${decision.route}]
      plan: ${plan ? plan.planPath : '(not written)'}${plan && plan.status === 'blocked' ? ` — BLOCKED: ${plan.blockedReason}` : ''}${plan && plan.planPathCorrected ? `\n      planPath CORRECTED: planner returned ${plan.planPathCorrected} (a trail sidecar); the baton's plan path stood` : ''}${substitutions && substitutions.length ? `\n      reviewer substitution: ${substitutions.join('; ')}  <-- the plan was NOT reviewed by whom the em named` : ''}${chain.reviewNote ? `\n      review path: ${chain.reviewNote}` : ''}${chain.chattyWave ? '\n      review path: one chatty wave (concurrent reviewers; a dedicated host ran the readiness op)' : ''}${chain.parallelWave ? '\n      review path: one parallel wave (each reviewer applied its own findings), a post-wave ledger verify, a dedicated host ran the readiness op' : ''}
      premise-check: ${premiseCheckLine}
      reviews: ${verdicts}${pivots.length ? `  <-- PIVOT (${pivots.map((r) => r.reviewer).join(', ')})` : ''}${blockers.length && !pivots.length ? `  <-- BLOCKED, held by ${blockers.map((r) => r.heldBy || 'unnamed').join(', ')}` : ''}${mixed}${aliases.length ? `\n      alias resolved: ${aliases.map((r) => `${r.reviewer}: ${r.aliased}`).join('; ')}` : ''}
      ${reviews.map((r) => `sidecar: ${r.sidecarPath}${r.premiseFailure ? ` premise-failure: ${r.premiseFailure}` : ''}${r.alternativesConsidered ? ` alternatives: ${r.alternativesConsidered}` : ''}`).join('\n      ')}
      premise rows: ${premiseLines(standingPremise(chain)).split('\n').join('\n      ')}
      readiness op: ${readinessOpLine(chain)}${chain.readyOpError ? `\n      readyOp error: ${chain.readyOpError}` : ''}${chain.readyOpDishonoured ? '\n      readyOp ran on a dishonoured reply' : ''}
      findings ledgers: ${ledgerLine(plan, reviews)}${prepGateLine(baton.id) ? `\n      prep gate (after reviewers, one revise-in-place loop): ${prepGateLine(baton.id)}` : ''}`]
}))

// HOST AVAILABILITY is never a pull reason and is not reconciled here: this script has
// no filesystem primitive to read a plan's `external_gate`, and every reconciliation below makes a
// verdict STRICTER. The op decides it from the plan (THE-BOX-THE-WAVE-RAN-ON-IS-NOT-THE-BOX-THE-PLAN-RUNS-ON).
function pivotReplanBrief(reviews) {
  return `Reconciled from the review set.\n`
    + reviews
      .map((r) => `${r.reviewer} [${r.verdict}]: ${r.premiseFailure
        || (Array.isArray(r.blockingCitations) && r.blockingCitations.length ? `blocking: ${r.blockingCitations.join('; ')}` : '')
        || `${r.findingCount || 0} finding(s), see ${r.sidecarPath}`}${r.alternativesConsidered ? ` | alternatives: ${r.alternativesConsidered}` : ''}`)
      .join('\n')
}

function opVerdictFor(chain) {
  const { baton, plan, reviews } = chain
  const base = { batonId: baton.id }
  if (!plan || plan.status === 'blocked') {
    return {
      ...base,
      verdict: 'pulled',
      reason: plan ? (plan.blockedReason || 'the planner returned blocked') : 'the planner returned no plan',
    }
  }
  const pivots = reviews.filter((r) => r.pivot)
  if (pivots.length) {
    const who = pivots.map((r) => r.reviewer).join(', ')
    return { ...base, verdict: 'replan', reason: `${who} returned PIVOT`, replanBrief: pivotReplanBrief(reviews) + (chain.chattyWave ? '\nThe plan is peer-edited: concurrent reviewers may have edited it before the PIVOT landed.' : '') }
  }
  const blockers = reviews.filter((r) => r && r.verdict === 'BLOCKED')
  const blockerNote = blockers.length
    ? `reviewer(s) ${blockers.map((r) => `${r.reviewer}${r.sidecarPath ? ` (ledger ${r.sidecarPath})` : ''}`).join(', ')} returned BLOCKED; to clear it, resolve the BLOCKED findings in the ledger(s), then re-fire.`
    : ''
  const standing = standingById.get(baton.id)
  if (standing && standing.verdict === 'errored') {
    return {
      ...base,
      verdict: 'errored',
      reason: standing.dropClause
        ? `the post-repair plan.readiness_verdict reply did not stand (${standing.dropClause}); review set kept`
        : 'plan.readiness_verdict failed after one in-wave retry; the review set is preserved',
      opError: capOpError(blockerNote ? `${blockerNote} ${standing.error}` : standing.error),
      opErrorStage: standing.stage,
      readinessAttempts: standing.attempts,
      readinessParams: standing.params,
      ...(chain.readinessDropped ? { droppedReply: chain.readinessDropped } : {}),
    }
  }
  if (!standing) {
    const repairParams = chain.repairReadinessParams
    if (repairParams || (chain.readinessParams && !chain.readinessReply)) {
      return {
        ...base,
        verdict: 'errored',
        reason: `no usable ${repairParams ? 'post-repair ' : ''}plan.readiness_verdict reply stood; review set kept`,
        opError: blockerNote || `no honoured ${repairParams ? 'post-repair ' : ''}plan.readiness_verdict reply stood. To clear it, run \`coordinator-invoke plan.readiness_verdict\` with readinessParams, then re-fire.`,
        opErrorStage: 'no-usable-reply',
        readinessAttempts: chain.readinessAttempts || 1,
        readinessParams: repairParams || chain.readinessParams,
      }
    }
    return { ...base, verdict: 'pulled', pullClass: 'unusable', reason: 'no usable plan.readiness_verdict reply stood' }
  }
  if (standing.verdict === 'ready') {
    const unrepaired = chain.readinessReply && chain.readinessReply.mechanical_repairs.length === 0
      && !prepGateById.has(baton.id)
    const resolverFinal = standing.judgmentResolve && standing.judgmentResolve.state === 'resolved'
      && !premiseRecheckById.has(baton.id)
    const readyOpSource = resolverFinal
      ? judgmentResolveById.get(baton.id)
      : (unrepaired ? chain : prepGateById.get(baton.id))
    return {
      ...base, verdict: 'ready', reason: standing.reason, pullClass: standing.pullClass,
      ...(standing.judgmentResolve ? { judgmentResolve: standing.judgmentResolve } : {}),
      ...readyOpFields(readyOpSource),
    }
  }
  if (standing.verdict === 'judgment') {
    const blocking = standing.blockingFindings || 0
    const advisory = standing.advisoryFindings || 0
    return {
      ...base,
      verdict: 'pulled',
      reason: `${blocking} blocking, ${advisory} advisory: ${standing.reason}`,
      pullClass: standing.pullClass,
      blockingFindings: blocking,
      advisoryFindings: advisory,
      findingCountSource: standing.findingCountSource || 'wave',
      ...(Array.isArray(standing.blocking) ? { blocking: standing.blocking } : {}),
      judgmentResolve: standing.judgmentResolve || { state: 'not-attempted', reason: 'no resolver state reached the verdict' },
    }
  }
  return {
    ...base,
    verdict: 'pulled',
    reason: standing.reason,
    pullClass: standing.pullClass,
    ...(Array.isArray(standing.blocking) ? { blocking: standing.blocking } : {}),
    ...(standing.verdict === 'pulled' ? { prepGateReport: standing.message || null } : {}),
  }
}

// WAVE RESULT
const routeById = new Map(decisions.map((d) => [d.batonId, d.route]))
const reviewsById = new Map(chains.filter(Boolean).map(({ baton, reviews }) => [baton.id, reviews]))
const premiseById = new Map(
  chains.filter(Boolean).map((chain) => [chain.baton.id, standingPremise(chain)]),
)
const reviewedById = new Map(
  chains.filter(Boolean).map(({ baton, plan, reviews }) => [baton.id, {
    ran: (reviews || []).some((r) => r.reviewer !== PREMISE_REVIEWER),
    planWritten: Boolean(plan && plan.status !== 'blocked'),
  }]),
)

const planPathById = new Map(
  chains
    .filter(Boolean)
    .map(({ baton, plan }) => [baton.id, (plan && plan.planPath) || baton.planPath || null])
    .filter(([, p]) => p),
)

const coverageById = new Map(fireChains.map((c) => [c.baton.id, coverageForOp(c.coverage)]))
const opReviewsById = new Map(fireChains.map((c) => [c.baton.id, opStanding(c)?.readinessReply ? c.repairReadinessParams.reviews : (c.opReviews || [])]))

const notReady = ({ readyOpReply, ...rest }) => rest

const verdicts = fireChains
  .map(opVerdictFor)
  .map((v) => {
  const reviews = reviewsById.get(v.batonId) || []
  const entry = {
    ...v,
    route: routeById.get(v.batonId) || null,
    trail: trailById.get(v.batonId) || null,
    planPath: repoRelativeCitation(planPathById.get(v.batonId)) || null,
    reviewVerdicts: reviews.map((r) => ({ reviewer: r.reviewer, verdict: r.verdict })),
    coverage: coverageById.get(v.batonId) || null,
    reviews: opReviewsById.get(v.batonId) || [],
    premise: premiseForOp(premiseById.get(v.batonId)),
  }
  // SPINE, reconciled mechanically: a plan with no `plan-tasks` block declares no schedulable
  // work. Measured: an 869-line plan with zero fenced blocks passed every gate and was refused
  // a ceremony later with SPINE/spine-absent; the premise pass reports it, here it pulls.
  const premiseRow = premiseById.get(v.batonId)
  if (premiseRow && premiseRow.spinePresent === false && entry.verdict === 'ready') {
    return {
      ...notReady(entry),
      verdict: 'pulled',
      spineOverride:
        'The op verdict was ready; the premise check reported plan-spine-check NO-SPINE for this plan. '
        + 'Reconciled to pulled. VERIFY BEFORE ACTING ON IT: re-run plan-spine-check against the '
        + 'plan, and if it reports VALID this override is wrong and the op verdict stood.',
      spinePresentSource: premiseRow.sidecarPath || null,
      reason: `${entry.reason} [reconciled: premise check reported no plan-tasks spine — nothing to schedule]`,
    }
  }

  // REVIEW, reconciled mechanically: a missing review pass is INDISTINGUISHABLE AT THE RETURN from
  // a review that ran and found nothing; `planWritten` tells the two apart.
  const reviewRow = reviewedById.get(v.batonId)
  if (reviewRow && reviewRow.planWritten && entry.verdict === 'ready' && !reviewRow.ran) {
    return {
      ...notReady(entry),
      verdict: 'pulled',
      reviewOverride:
        'The op verdict was ready; the plan was written and no reviewer ran over it, so no finding is '
        + 'known to have been applied. Reconciled to pulled.',
      reason: `${entry.reason} [reconciled: no reviewer ran over a plan that exists]`,
    }
  }

  const prepRow = prepGateById.get(v.batonId)
  if (prepRow && prepRow.after !== 'PREPPED' && entry.verdict === 'ready') {
    return {
      ...notReady(entry),
      verdict: 'pulled',
      prepGateOverride:
        `The op verdict was ready; plan.prep_gate was ${prepRow.before} before and ${prepRow.after} after `
        + 'the one revise-in-place loop. Reconciled to pulled.',
      prepGateReport: prepRow.gateReport || null,
      reason: `${entry.reason} [reconciled: prep gate ${prepRow.after} after revise — ${prepRow.gateReport || 'no report'}]`,
    }
  }

  return entry
})

// Phase 7 — Adjudicate: one sonnet call rules every PM-bound entry.
const ADJUDICATOR = 'coordinator:lean-editor'

const IRREVERSIBLE_GATE = /\b(merge[ds]? (to|into) main|push(ed|ing)? to main|force-push|publish(ed|ing)?|release|cross-repo commit|branch deletion|history rewrite|rewrite history)\b/i

const ADJUDICATION_BATCH_SCHEMA = {
  type: 'object',
  required: ['rulings', 'sidecarPath', 'tldr'],
  properties: {
    rulings: { type: 'array', items: ADJUDICATION_SCHEMA },
    sidecarPath: { type: 'string' },
    tldr: RETURN_TLDR_SCHEMA,
  },
}

async function adjudicateAll(pmBound) {
  if (!pmBound.length) return new Map()
  const matters = pmBound.map(({ entry, kind }) => {
    const baton = batonFor(entry)
    const question = entry.surfacedQuestion || entry.rationale || entry.reason || '(no question stated)'
    return `- Baton: ${entry.batonId}${baton ? ` — "${baton.title}" (${baton.path})` : ''}
  Route: ${entry.route}   Size: ${entry.tshirt}   Surfaced as: ${kind}
  Question: ${question}
  Blitz-em rationale: ${entry.rationale || '(none)'}`
  }).join('\n')
  let rulings = []
  let error = null
  try {
    const v = await trackAgent('adjudicator:wave', agent(
      `phase: adjudicate

You are the PM's delegate for this plan-blitz wave's PM-bound matters. Nobody escalates to the
human here. Rule each one; do not re-ask it. Keep it brief: read only what a matter cites.

${matters}

For each matter:
  1. Decide the question with what is on disk.
  2. Write one line on the baton record: \`pm_ruling: "apm (PM-delegated) <your ruling>"\`.
  3. Return a rulings[] entry with its batonId, verdict 'ruled' and pmOnly false.

A matter that needs a plan of its own to answer is plan-weight: rule "spin out as its own baton"
and do not work it here. Return pmOnly true (verdict 'pm-only', with pmOnlyGround) ONLY when the
matter is important AND urgent AND has no clear right answer, or needs an external or irreversible
act (merge, publish, push to main, a project EM's cross-repo assent). Being unsure is not a ground.
${NO_EXECUTION_RULE}
${REPO_ROOT_RULE}
${MID_RUN_DIRECTION_RULE}
${TRAIL_RULE(sidecarFor(trailDir, `wave-${waveIndex}`, 'pm-adjudication'))}`,
      { agentType: 'coordinator:lean-editor',
        effort: 'low',
        label: 'adjudicate:wave',
        phase: 'Adjudicate',
        schema: ADJUDICATION_BATCH_SCHEMA,
      },
    ))
    rulings = (v && Array.isArray(v.rulings)) ? v.rulings : []
  } catch (err) {
    error = String((err && (err.message || err.error)) || err).slice(0, 500)
  }
  const byId = new Map(rulings.map((r) => [r.batonId, r]))
  return new Map(pmBound.map(({ entry }) => [entry.batonId, {
    agentType: ADJUDICATOR,
    verdict: byId.get(entry.batonId) || null,
    error: byId.has(entry.batonId) ? null : (error || 'no ruling returned for this baton'),
  }]))
}

function settleAdjudication(entry, outcome) {
  const v = outcome.verdict
  const text = [entry.surfacedQuestion, entry.rationale, entry.reason, v && v.ruling].join(' ')
  const gated = IRREVERSIBLE_GATE.test(text)
  const pmOnly = !v || v.pmOnly === true || gated
  return {
    ...entry,
    adjudication: {
      adjudicator: outcome.agentType,
      verdict: v ? v.verdict : 'unavailable',
      ...(!v && outcome.error ? { error: outcome.error } : {}),
      pmOnly,
      ...(v && v.pmOnlyGround ? { pmOnlyGround: v.pmOnlyGround } : {}),
      ...(gated && !(v && v.pmOnly === true) ? { pmOnlyGround: 'external-or-irreversible' } : {}),
      ruling: v ? v.ruling : null,
      sidecarPath: v ? v.sidecarPath : null,
    },
  }
}

const pmBound = [
  ...surfacedToPm.map((d) => ({ entry: d, kind: 'surfacedToPm' })),
  ...routedElsewhere.filter((r) => r.route === 'pm-decision').map((r) => ({ entry: r, kind: 'routedElsewhere' })),
]
const outcomes = await adjudicateAll(pmBound)
const settled = pmBound.map(({ entry, kind }) => ({
  kind,
  entry: settleAdjudication(entry, outcomes.get(entry.batonId)),
}))
const settledIds = new Set(settled.map((x) => x.entry.batonId))
const residueSurfacedToPm = settled.filter((x) => x.entry.adjudication.pmOnly).map((x) => x.entry)
const adjudicated = settled.filter((x) => !x.entry.adjudication.pmOnly).map((x) => x.entry)
const residueRoutedElsewhere = routedElsewhere.filter((r) => !settledIds.has(r.batonId))

return {
  waveIndex,
  trailDir,
  ...(parsedArgs.engineRef ? { engineRef: parsedArgs.engineRef } : {}),
  ...(agentIncidents.length
    ? {
      completed: false,
      agentErrors: agentIncidents.length,
      incompleteReason:
        `${agentIncidents.length} agent(s) did not complete: `
        + agentIncidents.map((i) => `${i.role} (${i.kind})`).join(', ')
        + '. Every lane below is a PARTIAL result, and a verdict in it may have been reached '
        + 'without the pass that would have changed it — an integration that never ran reads '
        + 'exactly like an integration that found nothing. Re-run or resume before landing.',
      agentIncidents,
    }
    : {}),
  ...(advisoryIncidents.length ? { advisoryIncidents } : {}),
  trailSlotDir: `${trailDir}/${waveSlot}`,
  ready: verdicts.filter((v) => v.verdict === 'ready'),
  pulled: verdicts.filter((v) => v.verdict === 'pulled'),
  replan: verdicts.filter((v) => v.verdict === 'replan'),
  errored: verdicts.filter((v) => v.verdict === 'errored'),
  surfacedToPm: residueSurfacedToPm,
  adjudicated,
  duplicateDecisions,
  sizingObjectAbsences: decisions
    .filter((d) => d && !d.sizingObject && PLANNABLE_ROUTES.has(String(d.route)))
    .map((d) => ({
      batonId: d.batonId,
      route: d.route,
      reason: d.sizingObjectAbsence || '(NOT STATED — the em returned a bare null on a plannable '
        + 'route, so it is unknown whether no sizing was owed or a scaffold was refused)',
    })),
  dispatched: [],
  xsRuns,
  routedElsewhere: residueRoutedElsewhere,
  unreachableSidecars,
  divergentSidecars: divergentSidecarHolders(),
  ...(SINGLE_MODE
    ? {
      digest: planDigest({
        verdict: (verdicts[0] && verdicts[0].verdict) || 'surfaced',
        reviews: reviewsById.get(batons[0].id) || [],
        premiseCheckVerdict: resolveVerdict(
          premiseAsReview(
            batons[0], premiseById.get(batons[0].id),
            (fireChains.find((c) => c.baton.id === batons[0].id) || {}).readinessReply,
          ) || {},
        ),
        surfacedQuestion:
          (surfacedToPm.find((d) => d.batonId === batons[0].id) || {}).surfacedQuestion || null,
        planPath: planPathById.get(batons[0].id) || null,
        deliverableId: batons[0].deliverableId || null,
        exitCriterionStatement: batons[0].exitCriterion || null,
        sizingObject: batons[0].sizingObject || null,
        batonId: batons[0].id,
        opError: (verdicts[0] && verdicts[0].opError) || null,
      }),
    }
    : {}),
}
