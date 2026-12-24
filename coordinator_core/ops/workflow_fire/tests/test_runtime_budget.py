"""The headless runtime's `budget` global, driven through real node with a scripted broker."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.grind_compose import total_tokens
from coordinator_core.ops.dispatch_emit.pipeline_compose import _FIRE_BACKEND_DECL
from coordinator_core.testing.node_host import host

NODE = shutil.which("node")
RUNTIME = Path(__file__).parents[1] / "runtime.mjs"
GOLDEN = Path(__file__).parents[2] / "dispatch_emit" / "tests" / "fixtures" / "grind-fixture.golden.mjs"
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is required for Workflow execution")

_HEAD = "export const meta = {};\n"
_PROBE = """
const read = f => { try { return String(f()); } catch (e) { return e.name; } };
const state = () => [budget.total, read(() => budget.spent()), read(() => budget.remaining())];
"""


def snapshot(spent: int = 0, *unknown: str) -> dict:
    return {"spent": None if unknown else spent, "known_output_tokens": spent,
            "unknown": [{"key": key, "reason": "no usage"} for key in unknown]}


def reply(spent: int = 0, *unknown: str) -> dict:
    return {"result": "ok", "budget": snapshot(spent, *unknown)}


def run(tmp_path: Path, body: str, replies=(), budget: dict | None = None, flags=(), head: str = _HEAD):
    """Run a workflow, answering its requests with `replies` in order, or each with `replies()`."""
    script = tmp_path / "workflow.mjs"
    script.write_text(head + body, encoding="utf-8")
    command = [NODE, str(RUNTIME), str(script), *flags]
    if budget is not None:
        command += ["--budget", json.dumps(budget)]
    queue = [] if callable(replies) else list(replies)
    child = host().open(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    events = []
    try:
        for line in child.stdout:
            event = json.loads(line)
            events.append(event)
            if event["type"] in ("agent", "invoke"):
                answer = replies() if callable(replies) else queue.pop(0)
                child.stdin.write(json.dumps({"id": event["id"], **answer}) + "\n")
                child.stdin.flush()
        child.wait(timeout=20)
        return child.returncode, events
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdin.close()
        child.stdout.close()


def grind_reply(known: int) -> dict:
    """A reply an emitted grind script accepts, from a fire holding one unknown process."""
    return {"result": {}, "budget": snapshot(known, "w")}


def result_of(events: list) -> object:
    assert events[-1]["type"] == "result", events[-1]
    return events[-1]["result"]


def agent_requests(events: list) -> int:
    return sum(event["type"] == "agent" for event in events)


def test_reported_usage_gives_null_total_the_sum_and_infinite_remaining(tmp_path) -> None:
    code, events = run(tmp_path, _PROBE + """
const before = state();
await agent('a');
await agent('b').catch(() => {});
return { before, after: state() };
""", [reply(5), {"error": "boom", "budget": snapshot(12)}], budget=snapshot())
    assert code == 0
    assert result_of(events) == {"before": [None, "0", "Infinity"], "after": [None, "12", "Infinity"]}


def lower_bound_logs(events: list) -> list:
    return [e["message"] for e in events if e.get("event") == "log" and "lower bound" in e["message"]]


def test_unknown_usage_admits_the_next_agent_and_reads_the_known_count(tmp_path) -> None:
    code, events = run(tmp_path, _PROBE + """
await agent('a');
const second = await agent('b');
return { second, state: state(), again: state() };
""", [reply(5, "worker-1"), reply(7, "worker-1")], budget=snapshot())
    assert code == 0
    assert result_of(events) == {"second": "ok", "state": [None, "7", "Infinity"], "again": [None, "7", "Infinity"]}
    assert agent_requests(events) == 2
    assert len(lower_bound_logs(events)) == 1


def test_without_the_flag_spent_is_zero_and_agents_are_admitted(tmp_path) -> None:
    code, events = run(tmp_path, _PROBE + "const got = await agent('a');\nreturn { got, state: state() };\n",
                       [{"result": "ok"}])
    assert code == 0
    assert result_of(events) == {"got": "ok", "state": [None, "0", "Infinity"]}
    [message] = lower_bound_logs(events)
    assert "not metered" in message


def test_metered_reply_without_budget_stays_unknown_after_a_later_snapshot(tmp_path) -> None:
    code, events = run(tmp_path, _PROBE + """
await parallel([() => agent('a'), () => agent('b')]);
const before = state();
await agent('c');
return [before, state()];
""", [{"result": "ok"}, reply(9), reply(11)], budget=snapshot())
    assert code == 0
    # invariant: the unmetered reply stays unknown although the host's later snapshot does not list it.
    assert result_of(events) == [[None, "9", "Infinity"], [None, "11", "Infinity"]]
    assert agent_requests(events) == 3
    [message] = lower_bound_logs(events)
    assert "1 process(es)" in message


def test_nested_workflow_reads_and_updates_the_parent_spend(tmp_path) -> None:
    child = tmp_path / "child.mjs"
    child.write_text(_HEAD + "const start = budget.spent();\nawait agent('c');\n"
                     "return [start, budget.spent()];\n", encoding="utf-8")
    code, events = run(tmp_path, f"""
await agent('a');
const child = await workflow({{ scriptPath: {json.dumps(str(child))} }});
return {{ child, parent: budget.spent() }};
""", [reply(3), reply(8)], budget=snapshot())
    assert code == 0
    assert result_of(events) == {"child": [3, 8], "parent": 8}


def test_nested_workflows_log_one_lower_bound_line_for_unknown_usage(tmp_path) -> None:
    child = tmp_path / "child.mjs"
    child.write_text(_HEAD + "await agent('c');\nreturn budget.spent();\n", encoding="utf-8")
    code, events = run(tmp_path, f"""
const child = await workflow({{ scriptPath: {json.dumps(str(child))} }});
await agent('a');
return {{ child, parent: budget.spent() }};
""", [reply(3, "w"), reply(8, "w")], budget=snapshot())
    assert code == 0
    assert result_of(events) == {"child": 3, "parent": 8}
    assert len(lower_bound_logs(events)) == 1


@pytest.mark.parametrize("known, refused_rows", [(10, []), (5000, ["row4", "row5", "row6"])])
def test_grind_ceiling_stops_on_the_known_count_not_on_unknown_usage(tmp_path, known, refused_rows) -> None:
    source = GOLDEN.read_text(encoding="utf-8")
    # invariant: room for 1000 output tokens beyond one reserve; one batch at a time checks the second after spend.
    reserve = int(re.search(r"const RESERVE = (\d+);", source)[1])
    for declared, value in (("const BUDGET_TOKENS = null;", f"const BUDGET_TOKENS = {reserve + total_tokens(1000)};"),
                            ("const WINDOW = 2;", "const WINDOW = 1;")):
        assert declared in source
        source = source.replace(declared, value)
    args = tmp_path / "args.json"
    args.write_text(json.dumps({"run_stamp": "20261222T000000Z", "script_path": "grind.mjs",
                                "profile_dir": "profile", "repo_root": "."}), encoding="utf-8")
    code, events = run(tmp_path, source, lambda: grind_reply(known), budget=snapshot(), flags=(str(args),), head="")
    assert code == 0, events[-1]
    handed_back = result_of(events)["run_record"]["handed_back"]
    assert [h["row"] for h in handed_back if h["type"] == "budget-exhausted"] == refused_rows
    assert len(lower_bound_logs(events)) == 1


@pytest.mark.parametrize("value", [
    "nope", "[]", "{}", '{"spent": 1, "known_output_tokens": 1}',
    '{"spent": null, "known_output_tokens": 0, "unknown": []}',
    '{"spent": 0, "known_output_tokens": 0, "unknown": [{"key": "a", "reason": "r"}]}',
    '{"spent": -1, "known_output_tokens": 0, "unknown": []}',
])
def test_malformed_budget_is_refused(tmp_path, value) -> None:
    code, events = run(tmp_path, "return 1;\n", flags=("--budget", value))
    assert code == 1
    assert "--budget requires" in events[-1]["error"]


def test_flag_without_a_value_is_refused(tmp_path) -> None:
    code, events = run(tmp_path, "return 1;\n", flags=("--budget",))
    assert code == 1 and "--budget requires" in events[-1]["error"]


def test_script_may_declare_its_own_budget(tmp_path) -> None:
    code, events = run(tmp_path, "const budget = 7;\nreturn budget;\n", budget=snapshot())
    assert code == 0 and result_of(events) == 7


def test_fire_backend_stays_codex_at_both_depths(tmp_path) -> None:
    child = tmp_path / "child.mjs"
    child.write_text(_HEAD + _FIRE_BACKEND_DECL + "\nreturn FIRE_BACKEND;\n", encoding="utf-8")
    code, events = run(tmp_path, f"""{_FIRE_BACKEND_DECL}
return [FIRE_BACKEND, await workflow({{ scriptPath: {json.dumps(str(child))} }})];
""", budget=snapshot(), flags=("--backend", "codex"))
    assert code == 0 and result_of(events) == ["codex", "codex"]


def test_without_engine_op_there_is_no_budget(tmp_path) -> None:
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f"import {{executeWorkflow}} from {json.dumps(RUNTIME.as_uri())};\n"
        f"const source = {json.dumps(_HEAD + _FIRE_BACKEND_DECL + chr(10) + 'return [typeof budget, FIRE_BACKEND];')};\n"
        "console.log(JSON.stringify(await executeWorkflow(source, async () => null)));\n", encoding="utf-8")
    done = subprocess.run([NODE, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=30,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == ["undefined", "unknown"]


def test_golden_grind_script_reaches_its_first_agent_request(tmp_path) -> None:
    args = tmp_path / "args.json"
    args.write_text(json.dumps({"run_stamp": "20261222T000000Z", "script_path": "grind.mjs",
                                "profile_dir": "profile", "repo_root": "."}), encoding="utf-8")
    child = host().open(
        [NODE, str(RUNTIME), str(GOLDEN), str(args), "--budget", json.dumps(snapshot())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    seen = []
    try:
        for line in child.stdout:
            seen.append(json.loads(line))
            if seen[-1]["type"] == "agent":
                break
            if seen[-1]["type"] == "invoke":
                child.stdin.write(json.dumps({"id": seen[-1]["id"], "result": {}}) + "\n")
                child.stdin.flush()
    finally:
        child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()
    assert seen and seen[-1]["type"] == "agent", seen[-3:]
