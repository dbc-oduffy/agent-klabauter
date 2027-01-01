"""A halt commit never splits a test/comparator pair on its late withholds: the blob-drift re-commit leg
re-closes the pair, and the late_product leg withholds product and tests alike."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    RUN,
    _git,
    repo,
)

from coordinator_core.ops.dispatch_emit.tests import test_commit_halt_keeps_own_files_in_tree as kept
from coordinator_core.ops.dispatch_emit.tests.test_commit_halt_keeps_own_files_in_tree import (  # noqa: F401
    repo as kept_repo,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import records_commit_sha

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SOURCE = "pkg/headless.py"
TEST = "pkg/tests/test_headless_terminal_releases_reservation.py"
SOURCE_HEAD = "def fresh():\n    return 0\n"
SOURCE_TREE = "def fresh():\n    return 1\n"
TEST_HEAD = "def test_x():\n    pass\n"
TEST_TREE = "from pkg import headless\n\n\ndef test_x():\n    assert headless.fresh() == 1\n"


def _write(root, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _halted_run(root, marker_withheld: dict) -> None:
    """HEAD holds both files; the run edited both (baseline == HEAD, so each is the run's own whole file)."""
    heads = {SOURCE: SOURCE_HEAD, TEST: TEST_HEAD}
    for rel, text in heads.items():
        _write(root, rel, text)
    _git(["add", *heads], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    baseline = {rel: _git(["hash-object", "-w", rel], root).strip() for rel in heads}
    for rel, text in {SOURCE: SOURCE_TREE, TEST: TEST_TREE}.items():
        _write(root, rel, text)
    record = f"{RECORD_DIR_ROOT}/{RUN}"
    _write(root, f"{record}/halted.json", json.dumps({
        "status": "halted", "halted": "review_blocked", "run_artifacts": {"withheld": marker_withheld},
    }))
    _write(root, f"{record}/manifest.json", json.dumps({"rows": [], "write_baseline": baseline}))


def _land(root) -> dict:
    return terminal_commit._handler({"run_id": RUN, HALTED_RECORD_PARAM: LEDGER}, repo_root=root / ".git")


def _committed(root, out: dict) -> set:
    sha = out.get("sha")
    if not sha:
        return set()
    return set(_git(["show", "--name-only", "--format=", sha], root).split())


def test_a_late_product_withhold_takes_product_and_tests_alike(repo) -> None:
    _halted_run(repo, {SOURCE: "halt-record-only", TEST: "halt-record-only"})

    out = _land(repo)

    landed = _committed(repo, out)
    assert (SOURCE in landed) == (TEST in landed), (landed, out.get("withheld"))
    assert SOURCE not in landed and TEST not in landed


@pytest.mark.parametrize("drifted", [SOURCE, TEST])
def test_a_blob_drift_withhold_of_either_half_commits_neither_half(repo, monkeypatch, drifted: str) -> None:
    _halted_run(repo, {SOURCE: "halt-record-only", TEST: "halt-record-only"})
    real = hrc._commit_v2_retrying_ref_cas
    seen: list = []

    def drift_once(worktree_root, repo_root, params):
        if not seen:
            seen.append(1)
            return {"refused": "blob-drift", "blob_drift": [{"path": drifted}]}
        return real(worktree_root, repo_root, params)

    monkeypatch.setattr(hrc, "_commit_v2_retrying_ref_cas", drift_once)
    closures: list = []
    real_reclose = hrc.reclose_pairs

    def spy(root, paths, deleted, withheld, own):
        closures.append((drifted in withheld, withheld.get(drifted)))
        return real_reclose(root, paths, deleted, withheld, own)

    monkeypatch.setattr(hrc, "reclose_pairs", spy)

    out = _land(repo)

    assert closures == [(True, "blob-drift")], "the pair closure runs once, after the drifted path is withheld"
    assert seen == [1]
    landed = _committed(repo, out)
    assert SOURCE not in landed and TEST not in landed, (landed, out.get("withheld"))
    assert out.get("sha"), out
    assert landed, "the halt record itself still lands"


def test_reclose_pairs_withholds_a_test_whose_comparator_left(tmp_path) -> None:
    _write(tmp_path, SOURCE, SOURCE_TREE)
    _write(tmp_path, TEST, TEST_TREE)
    paths = [TEST, "notes.md"]
    withheld = {SOURCE: "blob-drift"}

    removed = hrc.reclose_pairs(tmp_path, paths, [], withheld, [TEST])

    assert removed == [TEST]
    assert paths == ["notes.md"]
    assert TEST in withheld


def test_reclose_pairs_withholds_a_comparator_whose_test_left(tmp_path) -> None:
    named = "pkg/tests/test_headless.py"
    _write(tmp_path, SOURCE, SOURCE_TREE)
    _write(tmp_path, named, TEST_TREE)
    paths = [SOURCE, "notes.md"]
    withheld = {named: "blob-drift"}

    removed = hrc.reclose_pairs(tmp_path, paths, [], withheld, [SOURCE, named])

    assert removed == [SOURCE], (removed, withheld)
    assert paths == ["notes.md"]


def test_reclose_pairs_leaves_an_unrelated_test(tmp_path) -> None:
    _write(tmp_path, "pkg/tests/test_other.py", "def test_y():\n    assert True\n")
    paths = ["pkg/tests/test_other.py"]

    removed = hrc.reclose_pairs(tmp_path, paths, [], {SOURCE: "blob-drift"}, paths)

    assert removed == [] and paths == ["pkg/tests/test_other.py"]


def test_reclose_pairs_runs_a_chain_deeper_than_eight_rounds_to_its_fixed_point(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halt_landed_closure, halted_record_eviction

    monkeypatch.setattr(halted_record_eviction, "withhold_tests_of_withheld_product", lambda *a, **k: None)

    def one_per_round(root, paths, deleted, own, withheld):
        return paths[1:], [], ({paths[0]: "blob-drift"} if paths else {})

    monkeypatch.setattr(halt_landed_closure, "close_landing", one_per_round)
    paths = [f"pkg/f{i}.py" for i in range(12)]

    removed = hrc.reclose_pairs(tmp_path, paths, [], {}, [])

    assert paths == [] and len(removed) == 12


def _stamped_heads(root, record: str) -> dict:
    index = json.loads((root / record / "evicted.json").read_text(encoding="utf-8"))
    return {rel: entry["head"] for rel, entry in index.items()}


def _tree_blob(root, sha: str, rel: str):
    out = _git(["ls-tree", sha, "--", rel], root).split()
    return out[2] if out else None


def test_a_head_that_moves_under_a_cas_retry_restamps_evicted_heads_from_the_committed_tree(
    kept_repo, monkeypatch,
) -> None:
    params = kept._stage_run(kept_repo)
    monkeypatch.setattr(hrc, "_run_written", lambda *_a, **_k: [kept.OWN_PY, kept.OWN_MD])
    real = hrc._commit_v2_retrying_ref_cas
    moved: list = []

    def peer_moves_head(worktree_root, repo_root, commit_params):
        if not moved:
            moved.append(1)
            kept._write(kept_repo, kept.OWN_PY, b"VALUE = 7\n")
            _git(["commit", "-q", "-m", "peer", "--", kept.OWN_PY], kept_repo)
            kept._write(kept_repo, kept.OWN_PY, kept.RUN_BYTES[kept.OWN_PY])
        return real(worktree_root, repo_root, commit_params)

    monkeypatch.setattr(hrc, "_commit_v2_retrying_ref_cas", peer_moves_head)

    out = hrc.commit_halted_record(kept_repo, kept_repo, params)

    sha = records_commit_sha(out)
    assert out.get("evicted_head_restamped") == [kept.OWN_PY], out
    heads = _stamped_heads(kept_repo, kept.REC)
    for rel in (kept.OWN_PY, kept.OWN_MD):
        assert heads[rel] == _tree_blob(kept_repo, sha, rel), (rel, heads)
    assert f"{kept.REC}/evicted.json" not in _git(["ls-tree", "-r", "--name-only", sha], kept_repo)
    assert _git(["rev-parse", "HEAD"], kept_repo).strip() == sha, "the restamp lands no second commit"


def test_an_unmoved_head_restamps_nothing(kept_repo, monkeypatch) -> None:
    monkeypatch.setattr(hrc, "_run_written", lambda *_a, **_k: [kept.OWN_PY, kept.OWN_MD])
    out = hrc.commit_halted_record(kept_repo, kept_repo, kept._stage_run(kept_repo))

    sha = records_commit_sha(out)
    assert "evicted_head_restamped" not in out
    heads = _stamped_heads(kept_repo, kept.REC)
    for rel in (kept.OWN_PY, kept.OWN_MD):
        assert heads[rel] == _tree_blob(kept_repo, sha, rel)

