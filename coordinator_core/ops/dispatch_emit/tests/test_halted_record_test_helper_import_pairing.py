"""A halt commit never lands a run's test while withholding the product the test reaches only through a
shared helper test module (the 05741b land_run witness): the test leaves with the product, an unrelated test lands."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import own_hunk_candidate, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    _landed,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SOURCE = "pkg/land.py"
HELPER = "pkg/tests/test_land_product.py"
WITNESS = "pkg/tests/test_land_already_landed_noop.py"
LONE = "pkg/tests/test_unrelated.py"
SOURCE_HEAD = "".join(f"line{i}\n" for i in range(1, 9))
SOURCE_PEER = SOURCE_HEAD.replace("line2\n", "PEER\n")
SOURCE_TREE = SOURCE_PEER + "\n\ndef fresh():\n    return 1\n"
HELPER_TEXT = "from pkg.land import fresh\n\n\ndef _land():\n    return fresh()\n"
WITNESS_HEAD = "def test_x():\n    pass\n"
WITNESS_TREE = "from pkg.tests.test_land_product import _land\n\n\ndef test_x():\n    assert _land() == 1\n"
LONE_HEAD = "def test_y():\n    pass\n"
LONE_TREE = "def test_y():\n    assert True\n"


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _blob(root, rel: str, text: str) -> str:
    _write(root, rel, text)
    return _git(["hash-object", "-w", rel], root).strip()


def _halted_run(root) -> None:
    """SOURCE's baseline already carries a peer hunk, so it is withheld whole; the run edited WITNESS (which
    names only the committed helper) and LONE (imports nothing withheld)."""
    heads = {SOURCE: SOURCE_HEAD, HELPER: HELPER_TEXT, WITNESS: WITNESS_HEAD, LONE: LONE_HEAD}
    for rel, text in heads.items():
        _write(root, rel, text)
    _git(["add", *heads], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    baseline = {
        SOURCE: _blob(root, SOURCE, SOURCE_PEER),
        WITNESS: _blob(root, WITNESS, WITNESS_HEAD),
        LONE: _blob(root, LONE, LONE_HEAD),
    }
    for rel, text in {SOURCE: SOURCE_TREE, WITNESS: WITNESS_TREE, LONE: LONE_TREE}.items():
        _write(root, rel, text)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "review_blocked",
        "run_artifacts": {"withheld": {p: "halt-record-only" for p in baseline}},
    }))
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def test_a_test_reaching_a_withheld_own_source_through_a_helper_is_withheld_with_it(repo):
    _halted_run(repo)

    out = _land(repo)

    assert out["withheld"][WITNESS] == own_hunk_candidate.TEST_OF_WITHHELD_REASON, out["withheld"]
    landed = _landed(repo, out, "--name-only")
    assert WITNESS not in landed and SOURCE not in landed
    assert (repo / WITNESS).read_text(encoding="utf-8") == WITNESS_TREE


def test_an_unrelated_test_still_lands_beside_the_helper_pairing(repo):
    _halted_run(repo)

    out = _land(repo)

    assert out["withheld"].get(LONE) != own_hunk_candidate.TEST_OF_WITHHELD_REASON
    assert (repo / LONE).read_text(encoding="utf-8") == LONE_TREE


def _staged(root) -> None:
    _write(root, SOURCE, SOURCE_HEAD)
    _write(root, HELPER, HELPER_TEXT)
    _write(root, WITNESS, WITNESS_TREE)
    _write(root, LONE, LONE_TREE)


def test_close_over_follows_a_helper_import_to_the_withheld_source(tmp_path):
    _staged(tmp_path)

    found = own_hunk_candidate.close_over(tmp_path, [WITNESS, LONE], [SOURCE], own_sources=[SOURCE])

    assert found == {WITNESS: own_hunk_candidate.TEST_OF_WITHHELD_REASON}


def test_a_helper_reaching_a_source_the_run_does_not_own_leaves_the_test_landing(tmp_path):
    _staged(tmp_path)

    assert own_hunk_candidate.close_over(tmp_path, [WITNESS], [SOURCE], own_sources=[LONE]) == {}


def test_a_relative_helper_import_is_followed(tmp_path):
    _staged(tmp_path)
    _write(tmp_path, WITNESS, "from .test_land_product import _land\n\n\ndef test_x():\n    assert _land()\n")

    found = own_hunk_candidate.close_over(tmp_path, [WITNESS], [SOURCE], own_sources=[SOURCE])

    assert found == {WITNESS: own_hunk_candidate.TEST_OF_WITHHELD_REASON}


def test_an_import_cycle_between_helpers_terminates_without_a_match(tmp_path):
    _staged(tmp_path)
    _write(tmp_path, HELPER, "from pkg.tests.test_unrelated import test_y\n")
    _write(tmp_path, LONE, "from pkg.tests.test_land_product import _land\n")

    assert own_hunk_candidate.close_over(tmp_path, [WITNESS, LONE], [SOURCE], own_sources=[SOURCE]) == {}
