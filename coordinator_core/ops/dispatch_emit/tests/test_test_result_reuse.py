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
