"""A halt commit never lands a staged test that names a path the run withheld (a non-`.py` script or
markdown path, or run dirt a test imports) without that path: the test leaves with it, an unrelated test lands."""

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

SCRIPT = "tools/run_blitz_triage.sh"
DOC = "skills/blitz/triage-flow.md"
PRODUCT = "pkg/dirt.py"
READS_SCRIPT = "pkg/tests/test_reads_script.py"
READS_DOC = "pkg/tests/test_reads_doc.py"
IMPORTS_PRODUCT = "pkg/tests/test_imports_dirt.py"
LONE = "pkg/tests/test_unrelated.py"
SCRIPT_HEAD = "echo one\necho two\necho three\n"
SCRIPT_PEER = SCRIPT_HEAD.replace("two", "PEER")
SCRIPT_TREE = SCRIPT_PEER + "echo four\n"
DOC_HEAD = "# flow\n\nstep one\n"
DOC_PEER = DOC_HEAD.replace("one", "PEER")
DOC_TREE = DOC_PEER + "step two\n"
PRODUCT_HEAD = "".join(f"line{i}\n" for i in range(1, 9))
PRODUCT_PEER = PRODUCT_HEAD.replace("line2\n", "PEER\n")
PRODUCT_TREE = PRODUCT_PEER + "\n\ndef fresh():\n    return 1\n"
TEST_HEAD = "def test_x():\n    pass\n"
READS_SCRIPT_TREE = "def test_x():\n    assert 'tools/run_blitz_triage.sh' in 'x'\n"
READS_DOC_TREE = "def test_x():\n    assert 'triage-flow.md'\n"
IMPORTS_TREE = "from pkg.dirt import fresh\n\n\ndef test_x():\n    assert fresh()\n"
LONE_HEAD = "def test_y():\n    pass\n"
LONE_TREE = "def test_y():\n    assert 'run_other_thing.sh'\n"


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _blob(root, rel: str, text: str) -> str:
    _write(root, rel, text)
    return _git(["hash-object", "-w", rel], root).strip()


def _halted_run(root) -> None:
    """SCRIPT, DOC and PRODUCT carry a peer hunk in the baseline, so each is withheld whole; the run edited
    the tests that read or import them and LONE, which names none of them."""
    heads = {
        SCRIPT: SCRIPT_HEAD, DOC: DOC_HEAD, PRODUCT: PRODUCT_HEAD, READS_SCRIPT: TEST_HEAD,
        READS_DOC: TEST_HEAD, IMPORTS_PRODUCT: TEST_HEAD, LONE: LONE_HEAD,
    }
    for rel, text in heads.items():
        _write(root, rel, text)
    _git(["add", *heads], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    baseline = {
        SCRIPT: _blob(root, SCRIPT, SCRIPT_PEER),
        DOC: _blob(root, DOC, DOC_PEER),
        PRODUCT: _blob(root, PRODUCT, PRODUCT_PEER),
        READS_SCRIPT: _blob(root, READS_SCRIPT, TEST_HEAD),
        READS_DOC: _blob(root, READS_DOC, TEST_HEAD),
        IMPORTS_PRODUCT: _blob(root, IMPORTS_PRODUCT, TEST_HEAD),
        LONE: _blob(root, LONE, LONE_HEAD),
    }
    tree = {
        SCRIPT: SCRIPT_TREE, DOC: DOC_TREE, PRODUCT: PRODUCT_TREE, READS_SCRIPT: READS_SCRIPT_TREE,
        READS_DOC: READS_DOC_TREE, IMPORTS_PRODUCT: IMPORTS_TREE, LONE: LONE_TREE,
    }
    for rel, text in tree.items():
        _write(root, rel, text)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "review_blocked",
        "run_artifacts": {"withheld": {p: "halt-record-only" for p in baseline}},
    }))
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def test_a_test_reading_a_withheld_script_by_path_is_withheld_with_it(repo):
    _halted_run(repo)

    out = _land(repo)

    assert out["withheld"][READS_SCRIPT] == own_hunk_candidate.PAIRED_PATH_REASON.format(path=SCRIPT), out["withheld"]
    landed = _landed(repo, out, "--name-only")
    assert READS_SCRIPT not in landed and SCRIPT not in landed
    assert (repo / READS_SCRIPT).read_text(encoding="utf-8") == READS_SCRIPT_TREE


def test_a_test_importing_a_withheld_product_is_withheld_with_it(repo):
    _halted_run(repo)

    out = _land(repo)

    assert IMPORTS_PRODUCT in out["withheld"], out["withheld"]
    assert IMPORTS_PRODUCT not in _landed(repo, out, "--name-only")


def test_an_unrelated_test_still_lands(repo):
    _halted_run(repo)

    out = _land(repo)

    assert not str(out["withheld"].get(LONE, "")).startswith(own_hunk_candidate.TEST_OF_WITHHELD_REASON), out["withheld"]
    assert str(out["withheld"].get(LONE, "")).startswith("halt-record-commit-refuses-product-path"), out["withheld"].get(LONE)


def _staged(root) -> None:
    _write(root, SCRIPT, SCRIPT_HEAD)
    _write(root, DOC, DOC_HEAD)
    _write(root, PRODUCT, PRODUCT_HEAD)
    _write(root, READS_SCRIPT, READS_SCRIPT_TREE)
    _write(root, READS_DOC, READS_DOC_TREE)
    _write(root, IMPORTS_PRODUCT, IMPORTS_TREE)
    _write(root, LONE, LONE_TREE)


def test_close_over_pairs_a_dirt_product_import_only_when_the_product_is_a_source(tmp_path):
    _staged(tmp_path)

    unpaired = own_hunk_candidate.close_over(tmp_path, [IMPORTS_PRODUCT], [PRODUCT], own_sources=[])
    paired = own_hunk_candidate.close_over(tmp_path, [IMPORTS_PRODUCT], [PRODUCT], own_sources=[PRODUCT])

    assert unpaired == {}
    assert paired == {IMPORTS_PRODUCT: own_hunk_candidate.TEST_OF_WITHHELD_REASON}


def test_close_over_names_the_non_python_path_in_the_reason(tmp_path):
    _staged(tmp_path)

    found = own_hunk_candidate.close_over(tmp_path, [READS_SCRIPT, READS_DOC, LONE], [SCRIPT, DOC], own_sources=[])

    assert found == {
        READS_SCRIPT: own_hunk_candidate.PAIRED_PATH_REASON.format(path=SCRIPT),
        READS_DOC: own_hunk_candidate.PAIRED_PATH_REASON.format(path=DOC),
    }


def test_a_generic_basename_or_a_longer_name_does_not_pair(tmp_path):
    _write(tmp_path, "skills/blitz/SKILL.md", "x\n")
    _write(tmp_path, "tools/a.json", "{}\n")
    _write(tmp_path, READS_DOC, "def test_x():\n    assert 'SKILL.md' and 'data_a.json' and 'a.jsonl'\n")

    found = own_hunk_candidate.close_over(
        tmp_path, [READS_DOC], ["skills/blitz/SKILL.md", "tools/a.json"], own_sources=[],
    )

    assert found == {}


def test_no_pairing_without_own_sources(tmp_path):
    _staged(tmp_path)

    assert own_hunk_candidate.close_over(tmp_path, [READS_SCRIPT], [SCRIPT]) == {}
