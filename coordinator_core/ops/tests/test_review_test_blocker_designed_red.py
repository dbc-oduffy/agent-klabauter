"""A designed_red failing node yields no blocker; an unmarked one still does."""

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify
from coordinator_core.ops.review_test_blocker import (
    NON_GATING_MARKERS,
    from_reverify,
    is_designed_red,
    is_non_gating,
    non_gating_ids,
    own_diff_blockers,
)

RED_MODULE = "import pytest\npytestmark = pytest.mark.designed_red\n\ndef test_x():\n    assert False\n"
PLAIN_MODULE = "def test_x():\n    assert False\n\n@pytest.mark.designed_red\ndef test_dec():\n    assert False\n"


def _tree(tmp_path) -> str:
    (tmp_path / "red.py").write_text(RED_MODULE)
    (tmp_path / "plain.py").write_text(PLAIN_MODULE)
    return str(tmp_path)


def _result(*ids):
    return {"failing": list(ids)}


def test_module_level_pytestmark_excluded_unmarked_kept(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    r = _result("red.py::test_x", "plain.py::test_x")
    assert [b.node_id for b in from_reverify(r, root)] == ["plain.py::test_x"]
    assert [b.node_id for b in own_diff_blockers(r, ["red.py", "plain.py"], root)] == ["plain.py::test_x"]


def test_function_decorator_excluded_sibling_function_kept(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    r = _result("plain.py::test_dec", "plain.py::test_x")
    assert [b.node_id for b in from_reverify(r, root)] == ["plain.py::test_x"]


def test_list_pytestmark_and_cwd_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "m.py").write_text("import pytest\npytestmark = [pytest.mark.slow, pytest.mark.designed_red]\n")
    monkeypatch.chdir(tmp_path)
    assert is_designed_red("m.py::test_a[param]")
    assert from_reverify(_result("m.py::test_a")) == []


def test_missing_file_still_blocks(tmp_path: Path) -> None:
    assert [b.node_id for b in from_reverify(_result("nope.py::t"), str(tmp_path))] == ["nope.py::t"]


def test_edited_module_is_reread(tmp_path: Path) -> None:
    p = tmp_path / "e.py"
    p.write_text("def test_a():\n    pass\n")
    assert is_designed_red("e.py::test_a", str(tmp_path)) is False
    p.write_text("import pytest\npytestmark = pytest.mark.designed_red\n" + "# pad\n" * 3)
    assert is_designed_red("e.py::test_a", str(tmp_path)) is True


def test_non_gating_markers_equal_the_land_tier_exclusion() -> None:
    assert set(NON_GATING_MARKERS) == set(clean_overlay_verify.TIER_EXCLUDED)


@pytest.mark.parametrize("tier", NON_GATING_MARKERS)
def test_every_non_gating_tier_is_excluded_from_blockers(tmp_path: Path, tier: str) -> None:
    (tmp_path / "t.py").write_text(f"import pytest\npytestmark = pytest.mark.{tier}\n")
    (tmp_path / "d.py").write_text(f"import pytest\n\n@pytest.mark.{tier}\nclass TestA:\n    def test_a(self): ...\n")
    assert is_non_gating("t.py::test_x", str(tmp_path))
    assert is_non_gating("d.py::TestA::test_a", str(tmp_path))
    assert from_reverify(_result("t.py::test_x", "d.py::TestA::test_a"), str(tmp_path)) == []


def test_gating_marker_and_missing_file_are_not_non_gating(tmp_path: Path) -> None:
    (tmp_path / "s.py").write_text("import pytest\npytestmark = pytest.mark.slow\n")
    assert not is_non_gating("s.py::t", str(tmp_path))
    assert not is_non_gating("gone.py::t", str(tmp_path))


def test_non_gating_ids_sorted_unique_subset(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    ids = ["red.py::test_x", "plain.py::test_x", "plain.py::test_dec", "red.py::test_x", "nope.py::t"]
    assert non_gating_ids(ids, root) == ["plain.py::test_dec", "red.py::test_x"]
    assert non_gating_ids([], root) == []

