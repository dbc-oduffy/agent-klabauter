"""A mirrored session is labelled with the box it runs on, never with another box's ssh alias."""
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def roster(monkeypatch):
    """The roster module with an empty `_ADDRESS_BOXES` cache, whatever a prior test learned."""
    spec = importlib.util.spec_from_file_location("unimatrix_roster_true_box", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_ADDRESS_BOXES", {})
    return mod


def test_alias_naming_another_box_loses_to_the_rows_own_box(roster):
    assert roster.labelled("group-em-5a", "gipsy", "machine-a") == "group-em-5a.machine-a"


def test_mirror_entry_name_uses_the_row_box_not_the_reaching_alias(roster):
    entry = {"name": "group-em-5a", "unimatrixBox": "machine-a"}
    name = roster.mirror_entry_name(entry, "me@gipsy", "/tmp/cc-socks/1.sock", scan=[])
    assert name == "group-em-5a.machine-a"


@pytest.mark.parametrize("remote,box", [("Mac-mini.local", "mac-mini"), ("machine-a", "machine-a"),
                                        ("machine-a-lan", "machine-a")])
def test_alias_of_the_same_box_keeps_its_spelling(roster, remote, box):
    assert roster.labelled("x-1", remote, box) == f"x-1.{roster.stable_label(remote)}"


def test_no_row_box_falls_back_to_the_alias(roster):
    assert roster.labelled("x-1", "gipsy") == "x-1.gipsy"
