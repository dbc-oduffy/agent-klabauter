export const meta = { name: 'budget-probe-child', description: 'Run two agents in parallel' };
await parallel([
  () => agent('Reply with the single word: left', { label: 'probe-left' }),
  () => agent('Reply with the single word: right', { label: 'probe-right' }),
]);
return { spent: budget.spent() };
