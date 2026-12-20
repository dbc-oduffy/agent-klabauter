"""dispatch.emit's exact_tests door: a list that cannot be honoured is refused before any run id, script or pin
exists; a good list is pinned under the id its script addresses, and a later compose refusal removes the pin."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import exact_tests, op as op_module
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

_PLAN = (
    "---\n---\n\n# A plan\n\n## Tasks\n\n```yaml plan-tasks\n"
    "- id: C1\n  title: Do thing\n  writes: [src/a.py, tests/test_new.py]\n  body: |\n    Write it.\n```\n"
)


def _repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    plan = repo / "docs" / "plans" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_PLAN, encoding="utf-8")
    return repo, plan, plan.parent / "p.workflow.mjs"


def _emit(repo: Path, plan: Path, out: Path, tests: object) -> dict:
    return op_module._dispatch_emit(
        {"plan_path": str(plan), "output_path": str(out), "exact_tests": tests, "target_root": str(repo)}, repo
    )


def _nothing_written(repo: Path, out: Path) -> bool:
    return not out.exists() and not (repo / "state" / "warp").exists() and not (repo / "scratch" / "warp").exists()


def test_a_bad_entry_is_refused_naming_it_and_nothing_is_written(tmp_path: Path) -> None:
    repo, plan, out = _repo(tmp_path)

    reply = _emit(repo, plan, out, ["tests/test_a.py", "tests/test_gone.py", "tests/test_a.py::test_nope"])

    assert reply["ok"] is False and reply["refused"] == "exact_tests"
    assert "tests/test_gone.py" in reply["error"] and "tests/test_a.py::test_nope" in reply["error"]
    assert len(reply["problems"]) == 2
    assert _nothing_written(repo, out)


def test_an_empty_list_is_refused(tmp_path: Path) -> None:
    repo, plan, out = _repo(tmp_path)

    reply = _emit(repo, plan, out, [])

    assert reply["refused"] == "exact_tests"
    assert _nothing_written(repo, out)


def test_a_good_list_emits_and_the_pin_holds_it_under_the_script_run_id(tmp_path: Path) -> None:
    repo, plan, out = _repo(tmp_path)

    reply = _emit(repo, plan, out, ["tests\\test_a.py::test_x", "tests/test_new.py"])

    assert reply.get("path"), reply
    assert out.is_file()
    assert exact_tests.read_pin(repo, "p") == ("tests/test_a.py::test_x", "tests/test_new.py")


def test_a_test_a_row_declares_but_has_not_written_is_accepted_and_an_undeclared_one_is_not(tmp_path: Path) -> None:
    repo, plan, out = _repo(tmp_path)

    refused = _emit(repo, plan, out, ["tests/test_other_new.py"])

    assert refused["refused"] == "exact_tests" and "tests/test_other_new.py" in refused["error"]
    assert _emit(repo, plan, out, ["tests/test_new.py"]).get("path")


def test_a_compose_refusal_removes_the_pin_it_wrote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, plan, out = _repo(tmp_path)

    def refuse(*_a: object, **_k: object) -> str:
        assert exact_tests.read_pin(repo, "p") == ("tests/test_a.py",)
        raise ValueError("compose refused")

    monkeypatch.setattr(op_module, "emit_script", refuse)
    with pytest.raises(ValueError, match="compose refused"):
        _emit(repo, plan, out, ["tests/test_a.py"])

    assert exact_tests.read_pin(repo, "p") is None
    assert not record_dir(repo, "p").exists()


def test_a_second_emit_with_a_different_list_to_the_same_script_is_refused(tmp_path: Path) -> None:
    repo, plan, out = _repo(tmp_path)
    assert _emit(repo, plan, out, ["tests/test_a.py"]).get("path")

    with pytest.raises(ValueError, match="changed list is a new run"):
        _emit(repo, plan, out, ["tests/test_new.py"])

    assert exact_tests.read_pin(repo, "p") == ("tests/test_a.py",)


def test_a_route_that_takes_no_list_is_refused_by_name(tmp_path: Path) -> None:
    repo, _plan, out = _repo(tmp_path)

    reply = op_module._dispatch_emit(
        {"queue": ["q"], "profile": "p", "profile_dir": "d", "output_path": str(out), "exact_tests": ["tests/test_a.py"]},
        repo,
    )

    assert reply["refused"] == "exact_tests" and "queue" in reply["error"]


def test_the_ask_route_refuses_before_a_run_id_is_minted(tmp_path: Path) -> None:
    repo, _plan, out = _repo(tmp_path)

    reply = op_module._dispatch_emit({"ask": "do x", "exact_tests": ["tests/test_gone.py"], "target_root": str(repo)}, repo)

    assert reply["refused"] == "exact_tests" and "tests/test_gone.py" in reply["error"]
    assert _nothing_written(repo, out)


def test_a_refire_naming_a_prior_run_with_a_different_list_is_refused_and_with_none_inherits(tmp_path: Path) -> None:
    repo, _plan, _out = _repo(tmp_path)
    exact_tests.write_pin(repo, "ask-prior", ("tests/test_a.py",))

    changed = op_module._dispatch_emit(
        {"ask": "do x", "exact_tests": ["tests/test_a.py::test_x"], "resume_run_id": "ask-prior", "target_root": str(repo)}, repo
    )
    assert changed["refused"] == "exact_tests" and "new run" in changed["error"]

    params = {"ask": "do x", "resume_run_id": "ask-prior"}
    assert op_module._exact_tests_door(params, repo) == (None, None)
    assert op_module._ask_exact_pin_list(params, repo, "ask-next") == ("tests/test_a.py",)
    assert op_module._ask_exact_pin_list(params, repo, "ask-prior") is None
