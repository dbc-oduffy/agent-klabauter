"""A multi-ask submission is taken by the submit hook: the fan-out writes each child's sizing and parent record,
each child is emitted inside the hook's budget, and one launcher script is the rewrite that starts them."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real

repo = real.repo
ASKS = 15
_PARENT = re.compile(r"ask-parent-\d{8}T\d{6}-[0-9a-f]{6}")


@pytest.fixture(autouse=True)
def _inline_emit_budget(monkeypatch):
    """These tests pin what the inline per-child emits write, not the hook's time budget: a fan-out of 15 emits does not fit the door deadline (the overrun spools)."""
    monkeypatch.setattr(mod, "_DOOR_HOOK_READ_DEADLINE_S", 600.0)
    monkeypatch.setattr(mod, "_defers_group", lambda payload, launch: False)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_HOOK_TIMEOUT_S", "600")


def _asks(n: int = ASKS, pad: int = 200) -> list:
    return [
        {"ask": f"job {i}", "label": f"job-{i}", "source": "relayed", "writes": [f"pkg/m{i}.py"], "em_context": "ctx " * pad}
        for i in range(n)
    ]


def _payload(root: Path, asks: list) -> dict:
    return real._payload(root, {"asks": asks})


def _script(env: dict) -> Path:
    return Path(env["hookSpecificOutput"]["updatedInput"]["scriptPath"])


def _children(text: str) -> list:
    literal = re.search(r"^const CHILDREN = (\[.*\]);$", text, re.MULTILINE)
    assert literal, "the launcher names its children"
    return json.loads(literal.group(1))


def test_fifteen_asks_are_taken_with_one_script_write_and_a_minted_parent_id(repo):
    env = mod.evaluate(_payload(repo, _asks()))
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    parent_id = _PARENT.search(hso["additionalContext"])
    assert parent_id, hso
    parent_id = parent_id.group(0)
    assert (repo / "scratch" / "warp" / parent_id / "parent.json").is_file()
    launcher = _script(env)
    assert launcher.name == f"{parent_id}.launcher.workflow.mjs" and launcher.is_file()
    assert launcher.name in hso["permissionDecisionReason"]
    assert len(list((repo / "state" / "sizings").rglob("*.yaml"))) == ASKS
    assert len(list((repo / "scratch" / "warp").glob("*.launcher.workflow.mjs"))) == 1


def test_the_script_embeds_every_ask_and_names_the_fanout_op_and_the_launcher_body(repo):
    env = mod.evaluate(_payload(repo, _asks()))
    text = _script(env).read_text(encoding="utf-8")
    children = _children(text)
    assert len(children) == ASKS
    assert sorted(c["sizing_rel"] for c in children) == sorted(
        p.relative_to(repo).as_posix() for p in (repo / "state" / "sizings").rglob("*.yaml")
    )
    assert "parallel(" in text  # the engine's launcher body starts the children
    assert not re.findall(r"(?<![A-Za-z0-9_])__[A-Z][A-Z_]*__(?![A-Za-z0-9_])", text)


def test_the_launcher_names_every_child_and_the_hook_emits_each_inline_with_no_relay_script(repo):
    env = mod.evaluate(_payload(repo, _asks(3, pad=1)))
    text = _script(env).read_text(encoding="utf-8")
    children = _children(text)
    assert len(children) == 3
    emitted = json.loads(re.search(r"^const EMITTED = (\[.*\]);$", text, re.MULTILINE).group(1))
    assert [e["run_id"] for e in emitted] == [c["run_id"] for c in children]
    assert all(e["path"].startswith("scratch/warp/") and (repo / e["path"]).is_file() for e in emitted)
    assert not list((repo / "scratch" / "warp").glob("defer-*.mjs"))
    for child in children:
        assert (repo / child["sizing_rel"]).is_file()


def test_an_injected_fanout_still_runs_inline(repo):
    seen: list = []

    def fan(params, root):
        seen.append(params)
        return {"error": "stub refusal"}

    env = mod.evaluate(_payload(repo, _asks(2, pad=1)), fanout=fan)
    assert len(seen) == 1
    assert env["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert not list((repo / "scratch" / "warp").glob("*.mjs"))


def test_a_launcher_that_cannot_be_written_refuses_and_leaves_no_script(repo):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    env = mod.evaluate(_payload(repo, _asks(2, pad=1)), launch=fail)
    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny" and "disk full" in hso["permissionDecisionReason"], env
    assert not list((repo / "scratch" / "warp").glob("*.launcher.workflow.mjs"))
