"""`args.exact_tests` is an accepted engine-ask key: it reaches dispatch.emit's params for an ask with no sizing,
a malformed or fan-out use is refused by name, and an engine refusal reaches the caller as the hook's text."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.hooks import submit_engine_ask as mod


def _payload(tmp_path: Path, args: dict) -> dict:
    return {
        "tool_name": "Workflow",
        "cwd": str(tmp_path),
        "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": args},
    }


def _repo(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()


def _boom(*_a, **_k):
    raise AssertionError("the engine must not be reached")


def _reason(env: dict) -> str:
    return env["hookSpecificOutput"]["permissionDecisionReason"]


def test_exact_tests_is_an_accepted_args_key() -> None:
    assert "exact_tests" in mod._ARGS_KEYS


def test_an_ask_with_no_sizing_carries_the_list_into_the_emit_params(tmp_path: Path) -> None:
    _repo(tmp_path)
    seen: list[dict] = []

    def emit(params: dict, root: Path) -> dict:
        seen.append(params)
        return {"path": str(tmp_path / "run.js"), "run_id": "r1", "fire_args": {}}

    args = {"ask": "fix it", "exact_tests": [" tests/test_a.py ", "tests/test_b.py::test_x"]}
    env = mod.evaluate(_payload(tmp_path, args), emit=emit)

    assert env["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert seen[0]["exact_tests"] == ["tests/test_a.py", "tests/test_b.py::test_x"]


def test_a_call_without_the_key_carries_none(tmp_path: Path) -> None:
    _repo(tmp_path)
    seen: list[dict] = []

    def emit(params: dict, root: Path) -> dict:
        seen.append(params)
        return {"path": str(tmp_path / "run.js"), "run_id": "r1", "fire_args": {}}

    mod.evaluate(_payload(tmp_path, {"ask": "fix it"}), emit=emit)

    assert "exact_tests" not in seen[0]


def test_a_malformed_list_denies_before_the_engine(tmp_path: Path) -> None:
    _repo(tmp_path)
    for bad in ("tests/test_a.py", [], [""], [1]):
        env = mod.evaluate(_payload(tmp_path, {"ask": "fix it", "exact_tests": bad}), emit=_boom)
        assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "exact_tests must be a non-empty list" in _reason(env)


def test_a_fan_out_of_asks_denies_naming_the_key(tmp_path: Path) -> None:
    _repo(tmp_path)
    args = {"asks": [{"ask": "one"}, {"ask": "two"}], "exact_tests": ["tests/test_a.py"]}

    env = mod.evaluate(_payload(tmp_path, args), emit=_boom, fanout=_boom)

    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "exact_tests rides one run" in _reason(env)


def test_an_engine_refusal_reaches_the_caller_as_the_hooks_refusal_text(tmp_path: Path) -> None:
    _repo(tmp_path)

    def emit(params: dict, root: Path) -> dict:
        return {"ok": False, "refused": "exact_tests", "error": "dispatch.emit exact_tests refused: tests/gone.py: file does not exist"}

    env = mod.evaluate(_payload(tmp_path, {"ask": "fix it", "exact_tests": ["tests/gone.py"]}), emit=emit)

    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "tests/gone.py: file does not exist" in _reason(env)
