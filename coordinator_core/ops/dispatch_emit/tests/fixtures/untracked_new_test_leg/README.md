# untracked_new_test_leg fixtures

Records of three halted runs whose newest write was, or sat beside, a new untracked test file. Each halted
`commit / ledger-unmet` with `tests_ran_at absent` and parked the new test as `evicted-parked`. The originals
live under the untracked `state/warp/<run>` and `scratch/warp/<run>`; these files are trimmed copies, so the
replay never reads `state/warp`.

One JSON per run: `leg`, `stale_rerun`, `evicted`, `withheld_own_delta`, `manifest` (declared paths, test
targets, write baseline only) and `halt_reason` are the run's records with interpreter and drive paths and the
bulky `pytest_phases`, `failing_detail` and `fixture_watch` fields removed. `collected_files` is derived: the
per-file node counts read from the leg's pytest stdout.

| run | leg record | where it lives | collected the new test | failures | replay expects |
| --- | --- | --- | --- | --- | --- | --- |
| 1028da | `test-leg.json` | `state/warp/<run>` (an earlier `scratch/warp/<run>/halt-reverify-tests.json` also ran 257 and shows the same 19 nodes) | yes, 19 of the 107 nodes visible in the cut stdout (257 ran) | 3, all `pre_existing` | credited |
| 1817ee | `halt-reverify-tests.json` | `scratch/warp/<run>`; no `test-leg.json` in state or scratch | no: 31 nodes, two other files | 3, all `pre_existing` | fail-closed |
| 1b4762 | `halt-reverify-tests.json` | `scratch/warp/<run>`; no `test-leg.json` in state or scratch | yes, 66 nodes | 16, all `unverified_at_base` | fail-closed |

Findings the replay pins:

- No leg record carries `tests_ran_at`, `covered_writes` or `tested_blobs`. `stamp_green_leg` writes those only when `leg_credit` holds.
- `failing` uses backslash node ids and `pre_existing` uses forward slashes.
- `record_dir` returns `state/warp/<run>` because `run.json` is there. `_recorded_run_at` also opens `scratch/warp/<run>` for `halt-reverify-tests.json`. The scratch records stay uncredited because they were never stamped, not because the name is missing from `_LEG_RECORD_NAMES`.
- 1817ee's manifest lists the new test as a test target, yet the leg never ran it: a stamp that trusts the target list would credit an unrun test. The replay stamps `collected_files`. Its `halted.json` reason is `died_mid_stage`, not `ledger-unmet`. The EM note on that run is the ledger gap (`tests_ran_at` absent) and halt commit `ca8e044cca` lacks the new test; `evicted.json` parks it.
- 1b4762's `stale-rerun.json` is `green: false` with `tests_run` 66 and `tests_failed` 16 (the same 16 nodes as the leg) and it carries `tests_ran_at`. It is not a leg record name. The halt reason says the new test passes 66/66; the leg record does not.
- 1028da's `tests_ran_at absent` reason is a `halted.json` history entry (`halted: commit`). The current top-level reason is a later review-prep refusal. Commit `7c9e307928` lacks the new test.
- `late-leg-witness` in each record dir is the two bytes `1\n`, not a leg record.
