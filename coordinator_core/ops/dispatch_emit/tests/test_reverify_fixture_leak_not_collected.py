"""A collected node whose test file is in no tree and not at HEAD (a fixture a test wrote into a shared cwd) is infrastructure (fixture_leak), never a red."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import review_test_blocker
from coordinator_core.ops.tests.test_review_reverify import _revert, world  # noqa: F401 -- `world` is the shared fixture

LEAKED = "test_bad.py::test_bad"
REAL = "tests/test_plain.py::test_p"


@pytest.fixture(autouse=True)
def _tree_reruns_nothing_green(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "_rerun_alone", lambda _root, _ids: [])
    monkeypatch.setattr(rr, "_head_readable", lambda _root: True)
    monkeypatch.setattr(rr.git_state, "head_blobs", lambda _root, _paths: {})


def _blockers(out: dict, failing: list) -> list:
    return [b.node_id for b in review_test_blocker.from_reverify({"failing": failing, **out})]


def test_1c2731_shape_a_failing_node_in_a_file_no_tree_holds_is_a_fixture_leak(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [LEAKED], failing_output={LEAKED: "assert False"})

    assert out["error"] is None
    assert out["fixture_leak"] == [LEAKED]
    assert LEAKED in out["foreign_red"] and LEAKED not in out["unattributed"]
    assert _blockers(out, [LEAKED]) == []


def test_a_real_failing_node_beside_a_leak_still_blocks(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [LEAKED, REAL], failing_output={LEAKED: "assert False", REAL: "AssertionError: real"})

    assert out["fixture_leak"] == [LEAKED]
    assert _blockers(out, [LEAKED, REAL]) == [REAL]


def test_a_file_the_run_overlay_holds_is_not_a_leak(world, tmp_path_factory: pytest.TempPathFactory) -> None:
    root, _orig, _declared = world
    overlay = tmp_path_factory.mktemp("overlay")
    (overlay / "test_bad.py").write_text("def test_bad():\n    assert False\n", encoding="utf-8")
    out = _revert(root, [LEAKED], failing_output={LEAKED: "assert False"}, verdict_context={"overlay_root": str(overlay)})

    assert out["fixture_leak"] == []
    assert _blockers(out, [LEAKED]) == [LEAKED]


def test_a_file_in_the_worktree_is_not_a_leak(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [REAL], failing_output={REAL: "AssertionError: real"})

    assert out["fixture_leak"] == []


def test_a_file_tracked_at_head_but_missing_from_the_tree_is_not_a_leak(world, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _orig, _declared = world
    monkeypatch.setattr(rr.git_state, "head_blobs", lambda _root, paths: {p: (0o100644, "0" * 40) for p in paths})
    out = _revert(root, [LEAKED], failing_output={LEAKED: "assert False"})

    assert out["fixture_leak"] == []


def _spawned_session(monkeypatch: pytest.MonkeyPatch, cwd: str) -> tuple:
    """(argv, env, cwd) of the one pytest child `test_leg_run._pytest` spawns for `cwd`."""
    import subprocess
    from types import SimpleNamespace

    from coordinator_core.ops import test_leg_run as tlr

    seen: list = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), dict(kwargs["env"]), kwargs["cwd"]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tlr, "_RAN_PY", [sys.executable])
    tlr._pytest(["tests/test_plain.py::test_p"], cwd, 5.0)
    return seen[0]


def test_each_reverify_session_gets_its_own_basetemp_outside_any_git_tree(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".git").mkdir()
    first = _spawned_session(monkeypatch, str(tmp_path))
    second = _spawned_session(monkeypatch, str(tmp_path))

    def basetemp(argv: list) -> Path:
        return Path(next(a for a in argv if a.startswith("--basetemp=")).split("=", 1)[1])

    one, two = basetemp(first[0]), basetemp(second[0])
    assert one != two
    for bt, env in ((one, first[1]), (two, second[1])):
        assert not any((p / ".git").exists() for p in (bt, *bt.parents))
        assert Path(env["TMPDIR"]) != Path(tempfile.gettempdir())
        assert not (Path(env["TMPDIR"]).is_relative_to(tmp_path))
    assert first[2] == second[2] == str(tmp_path)


def test_a_leaked_node_is_recorded_across_calls(world) -> None:
    root, _orig, _declared = world
    out = _revert(root, [LEAKED], failing_output={LEAKED: "assert False"})

    import json

    assert json.loads((root / out["record"]).read_text(encoding="utf-8"))["fixture_leak"] == [LEAKED]
