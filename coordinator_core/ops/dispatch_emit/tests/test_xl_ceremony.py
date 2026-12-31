"""xl_ceremony: the agent shadow, run through node over a stub inner agent, and the tier table."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import emit, xl_ceremony as xc

_NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(_NODE is None, reason="node is not installed")

PA, OE, SE = "coordinator:plan-author", "coordinator:overengineering-reviewer", "coordinator:staff-eng"
PC, PR = "coordinator:premise-checker", "coordinator:prior-art-checker"


def _run(tshirt: str, calls: list[tuple[str, str]]) -> dict:
    """Run `calls` ((agentType, label) pairs) through the shadow; return the stub's seen calls, results and legs."""
    script = (
        f"const _gate = {{ tshirt: {json.dumps(tshirt)} }};\n"
        "const _xlLegs = [];\n"
        "const seen = [];\n"
        "const _inner = (p, o) => { seen.push({ p, o }); return Promise.resolve('r' + seen.length); };\n"
        f"const agent = {xc.agent_shadow_js('_inner')};\n"
        f"const calls = {json.dumps(calls)};\n"
        "(async () => {\n"
        "  const out = [];\n"
        "  for (const [agentType, label] of calls) out.push(await agent('p:' + label, { agentType, label }));\n"
        "  console.log(JSON.stringify({ seen, out, legs: _xlLegs }));\n"
        "})();\n"
    )
    done = subprocess.run([_NODE, "-e", script], capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _types(res: dict) -> list[str]:
    return [c["o"]["agentType"] for c in res["seen"]]


def test_tier_overrides_are_strictly_cheaper_than_their_pins():
    assert set(xc.XL_TIER_OVERRIDES) == {PA, OE}
    for agent_type, model in xc.XL_TIER_OVERRIDES.items():
        assert emit.strictly_cheaper_model(model, emit._AGENT_MODELS[agent_type])
    assert SE not in xc.XL_TIER_OVERRIDES and emit._AGENT_MODELS[SE] == "opus"


@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_xl_routes_plan_author_and_overengineering_to_sonnet_and_staff_eng_keeps_its_pin(tshirt):
    res = _run(tshirt, [(PA, "plan:A"), (OE, "review:A:coordinator:overengineering-reviewer"), (SE, "review:A:coordinator:staff-eng")])
    models = {c["o"]["agentType"]: c["o"].get("model") for c in res["seen"]}
    assert models == {PA: "sonnet", OE: "sonnet", SE: None}


@pytest.mark.parametrize("label", sorted(xc.OPUS_REPLAN_LABELS))
def test_an_ask_level_replan_label_keeps_the_opus_pin(label):
    res = _run("XL", [(PA, label), (PA, label + ":2")])
    assert [c["o"].get("model") for c in res["seen"]] == [None, None]


def test_xl_runs_each_once_per_run_checker_once_and_a_recheck_still_reaches_the_agent():
    res = _run("XL", [
        (PC, "premise:A"), (PC, "premise:B"), (PR, "prior-art:A"), (PR, "prior-art:B"),
        (PC, "premise-recheck:A"),
    ])
    assert _types(res) == [PC, PR, PC]
    assert [c["o"]["label"] for c in res["seen"]] == ["premise:A", "prior-art:A", "premise-recheck:A"]
    assert res["out"][:2] == [res["out"][0], res["out"][0]] and res["out"][2:4] == [res["out"][2]] * 2
    assert len(res["legs"]) == 3


def test_xl_caps_staff_eng_at_one_round_per_baton():
    res = _run("XL", [
        (SE, "review:A:coordinator:staff-eng"),
        (SE, "review:A:coordinator:staff-eng"),
        (SE, "review:B:coordinator:staff-eng"),
        (SE, "review-continuation:A:0"),
    ])
    assert [c["o"]["label"] for c in res["seen"]] == [
        "review:A:coordinator:staff-eng", "review:B:coordinator:staff-eng", "review-continuation:A:0",
    ]
    assert res["out"][1] == res["out"][0]
    assert xc.STAFF_ENG_ROUND_CAP == 1


def test_xl_staff_eng_call_with_an_unparseable_label_is_uncapped():
    res = _run("XL", [(SE, "reviewer-call"), (SE, "reviewer-call")])
    assert len(res["seen"]) == 2


def test_xl_records_each_inner_call_as_a_leg():
    res = _run("XL", [(PA, "plan:A"), (SE, "review:A:coordinator:staff-eng"), (SE, "review:A:coordinator:staff-eng")])
    assert res["legs"] == [
        {"agentType": PA, "model": "sonnet", "label": "plan:A"},
        {"agentType": SE, "model": None, "label": "review:A:coordinator:staff-eng"},
    ]


def test_m_sees_every_call_unchanged():
    calls = [
        (PA, "plan:A"), (OE, "review:A:coordinator:overengineering-reviewer"),
        (PC, "premise:A"), (PC, "premise:B"), (PR, "prior-art:A"), (PR, "prior-art:B"),
        (SE, "review:A:coordinator:staff-eng"), (SE, "review:A:coordinator:staff-eng"),
    ]
    res = _run("M", calls)
    assert [(c["o"]["agentType"], c["o"]["label"]) for c in res["seen"]] == [tuple(c) for c in calls]
    assert all("model" not in c["o"] for c in res["seen"])
    assert res["legs"] == []
