---
deliverable_id: dlv-artifact-replay
---
# Artifact outputs: an artifact-only row, a sibling destination, a mismatched authority, an empty row

## Tasks

```yaml plan-tasks
- id: A1
  title: write the report to the Desktop
  change_kind: verification
  surface: reports/report.html
  writes: []
  artifact_outputs:
    - produce: run_dir:out/report.html
      deliver_to: desktop:reports/report.html
      authority:
        sizing: state/sizings/s.yaml
        row: R1
        quote: report on my Desktop
        destination: desktop:reports/report.html
  agent_type: coordinator:executor
  body: |
    Produce the HTML report.
- id: S1
  title: write the report beside the authorised file
  change_kind: verification
  surface: reports/report.html
  writes: []
  artifact_outputs:
    - produce: run_dir:out/report.html
      deliver_to: desktop:reports/sibling.html
      authority:
        sizing: state/sizings/s.yaml
        row: R1
        quote: report on my Desktop
        destination: desktop:reports/report.html
  agent_type: coordinator:executor
  body: |
    Produce the HTML report.
- id: M1
  title: cite a quote the PM row does not carry
  change_kind: verification
  surface: reports/report.html
  writes: []
  artifact_outputs:
    - produce: run_dir:out/report.html
      deliver_to: desktop:reports/report.html
      authority:
        sizing: state/sizings/s.yaml
        row: R1
        quote: files in my Documents
        destination: desktop:reports/report.html
  agent_type: coordinator:executor
  body: |
    Produce the HTML report.
- id: T1
  title: tracked write beside the report
  change_kind: verification
  surface: reports/report.html
  writes:
    - docs/t1.md
  artifact_outputs:
    - produce: run_dir:out/report.html
      deliver_to: desktop:reports/report.html
      authority:
        sizing: state/sizings/s.yaml
        row: R1
        quote: report on my Desktop
        destination: desktop:reports/report.html
  agent_type: coordinator:executor
  body: |
    Write the note and the report.
- id: E1
  title: an empty row
  change_kind: verification
  surface: reports/report.html
  writes: []
  agent_type: coordinator:executor
  body: |
    Nothing to write.
```
