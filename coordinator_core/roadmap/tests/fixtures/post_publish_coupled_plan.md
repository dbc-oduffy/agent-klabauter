- id: C1
  title: Admit the landing rows
  body: Change the admission predicate and pin it with a failing-first test.
  change_kind: code-edit
  surface: coordinator_core/roadmap/prep_gate.py
  writes: [coordinator_core/roadmap/prep_gate.py]
  queue_scope: project
  disposition: open
  depends_on:
    - chunk: C5
      gate_kind: output-consumption-runtime
      note: needs the installed witness
- id: C5
  title: Installed witness after publish
  body: After publish, record the installed witness for the landed rows.
  change_kind: verification
  surface: coordinator_core/roadmap/prep_gate.py
  writes: []
  em_run: true
  queue_scope: project
  disposition: open
