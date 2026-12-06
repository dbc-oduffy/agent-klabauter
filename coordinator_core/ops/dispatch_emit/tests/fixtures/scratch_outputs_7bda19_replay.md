---
deliverable_id: dlv-scratch-replay-7bda19
---
# 7bda19 C0 shape: a writes: [] evidence row with scratch outputs

## Tasks

```yaml plan-tasks
- id: C0
  title: replay the hook and retain replay inputs and metrics
  change_kind: verification
  surface: coordinator_core/ops/dispatch_emit/emit.py
  writes: []
  scratch_outputs:
    - run_dir:replay/inputs.json
    - scratch_root:7bda19/metrics.json
  agent_type: coordinator:executor
  body: |
    Replay the hook and retain the replay inputs and metrics for the next row.
- id: C1
  title: implement the fix
  change_kind: code-edit
  surface: coordinator_core/ops/dispatch_emit/emit.py
  writes:
    - coordinator_core/ops/dispatch_emit/emit.py
  depends_on:
    - chunk: C0
      gate_kind: output-consumption-runtime
      note: consumes the replay evidence
  agent_type: coordinator:executor
  body: |
    Implement the fix the replay evidence points at.
```
