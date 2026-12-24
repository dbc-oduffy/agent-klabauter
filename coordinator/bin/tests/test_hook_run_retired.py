"""hook-run and the doors do nothing for a removed hook, except never silencing a submission."""

from __future__ import annotations

import importlib.util
import io
import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from coordinator_core.hooks.event_dispatch import EVENT_TABLE
from coordinator_core.hooks.production_leg_ledger import (
    PRODUCTION_LEG_LEDGER,
    PRODUCTION_LEG_RULES,
    RETIRED_BESIDE_SUBMIT,
    RETIRED_HOOK_OPS,
    RETIRED_LEGS,
)
from coordinator_core.ops._registry_map import resolves

_REPO = Path(__file__).resolve().parents[3]
_HOOK_RUN = _REPO / "coordinator" / "bin" / "hook-run.py"
_DOOR_CORE_C = _REPO / "coordinator_core" / "warm" / "door" / "door_core.c"


def _load():
    spec = importlib.util.spec_from_file_location("hook_run_retired_under_test", _HOOK_RUN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook_run = _load()


class _Stdin(io.StringIO):
    def __init__(self, payload: str):
        super().__init__(payload)
        self.buffer = io.BytesIO(payload.encode("utf-8"))


_PLAIN = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}})
_SUBMIT = json.dumps(
    {"hook_event_name": "PreToolUse", "tool_name": "Workflow", "tool_input": {"name": "engine-ask"}}
)


@pytest.fixture
def no_start(monkeypatch):
    """Records child starts and engine dispatches instead of running them."""
    started: list = []
    served: list = []

    class _Done:
        returncode = 7

    def fake_run(argv, **kwargs):
        started.append((argv, kwargs.get("input")))
        return _Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr(hook_run, "_serve", lambda *a, **k: served.append(a[0]) or 0)

    def go(argv: "list[str]", payload: str = _PLAIN) -> int:
        monkeypatch.setattr("sys.stdin", _Stdin(payload))
        return hook_run.main(["hook-run", *argv])

    return go, started, served


@pytest.mark.parametrize("op", sorted(RETIRED_HOOK_OPS))
@pytest.mark.parametrize("flags", [[], ["--stdin-hook"], ["--advisory"]])
def test_a_retired_op_prints_nothing_and_dispatches_nothing(no_start, capsys, op, flags):
    go, started, served = no_start
    assert go([*flags, op]) == 0
    assert capsys.readouterr() == ("", "")
    assert started == [] and served == []


def test_an_unknown_name_that_is_not_retired_is_still_dispatched(no_start):
    go, _, served = no_start
    go(["hooks.no_such_op"])
    assert served == ["hooks.no_such_op"]


@pytest.mark.parametrize("op", sorted(RETIRED_BESIDE_SUBMIT))
def test_an_op_that_stood_beside_the_submit_op_reports_no_lost_submission(no_start, capsys, op):
    go, started, served = no_start
    assert go(["--advisory", op], _SUBMIT) == 0
    assert capsys.readouterr() == ("", "")
    assert started == [] and served == []


@pytest.mark.parametrize("op", sorted(set(RETIRED_HOOK_OPS) - RETIRED_BESIDE_SUBMIT))
def test_a_submission_is_never_silenced_by_another_retired_op(no_start, capsys, op):
    go, _, _ = no_start
    assert go([op], _SUBMIT) == 0
    said = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert "re-submit" in said["additionalContext"] and "permissionDecision" not in said


def _when(legs: str) -> "list[str]":
    return [f"--when-applies={legs}", "--", "the-command"]


def test_only_retired_legs_start_nothing(no_start, capsys):
    go, started, _ = no_start
    assert go(_when(",".join(RETIRED_LEGS))) == 0
    assert capsys.readouterr() == ("", "")
    assert started == []


def test_a_mixed_list_still_starts_the_command_for_the_live_leg(no_start):
    go, started, _ = no_start
    assert go(_when("guard-corpus-first,guard-loop-arming-cadence")) == 7
    assert started == [(["the-command"], None)]


@pytest.mark.parametrize("payload", [_SUBMIT, "{"], ids=["submission", "unreadable"])
def test_retired_legs_start_the_command_with_stdin_on_a_submission_or_doubt(no_start, payload):
    go, started, _ = no_start
    assert go(_when("guard-corpus-first"), payload) == 7
    assert started == [(["the-command"], payload.encode("utf-8"))]


def test_check_all_knows_every_retired_name_and_still_reports_an_unknown_one(monkeypatch, capsys):
    """DoE's hook-launch-select.py sends all hooks through Python when a name in its hooks.json is unresolved."""
    monkeypatch.setattr(hook_run, "_resolve_engine_identity", lambda: (_REPO, "0" * 40))
    monkeypatch.setattr("sys.stdin", _Stdin("".join(op + "\n" for op in sorted(RETIRED_HOOK_OPS))))
    assert hook_run.main(["hook-run", "--check-all"]) == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", _Stdin("hooks.no_such_op\n" + min(RETIRED_HOOK_OPS) + "\n"))
    assert hook_run.main(["hook-run", "--check-all"]) == 2
    assert capsys.readouterr().out == "hooks.no_such_op\n"


def test_no_name_is_both_retired_and_registered():
    assert not [op for op in RETIRED_HOOK_OPS if resolves(op)]
    ruled = {rule.leg for rule in PRODUCTION_LEG_RULES}
    for leg in RETIRED_LEGS:
        assert not any(fnmatchcase(leg, rule) for rule in ruled), leg
        ops = PRODUCTION_LEG_LEDGER[leg].native_ops
        assert ops and all(op.startswith("hooks.") for op in ops), leg
        assert any(op in row.ops for row in EVENT_TABLE for op in ops), leg


def test_hook_run_lists_equal_the_ledger():
    assert hook_run._RETIRED_HOOK_OPS == frozenset(RETIRED_HOOK_OPS)
    assert hook_run._RETIRED_LEGS == frozenset(RETIRED_LEGS)
    assert hook_run._RETIRED_BESIDE_SUBMIT == RETIRED_BESIDE_SUBMIT < frozenset(RETIRED_HOOK_OPS)


def _c_list(name: str) -> "list[str]":
    source = _DOOR_CORE_C.read_text(encoding="utf-8")
    body = re.search(rf"{name}\[\]\s*=\s*(.*?);", source, re.DOTALL)
    assert body, f"{name} not found in door_core.c"
    return "".join(re.findall(r'"([^"]*)"', body.group(1))).split("|")


@pytest.mark.parametrize("twin", ["door.c", "door_posix.c"])
def test_both_doors_ask_the_shared_silence_rule(twin):
    source = (_DOOR_CORE_C.parent / twin).read_text(encoding="utf-8")
    assert "door_hook_op_is_silent(g_hook_op, g_submission_kind)" in source
    assert "door_hook_op_is_retired(" not in source


@pytest.mark.parametrize(
    "c_name,python_names",
    [("door_retired_hook_ops", RETIRED_HOOK_OPS), ("door_retired_legs", RETIRED_LEGS),
     ("door_retired_beside_submit", RETIRED_BESIDE_SUBMIT)],
)
def test_the_c_lists_equal_the_python_lists(c_name, python_names):
    patterns = _c_list(c_name)
    assert len(patterns) == len(python_names)
    for name, pattern in zip(sorted(python_names), sorted(patterns)):
        assert fnmatchcase(name, pattern), (name, pattern)
