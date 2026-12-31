"""Pins the roadmap-fanout composed scripts: standalone under 90% of the Workflow runner byte cap, in-run at its measured size.

Standalone is composed exactly as test_ask_roadmap_fanout_e2e._scripts does, cap in force. A refused compose carries
no script, so its bytes come from the refusal text; a composed script is measured as its UTF-8 length.
In-run is measured as delivered, from the installed plan-blitz and roadmap-blitz texts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script, is_child_key
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.compose_size_probe import compose_bytes, compose_roadmap_in_run, parse_cap_refusal
from coordinator_core.ops.dispatch_emit.tests.test_ask_roadmap_fanout_e2e import (
    _compose_standalone,
    _put,
    repo,  # noqa: F401
)
from coordinator_core.warm.caller_context import resolve_caller_context

pytestmark = pytest.mark.complete

_CEILING = ASK_SCRIPT_CEILING_BYTES


#: 2026-12-23: measured 506407 + 4096 on the tree of the commit that sets it, whose parent is c1e91c69e1c. Inputs: the installed
#: plan-blitz and roadmap-blitz texts, `deliver_script` output, hoisting, renaming, minifying and `staged_out` on. (The 507146 the ruling
#: quotes had the same inputs on an earlier tree; the stub texts gave 544169 unstaged.) APM ruling
#: state/apm-rulings/2026-12-23-ask-script-size-lines.md (ceiling for this pin 511242). It only goes down; up needs a fresh ruling.
_IN_RUN_PIN = 510503

#: The pin was measured on a script that passed the spill step. A first pass that fits the runner's cap skips that step and comes
#: out longer, so the pin's compose gets this lower cap: the figure stays the smallest size the composer can reach.
_SPILLED_CAP = 516000

_needs_plugin = pytest.mark.skipif(
    not resolve_caller_context().plugin_root, reason="plugin root does not resolve; the installed roadmap texts are unreachable"
)


def _delivered_in_run(**extra) -> int:
    sink: dict = {}
    script = compose_roadmap_in_run(str(Path(__file__).resolve().parents[4]), staged_out=sink, **extra)
    assert not any(is_child_key(k) for k in sink), "the script was split; the pin is for one unsplit script"
    return len(deliver_script(script).encode("utf-8"))


@pytest.fixture(scope="module")
def in_run_sizes() -> dict[str, int]:
    """Delivered bytes of a first in-run compose and of a refire carrying 60 long notes.

    trap: module scope, so both compose before the per-test fixtures switch off the plugin root and the shortening passes production runs."""
    notes = [
        {"id": f"N{i}", "run": "run-0", "at": "2026-12-23T10:00:00Z", "from": "pm",
         "note": (f"Point {i}: keep the ledger row open until its test ran. " * 40)[:2000]}
        for i in range(60)
    ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", _SPILLED_CAP)
        spilled = _delivered_in_run()
    return {"first": _delivered_in_run(), "spilled": spilled, "refire": _delivered_in_run(carried_notes=notes, prior_run_ids=("run-0",))}


@_needs_plugin
def test_in_run_roadmap_script_stays_at_its_measured_size(in_run_sizes):
    assert in_run_sizes["spilled"] <= _IN_RUN_PIN
    assert in_run_sizes["first"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP


@_needs_plugin
def test_in_run_roadmap_refire_with_carried_notes_fits_the_runner_unsplit(in_run_sizes):
    assert in_run_sizes["spilled"] < in_run_sizes["refire"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_standalone_roadmap_fanout_script_keeps_ten_percent_headroom(repo):
    _put(repo)
    which = "standalone"
    got = compose_bytes(lambda: _compose_standalone(repo))
    where = f" (largest inlined component {got['largest_component']['name']}: {got['largest_component']['bytes']} bytes)" if "largest_component" in got else ""
    state = "refused at compose" if got["refused"] else "composed"
    assert got["total"] <= _CEILING, f"{which} {state} at {got['total']} bytes > {_CEILING} ceiling{where}"


def test_parse_cap_refusal_reads_total_and_largest_component():
    text = "composed ask script is over the Workflow runner's 524288-byte cap: 533824 bytes; largest inlined component other body lines (120579 bytes)"
    assert parse_cap_refusal(text) == {
        "total": 533824, "refused": True, "largest_component": {"name": "other body lines", "bytes": 120579},
    }
    assert "largest_component" not in parse_cap_refusal("x runner's 524288-byte cap: 600000 bytes")
    with pytest.raises(ValueError):
        parse_cap_refusal("some other refusal")
