"""A declared path in the run's own measured-touched.json stays in the overlay candidate when a finished run
(not live, not halted-withholding) is its named owner; a live peer's hunk stays split. The collection-failure
head names the exception class the traceback raised, not pytest's `ImportError while importing` framing."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from coordinator_core.git import git_dir, git_objects, git_state
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_declared_settle
from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import kept_work, peer_hunk_gate, run_lineage

PATH = "coordinator_core/ops/dispatch_emit/landing_integrity.py"
ME = "warp-2026-11-21-13b869-6"
PEER = "ask-20261121T160000-bbbbbb"
LINES = 60


def _text(edits: dict[int, str]) -> bytes:
    return "".join(f"{edits.get(i, f'line{i}')}\n" for i in range(1, LINES + 1)).encode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    blobs: dict[str, bytes] = {}
    state: dict = {"head": None, "baseline": None, "owner": [], "preds": [], "declared": frozenset({PATH})}

    def no_spawn(*a, **k):
        raise AssertionError("peer_split must not spawn")

    def put(data: bytes) -> str:
        sha = f"{len(blobs) + 1:040x}"
        blobs[sha] = data
        return sha

    monkeypatch.setattr(subprocess, "run", no_spawn)
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setattr(git_dir, "resolve_git_common_dir", lambda root: tmp_path / ".git")
    monkeypatch.setattr(git_objects, "read_object", lambda cd, sha: ("blob", blobs[sha]) if sha in blobs else None)
    monkeypatch.setattr(
        git_state, "head_blobs", lambda root, paths: {PATH: (0o100644, state["head"])} if state["head"] else {}
    )
    monkeypatch.setattr(hha, "_baseline", lambda root, run: {PATH: state["baseline"]})
    monkeypatch.setattr(kept_work, "checkin_form", lambda root, rel, data: data.replace(b"\r\n", b"\n"))
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [(PATH, o) for o in state["owner"]])
    monkeypatch.setattr(hp, "_halted_holder", lambda root, run, plan, path: None)
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: False)
    monkeypatch.setattr(co_declared_settle, "settled_blob", lambda root, path, head_bytes, hunks: "b" * 40)
    monkeypatch.setattr(run_lineage, "chain_kin", lambda root, run, cands: set())
    monkeypatch.setattr(run_lineage, "lineage_kin", lambda root, run: ())
    monkeypatch.setattr(
        hp.RunInvariants, "own_artifacts",
        lambda self: SimpleNamespace(predecessors=tuple(state["preds"]), covers=lambda p: False),
    )
    monkeypatch.setattr(hp.RunInvariants, "predecessors", lambda self: tuple(state["preds"]))
    monkeypatch.setattr(hp.RunInvariants, "declared", lambda self: state["declared"])

    class World:
        root = tmp_path
        st = state

        @staticmethod
        def setup_worktree_hunk() -> bytes:
            """HEAD is plain; the run's baseline carried a line-2 hunk and the run itself added line 40."""
            state["head"] = put(_text({}))
            baseline = _text({2: "BASELINE"})
            state["baseline"] = put(baseline)
            (tmp_path / PATH).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / PATH).write_bytes(_text({2: "BASELINE", 40: "OWN"}))
            return baseline

        @staticmethod
        def record(run: str, name: str, doc) -> None:
            d = tmp_path / "state" / "warp" / run
            d.mkdir(parents=True, exist_ok=True)
            (d / name).write_text(json.dumps(doc), encoding="utf-8")

    return World


def _split(world):
    return hp.peer_split(world.root, ME, [PATH], own_plan="plan-a")


def _own_measured_behind_a_finished_owner(world, monkeypatch, *, live: bool):
    world.setup_worktree_hunk()
    world.st["preds"] = []
    world.st["owner"] = [PEER]
    world.record(ME, "measured-touched.json", [PATH])
    world.record(PEER, "measured-touched.json", [PATH])
    if not live:
        # A finished owner with no blob record is named only when halted.
        world.record(PEER, "halted.json", {"status": "halted", "run_id": PEER})
    monkeypatch.setattr(hp, "_non_live", lambda root, owner: not live)


def test_an_own_measured_declared_path_stays_whole_when_a_finished_run_also_touched_it(world, monkeypatch):
    _own_measured_behind_a_finished_owner(world, monkeypatch, live=False)
    assert _split(world) == ({}, {})


def test_a_live_peer_still_splits_the_path_the_run_measured(world, monkeypatch):
    _own_measured_behind_a_finished_owner(world, monkeypatch, live=True)
    split, _unsettled = _split(world)
    assert split[PATH]["owner"] == PEER


def test_a_finished_owner_of_a_path_the_run_did_not_measure_stays_split(world, monkeypatch):
    _own_measured_behind_a_finished_owner(world, monkeypatch, live=False)
    world.record(ME, "measured-touched.json", [])
    split, _unsettled = _split(world)
    assert split[PATH]["owner"] == PEER


def test_a_finished_owner_of_an_undeclared_path_stays_split(world, monkeypatch):
    _own_measured_behind_a_finished_owner(world, monkeypatch, live=False)
    world.st["declared"] = frozenset()
    split, _unsettled = _split(world)
    assert split[PATH]["owner"] == PEER


def test_a_halted_holder_withholding_the_path_stays_split(world, monkeypatch):
    _own_measured_behind_a_finished_owner(world, monkeypatch, live=False)
    monkeypatch.setattr(hp, "_halted_holder", lambda root, run, plan, path: PEER)
    split, _unsettled = _split(world)
    assert split[PATH]["owner"] == PEER


_ATTRIBUTE_ERROR = (
    "_ ERROR collecting t/test_stage_images.py __\n"
    "ImportError while importing test module '/m/t/test_stage_images.py'.\n"
    "Hint: make sure your test modules/packages have valid Python names.\n"
    "Traceback:\n"
    "t/test_stage_images.py:3: in <module>\n"
    "    import stage_images\n"
    "stage_images.py:25: in <module>\n"
    "    X = rd.STAGES_DIR\n"
    "E   AttributeError: module 'review_delivery' has no attribute 'STAGES_DIR'\n"
    "=== short test summary info ===\n"
)


def test_a_collection_failure_head_names_the_raised_attribute_error():
    head = cov.first_setup_error(_ATTRIBUTE_ERROR)
    assert head.startswith("first setup ERROR: raised AttributeError | ")
    assert "STAGES_DIR" in head


def test_a_collection_failure_that_raised_import_error_names_import_error():
    out = "_ ERROR collecting t/test_x.py __\nImportError while importing test module\nE   ImportError: cannot import name 'x'\n"
    assert cov.first_setup_error(out).startswith("first setup ERROR: raised ImportError | ")


def test_a_failure_with_no_exception_line_names_no_class():
    out = "_ ERROR at setup of test_a __\nE       fixture 'absent' not found\n"
    assert "raised" not in cov.first_setup_error(out)


def test_a_conftest_load_failure_names_the_raised_class():
    out = "ImportError while loading conftest '/m/conftest.py'.\nE   AttributeError: module 'm' has no attribute 'Y'\n"
    head = cov.first_setup_error(out)
    assert head.startswith("first setup ERROR: raised AttributeError | ")
    assert "conftest" in head
