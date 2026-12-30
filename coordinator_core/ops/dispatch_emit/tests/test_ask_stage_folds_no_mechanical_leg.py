"""The ask route composes no standalone read, restage or run-base leg: each engine-owned stage agent returns the
stage reply itself, the run base is the manifest's head_sha, and the one conditional `blitz-stage-read` leg exists
only on the plan-blitz arm behind the readyOp-did-not-run predicate."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_contract import STOP_AFTER_PLAN
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_leg_register_ratchet import _ask, _ask_scripts
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

_RETIRED = ("manifest-read", "ledger-restage", "ready-restage", "run-base")
_BLITZ_LEG = "blitz-stage-read"
_SHA = "e" * 40


def _labels(script: str) -> set[str]:
    return set(re.findall(r"label: '([^']*)'", script))


def test_no_ask_script_composes_a_retired_mechanical_leg(tmp_path: Path) -> None:
    for script in _ask_scripts(tmp_path):
        assert not set(_RETIRED) & _labels(script), _labels(script)
        assert "rev-parse HEAD" not in script


def test_the_blitz_stage_read_leg_composes_only_with_the_plan_blitz_fold(tmp_path: Path) -> None:  # noqa: D103
    scripts = _ask_scripts(tmp_path)
    # Every ask script composes the stage-recover re-ask under this label; the plan-blitz arm adds the readyOp-miss read.
    assert any("const _blitzStageRead" in s for s in scripts), "no composed ask script carries the plan-blitz arm's leg"
    for script in scripts:
        has_fold = "const _blitzStageRead" in script
        recovers = script.count("_stageRecover = async")
        assert recovers in (0, 1)
        # recovers == 0: the roadmap arm composes its own single stage-read leg; a stop_after script never stages.
        roadmap = recovers == 0 and "phase: 'roadmap-blitz'" in script
        if recovers == 0:
            assert (roadmap or f"stop_after: '{STOP_AFTER_PLAN}'" in script) and not has_fold
        # The roadmap arm reads twice, each from its own sidecar: the disk stage and the review records.
        # The XS verify verdict, the evicted-file restore and the red-fix scope read are relayed through this leg too.
        relays = sum(f"/{_BLITZ_LEG}-{arm}/" in script for arm in ("xs", "restore-evicted"))
        relays += f"'{_BLITZ_LEG}-fix-scope-'" in script
        assert script.count(f"label: '{_BLITZ_LEG}'") == recovers + 2 * int(roadmap) + int(has_fold) + relays
        if roadmap:
            assert all(f"/{_BLITZ_LEG}-{arm}/" in script for arm in ("disk", "reviews"))


def test_the_leg_is_called_only_when_readyop_never_ran(tmp_path: Path) -> None:
    for script in _ask_scripts(tmp_path):
        lines = script.splitlines()
        # A bound plan taken as is skips plan-blitz, so it has no readyOp and carries its own one-line guard.
        bound = [line for line in lines if "await _blitzStageRead()" in line and "_gate.resume_plan" in line]
        for line in bound:
            assert "!_stagedManifest && !_stageRefusal && !_diskHalt && !_relayGap && !_parked" in line, line
        guards = {
            max(j for j in range(i) if lines[j].lstrip().startswith("if (") and "&& !_parked) {" in lines[j])
            for i, line in enumerate(lines)
            if "await _blitzStageRead()" in line and "_gate.resume_plan" not in line
        }
        for g in guards:
            guard, parked, owed, errored, replied, unrun = lines[g : g + 6]
            assert "!_stagedManifest && !_stageRefusal && !_diskHalt && !_relayGap && !_parked" in guard, guard
            assert ".parked && !" in parked and "_parked = String(" in parked, parked
            assert "readyOpReply?.error && !" in owed and "/owed by the EM/.test(String(" in owed, owed
            assert "await _blitzStageRead()" in owed and owed.lstrip().startswith("else if"), owed
            assert "readyOpReply?.error && !" in errored and "_adoptStageReply(" in errored, errored
            assert "readyOpReply != null" in replied and "await _blitzStageRead()" in replied, replied
            # The composer may share the repeated regex into an `_RXn` constant.
            matched = re.search(r"readyOpError == null \|\| (/did not run\|owed by the EM/|_RX\d+)\.test\(String\(", unrun)
            assert matched and unrun.lstrip().startswith("else if"), unrun
            pattern = matched.group(1)
            ready = "/did not run|owed by the EM/"
            assert pattern == ready or f"{pattern} = {ready}" in script, unrun
        assert sum(line.count("await _blitzStageRead()") for line in lines) == 3 * len(guards) + len(bound)


def test_every_engine_owned_fold_site_returns_the_stage_reply_under_the_stage_reply_schema() -> None:
    schema_of = ask_compose.STAGE_REPLY_SCHEMA
    assert set(schema_of["properties"]) == {
        "manifest_handle", "error", "owed_em_ids", "owed_plan", "parked", "plan_path",
        "already_staged", "stage_in_flight", "twin_path", "waiting", "remedy",
        "family_routes", "warnings", "interpreter_pin_defect", "applied", "criterion_blocking_drops",
        "em_owed", "gated_rows", "joint_land", "materialised", "owed_memo_rows", "park_source",
        "plan_executing_stamp", "prompts_narrow_skipped", "merge_held_writes", "research_belt", "set_aside_reports",
        "twin_sha256",
    }
    for schema in (ask_compose._GATE_STAGED_SCHEMA, ask_compose._REWORD_SCHEMA, ask_compose._REVISE_STAGED_SCHEMA,
                   ask_compose._SPINE_REVIEW_STAGED_SCHEMA, ask_compose._REPLAN_STAGED_SCHEMA,
                   ask_compose._ASK_SCOUT_STAGED_SCHEMA, ask_compose._BLITZ_STAGE_READ_SCHEMA):
        reply = schema["properties"]["stage_reply"]
        assert {k: v for k, v in reply.items() if k != "type"} == {k: v for k, v in schema_of.items() if k != "type"}
        assert "null" in reply["type"]
        assert "manifest" not in schema["properties"] and "stage_error" not in schema["properties"]
    assert ask_compose._PLAN_STAGED_SCHEMA["properties"]["stage_reply"] == schema_of
    assert "stage_reply" in ask_compose._PLAN_STAGED_SCHEMA["required"]


def _node(program: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=60, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_run_base_is_the_relayed_manifests_head_sha_and_a_missing_one_is_empty() -> None:
    script = _ask()
    line = next(ln.strip() for ln in script.splitlines() if ln.strip().startswith("_runBase = /^[0-9a-f]{40}$/"))
    for manifest, want in (({"head_sha": _SHA}, _SHA), ({"head_sha": None}, ""), ({"head_sha": "HEAD"}, "")):
        program = f"let _runBase = 'emit'; const _manifest = {json.dumps(manifest)}; {line}\nconsole.log(JSON.stringify(_runBase));"
        assert _node(program) == want


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_trimmed_engine_manifest_halts_by_name_and_a_whole_one_proceeds() -> None:
    from coordinator_core.ops.dispatch_emit.tests.test_ask_fold_reads_disk_manifest_e2e import (
        _TRIMMED, _WHOLE, fold_manifest,
    )

    out = fold_manifest(_TRIMMED)
    assert out["halted"]["reason"] == "stage manifest relay is not whole: review_declared_paths"
    out = fold_manifest(_WHOLE)
    assert out["halted"] is None and out["manifest"] == _WHOLE and out["seen"] == []
