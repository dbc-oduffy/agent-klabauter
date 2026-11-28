"""A refactor-naming intent floors at L, through `floor` and through the sizing-assemble entry point."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.sizing_floor import floor, names_refactor

_BIN = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "sizing-assemble.py"

REFACTOR_ASK = "refactor the unimatrix process model"
ELEVEN_PARTS = "Refactor: " + " ".join(f"P-{c}" for c in "ABCDEFGHIJK")


@pytest.fixture(autouse=True)
def _engine_root_is_this_tree(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(_BIN.parents[2]))


def _main(argv):
    if str(_BIN.parent) not in sys.path:
        sys.path.insert(0, str(_BIN.parent))
    spec = importlib.util.spec_from_file_location("sizing_assemble_bin_refactor", _BIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.main(argv)


@pytest.mark.parametrize(
    "intent",
    ["refactor the engine", "Refactoring the engine", "REFACTORS everywhere", "we refactored it", "a big (refactor)"],
)
def test_refactor_word_forms_floor_at_l(intent):
    assert floor(intent).tshirt_floor == "L"


@pytest.mark.parametrize("intent", ["fix a typo", "prefactor", "refactorable", "", None])
def test_non_refactor_intent_keeps_part_count_floor(intent):
    assert floor(intent).tshirt_floor == "XS"


def test_non_refactor_part_count_floor_unchanged():
    assert floor("P-A P-B").tshirt_floor == "S"
    assert not names_refactor("P-A P-B")


def test_higher_part_count_floor_still_wins():
    assert floor(ELEVEN_PARTS).tshirt_floor == "XL"


def test_refactor_floor_never_lowers_a_part_count_floor():
    assert floor("refactor P-A P-B P-C P-D P-E P-F P-G P-H").tshirt_floor == "L"


@pytest.mark.parametrize("shirt", ["XS", "S", "M"])
def test_entry_point_refuses_below_l_for_a_refactor(shirt, capsys):
    assert _main(["--intent", REFACTOR_ASK, "--tshirt", shirt]) == 2
    assert "below the floor L" in capsys.readouterr().err


def test_entry_point_does_not_floor_refuse_l(capsys):
    _main(["--intent", REFACTOR_ASK, "--tshirt", "L"])
    assert "below the floor" not in capsys.readouterr().err


def test_entry_point_floor_output_for_a_refactor(capsys):
    assert _main(["--floor", "--intent", REFACTOR_ASK]) == 0
    assert json.loads(capsys.readouterr().out)["tshirt_floor"] == "L"


def test_entry_point_floor_output_for_a_refactor_with_eleven_parts(capsys):
    assert _main(["--floor", "--intent", ELEVEN_PARTS]) == 0
    assert json.loads(capsys.readouterr().out)["tshirt_floor"] == "XL"


def test_entry_point_non_refactor_xs_is_not_refused(capsys):
    _main(["--intent", "fix a typo", "--tshirt", "XS"])
    assert "below the floor" not in capsys.readouterr().err
