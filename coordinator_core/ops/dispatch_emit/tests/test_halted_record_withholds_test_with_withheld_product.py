"""A halt-record commit never carries a run-written test whose product it withholds: the test leaves with the
product (reason `withheld-with-product: <path>`), an unrelated test still lands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_eviction as hre
from coordinator_core.ops.dispatch_emit import terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    _landed,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PRODUCT = "pkg/ledger.py"
HELPER = "pkg/tests/test_ledger_helper.py"
TESTED = "pkg/tests/test_revise_dead.py"
VIA_HELPER = "pkg/tests/test_via_helper.py"
READS = "pkg/tests/test_reads_product.py"
LONE = "pkg/tests/test_unrelated.py"
PRODUCT_HEAD = "def old():\n    return 0\n"
PRODUCT_TREE = PRODUCT_HEAD + "\n\ndef fresh():\n    return 1\n"
HELPER_TEXT = "from pkg.ledger import fresh\n\n\ndef _get():\n    return fresh()\n"
HEAD_TEXT = "def test_x():\n    pass\n"
TESTED_TREE = "from pkg.ledger import fresh\n\n\ndef test_x():\n    assert fresh() == 1\n"
VIA_HELPER_TREE = "from pkg.tests.test_ledger_helper import _get\n\n\ndef test_x():\n    assert _get() == 1\n"
READS_TREE = "from pathlib import Path\n\n\ndef test_x():\n    assert Path('pkg/ledger.py').read_text()\n"
LONE_TREE = "def test_y():\n    assert True\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _stage_tree(root: Path, *, commit: bool = False) -> None:
    """The run edited PRODUCT (withheld from the halt commit) and four tests: three reach it, LONE does not."""
    heads = {PRODUCT: PRODUCT_HEAD, HELPER: HELPER_TEXT, TESTED: HEAD_TEXT, VIA_HELPER: HEAD_TEXT, READS: HEAD_TEXT, LONE: HEAD_TEXT}
    for rel, text in heads.items():
        _write(root, rel, text)
    if commit:
        _git(["add", *heads], root)
        _git(["commit", "-q", "-m", "pkg"], root)
    for rel, text in {
        PRODUCT: PRODUCT_TREE, TESTED: TESTED_TREE, VIA_HELPER: VIA_HELPER_TREE, READS: READS_TREE, LONE: LONE_TREE,
    }.items():
        _write(root, rel, text)


def test_a_staged_test_reaching_a_withheld_product_leaves_with_it(tmp_path):
    _stage_tree(tmp_path)
    paths = [TESTED, VIA_HELPER, READS, LONE]
    withheld = {PRODUCT: "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tmp_path, paths, withheld)

    why = f"{hre.WITHHELD_WITH_PRODUCT}: {PRODUCT}"
    assert paths == [LONE]
    assert withheld[TESTED] == why and withheld[VIA_HELPER] == why and withheld[READS] == why
    assert LONE not in withheld


def test_a_test_beside_a_withheld_product_it_does_not_reach_still_lands(tmp_path):
    _stage_tree(tmp_path)
    paths = [LONE]
    withheld = {PRODUCT: "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tmp_path, paths, withheld)

    assert paths == [LONE] and list(withheld) == [PRODUCT]


def test_a_test_that_cannot_be_analysed_is_not_landed_beside_a_withheld_product(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

    _stage_tree(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("unparsable")

    monkeypatch.setattr(ohc, "_imported_files", boom)
    paths = [LONE]
    withheld = {PRODUCT: "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tmp_path, paths, withheld)

    assert paths == [] and withheld[LONE].startswith(f"{hre.WITHHELD_WITH_PRODUCT}: ")


def test_a_non_python_test_path_is_outside_the_withhold(tmp_path):
    _stage_tree(tmp_path)
    shell_test = "pkg/tests/test_reads.sh"
    _write(tmp_path, shell_test, "cat pkg/ledger.py\n")
    paths = [shell_test]

    hre.withhold_tests_of_withheld_product(tmp_path, paths, {PRODUCT: "halt-record-only"})

    assert paths == [shell_test]


def test_the_eviction_follows_is_test_module_where_the_classifiers_disagree(tmp_path):
    from coordinator_core.git.checkpoint_hunks import _is_test_path
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import is_test_module

    _stage_tree(tmp_path)
    conftest = "pkg/conftest.py"
    support = "pkg/test_support.py"
    _write(tmp_path, conftest, "from pkg.ledger import fresh\n")
    _write(tmp_path, support, "from pkg.ledger import fresh\n\n\ndef helper():\n    return fresh()\n")
    assert is_test_module(tmp_path, conftest) and not _is_test_path(conftest)
    assert not is_test_module(tmp_path, support) and _is_test_path(support)
    paths = [conftest, support]
    withheld = {PRODUCT: "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tmp_path, paths, withheld)

    assert paths == [support]
    assert withheld[conftest] == f"{hre.WITHHELD_WITH_PRODUCT}: {PRODUCT}" and support not in withheld


def test_no_withheld_path_withholds_nothing(tmp_path):
    _stage_tree(tmp_path)
    paths = [TESTED, LONE]

    hre.withhold_tests_of_withheld_product(tmp_path, paths, {})

    assert paths == [TESTED, LONE]


def test_a_backslashed_withheld_path_is_matched(tmp_path):
    _stage_tree(tmp_path)
    paths = [TESTED.replace("/", "\\"), LONE]
    withheld = {PRODUCT.replace("/", "\\"): "halt-record-only"}

    hre.withhold_tests_of_withheld_product(tmp_path, paths, withheld)

    assert paths == [LONE]


def test_an_eviction_landable_test_of_a_withheld_product_is_not_landed(repo):
    """The plan_tree_eviction route: both tests' recorded blobs equal their bytes, so each is landable; the
    product is withheld by another leg and so never parked."""
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    _stage_tree(repo, commit=True)
    for rel, text in {PRODUCT: PRODUCT_TREE, TESTED: TESTED_TREE, LONE: LONE_TREE}.items():
        _write(repo, rel, text)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    blobs = {p: _git(["hash-object", p], repo).strip() for p in (TESTED, LONE)}
    _write(repo, f"{record}/{WITHHELD_OWN_DELTA_FILE}", json.dumps({"paths": {p: {"blob": b} for p, b in blobs.items()}}))
    withheld = {PRODUCT: "halt-record-only"}
    paths: list = []

    hre.plan_tree_eviction(repo, record, [TESTED, LONE], {TESTED, LONE}, [TESTED, LONE], withheld, paths)

    assert LONE in paths and TESTED not in paths
    assert withheld[TESTED] == f"{hre.WITHHELD_WITH_PRODUCT}: {PRODUCT}"
    assert LONE not in withheld


def _halted_run(root: Path) -> None:
    _stage_tree(root, commit=True)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "review_blocked",
        "run_artifacts": {"withheld": {PRODUCT: "halt-record-only"}},
    }))
    baseline = {p: _git(["hash-object", "-w", p], root).strip() for p in (PRODUCT, TESTED, LONE)}
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))


def test_the_halt_commit_carries_neither_product_nor_its_test(repo):
    _halted_run(repo)

    out = terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=repo / ".git")

    landed = set(_landed(repo, out, "--name-only")) if out.get("sha") else set()
    assert PRODUCT not in landed and TESTED not in landed and VIA_HELPER not in landed
    assert (repo / TESTED).read_text(encoding="utf-8") == TESTED_TREE
    assert (repo / PRODUCT).read_text(encoding="utf-8") == PRODUCT_TREE
