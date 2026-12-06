# Requirements -- run warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T031009-f0982e

Every row of the requirement_register of state/sizings/2026-12/2026-12-02-close-loop-one-engineering-levers-5859da.yaml still to deliver: the PM's words, the ask (origin `ask`: the PM's own words as submitted), and each revision the EM (or a peer session, named in `from`) sent while the run was in flight, in the order they arrived. A revision governs over an earlier row it changes.

All of the PM's ask is mandatory (all_of_pm_ask): yes

## T34 (source document)

> have we passed loop one yet?  or are we jumping the gun?

## R2 (revision, 2026-12-02T00:37:09Z)

> then what the fuck are you three playing at?  I want loop one closed!  I don't want "our own scorer" to be the only method, I want the official scorer too

## R3 (revision, 2026-12-02T00:37:28Z)

> that doesn't mean cancel things in flight, that means actually do the loops in order

## R4 (revision, 2026-12-02T00:38:52Z)

> FaceScape benchmark is not the only benchmark, because each model has their published benchmarks too.  We do both

## Revise notes (the EM's words, not PM verbatim; binding EM context, act on them)

ask-20261202T003551-5859da N1 at 2026-12-02T00:37:56Z:

> APM ruling state/apm-rulings/2026-12-02-loop-one-coverage-and-raw-scan-p90.md binds: loop one covers hrn, mvhrn, head_hrn, 3ddfa_v3, pixel3dmm, none exempt. Every row carries the official FaceScape scorer number beside ours. Models with no official-split figure are scored by the official scorer on the frozen 10 test subjects and pass at <=1.1x their own published figure. Raw-scan p90 does not decide loop one. head_hrn bar is pending a PM answer: measure it, do not block on it.

(flagged: contradicts pm-verbatim#1)

ask-20261202T003551-5859da N2 at 2026-12-02T00:38:52Z:

> Reading: every loop-one model gets two measurements. (1) FaceScape: the official FaceScape scorer and ours, side by side, on the frozen 10 subjects. (2) Its own published benchmark (whatever the authors report, e.g. NoW, REALY, their own split), run with that benchmark's official evaluator and compared to the published number. A model closes loop one only when both are recorded. This supersedes the APM note that a model with no FaceScape split figure is judged only on FaceScape; head_hrn is judged on its own published benchmark.

warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T004203-d1cd11 N1 at 2026-12-02T01:15:59Z:

> Halt diagnosis (EM, 2026-12-02 ~01:25Z). C2 and C6 cannot run: preflight on Machine-a found official_repro's inputs absent. Blocker evidence: GO-0520 launch refused SettingsKeyUnresolved likeness.loop_one_hrn_pred_dir (F:/scratch/GO-0520/job.out.log); preflight for C6 (3ddfa_v3, pixel3dmm) found vendor.facescape_upstream_dir, likeness.loop_one_3ddfa_v3_pred_dir and likeness.loop_one_pixel3dmm_pred_dir unset, with no lab/ prediction meshes and no inference runner in the repo. The 11-30 hrn predictions live on gipsy (/mnt/yancy/.../ed3322-hrn-pred), which the PM has powered off. Clearing actions, as new code rows before the GPU rows: (1) clone the FaceScape upstream at upstream_commit 6a43878cdb61834472eb6cac7009d91f14a972d4 and set vendor.facescape_upstream_dir; (2) one prediction runner per model (hrn fswild+fslab, mvhrn, head_hrn, 3ddfa_v3, pixel3dmm) that runs the vendored model unmodified on the FaceScape benchmark images and writes the pred_dir layout each C5 pred_loader reads, with each model's own preprocessing and pose, no landmark or Procrustes fit, and a test that fails without it; (3) an official_repro subject filter, so the one-frozen-subject-first then frozen n=10 (state/likeness/loop1/verdict/subjects.json) iteration the plan requires is possible, with the full split kept as the published-figure reproduction; (4) C7 preflight before any launch. GPU launches only under a G-EM GO per launch (group-em-b3), one heavy process at a time; mvhrn and head_hrn rows are held until 0d's f16e11 C4 reports whether it covers them. Repro: cd tools/likeness-prototype && python -m likeness.scan_truth.official_repro --model 3ddfa_v3 --split fslab -> SettingsKeyUnresolved.

(flagged: contradicts pm-verbatim#1, pm-verbatim#1)

warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T004203-d1cd11 N2 at 2026-12-02T01:16:41Z:

> Addendum (EM ~01:35Z): HRN predictions producer already exists: tools/likeness-prototype/scripts/facescape_bench_hrn_gpu.py (args TREE SITE SRC DATA OUT STOP wild,lab; env MESH=mid; launch template facescape_e2e.py); reuse it, wire it to write likeness.loop_one_hrn_pred_dir, rather than writing a new HRN runner. Unset on Machine-a: example-game-repo.likeness.hrn_tree, vendor.facescape_upstream_dir, likeness.loop_one_hrn_pred_dir; set: hrn_site, hrn_python, facescape_eval_python/sites, epoch_10.pth in model cache; FaceScape root E:/dev/likeness-archive/facescape/benchmark (wild_img presence unverified). No copy of ed3322-hrn-pred is reachable (gipsy off, no yancy share). 3ddfa_v3 and pixel3dmm checkouts at D:/.models/3ddfa-v3 and D:/.models/pixel3dmm; no runner for them yet.

warp-2026-12-02-close-loop-one-engineering-levers-5859da-20261202T004203-d1cd11 N3 at 2026-12-02T03:10:07Z:

> EM fence (agreed with 0d, bc95382f, owner of run f16e11): f16e11's uncommitted Loop 1 code is on disk and 0d's C4 runs on it now. This run must NOT edit, stage or commit any of these paths under tools/likeness-prototype/: likeness/pipeline/loop_one_hrn_stage.py, likeness/loop_one_protocol_table.py, likeness/loop_one_protocol.py, likeness/loop_one_record.py, likeness/loop_one_verdict.py, likeness/loop_one_verdict.schema.json, likeness/scan_truth/published_benchmarks.json, likeness/scan_truth/l1_paper_figures.json, likeness/photo_gate/hrn_head_runner.py, likeness/photo_gate/mvhrn_runner.py, likeness/pipeline/dense_fit_stage.py, likeness/pipeline/dense_fit_hrn_head.py, likeness/pipeline/dense_models/hrn_adapter.py, likeness/pipeline/dense_models/mvhrn_adapter.py, likeness/pipeline/loop_one_bench_record.py, likeness/mh_maps/hrn_dense.py; tests test_loop_one_hrn_stage, test_loop_one_protocol_table, test_loop_one_record_gate, test_loop_one_verdict, test_chain_hrn_preflight, test_clean_view_removal_backgrounds, test_likeness_pipeline_dense_fit_stage, test_likeness_pipeline_dense_models_clean_view, test_photo_gate_hrn_head_runner, test_photo_gate_mvhrn_runner, test_loop_one_bench_record. Put the official_repro subject filter, prediction runners and C7 preflight in new modules. If the filter genuinely needs loop_one_protocol_table.py, halt and say so (EM clears it with 0d first). No GPU launch: C2/C6/C7 GPU rows wait for a fresh G-EM GO after 0d's C4 END; land the code rows and their tests, then halt at the first GPU launch with missing-go.

(flagged: contradicts pm-verbatim#1)

Withdraw a note with `workflow.revise {run_id: <the note's run>, retract_note: {note_id, reason}}`.

## Accepted PM rulings (applicable)

- DR-2026-11-30-AGENTS-MD-IS-THE-ONE-ROOT-INSTRUCTION-FILE (pm_turn: docs/decisions/DR-2026-11-30-AGENTS-MD-IS-THE-ONE-ROOT-INSTRUCTION-FILE.md): "Example-Game-Repo PM, 2026-11-30T19:56:18Z, sizing `state/sizings/2026-11/2026-11-30-claude-md-to-agents-md-merge-995844.yaml`, pm_verbatims turn 19 (register row T19): > yes I did ask for that change to CLAUDE.md, and whether I said it or not should be traceable back to PM verbatims, which has a paper trail The ask it confirms came through coordinator-content-repo session 844b3f41, 2026-11-30, turns 17 and 18 (requirements R5 and R6 of DoE sizing 3ce26d), relayed by the inbox memo `state/cross-repo/inbox/2026-11-30-coordinator-content-repo-em-agents-md-cutover-example-game-workbench-repo.md`: > what we actually need to do is migrate from CLAUDE.md and over to AGENTS.md, no longer having a CLAUDE.md across the fleet > that also means we need to switch our doctrine guards to go to AGENTS.md. the guard also CANNOT be so harsh as to prevent reading and other simple actions, that's a complete antipattern Earlier rulings R1 to R4 are on `coordinator-content-repo:state/sizings/2026-11/2026-11-29-fleet-agents-md-cutover-3ce26d.yaml` (coordinator-content-repo repo)."
- DR-2026-12-02-PM-EVERY-RUN-USES-EXAMPLE-RETRIEVAL-REPO (pm_turn: docs/decisions/DR-2026-12-02-PM-EVERY-RUN-USES-EXAMPLE-RETRIEVAL-REPO.md): "Example-Game-Repo PM, 2026-12-02T00:50:02Z, relayed by group-em-b3 (group-em session bdb37a69, pm_turns 54), answering whether commit 637ab860ac could narrow the stop gate to UE runs: > "stop gate" -- no I do not approve of this loosening. they must all use example-retrieval-repo. even for a docs or python thing, example-retrieval-repo still must be used. Example-retrieval-repo also has the UE corpus via the addon, but it has one's own code as well"
- DR-EXAMPLE-GAME-REPO-JUDGES-ARE-DENSE (pm_turn: docs/decisions/DR-EXAMPLE-GAME-REPO-JUDGES-ARE-DENSE.md): "> Judges are dense."
- DR-LIKENESS-2026-11-12-PM-USE-THE-MODEL-DONT-REBUILD-IT (pm_turn: docs/decisions/DR-LIKENESS-2026-11-12-PM-USE-THE-MODEL-DONT-REBUILD-IT.md): "> We should use the model not rebuild it. **Scope:** all likeness and MetaHuman work. **Source:** PM ruling, 2026-11-12 (pm_turns.jsonl turns 50-54, session 9cb99b91). The likeness pipeline is an integration of excellent tools: Google's MediaPipe (landmarks, face parsing), the MetaHuman identity model, rig and DNA, and the other vendor models we call. They are presumably better than anything we can nudge them into. Our job is to: - use each tool as designed: its documented inputs, frames, units, camera model and defaults; - combine the tools correctly at every handoff; and - prove both with numbers across the preset pool. We are not trying to beat any of these tools."
- DR-LIKENESS-2026-12-02-PM-NO-LOOP-TWO-UNTIL-LOOP-ONE-PASSES (pm_turn: docs/decisions/DR-LIKENESS-2026-12-02-PM-NO-LOOP-TWO-UNTIL-LOOP-ONE-PASSES.md): "Example-Game-Repo PM, 2026-12-02, relayed by group-em-b3 (group-em session bdb37a69, pm_turns 53): > the team is wasting time optimizing for things like landing something in Metahuman that we don't know is even any good. they have been ignoring my instruction on loops 1+. they haven't passed loop 1, so they have no business running loops 2+ Example-Game-Repo PM, 2026-12-02T00:53:53Z, to example-game-workbench-repo-0d (session bc95382f, pm_turns 20): > currently active runs that are corresponding to loop 2+ can conclude. after they finish, that's it. everything else likeness can be `/spinoff`s. I'm sick of loop one not being taken seriously"

Already ruled: do not defer these. An unruled question goes to coordinator:apm by name.
