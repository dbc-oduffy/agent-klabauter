---
title: fixture ruling apply
status: draft
created: 2026-09-07
author: fixture-session
census: []
capabilities: []
prime_exit_criterion:
  statement: "`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest coordinator_core/roadmap/tests/test_prep_gate.py` passes"
  derived_from: state/sizings/2026-09-07-fixture.yaml
---

# Fixture: record an issued ruling, gate its placement

## Tasks

```yaml plan-tasks
- id: A1
  title: Record the ruling in the config that encodes it
  traces_to_brief: "apply 2026-11-21-pending-pm-ruling-is-not-a-state"
  body: |
    Record the ruling in config per 2026-11-21-pending-pm-ruling-is-not-a-state and pin it with a failing-first test.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
- id: P1
  title: Physical placement of the ruled change
  traces_to_brief: "2026-11-21-pending-pm-ruling-is-not-a-state"
  body: |
    The live placement waits for the PM to decide? 2026-11-21-pending-pm-ruling-is-not-a-state
  change_kind: verification
  surface: coordinator_core/roadmap/prep_gate.py
  writes: []
  em_run: true
  performer: em
  queue_scope: project
  disposition: open
```
