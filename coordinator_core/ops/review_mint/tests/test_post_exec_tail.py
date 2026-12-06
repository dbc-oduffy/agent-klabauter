"""Tests for the pure post_exec_tail interface."""

from __future__ import annotations

import dataclasses

import pytest

from coordinator_core.ops.review_mint import post_exec_tail as pet


def test_three_wave_shared_file_quiescence_includes_later_row() -> None:
    waves = [["A", "B"], ["C"], ["D"]]
    writes = {"A": ["x/a.py", "shared.py"], "B": ["x/b.py"], "C": ["c.py"], "D": ["shared.py"]}
    g = pet.review_groups(waves, writes)
    assert [x.index for x in g] == [0, 1, 2]
    assert g[0].rows == ("A", "B")
    assert g[0].paths == ("shared.py", "x/a.py", "x/b.py")
    assert set(g[0].quiescence_rows) == {"A", "B", "D"}
    assert g[1].quiescence_rows == ("C",)
    assert set(g[2].quiescence_rows) == {"A", "D"}


def test_group_with_all_paths_in_later_wave_still_emitted() -> None:
    g = pet.review_groups([["A"], ["B"]], {"A": ["f.py"], "B": ["f.py"]})
    assert len(g) == 2
    assert set(g[0].quiescence_rows) == {"A", "B"}


def test_empty_waves_skipped_and_indices_dense() -> None:
    g = pet.review_groups([[], ["A"], [], ["B"]], {"A": ["a"], "B": ["b"]})
    assert [x.index for x in g] == [0, 1]
    assert [x.rows for x in g] == [("A",), ("B",)]


def test_windows_separators_normalised() -> None:
    g = pet.review_groups([["A"], ["B"]], {"A": ["pkg\\m.py"], "B": ["pkg/m.py"]})
    assert g[0].paths == ("pkg/m.py",)
    assert set(g[0].quiescence_rows) == {"A", "B"}


def test_group_is_frozen() -> None:
    g = pet.review_groups([["A"]], {"A": ["a"]})[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        g.index = 5  # type: ignore[misc]


def test_no_fixed_verify_wall_budget_remains() -> None:
    assert not hasattr(pet, "bounded_js") and not hasattr(pet, "VERIFY_WALL_BUDGET_S")


def test_group_slice_prefix_names_the_range_it_freezes() -> None:
    a, b = "a" * 40, "b" * 40
    assert pet.group_slice_prefix("k", 0, a) == f"k.g0-{'a' * 12}-prep"
    assert pet.group_slice_prefix("k", 0, a) == pet.group_slice_prefix("k", 0, a)
    assert pet.group_slice_prefix("k", 0, a) != pet.group_slice_prefix("k", 0, b)
