"""The verify leg builds the measured rev before the scoped tests, and the ledger charter reads a HEAD-measured gate as evidence."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_contract import MEASURED_REV_ENV, MEASURED_REV_OP
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _JUDGE_KW, _compose
from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text

_CHARTER_CLAUSE = "candidate commit, so it is evidence about this run"
_REFUSED_CLAUSE = "when the measured-rev op refused, that gate measured HEAD, not the change"
#: Matches the launcher by its file name only: the directory ahead of it is a host path.
_MEASURED_COMMAND = re.compile(
    rf"First run `[^`]*?coordinator-invoke(\.exe)?\"? {re.escape(MEASURED_REV_OP)} "
)


@pytest.fixture(autouse=True)
def _one_literal_per_use_site(monkeypatch):
    """Compose without hoisting or sharing: either one folds repeated text into a constant, and the counts below
    would then count definitions instead of legs."""
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    for share in ("_share_body_blocks", "_share_arrow_clones"):
        monkeypatch.setattr(ask_compose, share, lambda script: script)
    literal_script_text(monkeypatch)


def test_measured_rev_instruction_precedes_the_scoped_test_instruction():
    script = _compose(**_JUDGE_KW)
    # Each verify agent starts with no context, so every leg that runs scoped tests (the review
    # wave's and the remnant re-verify's) carries its own measured-rev instruction.
    measured = [m.start() for m in _MEASURED_COMMAND.finditer(script)]
    scoped = [m.start() for m in re.finditer(re.escape("Run the scoped test targets: ["), script)]
    assert len(measured) == len(scoped) >= 1
    previous_scoped = -1
    for rev_at, scoped_at in zip(measured, scoped):
        assert previous_scoped < rev_at < scoped_at
        previous_scoped = scoped_at
    assert f"{MEASURED_REV_ENV} set to that sha in the test process environment" in script
    assert "export_dir" not in script and "export: true" not in script
    assert "in the working tree with" in script
    assert "report the refusal as a red verify result; never fall back to the working tree" in script
    assert "run the tests without it" not in script


def test_the_instruction_passes_the_run_id_and_the_manifest_writes():
    script = _compose(**_JUDGE_KW)
    commands = [m.start() for m in _MEASURED_COMMAND.finditer(script)]
    assert commands
    for i in commands:
        window = script[i : i + 400]
        assert "_runId" in window and "_manifest.review_declared_paths" in window


def test_the_ledger_charter_carries_the_measured_gate_clause():
    script = _compose(**_JUDGE_KW)
    assert _CHARTER_CLAUSE in script and _REFUSED_CLAUSE in script
    assert 'never "no change"' in script


def test_the_ledger_check_halt_precedes_the_closeable_terminal_commit():
    script = _compose(**_JUDGE_KW)
    halt = script.index("halted: 'ledger-check'")
    assert halt < script.index("  _nextAction = _closeable")
    assert all(m.start() > halt for m in re.finditer(r"--from-task-output", script))


def test_no_posix_env_prefix_names_the_measured_env():
    script = _compose(**_JUDGE_KW)
    assert not re.search(rf"{MEASURED_REV_ENV}=\S", script)
    assert not re.search(rf"\bexport {MEASURED_REV_ENV}", script)
