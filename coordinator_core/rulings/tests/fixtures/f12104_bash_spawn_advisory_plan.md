---
title: "Bash spawn advisories log only, inject nothing"
created: 2026-12-11
author: Machine-a codex native skill discovery recovery (7f441137-d197-47b2-9b8f-5740218c6b21)
status: draft
scope_mode: spec-dispatch
branch: "example-operator/machine-a/landing-2026-12-11"
plan_id: "pln-bash-spawn-advisories-log-only-758fe6"
deliverable_id: "dlv-make-non-blocking-bash-spawn-advisory-230ca8"
initiative: null  # FK to state/initiatives/<id>.yaml; null when no named initiative
sizing_object: "state/sizings/2026-12/2026-12-11-053a3e-1-bash-spawn-advisory.yaml"
pm_brief: {source: baton-originating-ask, ref: "state/sizings/2026-12/2026-12-11-053a3e-1-bash-spawn-advisory.yaml"}
register_claims:
  sizing: "state/sizings/2026-12/2026-12-11-053a3e-1-bash-spawn-advisory.yaml"
  rows: ["R1"]
  pins: {"R1": "sha256:7df8c1ff38225602655de9f23f45ebc489236be1e973e791cb3f130d4aba4517"}
prime_exit_criterion:
  statement: >-
    A non-denied Bash call through bash_guards yields no additionalContext while real denies still deny,
    and tests covering touched files pass; entry point: `python -m coordinator_core.bash_guards.dispatch`
    fed a PreToolUse Bash envelope on stdin; runnable check: `python -m pytest coordinator_core/bash_guards/tests -q`.
  derived_from: "state/sizings/2026-12/2026-12-11-053a3e-1-bash-spawn-advisory.yaml"
census:
  - question: How many bash_guards source sites build the BASH-SPAWN ADVISORY text?
    command: grep -c -F "BASH-SPAWN ADVISORY" coordinator_core/bash_guards/_platform_verdict.py coordinator_core/bash_guards/guard_plumbing_and_loops.py coordinator_core/bash_guards/guard_grep_via_bash.py
    result: "_platform_verdict.py:1, guard_plumbing_and_loops.py:2, guard_grep_via_bash.py:2"
    count: 5
anchor_premises:
  - id: AP1
    claim: _platform_verdict.py builds the spawn advisory text at line 357
    check: {command: "grep -c -F 'BASH-SPAWN ADVISORY (non-blocking)' coordinator_core/bash_guards/_platform_verdict.py", expect: "1"}
  - id: AP2
    claim: guard_plumbing_and_loops.py builds two spawn advisory texts
    check: {command: "grep -c -F 'BASH-SPAWN ADVISORY (non-blocking)' coordinator_core/bash_guards/guard_plumbing_and_loops.py", expect: "2"}
  - id: AP3
    claim: guard_grep_via_bash.py builds the spawn advisory summary
    check: {command: "grep -c -F 'BASH-SPAWN ADVISORY: %s' coordinator_core/bash_guards/guard_grep_via_bash.py", expect: "2"}
capabilities: []
wiring:
  - id: bash-guards-advisory-log-only
    status: not_built
    consumes_external: ["Claude Code PreToolUse Bash hook calling coordinator_core.bash_guards.dispatch main()"]
gated_exit_criteria:
  - brightline: work-proportionate-to-question
    statement: >-
      One mechanism change (advisory -> log only) at the three named guards plus test updates; no new module.
    met: false
  - brightline: multi-os-first-class
    statement: >-
      Removing injected text is host-neutral; tests run on the existing cross-platform bash_guards suite.
    met: false
  - brightline: no-single-machine-assumptions
    statement: >-
      Log path comes from the existing guard-log mechanism; no hardcoded path introduced.
    met: false
  - brightline: work-vs-question-ratio
    statement: >-
      No new function or corpus-scale value; the pin test answers "does a non-denied Bash call get additionalContext?".
    met: false
  - brightline: right-not-merely-working
    statement: >-
      The delivered code is efficient and elegant — right, not merely working.
      Rejected: shortening advisory text (still harasses every call) and dedupe-per-session (already present, PM
      still saw bloat). Log-only at the advisory source is the smallest shape meeting "logs and injects nothing".
    met: false
grouping_approvals:
  do:
    status: pending
  spun_off:
    status: pending
  defer:
    status: pending
  ruled_out:
    status: pending
---

# Bash spawn advisories log only, inject nothing

## PM brief

> PM verbatim 2026-12-11: “every tool call?!  Holy fuck what have you slopped together?!” and “not to harass them with every fucking thing they do”. Goal: fix the bloat, including “spawn advisories” on Bash calls. coordinator_core/bash_guards (_platform_verdict.py, guard_plumbing_and_loops.py, guard_grep_via_bash.py) inject “[coordinator] BASH-SPAWN ADVISORY (non-blocking): …” blocks into ordinary Bash calls. A non-blocking advisory logs and injects nothing; keep real denies. Pin with a test that a non-denied Bash call gets no additionalContext from bash_guards.

## Problem

`coordinator_core/bash_guards` emits `[coordinator] BASH-SPAWN ADVISORY` text as `additionalContext` on allowed
Bash calls (`_platform_verdict.py:357`, `guard_plumbing_and_loops.py:415/431`, `guard_grep_via_bash.py:416-418`),
so ordinary EM Bash use is nagged on every call. Per R1, an advisory that does not deny is logged and injected into nothing; real denies keep denying.

File scope: the three guards above, `dispatch.py` only if the envelope merge must drop advisory context, and tests
`coordinator_core/bash_guards/tests/{test_advisory_session_dedupe.py,test_deny_message_accuracy.py,test_guard_plumbing_and_loops.py,fixtures/guard_render_baseline.json}` plus a new pin test.

## Anti-scope

- No deny is weakened or converted to allow; deny messages keep their text.
- Do not touch non-Bash hooks (Read/Grep nags) in this plan; this plan is the Bash spawn advisory slice.
- Do not delete the advisory record: it goes to the guard log, not to nowhere.

## Out of scope

Other engine-nag hooks named by the PM's broader bloat complaint (sibling sizings own them).

## Width rationale

Spine width is 1: an S change to one mechanism whose source and tests are tightly coupled; splitting would serialise anyway on the shared fixture.

## Tasks

```yaml plan-tasks
- id: C1
  title: Non-blocking Bash spawn advisories log only; pin no additionalContext on non-denied Bash calls
  change_kind: script-edit
  surface: coordinator_core/bash_guards
  writes:
    - coordinator_core/bash_guards/_platform_verdict.py
    - coordinator_core/bash_guards/guard_plumbing_and_loops.py
    - coordinator_core/bash_guards/guard_grep_via_bash.py
    - coordinator_core/bash_guards/dispatch.py
    - coordinator_core/bash_guards/tests/fixtures/guard_render_baseline.json
    - coordinator_core/bash_guards/tests/test_advisory_session_dedupe.py
    - coordinator_core/bash_guards/tests/test_deny_message_accuracy.py
    - coordinator_core/bash_guards/tests/test_guard_plumbing_and_loops.py
    - coordinator_core/bash_guards/tests/test_bash_advisory_no_context.py
  reads_at_head:
    - coordinator_core/bash_guards/_advisory_dedupe.py
    - coordinator_core/bash_guards/_advisory_value.py
  register_rows: ["R1"]
  traces_to_brief: "A non-blocking advisory logs and injects nothing; keep real denies. Pin with a test that a non-denied Bash call gets no additionalContext from bash_guards."
  model: sonnet
  effort: medium
  agent_type: coordinator:executor
  queue_scope: project
  disposition: open
  acceptance: >-
    A non-denied Bash call through bash_guards yields no additionalContext while real denies still deny, and
    tests covering touched files pass. LIVE-PATH RUN: piping a PreToolUse Bash envelope for `for f in a b; do echo $f; done`
    into `python -m coordinator_core.bash_guards.dispatch` prints no `additionalContext` key (empty or allow-only output);
    a command a guard denies still prints `"permissionDecision": "deny"`;
    `python -m pytest coordinator_core/bash_guards/tests -q` passes.
  body: |
    Serves R1 (quoted in ## PM brief): "A non-blocking advisory logs and injects nothing; keep real denies.
    Pin with a test that a non-denied Bash call gets no additionalContext from bash_guards."
    Outcome: every non-blocking advisory path in the three guards records to the existing guard log and
    returns no additionalContext; deny verdicts unchanged. Update the baseline fixture and tests that
    asserted the injected text; add test_bash_advisory_no_context.py driving dispatch main() with
    non-denied commands that previously advised (loop, head|tail plumbing, GNU-only grep) and asserting
    no additionalContext, plus one deny case still denying.
    Anchors: _platform_verdict.py:357 `"BASH-SPAWN ADVISORY (non-blocking): \`%s\` spawns a subprocess "`;
    guard_plumbing_and_loops.py:415 and :431 `"BASH-SPAWN ADVISORY (non-blocking): \`%s\`-shaped command %s.\n\n"`;
    guard_grep_via_bash.py:416 `summary="BASH-SPAWN ADVISORY: %s" % lede,`; dispatch.py:3718 `def main() -> int:`.
    symbol_context_unavailable: example-retrieval-repo MCP failed to connect (CONNECT_TIMEOUT) this session.
    Evidence: coordinator-invoke plan.tasks.mutate '{"verb":"evidence-append","plan_path":"docs/plans/2026-12/2026-12-11-053a3e-1-bash-spawn-advisory.md","id":"C1","text":"<live-path run output>"}'
```

## Exit criteria — verification

The plan is finished when, and only when:

1. `python -m pytest coordinator_core/bash_guards/tests -q` is green.
2. The C1 live-path run through `python -m coordinator_core.bash_guards.dispatch` shows no additionalContext on a non-denied Bash call and a deny still denies.
3. gated_exit_criteria rows carry close-out evidence and flip met: true.

The repo's fast tier and full suite are **never** a criterion for this plan.
