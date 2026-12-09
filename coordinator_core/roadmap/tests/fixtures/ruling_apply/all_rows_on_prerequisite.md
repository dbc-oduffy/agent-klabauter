---
title: fixture all rows on prerequisite
status: draft
created: 2026-09-07
author: fixture-session
census: []
capabilities: []
prime_exit_criterion:
  statement: "`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest coordinator_core/roadmap/tests/test_prep_gate.py` passes"
  derived_from: state/sizings/2026-09-07-fixture.yaml
---

# Fixture: every row hangs on one live-build prerequisite

## Tasks

```yaml plan-tasks
- id: C0
  title: Live pre-rollout build
  body: The EM runs the live pre-rollout build.
  change_kind: verification
  surface: coordinator_core/roadmap/prep_gate.py
  writes: []
  em_run: true
  performer: em
  queue_scope: project
  disposition: open
- id: C1
  title: Record the ruling
  body: Record 2026-11-21-pending-pm-ruling-is-not-a-state in config.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
  depends_on:
    - chunk: C0
      gate_kind: output-consumption-runtime
      note: needs the live build
- id: C2
  title: Update the docs
  body: Document the recorded ruling.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
      note: documents what C1 records
```
