---
title: fixture real deferral
status: draft
created: 2026-09-07
author: fixture-session
census: []
capabilities: []
prime_exit_criterion:
  statement: "`coordinator-invoke plan.prep_gate` reports per class; `python -m pytest coordinator_core/roadmap/tests/test_prep_gate.py` passes"
  derived_from: state/sizings/2026-09-07-fixture.yaml
---

# Fixture: a plan that genuinely defers an issued ruling

Whether 2026-11-21-pending-pm-ruling-is-not-a-state applies here is pending a PM ruling?

## Tasks

```yaml plan-tasks
- id: A1
  title: Do the work
  body: Change the admission predicate and pin it with a failing-first test.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
```
