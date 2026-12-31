"""The test-result reuse store: same head, targets and overlay bytes replay the first verdict; any change is a miss."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.git import git_state
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import test_result_reuse as reuse

HEAD, OTHER_HEAD = "a" * 40, "b" * 40
RUN = "run-reuse-1"
TARGETS = ["tests/test_a.py", "tests/test_b.py"]


class _Repo(os.PathLike):
    def __init__(self, root: Path, state: dict):
        self.root, self.state = root, state

    def __fspath__(self) -> str:
        return str(self.root)

    __str__ = __fspath__

    def __truediv__(self, other):
        return self.root / other


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "warp" / RUN).mkdir(parents=True)
    state = {"head": HEAD, "overlay": ({}, {})}
    monkeypatch.setattr(git_state, "head_sha", lambda *_a, **_k: state["head"])
    monkeypatch.setattr(tlr, "_declared_overlay", lambda *_a, **_k: state["overlay"])
    return _Repo(root, state)


def _run_leg(repo: Path, tmp_path: Path, monkeypatch, result: dict, *extra: str, targets=TARGETS) -> tuple[dict, list]:
    calls: list = []

    def fake_run(*args, **kwargs):
        calls.append(args)
        return dict(result)

    monkeypatch.setattr(tlr, "run", fake_run)
    out = tmp_path / "leg" / "out.json"
    tlr.main(["--repo-root", str(repo), "--run-id", RUN, *extra, "--out", str(out), "--", *targets])
    return json.loads(out.read_text(encoding="utf-8")), calls


GREEN = {"status": "pass", "status_after": "pass", "tests_run": 3, "tests_failed": 0, "over_budget": False}
RED = {"status": "fail", "status_after": "fail", "tests_run": 3, "tests_failed": 1, "over_budget": False}


def test_second_leg_at_same_head_targets_and_overlay_replays_without_spawning_pytest(repo, tmp_path, monkeypatch):
    first, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1 and not first.get("reused")
    second, calls = _run_leg(repo, tmp_path, monkeypatch, {"status": "error"})
    assert calls == []
    assert second["reused"] is True and second["status"] == "pass" and second["tests_run"] == 3


def test_a_red_verdict_is_replayed_verbatim_never_as_green(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, RED)
    second, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert calls == [] and second["status"] == "fail" and second["tests_failed"] == 1


def test_a_changed_head_is_a_miss(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    repo.state["head"] = OTHER_HEAD
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def test_a_changed_pathset_is_a_miss_and_order_is_not(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN, targets=["tests/test_a.py"])
    assert len(calls) == 1
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN, targets=list(reversed(TARGETS)))
    assert calls == []


def test_a_changed_overlay_blob_is_a_miss(repo, tmp_path, monkeypatch):
    repo.state["overlay"] = (["src/x.py"], {"src/x.py": b"one"})
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert calls == []
    repo.state["overlay"] = (["src/x.py"], {"src/x.py": b"two"})
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def test_an_error_result_is_never_stored(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, {"status": "error", "tests_run": 0, "over_budget": False})
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def test_a_touched_leg_neither_reads_nor_writes_the_store(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN, "--touched", "src/x.py")
    assert not (repo / "state" / "warp" / RUN / reuse.STORE_FILE).exists()


def test_a_different_base_sha_is_a_miss(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN, "--base-sha", HEAD)
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN, "--base-sha", OTHER_HEAD)
    assert len(calls) == 1


def test_an_unreadable_store_is_a_miss(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    (repo / "state" / "warp" / RUN / reuse.STORE_FILE).write_text("{not json", encoding="utf-8")
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def test_an_unreadable_overlay_is_a_miss(repo, tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("overlay unreadable")

    monkeypatch.setattr(tlr, "_declared_overlay", boom)
    assert reuse.key_for(repo, RUN, TARGETS) is None


def test_the_op_returns_hit_and_result_then_misses_on_a_changed_target_set(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    reply = reuse._handler({"run_id": RUN, "repo_root": str(repo), "targets": TARGETS})
    assert reply["hit"] is True and reply["result"]["status"] == "pass" and reply["result"]["reused"] is True
    assert reuse._handler({"run_id": RUN, "repo_root": str(repo), "targets": ["tests/test_c.py"]}) == {"hit": False}
    repo.state["head"] = OTHER_HEAD
    assert reuse._handler({"run_id": RUN, "repo_root": str(repo), "targets": TARGETS}) == {"hit": False}


def test_the_op_refuses_missing_params_and_an_unsafe_run_id_misses(repo):
    assert "error" in reuse._handler({"repo_root": str(repo), "targets": TARGETS})
    assert reuse._handler({"run_id": "../x", "repo_root": str(repo), "targets": TARGETS}) == {"hit": False}


def test_reuse_key_normalizes_absolute_and_backslash_targets(repo):
    absolute = (repo / "tests" / "test_a.py").as_posix()
    assert reuse.normalize_targets(repo, [absolute, "tests\\test_b.py"]) == TARGETS


def test_op_is_listed_in_the_op_catalog():
    catalog = Path(__file__).resolve().parents[3] / "contract" / "op-catalog.json"
    ops = {o["name"]: o for o in json.loads(catalog.read_text(encoding="utf-8"))["ops"]}
    assert ops[reuse.OP_NAME]["module"] == "coordinator_core.ops.dispatch_emit.test_result_reuse"


def test_legacy_node_pass_is_a_miss_for_cli_and_store_reader(repo, tmp_path, monkeypatch):
    node = ["tests/test_a.py::test_one"]
    key = reuse.key_for(repo, RUN, node)
    assert reuse.record(repo, RUN, key, GREEN)
    assert reuse._handler({"run_id": RUN, "repo_root": str(repo), "targets": node}) == {"hit": False}
    first, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN, targets=node)
    assert len(calls) == 1 and not first.get("reused")
    assert first["pytest_node_evidence"] is None
    second, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN, targets=node)
    assert len(calls) == 1 and not second.get("reused")


def test_a_real_two_node_leg_stores_both_outcomes_outside_the_printed_verdict(repo, tmp_path, monkeypatch):
    """The `leg-node-outcomes` seam: test_leg_run.main stores each node's outcome beside the verdict."""
    from coordinator_core.warm import breadcrumb

    svc = tmp_path / "svc"
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda engine_root=None: svc)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text(
        "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n", encoding="utf-8")
    nodes = ["tests/test_a.py::test_one", "tests/test_a.py::test_two"]
    out = tmp_path / "leg" / "out.json"
    tlr.main(["--repo-root", str(repo), "--run-id", RUN, "--out", str(out), "--", *nodes])

    printed = json.loads(out.read_text(encoding="utf-8"))
    assert printed["status"] == "pass" and printed["tests_run"] == 2, printed
    assert "nodes" not in printed and all("outcomes" not in batch for batch in printed.get("batches", []))
    store = json.loads((repo / "state" / "warp" / RUN / reuse.STORE_FILE).read_text(encoding="utf-8"))
    [entry] = store["entries"].values()
    assert entry["nodes"] == dict.fromkeys(nodes, "passed") and entry["targets"] == nodes
    assert "nodes" not in entry["result"]
    for node in nodes:
        assert reuse.node_verdict(repo, RUN, node, head_sha=HEAD) == ("passed", 1)


def test_an_entry_without_nodes_is_a_miss_and_measured_again(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, GREEN)
    path = repo / "state" / "warp" / RUN / reuse.STORE_FILE
    store = json.loads(path.read_text(encoding="utf-8"))
    for entry in store["entries"].values():
        del entry["nodes"]
    path.write_text(json.dumps(store), encoding="utf-8")
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def test_an_ungraded_verdict_is_not_stored_so_the_next_call_measures(repo, tmp_path, monkeypatch):
    _run_leg(repo, tmp_path, monkeypatch, {**GREEN, "incomplete_evidence": "revision mismatch"})
    _, calls = _run_leg(repo, tmp_path, monkeypatch, GREEN)
    assert len(calls) == 1


def _store(repo: _Repo, targets: list[str], nodes: dict, result: dict = GREEN) -> None:
    key = reuse.key_for(repo, RUN, targets)
    assert reuse.record(repo, RUN, key, result, targets=targets, nodes=nodes)


def _verdict(repo: _Repo, node: str, head: str = HEAD) -> tuple[str, int]:
    return reuse.node_verdict(repo, RUN, node, head_sha=head)


def test_node_verdict_answers_exact_parametrized_and_class_nodes(repo):
    _store(repo, ["tests/test_a.py"], {
        "tests/test_a.py::test_x[a]": "passed", "tests/test_a.py::test_x[b]": "passed",
        "tests/test_a.py::TestC::test_y": "passed", "tests/test_a.py::TestC::test_z": "skipped",
        "tests/test_a.py::test_p[1]": "passed", "tests/test_a.py::test_p[2]": "not-run",
        "tests/test_a.py::test_f[1]": "skipped", "tests/test_a.py::test_f[2]": "failed"}, RED)
    assert _verdict(repo, "tests/test_a.py::test_x[a]") == ("passed", 1)
    assert _verdict(repo, "tests/test_a.py::test_x") == ("passed", 2)
    assert _verdict(repo, "tests/test_a.py::TestC") == ("skipped", 2)
    assert _verdict(repo, "tests/test_a.py::test_p") == ("not-run", 2)
    assert _verdict(repo, "tests/test_a.py::test_f") == ("failed", 2)
    assert _verdict(repo, "tests/test_a.py::test_absent") == ("unmeasured", 0)


def test_a_leg_given_one_case_does_not_answer_for_the_whole_function(repo):
    _store(repo, ["tests/test_a.py::test_x[a]"], {"tests/test_a.py::test_x[a]": "passed"})
    assert _verdict(repo, "tests/test_a.py::test_x") == ("unmeasured", 0)
    assert _verdict(repo, "tests/test_a.py::test_x[a]") == ("passed", 1)


def test_the_newest_entry_that_ran_the_node_wins(repo):
    node = "tests/test_a.py::test_one"
    _store(repo, [node], {node: "passed"})
    _store(repo, ["tests/test_a.py"], {node: "failed"}, RED)
    assert _verdict(repo, node) == ("failed", 1)


def test_a_changed_head_or_overlay_leaves_the_node_unmeasured(repo):
    node = "tests/test_a.py::test_one"
    repo.state["overlay"] = (["src/x.py"], {"src/x.py": b"one"})
    _store(repo, [node], {node: "passed"})
    assert _verdict(repo, node) == ("passed", 1)
    assert _verdict(repo, node, OTHER_HEAD) == ("unmeasured", 0)
    repo.state["overlay"] = (["src/x.py"], {"src/x.py": b"two"})
    assert _verdict(repo, node) == ("unmeasured", 0)


def test_a_newer_partial_failure_is_not_outvoted_by_an_older_full_pass(repo):
    cases = {"tests/test_a.py::test_x[a]": "passed", "tests/test_a.py::test_x[b]": "passed"}
    _store(repo, ["tests/test_a.py"], cases)
    _store(repo, ["tests/test_a.py::test_x[a]"], {"tests/test_a.py::test_x[a]": "failed"}, RED)
    assert _verdict(repo, "tests/test_a.py::test_x") == ("failed", 1)


def test_an_entry_keyed_with_removed_paths_still_answers(repo):
    node = "tests/test_a.py::test_one"
    extra = ["removed:tests/test_old.py"]
    key = reuse.key_for(repo, RUN, [node], extra=extra)
    assert reuse.record(repo, RUN, key, GREEN, targets=[node], nodes={node: "passed"}, extra=extra)
    assert _verdict(repo, node) == ("passed", 1)


def test_a_reselected_entry_reports_its_handed_node_as_not_run(repo):
    node = "tests/test_a.py::test_gone"
    _store(repo, [node], {"tests/test_a.py::test_other": "passed"})
    assert _verdict(repo, node) == ("not-run", 0)


@pytest.mark.parametrize(("failing", "hit"), [("src/a.test.ts > adds", False), ("src/a.test.ts::adds", True)])
def test_a_stored_vitest_red_named_the_old_way_is_measured_again(monkeypatch, failing, hit):
    result = {"status": "fail", "failing": [failing], "js_runner": {"kind": "vitest"}}
    monkeypatch.setattr(reuse, "_store_path", lambda *a: None)
    monkeypatch.setattr(reuse, "_read_store", lambda _p: {"k": {"key": "k", "result": result, "nodes": {}}})
    assert (reuse.lookup("r", "run", "k") is not None) is hit
