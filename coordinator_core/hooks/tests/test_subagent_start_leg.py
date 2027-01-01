"""`subagent_start_answer` / `effective_type`: production's SubagentStart answer through the two engine ops."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import track_dispatched_agents
from coordinator_core.testing import git_setup
from coordinator_core.hooks.subagent_start_leg import effective_type, subagent_start_answer
from coordinator_core.hooks.support import plan_path_bridge
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.win_portability import no_console_passthrough_kwargs

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "0f0f0f0f-1111-2222-3333-444444444444"
AGENT = "a0123456789abcdef"
REVIEWER = "coordinator:code-reviewer"
LENS = "coordinator:docs-checker"
NAMED_AGENT = "areviewer-one-0123456789abcdef"
BLOCK = "leg-canary-block"
BLOCK_BODY = "LEG-CANARY: this sentence exists only in the contract block."


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    snippets = root / "snippets"
    snippets.mkdir(parents=True)
    (snippets / "registry.toml").write_text(
        f"schema_version = 1\n\n[snippet.{BLOCK}]\n"
        f'sentinel_begin = "<!-- BEGIN {BLOCK} -->"\n'
        f'sentinel_end = "<!-- END {BLOCK} -->"\nconsumers = []\n',
        encoding="utf-8",
    )
    (snippets / f"{BLOCK}.md").write_text(
        f"<!-- BEGIN {BLOCK} -->\n{BLOCK_BODY}\n<!-- END {BLOCK} -->\n", encoding="utf-8"
    )
    (root / "subagent-sandbox-policy.yaml").write_text(
        f"report_sidecar:\n  - {REVIEWER}\n  - {LENS}\n"
        f"contract_blocks:\n  {REVIEWER}:\n    - {BLOCK}\n"
        f"report_type_map:\n  {REVIEWER}: review-findings\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=root, check=True, **no_console_passthrough_kwargs())
    monkeypatch.delenv("SUBAGENT_SANDBOX_POLICY", raising=False)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-config"))
    return root


def _event(repo: Path, plugin: Path, agent_type: str = REVIEWER, agent_id: str = AGENT) -> dict:
    return {
        "hook_event_name": "SubagentStart",
        "session_id": SESSION,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "cwd": str(repo),
        "plugin_root": str(plugin),
    }


def _context(answer: dict) -> str:
    output = answer["hookSpecificOutput"]
    assert output["hookEventName"] == "SubagentStart"
    return output["additionalContext"]


def _share(repo: Path) -> Path:
    return repo / ".coordinator-local" / "subagent-share" / SESSION


def _delivered(repo: Path, answer: dict) -> str:
    """The injected text plus every companion and report file written under the session share."""
    files = [p.read_text(encoding="utf-8") for p in sorted(_share(repo).glob("*.md"))]
    return "\n".join([_context(answer), *files])


def _record(repo: Path, agent_id: str, subagent_type: str) -> None:
    hub = hub_for_common(repo / ".git")
    (hub / ".agents" / agent_id).mkdir(parents=True)
    (hub / ".agents" / agent_id / "em-session-id.txt").write_text(SESSION + "\n", encoding="utf-8")
    (hub / SESSION).mkdir(parents=True)
    (hub / SESSION / "dispatched-agents.txt").write_text(
        f"{agent_id}\tunknown\t{subagent_type}\t1700000000\n", encoding="utf-8"
    )


def test_one_call_records_the_dispatch_and_leaves_the_environment_alone(repo: Path, plugin: Path) -> None:
    before = dict(os.environ)

    answer = subagent_start_answer(_event(repo, plugin), "code duty")

    assert dict(os.environ) == before
    hub = hub_for_common(repo / ".git")
    rows = (hub / SESSION / "dispatched-agents.txt").read_text(encoding="utf-8").splitlines()
    assert [row.split("\t")[:3] for row in rows] == [[AGENT, "unknown", REVIEWER]]
    assert (hub / ".agents" / AGENT / "em-session-id.txt").read_text(encoding="utf-8").strip() == SESSION
    assert _context(answer).endswith("\n\ncode duty")


def test_reviewer_type_gets_contract_blocks_and_its_report_template(repo: Path, plugin: Path) -> None:
    answer = subagent_start_answer(_event(repo, plugin))

    delivered = _delivered(repo, answer)
    assert BLOCK_BODY in delivered
    assert "## Execution capability" in delivered and "## Findings" in delivered


def test_named_dispatch_with_a_record_is_catered_as_its_recorded_type(repo: Path, plugin: Path) -> None:
    _record(repo, NAMED_AGENT, REVIEWER)
    event = _event(repo, plugin, agent_type="reviewer-one", agent_id=NAMED_AGENT)

    assert effective_type(event) == REVIEWER
    assert BLOCK_BODY in _delivered(repo, subagent_start_answer(event))


def test_named_dispatch_without_a_record_falls_back_to_its_name(repo: Path, plugin: Path) -> None:
    event = _event(repo, plugin, agent_type="reviewer-one", agent_id=NAMED_AGENT)

    assert effective_type(event) == "reviewer-one"
    answer = subagent_start_answer(event, "code duty")
    assert answer and BLOCK_BODY not in _delivered(repo, answer)


def test_last_record_row_wins_and_unknown_is_no_answer(repo: Path, plugin: Path) -> None:
    _record(repo, AGENT, REVIEWER)
    dispatched = hub_for_common(repo / ".git") / SESSION / "dispatched-agents.txt"
    with open(dispatched, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{AGENT}\tunknown\tunknown\t1700000001\n")

    assert effective_type(_event(repo, plugin, agent_type="payload-type")) == "payload-type"


def test_plan_path_recorded_where_production_writes_it_reaches_the_start_text(
    repo: Path, plugin: Path
) -> None:
    assert plan_path_bridge.record_plan_path(SESSION, LENS, "docs/plans/leg-plan.md", cwd=str(repo))

    answer = subagent_start_answer(_event(repo, plugin, agent_type=LENS))

    assert "plan-sidecars/leg-plan." in _context(answer)


def test_missing_session_id_still_answers(repo: Path, plugin: Path) -> None:
    event = _event(repo, plugin)
    del event["session_id"]

    assert subagent_start_answer(event, "code duty")["hookSpecificOutput"]


@pytest.mark.parametrize("agent_id", [None, "", 7])
def test_without_a_usable_agent_id_only_the_code_intel_text_answers(
    repo: Path, plugin: Path, agent_id: object
) -> None:
    event = {**_event(repo, plugin), "agent_id": agent_id}

    assert _context(subagent_start_answer(event, "code duty")) == "code duty"
    assert subagent_start_answer(event) == {}
    assert not hub_for_common(repo / ".git").exists()


def test_missing_cwd_neither_raises_nor_records(repo: Path, plugin: Path) -> None:
    event = _event(repo, plugin)
    del event["cwd"]

    assert effective_type(event) == REVIEWER
    assert _context(subagent_start_answer(event, "code duty")).endswith("code duty")
    assert not hub_for_common(repo / ".git").exists()


def test_one_op_failing_keeps_the_other_and_says_so(
    repo: Path, plugin: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from coordinator_core import ipc

    def _one_fails(ops, *, origin_worktree=None):
        assert [name for name, _ in ops] == ["hooks.track_dispatched_agents", "hooks.cater_subagent_start"]
        note = {"hookSpecificOutput": {"additionalContext": "start text"}}
        return [ipc.HookDispatchError(ops[0][0], -1, "boom"), note]

    monkeypatch.setattr(ipc, "dispatch_ops_from_hook", _one_fails)

    answer = subagent_start_answer(_event(repo, plugin), "code duty")

    assert _context(answer) == "start text\n\ncode duty"
    assert "track-dispatched-agents:" in capsys.readouterr().err


def test_the_call_carries_the_policy_file_and_plugin_root(
    repo: Path, plugin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core import ipc

    sent: dict = {}

    def _capture(ops, *, origin_worktree=None):
        sent.update(ops[1][1], origin=origin_worktree)
        return [{}, {}]

    monkeypatch.setattr(ipc, "dispatch_ops_from_hook", _capture)

    assert subagent_start_answer(_event(repo, plugin)) == {}
    assert sent["policy_file"] == str(plugin / "subagent-sandbox-policy.yaml")
    assert sent["plugin_root"] == str(plugin)
    assert sent["contract_blocks"] == [BLOCK]
    assert sent["type"] == "review-findings"
    assert sent["origin"] == str(repo)


def test_the_dispatch_hook_run_makes_records_through_the_nested_dispatch(repo: Path, plugin: Path) -> None:
    from coordinator_core import ipc
    from coordinator_core.hooks import event_dispatch

    answer = ipc.dispatch_from_hook(
        event_dispatch.OP_NAME, {"payload": _event(repo, plugin)}, origin_worktree=str(repo)
    )

    assert _context(answer)
    rows = (hub_for_common(repo / ".git") / SESSION / "dispatched-agents.txt").read_text(encoding="utf-8")
    assert rows.split("\t")[:3] == [AGENT, "unknown", REVIEWER]


@pytest.mark.parametrize("event", [{}, None])
def test_a_malformed_event_never_raises(event: object) -> None:
    assert subagent_start_answer(event) == {}
    assert effective_type(event) == ""


def test_one_path_lock_is_contended_on_successive_event_loops(tmp_path: Path) -> None:
    path = str(tmp_path / "dispatched-agents.txt")
    order: list[str] = []

    async def hold(name: str) -> None:
        async with track_dispatched_agents._get_file_lock(path):
            order.append(name + " in")
            await asyncio.sleep(0)
            order.append(name + " out")

    async def contend() -> None:
        await asyncio.gather(hold("a"), hold("b"))

    asyncio.run(contend())
    asyncio.run(contend())

    assert order == ["a in", "a out", "b in", "b out"] * 2
