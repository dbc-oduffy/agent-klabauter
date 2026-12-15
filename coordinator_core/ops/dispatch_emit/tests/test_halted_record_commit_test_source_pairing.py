"""A halt commit lands a run's test and its run-owned source together or neither: a test whose import line
names a withheld own module leaves with it, even when its name is not `test_<stem>.py`."""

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

SOURCE = "pkg/headless.py"
PAIRED = "pkg/tests/test_headless_terminal_releases_reservation.py"
LONE = "pkg/tests/test_unrelated.py"
SOURCE_HEAD = "".join(f"line{i}\n" for i in range(1, 9))
SOURCE_PEER = SOURCE_HEAD.replace("line2\n", "PEER\n")
SOURCE_TREE = SOURCE_PEER + "\n\ndef fresh():\n    return 1\n"
PAIRED_HEAD = "def test_x():\n    pass\n"
PAIRED_TREE = "from pkg import headless\n\n\ndef test_x():\n    assert headless.fresh() == 1\n"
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
    """SOURCE's baseline already carries a peer hunk, so it is withheld whole; the run edited PAIRED (an
    importer of it) and LONE (imports nothing withheld)."""
    heads = {SOURCE: SOURCE_HEAD, PAIRED: PAIRED_HEAD, LONE: LONE_HEAD}
    for rel, text in heads.items():
        _write(root, rel, text)
    _git(["add", *heads], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    baseline = {
        SOURCE: _blob(root, SOURCE, SOURCE_PEER),
        PAIRED: _blob(root, PAIRED, PAIRED_HEAD),
        LONE: _blob(root, LONE, LONE_HEAD),
    }
    for rel, text in {SOURCE: SOURCE_TREE, PAIRED: PAIRED_TREE, LONE: LONE_TREE}.items():
        _write(root, rel, text)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "review_blocked",
        "run_artifacts": {"withheld": {p: "halt-record-only" for p in baseline}},
    }))
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def test_a_test_importing_a_withheld_own_source_is_withheld_with_it(repo):
    _halted_run(repo)

    out = _land(repo)

    assert out["withheld"][PAIRED] == own_hunk_candidate.TEST_OF_WITHHELD_REASON, out["withheld"]
    landed = _landed(repo, out, "--name-only")
    assert PAIRED not in landed and SOURCE not in landed
    assert (repo / PAIRED).read_text(encoding="utf-8") == PAIRED_TREE


def test_a_test_with_no_withheld_sibling_is_not_paired_out(repo):
    _halted_run(repo)

    out = _land(repo)

    assert out["withheld"].get(LONE) != own_hunk_candidate.TEST_OF_WITHHELD_REASON
    assert (repo / LONE).read_text(encoding="utf-8") == LONE_TREE


def _staged(root) -> None:
    _write(root, SOURCE, SOURCE_HEAD)
    _write(root, PAIRED, PAIRED_TREE)
    _write(root, LONE, LONE_TREE)


def test_an_own_source_withheld_late_closes_its_importing_test(tmp_path):
    _staged(tmp_path)

    found = own_hunk_candidate.close_over(tmp_path, [PAIRED, LONE], [SOURCE], own_sources=[SOURCE])

    assert found == {PAIRED: own_hunk_candidate.TEST_OF_WITHHELD_REASON}


def test_a_withheld_source_the_run_does_not_own_leaves_its_importing_test_landing(tmp_path):
    _staged(tmp_path)

    found = own_hunk_candidate.close_over(tmp_path, [PAIRED, LONE], [SOURCE], own_sources=[LONE])

    assert PAIRED not in found


def test_import_pairing_is_off_without_own_sources(tmp_path):
    _staged(tmp_path)

    assert own_hunk_candidate.close_over(tmp_path, [PAIRED, LONE], [SOURCE]) == {}


def test_backslashed_paths_pair_the_same(tmp_path):
    _staged(tmp_path)

    found = own_hunk_candidate.close_over(
        tmp_path, [PAIRED.replace("/", "\\")], [SOURCE.replace("/", "\\")], own_sources=[SOURCE.replace("/", "\\")],
    )

    assert found == {PAIRED: own_hunk_candidate.TEST_OF_WITHHELD_REASON}
