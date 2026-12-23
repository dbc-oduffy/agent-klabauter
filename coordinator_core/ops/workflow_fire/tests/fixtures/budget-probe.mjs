export const meta = { name: 'budget-probe', description: 'Report the headless runner spend across root and child agents' };
const before = budget.spent();
log(`budget before=${before}`);
await agent('Reply with the single word: ready', { label: 'probe-root' });
const afterRoot = budget.spent();
const child = await workflow({ scriptPath: 'coordinator_core/ops/workflow_fire/tests/fixtures/budget-probe-child.mjs' });
const spent = budget.spent();
log(`budget spent=${spent}`);
return { backend: engineOp.fireBackend, total: budget.total, before, afterRoot, spent, childSpent: child.spent };
