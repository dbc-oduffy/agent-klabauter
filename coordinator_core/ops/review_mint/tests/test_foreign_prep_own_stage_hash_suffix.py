"""The foreign-prep guard the review wave composes accepts the run's own prep prefix at any stage hash."""

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.review_mint.execute_review import FOREIGN_PREP_VERDICT, compose_execute_review
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _ratio_review
from coordinator_core.ops.review_slice_id import run_prep_slice_prefix
from coordinator_core.win_portability import no_console_creationflags

_RUNS = [
    "warp-2026-12-10-prep-prefix-and-refire-commit-params-3153e2-20261210T124751-b2e87c",
    "warp-725793-20261210T124751-b2e87c",
    "ask-20261210T124751-b2e87c",
    "warp-x y/z-20261210T124751-b2e87c",
]
_COMPOSE_BASE = "a" * 40
_RUNTIME_STAGE_HASH = "536f66fb8f82"
_PEER = "warp-720eea-20261116T190245-683d89"


def _wave_block(run: str) -> str:
    blocks = compose_execute_review(
        _ratio_review(),
        stage_schemas=_STAGE_SCHEMAS,
        plan_path="state/warp/r/manifest.json",
        run_base_sha=_COMPOSE_BASE,
        declared_paths=["x.py"],
        executor_rows=9,
        prep_in_wave=True,
        prep_run_id=run,
        run_key=run,
    )
    return dict(blocks)["Review wave"]


def _composed_helper(block: str) -> str:
    start = block.index("const _foreignPrepOf = ")
    start = block.rindex("\n", 0, start) + 1
    end = block.index("return null; };", start) + len("return null; };")
    return block[start:end]


def _reply(*names: str) -> dict:
    d = "state/review-trail/diffs/"
    first = names[0]
    return {
        "error": None,
        "whole_diff_path": f"{d}{first}.diff",
        "slices": [
            {"id": n, "files": ["x.py"], "diff_path": f"{d}{n}.diff", "sidecar_path": f".coordinator-local/{n}.md"}
            for n in names
        ],
    }


def _foreign_name(run: str, reply: dict):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    script = (
        f"const _reviewPrep = {json.dumps(reply)};\n"
        f"{_composed_helper(_wave_block(run))}\n"
        "console.log(JSON.stringify(_foreignPrepOf(_reviewPrep)));\n"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, **no_console_creationflags())
    return json.loads(out.stdout)


@pytest.mark.parametrize("run", _RUNS)
@pytest.mark.parametrize("suffix", ["", "-1", "-g2-1"])
def test_own_prefix_at_a_runtime_stage_hash_is_not_foreign(run, suffix):
    own = run_prep_slice_prefix(run, _RUNTIME_STAGE_HASH + "0" * 28)
    assert re.search(rf"-{_RUNTIME_STAGE_HASH}-prep$", own)
    assert own != run_prep_slice_prefix(run, _COMPOSE_BASE)
    assert _foreign_name(run, _reply(f"manifest-{own.removeprefix('manifest-')}{suffix}")) is None


@pytest.mark.parametrize("run", _RUNS)
def test_own_prefix_with_a_nobase_stem_is_not_foreign(run):
    assert _foreign_name(run, _reply(run_prep_slice_prefix(run, ""))) is None


@pytest.mark.parametrize("run", _RUNS)
def test_a_peer_run_prefix_at_a_stage_hash_is_still_foreign(run):
    peer = run_prep_slice_prefix(_PEER, _RUNTIME_STAGE_HASH + "0" * 28)
    assert _foreign_name(run, _reply(peer)) == f"{peer}.diff"


def test_a_peer_whose_id_extends_the_own_id_is_still_foreign():
    run = _RUNS[1]
    peer = run_prep_slice_prefix(f"{run}-2", _RUNTIME_STAGE_HASH + "0" * 28)
    assert _foreign_name(run, _reply(peer)) == f"{peer}.diff"


def test_the_composed_wave_halts_on_the_foreign_verdict_only():
    block = _wave_block(_RUNS[0])
    assert FOREIGN_PREP_VERDICT in block
    assert block.count("const _foreignPrepOf = ") == 1
