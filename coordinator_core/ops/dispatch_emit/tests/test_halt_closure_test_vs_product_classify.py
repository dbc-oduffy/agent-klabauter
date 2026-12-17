"""The halt closure classifies test vs product by collection rules, never a `test_` basename alone: a
`test_*.py` outside a `tests/` dir that defines no collectable test is a product module a staged test imports."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_landed_closure as hlc
from coordinator_core.ops.dispatch_emit import halted_record_eviction as hre
from coordinator_core.ops.dispatch_emit import land_run

PRODUCT = "pkg/test_transform.py"
TEST = "pkg/tests/test_parse_cost.py"
GENUINE_HELPER = "pkg/tests/test_helper_cases.py"
GENUINE_TEST = "pkg/tests/test_uses_helper.py"
FLAT_TEST = "pkg/test_flat_cases.py"
PRODUCT_TEXT = "_PARSED = {}\n\n\ndef transform():\n    return _PARSED\n"
TEST_TEXT = "from pkg import test_transform\n\n\ndef test_x():\n    assert test_transform.transform() == {}\n"
HELPER_TEXT = "def test_cases():\n    assert True\n\n\nCASES = [1]\n"
GENUINE_TEST_TEXT = "from pkg.tests.test_helper_cases import CASES\n\n\ndef test_y():\n    assert CASES\n"
FLAT_TEXT = "def test_flat():\n    assert True\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


@pytest.fixture
def tree(tmp_path):
    for rel in ("pkg/__init__.py", "pkg/tests/__init__.py"):
        _write(tmp_path, rel, "")
    _write(tmp_path, PRODUCT, PRODUCT_TEXT)
    _write(tmp_path, TEST, TEST_TEXT)
    _write(tmp_path, GENUINE_HELPER, HELPER_TEXT)
    _write(tmp_path, GENUINE_TEST, GENUINE_TEST_TEXT)
    _write(tmp_path, FLAT_TEST, FLAT_TEXT)
    return tmp_path


def test_a_test_prefixed_module_with_no_collectable_test_is_product(tree):
    assert hlc.is_test_module(tree, PRODUCT) is False
    assert land_run._is_test_importer(tree, PRODUCT) is False


def test_a_test_prefixed_module_that_defines_a_test_or_sits_under_tests_is_a_test(tree):
    for rel in (FLAT_TEST, TEST, GENUINE_HELPER, "pkg/x_test.py", "pkg/conftest.py"):
        assert hlc.is_test_module(tree, rel) is True, rel
        assert land_run._is_test_importer(tree, rel) is True, rel
    assert hlc.is_test_module(tree, "pkg/plain.py") is False


def test_the_real_percolate_module_is_product_at_head():
    root = Path(__file__).resolve().parents[4]
    rel = "coordinator_core/percolate/test_transform_parity.py"
    assert (root / rel).is_file()
    assert hlc.is_test_module(root, rel) is False
    assert land_run._is_test_importer(root, rel) is False


def test_close_landing_withholds_the_staged_test_with_its_withheld_test_named_product(tree):
    landing, _pulled, withheld = hlc.close_landing(
        tree, [TEST], [], {PRODUCT, TEST}, {PRODUCT: "halt-record-only"}, dirty={PRODUCT, TEST},
    )

    assert TEST not in landing
    assert TEST in withheld and PRODUCT in withheld


def test_the_halt_record_eviction_withholds_the_staged_test_with_the_product(tree):
    paths = [TEST, GENUINE_TEST]
    withheld = {PRODUCT: "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tree, paths, withheld)

    assert paths == [GENUINE_TEST]
    assert withheld[TEST] == f"{hre.WITHHELD_WITH_PRODUCT}: {PRODUCT}"


def test_land_run_withheld_import_pass_drops_the_test_importing_the_withheld_product(tree):
    out = land_run._tests_importing_dropped_modules(tree, [TEST, GENUINE_TEST], {PRODUCT})

    assert out == {TEST: f"{land_run.TEST_WITHOUT_SOURCE}: {PRODUCT}"}


def test_close_over_withholds_a_test_importing_only_head_names_of_a_withheld_test_named_product(tree):
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

    fresh = ohc.close_over(tree, [TEST, GENUINE_TEST], [PRODUCT], own_sources=[PRODUCT, TEST])

    assert TEST in fresh and GENUINE_TEST not in fresh


def test_a_genuine_test_to_test_import_still_lands(tree):
    landing, _pulled, withheld = hlc.close_landing(
        tree, [GENUINE_TEST, GENUINE_HELPER], [], {GENUINE_TEST, GENUINE_HELPER, PRODUCT},
        {PRODUCT: "halt-record-only"}, dirty={GENUINE_TEST, GENUINE_HELPER, PRODUCT},
    )

    assert set(landing) == {GENUINE_TEST, GENUINE_HELPER}
    assert GENUINE_TEST not in withheld and GENUINE_HELPER not in withheld
    assert land_run._tests_importing_dropped_modules(tree, [GENUINE_TEST], {PRODUCT}) == {}


def test_a_test_prefixed_product_is_not_paired_as_the_test_of_a_phantom_source(tree):
    assert hlc._partners(tree, PRODUCT) == ["pkg/test_test_transform.py", "pkg/tests/test_test_transform.py"]
    assert "pkg/flat_cases.py" in hlc._partners(tree, FLAT_TEST)
