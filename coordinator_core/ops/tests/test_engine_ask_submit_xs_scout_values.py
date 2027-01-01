"""engine_ask.submit supplies deterministic `args.scout_values` for an XS-shaped raw ask, and only for that."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import xs_scout_values as scout_mod
from coordinator_core.ops.dispatch_emit.ask_contract import SCOUT_VALUES_ARG
from coordinator_core.ops.tests.test_engine_ask_submit import (  # noqa: F401 -- fixtures
    _dispatch,
    session_family,
    verified_caller,
)
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.win_portability import no_console_creationflags

XS_ASK = "In pkg/foo.py make `compute_total` ignore negative amounts."
FIRE_ARGS = {"repoRoot": "R", "runToken": "tok"}


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, **no_console_creationflags()
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg" / "tests").mkdir(parents=True)
    (tmp_path / "pkg" / "foo.py").write_text("def compute_total(xs):\n    return sum(xs)\n", encoding="utf-8")
    (tmp_path / "pkg" / "tests" / "test_foo.py").write_text("def test_it():\n    assert True\n", encoding="utf-8")
    (tmp_path / "pkg" / "lonely.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.email=a@b", "-c", "user.name=t", "add", ".")
    _git(tmp_path, "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "init")
    return tmp_path


@pytest.fixture()
def submit(repo: Path, tmp_path_factory, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path_factory.mktemp("run") / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        envelope = rewrite_input(
            "PreToolUse", {"scriptPath": str(script), "args": dict(FIRE_ARGS)}, "Submitted to the engine as run run-abc123."
        )
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)

    def go(ask: str, **extra) -> dict:
        params = {"ask": ask, "ask_source": "pm", "session_id": "sess-1", "caller": "codex-em", "cwd": str(repo), "fire": False}
        return _dispatch({**params, **extra})

    return go


def test_an_xs_shaped_ask_carries_scout_values_sizing_xs(submit) -> None:
    args = submit(XS_ASK)["fire_params"]["args"]
    assert args["repoRoot"] == "R" and args["runToken"] == "tok"
    values = args[SCOUT_VALUES_ARG]
    assert values["tshirt"] == "XS"
    assert values["writes"] == ["pkg/foo.py"]


@pytest.mark.parametrize(
    "ask",
    [
        "build the thing",
        "In pkg/lonely.py change `x` to two.",
        "Refactor pkg/foo.py across the codebase.",
    ],
)
def test_an_ambiguous_ask_carries_no_scout_values_so_the_size_agent_runs(submit, ask: str) -> None:
    args = submit(ask)["fire_params"]["args"]
    assert SCOUT_VALUES_ARG not in args
    assert args == FIRE_ARGS


def test_a_relayed_ask_carries_no_scout_values(submit) -> None:
    assert SCOUT_VALUES_ARG not in submit(XS_ASK, ask_source="relayed")["fire_params"]["args"]


@pytest.mark.parametrize("key", ["sizing", "resume_run_id", "takeover", "supersedes"])
def test_a_planned_or_resumed_submission_is_never_given_scout_values(repo: Path, key: str) -> None:
    reply = {"fire_args": dict(FIRE_ARGS)}
    op._supply_xs_scout_values(reply, {"ask": XS_ASK, "ask_source": "pm", "cwd": str(repo), key: "x"}, None)
    assert reply["fire_args"] == FIRE_ARGS


def test_an_existing_scout_values_arg_is_never_overwritten(repo: Path) -> None:
    reply = {"fire_args": {**FIRE_ARGS, SCOUT_VALUES_ARG: {"tshirt": "S"}}}
    op._supply_xs_scout_values(reply, {"ask": XS_ASK, "ask_source": "pm", "cwd": str(repo)}, None)
    assert reply["fire_args"][SCOUT_VALUES_ARG] == {"tshirt": "S"}


def test_the_supplier_spawns_at_most_one_git_and_stays_inside_the_cpu_bar(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawns: list[list[str]] = []
    real = scout_mod.run_git
    monkeypatch.setattr(scout_mod, "run_git", lambda argv, **kw: spawns.append(list(argv)) or real(argv, **kw))
    reply = {"fire_args": dict(FIRE_ARGS)}
    started = time.process_time()
    op._supply_xs_scout_values(reply, {"ask": XS_ASK, "ask_source": "pm", "cwd": str(repo)}, None)
    assert time.process_time() - started < 0.5
    assert reply["fire_args"][SCOUT_VALUES_ARG]["tshirt"] == "XS"
    assert len(spawns) <= 1
