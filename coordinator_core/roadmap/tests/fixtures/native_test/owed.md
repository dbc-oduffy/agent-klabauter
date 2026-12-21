---
title: fixture
status: draft
created: 2026-12-20
author: fixture-session
census: []
capabilities: []
prime_exit_criterion:
  statement: "`coordinator-invoke plan.stamp` lands the four fields; `python -m pytest coordinator_core/roadmap/tests/test_prep_gate.py` passes"
  derived_from: state/sizings/2026-09-07-fixture.yaml
---

# Fixture

A plan that writes only C++ and owes its native check to the EM.

## Tasks

```yaml plan-tasks
- id: C1
  title: Add the widget
  body: Add the Widget class.
  change_kind: code-edit
  surface: coordinator_core/roadmap/Widget.cpp
  writes: [coordinator_core/roadmap/Widget.cpp]
  queue_scope: project
  disposition: open
- id: C2
  title: Run the widget automation tests
  body: The EM runs the named automation test in the editor and records the report.
  change_kind: verification
  surface: coordinator_core/roadmap/Widget.cpp
  writes: []
  performer: em
  disposition: open
  test_criterion:
    kind: ue-automation
    tests: [Project.Widget.Spawns]
```
