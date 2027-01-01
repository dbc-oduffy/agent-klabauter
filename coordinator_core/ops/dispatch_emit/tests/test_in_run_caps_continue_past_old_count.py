"""No fixed attempt count stops a run: each former cap (recovery 2, remnant 1, replan 2, in-run remedy 2) continues
past its old number while a clearance witness exists and holds with a notice when none does."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import ledger_recovery as lr
from coordinator_core.ops.dispatch_emit import self_correction as sc
from coordinator_core.ops.dispatch_emit.ledger_recovery import LEDGER_REVERIFY_LABEL, REMNANT_LABEL, REMNANT_REVERIFY_LABEL
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_ledger_recovery_loop as loop
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_remnant_completion as remnant
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_replan_attempt_research as replan
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import stage_root  # noqa: F401


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch):
    """These tests read the composed script by its source spelling, so the identifier rename and the minify stay off."""
    from coordinator_core.ops.dispatch_emit import script_minify, script_rename

    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_compose")]

_FIXED = {"status": "DONE", "paths": ["pkg/a.py"], "reason": "fixed"}


def test_the_old_cap_constants_are_gone() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    for module in (lr, sc, hrc, ask_compose):
        left = [n for n in dir(module) if n.endswith(("_ATTEMPT_CAP", "_CORRECTION_CAP")) or (n.startswith("MAX_") and n.endswith("_ATTEMPTS"))]
        assert left == [], (module.__name__, left)


def test_recovery_runs_a_third_pass_while_each_pass_closes_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    three = loop._unmet(["C1: g1", "C1: g2", "C1: g3"])
    two = loop._unmet(["C1: g2", "C1: g3"])
    one = loop._unmet(["C1: g3"])
    out = loop._run(
        loop._script(monkeypatch), items=[three],
        replies={"ledger-fix:C1": _FIXED, LEDGER_REVERIFY_LABEL: [{"items": [two]}, {"items": [one]}, {"items": [loop._MET]}]},
    )

    assert loop._fix_labels(out) == ["ledger-fix:C1"] * 3
    rec = loop._record(out)["chunks"]["C1"]
    assert rec["status"] == "fixed" and rec["attempts"] == 3
    assert out["result"]["halted_by"] is None
    assert "cap" not in loop._record(out)


def test_recovery_holds_the_chunk_with_a_notice_when_a_pass_closes_no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    out = loop._run(
        loop._script(monkeypatch), items=[loop._NAMED],
        replies={"ledger-fix:C1": _FIXED, LEDGER_REVERIFY_LABEL: {"items": [loop._NAMED]}},
    )

    assert loop._fix_labels(out) == ["ledger-fix:C1"]
    rec = loop._record(out)["chunks"]["C1"]
    assert rec["status"] == "exhausted" and rec["last_reason"] == sc.NO_PROGRESS
    assert loop._params(loop._commit_prompt(out))[lr.RECOVERY_WITHHELD_PARAM] == ["C1"]
    assert lr.STATUS_REASON[lr.STATUS_EXHAUSTED] == lr.NO_PROGRESS_HELD


def test_remnant_runs_a_second_pass_while_a_pass_closes_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    first = loop._unmet(["gap one"], rid="R1")
    second = loop._unmet(["gap two"], rid="R3")
    met3 = {**loop._MET, "id": "R3"}
    out = remnant._run(
        remnant._script(monkeypatch), items=[first, second],
        replies={
            REMNANT_LABEL: remnant._DONE,
            REMNANT_REVERIFY_LABEL: [{"items": [loop._MET, second]}, {"items": [loop._MET, met3]}],
        },
    )

    labels = remnant._labels(out)
    assert labels.count(REMNANT_LABEL) == 2 and labels.count(REMNANT_REVERIFY_LABEL) == 2
    assert remnant._record(out)["status"] == "fixed"
    assert "cap" not in remnant._record(out)


def test_remnant_holds_when_a_pass_closes_no_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    out = remnant._run(
        remnant._script(monkeypatch), items=[remnant._ORPHAN],
        replies={REMNANT_LABEL: remnant._DONE, REMNANT_REVERIFY_LABEL: {"items": [remnant._ORPHAN]}},
    )

    assert remnant._labels(out).count(REMNANT_LABEL) == 1
    assert out["result"]["halted_by"]["halted"] == "ledger-check"
    assert remnant._record(out)["status"] == "exhausted"


@pytest.fixture
def uncapped_runner(monkeypatch: pytest.MonkeyPatch, m_plus_known_arm) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)


def _repeats(regate: list, pulled: list) -> bool:
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    block = replan._pulled_block()
    start = block.index("const _blockKey")
    decl = block[start : block.index("_pullFindings =", start)]
    js = (
        "const _ZA = Array.isArray, _ZJ = JSON.stringify;"  # the composer's shared aliases, declared at the script head
        f"const _blitz = {json.dumps({'regate': {'pulled': regate}, 'pulled': pulled})};"
        f"const _pulledEntry = _blitz.pulled[0];{decl}\nconsole.log(JSON.stringify(_pullRepeats() > 0));"
    )
    done = subprocess.run(
        ["node", "-"], input=js, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip())


def test_a_fourth_pull_with_a_changed_blocking_set_is_not_held_for_research(uncapped_runner) -> None:
    entry = lambda *b: {"planPath": "p", "blocking": list(b)}  # noqa: E731
    pulled = [entry("a")]
    assert _repeats([entry("b"), entry("c"), entry("d")], pulled) is False


def test_a_pull_repeating_an_earlier_blocking_set_is_held_for_research(uncapped_runner) -> None:
    entry = lambda *b: {"planPath": "p", "blocking": list(b)}  # noqa: E731
    assert _repeats([entry("b"), entry("c"), entry("a")], [entry("a")]) is True


def test_remedy_or_halt_continues_past_the_old_count_only_on_a_clearance_witness() -> None:
    calls: list[int] = []

    def until_fifth(n: int) -> str:
        calls.append(n)
        if n < 5:
            raise RuntimeError(f"not yet {n}")
        return "done"

    assert hrc.remedy_or_halt("targeted-tests-failed", until_fifth, lambda f: "held", cleared=lambda f: True) == "done"
    assert calls == [1, 2, 3, 4, 5]
    calls.clear()
    assert hrc.remedy_or_halt("targeted-tests-failed", until_fifth, lambda f: "held") == "held"
    assert calls == [1]


@pytest.mark.parametrize("done", [2, 3, 4, 9])
def test_retest_step_runs_past_the_old_count_unless_the_retest_repeats_its_witness(done: int) -> None:
    finding = ltt.zero_fail_finding("failing: coordinator_core/x/tests/test_a.py::test_one")
    witness = ltt.retest_step([finding], {})["witness"]

    moved = ltt.retest_step([finding], {ltt.RETEST_ATTEMPTS_PARAM: done, ltt.RETEST_WITNESS_PARAM: "other"})
    held = ltt.retest_step([finding], {ltt.RETEST_ATTEMPTS_PARAM: done, ltt.RETEST_WITNESS_PARAM: witness})

    assert moved["exhausted"] is False and moved["attempt"] == done + 1
    assert held["exhausted"] is True


def test_the_writes_replan_loop_continues_while_the_owed_set_shrinks_and_holds_when_it_does_not() -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    js = ask_compose._writes_replan_js("CALL()")

    assert "while (_wrOwed.length) {" in js and "_wrTry <" not in js
    assert "if (_wrOwed.length >= _wrBefore)" in js and "break;" in js


def test_the_commit_stage_red_fix_loop_has_no_count_and_holds_on_a_repeated_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_compose

    lines: list[str] = []
    ask_compose._append_docs_and_commit(
        lines, head="h", anchor="a", repo_root="/r", run_id="run-1", manifest_rel="m.json",
    )
    body = "\n".join(lines)

    assert "_redFixes" not in body and "_redSeen.includes(_redKey)" in body
    assert "_retestWitness" in body and "retest_witness" in body
