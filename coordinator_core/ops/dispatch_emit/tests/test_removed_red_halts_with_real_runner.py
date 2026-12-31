"""A fix leg that removes or renames the red test does not clear it: the real runner's answer, unchanged, reaches the
composed review recovery and halts as tests not run, naming the test."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit.ask_compose import HALT_TESTS_NOT_RUN
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL
from coordinator_core.ops.tests.test_test_leg_run_requested_test_gone import _put, repo  # noqa: F401

from .test_ask_compose_halt_self_correction import _OWN, _OWN_TEST, _OWNED, _done, _drive, _labels, _red

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_KEPT = "def test_b():\n    assert True\n"


def _answer(root, body) -> dict:
    """What the halt re-verify command prints after the fix leg left `body` as the red test's file."""
    if body is None:
        (root / _OWN_TEST).unlink(missing_ok=True)
        _put(root, "pkg/tests/test_near.py", _KEPT)
    else:
        _put(root, _OWN_TEST, body)
    out = root.parent / "halt-reverify-tests.json"
    beside = [_OWN_TEST] if body else ["pkg/tests/test_near.py"]
    tlr.main(["--repo-root", str(root), "--out", str(out), "--", _OWNED, *beside])
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("body", [_KEPT, _KEPT + "\n\ndef test_a_renamed():\n    assert True\n", "VALUE = 1\n", None],
                         ids=["removed", "renamed", "file-emptied", "file-deleted"])
def test_a_red_test_the_fix_leg_took_away_halts_naming_it(repo, body):  # noqa: F811
    answer = _answer(repo, body)
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": answer, "slices": []}] * 3},
    )

    assert out["halted"] is not None
    assert out["halted"]["halted"] == HALT_TESTS_NOT_RUN
    assert [i["id"] for i in out["halted"]["blocking_items"]] == [_OWNED]


def test_a_red_test_the_fix_leg_really_fixed_does_not_halt(repo):  # noqa: F811
    answer = _answer(repo, "def test_a():\n    assert True\n")
    out = _drive(reverify=_red(_OWNED),
                 replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": answer, "slices": []}]})

    assert answer["status_after"] == "pass" and out["halted"] is None
    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
