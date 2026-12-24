"""The in-run roadmap ask, split one byte under the smallest size the spill tier reaches, behaves as the unsplit script does.

Both forms are composed from the installed workflow texts and delivered as written to disk, then played in node with the same
seeded stub replies. The `workflow()` stand-in passes arguments and results through JSON, refuses nesting, and refuses eval and
Function: a stand-in that hands functions over hid four lost-value faults the Workflow host would have hit.
"""

from __future__ import annotations

import base64
import difflib
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, compose_size_probe, emit
from coordinator_core.ops.dispatch_emit.ask_phase_children import ASK_CHILD_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script, is_child_key
from coordinator_core.warm.caller_context import resolve_caller_context
from coordinator_core.win_portability import no_console_creationflags

_NODE = shutil.which("node")
_HARNESS = Path(__file__).with_name("_split_compare.mjs")
_SEEDS = 1500

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.skipif(_NODE is None, reason="node is not installed"),
    pytest.mark.skipif(not resolve_caller_context().plugin_root, reason="plugin root does not resolve; plan-blitz is unreachable"),
]


def _compose_in_run(cap: int, split: bool) -> tuple[str, dict[str, str], dict[str, str]]:
    """The delivered in-run roadmap script, its phase children and its staged prompt texts, composed under ``cap``."""
    sink: dict = {}
    with (
        mock.patch.object(ask_compose, "SPLIT_PROVEN", split),
        mock.patch.object(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap),
    ):
        script = compose_size_probe.compose_roadmap_in_run(str(Path(__file__).resolve().parents[4]), staged_out=sink)
    children = {k: v for k, v in sink.items() if is_child_key(k)}
    return deliver_script(script), children, {k: v for k, v in sink.items() if k not in children}


@pytest.fixture(scope="module")
def forms() -> dict:
    """trap: module scope, so both forms compose before the per-test fixtures switch off the shortening passes production runs."""
    base, none, base_prompts = _compose_in_run(emit._WORKFLOW_SCRIPT_BYTE_CAP, False)
    assert none == {}
    with pytest.raises(ask_compose.AskComposeRefused) as refused:
        _compose_in_run(ASK_CHILD_CEILING_BYTES, False)
    spilled = int(re.search(r"-byte cap: (\d+) bytes", str(refused.value)).group(1))
    parent, children, split_prompts = _compose_in_run(spilled - 1, True)
    return {"base": base, "parent": parent, "children": children, "cap": spilled - 1, "prompts": (base_prompts, split_prompts)}


def test_the_split_fits_the_cap_and_the_child_ceiling(forms) -> None:
    assert len(forms["children"]) >= 2
    assert len(forms["parent"].encode("utf-8")) <= forms["cap"]
    assert all(len(t.encode("utf-8")) <= ASK_CHILD_CEILING_BYTES for t in forms["children"].values())


def test_both_forms_stage_the_same_prompt_texts(forms) -> None:
    """Names the text when two composes seconds apart differ; the call comparison below shows only a hashed file name."""
    base, split = forms["prompts"]
    old, new = ([line for k in sorted(p) for line in str(p[k]).splitlines()] for p in (base, split))
    assert base == split, "\n".join(list(difflib.unified_diff(old, new, "unsplit", "split", lineterm="", n=0))[:20])


def test_the_split_makes_the_same_agent_calls_and_returns_the_same_result(forms, tmp_path) -> None:
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({
        "base": {"top": forms["base"], "kids": {}},
        "split": {"top": forms["parent"], "kids": forms["children"]},
    }), encoding="utf-8")
    done = subprocess.run(
        [_NODE, str(_HARNESS), str(cases), str(_SEEDS)],
        capture_output=True, text=True, encoding="utf-8", timeout=120, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)

    for leg in ("work:r#", "review:coordinator:code-reviewer", "verify-tests", "verify", "ledger-late", "halt-fix"):
        assert report["labels"].get(leg), f"no seed reached {leg}"
    assert report["evidence_lost"] == 0, "a verify prompt was built before the helpers it calls were ready"
    assert report["differ"] == []
    # A restage inside a phase child reads its manifest through a nested workflow(), which the host refuses: the open gap
    # `ask_compose.SPLIT_PROVEN` stays off for. No other nested call may appear, and it stays a rare path.
    assert report["foreign_nested"] == [] and report["restaged"] <= _SEEDS // 50

    crash = report["crash"]
    assert isinstance(crash, dict), crash
    assert crash["halted_by"]["halted"] == "run_failed" and "child exploded" in crash["halted_by"]["reason"]
    assert crash["run_id"] == "probe-2" and "halt-commit leg failed" not in json.dumps(crash["halt_commit"])
    # The host has no engineOp: the last call is the commit agent, and its brief carries this halt.
    (last,) = report["crash_calls"]
    assert last.startswith("halt-commit|")
    decoded = [base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-8", "replace") for b in re.findall(r"[A-Za-z0-9+/_-]{200,}", last)]
    assert any("run_failed" in d and "child exploded" in d for d in decoded)
