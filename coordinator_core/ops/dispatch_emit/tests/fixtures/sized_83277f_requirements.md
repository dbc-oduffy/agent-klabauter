# Requirements -- run warp-2026-12-02-hair-render-set-measure-r6-83277f-20261202T020806-7ccc21

Every row of the requirement_register of state/sizings/2026-12/2026-12-02-hair-render-set-measure-r6-83277f.yaml still to deliver: the PM's words, the ask (origin `relayed`: an EM's relay, not the PM's words; a `pm_verbatims` row outranks it), and each revision the EM (or a peer session, named in `from`) sent while the run was in flight, in the order they arrived. A revision governs over an earlier row it changes.

All of the PM's ask is mandatory (all_of_pm_ask): no

## R1 (relayed)

> Example-Game-Repo runs `hair_structure@1` (same producer and version as the photo path) on each render set we publish with the manifest and pose list in OVERVIEW's Library render rig section (N3 geometry), and returns one record per render carrying its measured yaw/pitch/roll, plus its photo-median px-per-iris target (its R6) so we can replace our >= 25 px-per-iris placeholder.

## R2 (revision, 2026-12-02T02:04:02Z)

> player-preview-3b (relayed): do not read D:/builds/HairRenderRig/run1. A later 5-row subset run overwrote it, so it now holds 5 renders, not 65. The full 65-row set is being re-rendered into D:/builds/HairRenderRig/full; its path and manifest sha come in a later message. Build and test the render-set entry point and the R6 photo-median against our own photos now. Run the per-render records only on D:/builds/HairRenderRig/full, once its manifest sha is confirmed. Never produce 65-row results from run1.

## R3 (revision, 2026-12-02T02:04:41Z)

> player-preview-3b path correction (relayed), superseding the earlier 'full' path: the full 65-row set re-renders to D:/builds/HairRenderRig/run1, not D:/builds/HairRenderRig/full. Subset runs now go to D:/builds/HairRenderRig/subset (player-preview a22b461). Treat run1 as stale until player-preview-3b sends its manifest sha. Run the per-render records only on D:/builds/HairRenderRig/run1, after that sha is confirmed. Never read 'full' or 'subset' for the 65-row records.

## R4 (revision, 2026-12-02T02:07:37Z)

> player-preview-3b (relayed): the full set is written at D:/builds/HairRenderRig/run1. manifest.json sha256 e73a0586fb5160d4b9d0d2e02d130023f0cb19b6b01fa0fa724317f79809b3e1 (EM-verified), 65 rows and 65 PNGs under images/, schema-valid at player-preview a22b461, registration_method none on every row. Run the per-render hair_structure@1 records on this set now. Refuse if the manifest sha differs at read time.

## Accepted PM rulings (applicable)

- DR-2026-11-30-AGENTS-MD-IS-THE-ONE-ROOT-INSTRUCTION-FILE (pm_turn: docs/decisions/DR-2026-11-30-AGENTS-MD-IS-THE-ONE-ROOT-INSTRUCTION-FILE.md): "Example-Game-Repo PM, 2026-11-30T19:56:18Z, sizing `state/sizings/2026-11/2026-11-30-claude-md-to-agents-md-merge-995844.yaml`, pm_verbatims turn 19 (register row T19): > yes I did ask for that change to CLAUDE.md, and whether I said it or not should be traceable back to PM verbatims, which has a paper trail The ask it confirms came through coordinator-content-repo session 844b3f41, 2026-11-30, turns 17 and 18 (requirements R5 and R6 of DoE sizing 3ce26d), relayed by the inbox memo `state/cross-repo/inbox/2026-11-30-coordinator-content-repo-em-agents-md-cutover-example-game-workbench-repo.md`: > what we actually need to do is migrate from CLAUDE.md and over to AGENTS.md, no longer having a CLAUDE.md across the fleet > that also means we need to switch our doctrine guards to go to AGENTS.md. the guard also CANNOT be so harsh as to prevent reading and other simple actions, that's a complete antipattern Earlier rulings R1 to R4 are on `coordinator-content-repo:state/sizings/2026-11/2026-11-29-fleet-agents-md-cutover-3ce26d.yaml` (coordinator-content-repo repo)."
- DR-2026-12-02-PM-EVERY-RUN-USES-EXAMPLE-RETRIEVAL-REPO (pm_turn: docs/decisions/DR-2026-12-02-PM-EVERY-RUN-USES-EXAMPLE-RETRIEVAL-REPO.md): "Example-Game-Repo PM, 2026-12-02T00:50:02Z, relayed by group-em-b3 (group-em session bdb37a69, pm_turns 54), answering whether commit 637ab860ac could narrow the stop gate to UE runs: > "stop gate" -- no I do not approve of this loosening. they must all use example-retrieval-repo. even for a docs or python thing, example-retrieval-repo still must be used. Example-retrieval-repo also has the UE corpus via the addon, but it has one's own code as well"
- DR-EXAMPLE-GAME-REPO-JUDGES-ARE-DENSE (pm_turn: docs/decisions/DR-EXAMPLE-GAME-REPO-JUDGES-ARE-DENSE.md): "> Judges are dense."
- DR-LIKENESS-2026-11-12-PM-USE-THE-MODEL-DONT-REBUILD-IT (pm_turn: docs/decisions/DR-LIKENESS-2026-11-12-PM-USE-THE-MODEL-DONT-REBUILD-IT.md): "> We should use the model not rebuild it. **Scope:** all likeness and MetaHuman work. **Source:** PM ruling, 2026-11-12 (pm_turns.jsonl turns 50-54, session 9cb99b91). The likeness pipeline is an integration of excellent tools: Google's MediaPipe (landmarks, face parsing), the MetaHuman identity model, rig and DNA, and the other vendor models we call. They are presumably better than anything we can nudge them into. Our job is to: - use each tool as designed: its documented inputs, frames, units, camera model and defaults; - combine the tools correctly at every handoff; and - prove both with numbers across the preset pool. We are not trying to beat any of these tools."
- DR-LIKENESS-2026-12-02-PM-NO-LOOP-TWO-UNTIL-LOOP-ONE-PASSES (pm_turn: docs/decisions/DR-LIKENESS-2026-12-02-PM-NO-LOOP-TWO-UNTIL-LOOP-ONE-PASSES.md): "Example-Game-Repo PM, 2026-12-02, relayed by group-em-b3 (group-em session bdb37a69, pm_turns 53): > the team is wasting time optimizing for things like landing something in Metahuman that we don't know is even any good. they have been ignoring my instruction on loops 1+. they haven't passed loop 1, so they have no business running loops 2+ Example-Game-Repo PM, 2026-12-02T00:53:53Z, to example-game-workbench-repo-0d (session bc95382f, pm_turns 20): > currently active runs that are corresponding to loop 2+ can conclude. after they finish, that's it. everything else likeness can be `/spinoff`s. I'm sick of loop one not being taken seriously"

Already ruled: do not defer these. An unruled question goes to coordinator:apm by name.
