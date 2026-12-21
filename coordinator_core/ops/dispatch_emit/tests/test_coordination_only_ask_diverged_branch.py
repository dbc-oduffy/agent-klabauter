"""A coordination-only ask on a branch ahead of and behind origin passes the land-ref check; a write-carrying ask carries the diverged verdict and remedy as a flag, and a behind branch is still refused."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate, ask_staged_prompts, upstream_behind
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose
from coordinator_core.ops.dispatch_emit.tests.test_upstream_behind import commit, git, give_upstream, origin_advances
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "warp-2026-12-13-coordination-only-aaaaaa-20261213T000000-000000"
SIZING_REL = "state/sizings/2026-12/handoff.yaml"
REFUSAL = "1 ahead of and 1 behind"


@pytest.fixture
def diverged_root(tmp_path: Path, monkeypatch) -> tuple[Path, list[Path]]:
    """A repo 1 ahead of and 1 behind its origin, with a spy on `upstream_behind.check` that forwards the gate's keyword arguments."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    commit(root, "seed")
    origin = give_upstream(root, tmp_path)
    (root / "o1").write_text("local clash\n", encoding="utf-8", newline="\n")
    git(root, "add", "o1")
    git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "local-1")
    origin_advances(root, origin, tmp_path, "o1")
    monkeypatch.setattr(ask_gate, "_landed_run_stop", lambda root, run_id: None)
    calls: list[Path] = []
    real = upstream_behind.check
    monkeypatch.setattr(upstream_behind, "check", lambda r, *a, **k: calls.append(r) or real(r, *a, **k))
    return root, calls


def _sizing(root: Path, route_line: str, *, status: str = "sized", tshirt: str = "S") -> None:
    path = root / SIZING_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "schema: sizing-object\nname: handoff\nintent: Deliver a peer handoff\n"
        f"estimate: {{tshirt: {tshirt}, provisional: true}}\nroute: spec-dispatch\nstatus: {status}\n"
        "premise: {provenance: not-applicable, evidence: fixture}\ninteraction_mode: pm\n"
        "exit_criterion: {statement: Peer handoff receipt, accepted: null}\n" + route_line,
        encoding="utf-8", newline="\n",
    )


def _ask(root: Path, **extra) -> dict:
    return ask_gate._handler({"sizing_path": SIZING_REL, "run_id": RUN_ID, **extra}, repo_root=root)


def _assert_flagged(reply: dict) -> None:
    assert reply["halt"] is None, reply
    flag = reply["land_ref"]
    assert flag["state"] == "diverged"
    assert (flag["ahead"], flag["behind"]) == (1, 1)
    assert REFUSAL in flag["verdict"]
    assert flag["remedy"]


def test_a_write_carrying_ask_on_a_diverged_branch_is_flagged_not_refused(diverged_root) -> None:
    root, calls = diverged_root
    _sizing(root, "")

    _assert_flagged(_ask(root, writes=["x.py"]))
    assert len(calls) == 1


def test_a_write_carrying_ask_on_a_behind_branch_is_still_refused(diverged_root, monkeypatch) -> None:
    root, calls = diverged_root
    _sizing(root, "")
    monkeypatch.setattr(
        upstream_behind, "check",
        lambda r, *a, **k: upstream_behind.Verdict(upstream_behind.BEHIND, 0, 2, "origin/x", "fast-forward failed"),
    )

    halt = _ask(root, writes=["x.py"])["halt"]
    assert halt["kind"] == "refusal"
    assert "fast-forward failed" in halt["reason"]


def test_an_ask_flagged_coordination_only_skips_the_land_ref_check_despite_guessed_writes(diverged_root) -> None:
    root, calls = diverged_root
    _sizing(root, "")

    reply = _ask(root, writes=["x.py"], coordination_only=True)
    assert reply["halt"] is None, reply
    assert reply["arm"] == "s"
    assert reply["delivery_route"] == "coordination"
    assert calls == []


def test_readable_sizing_without_writes_carries_the_diverged_flag_not_a_refusal(diverged_root) -> None:
    root, calls = diverged_root
    _sizing(root, "")

    reply = _ask(root)

    assert reply["halt"] is None, reply
    assert reply["land_ref"]["state"] == "diverged"
    assert len(calls) == 1


@pytest.mark.parametrize("route", ["coordination", "peer-handoff", "message", "peer-review"])
def test_a_sizing_with_a_coordination_delivery_route_skips_the_land_ref_check(diverged_root, route) -> None:
    root, calls = diverged_root
    _sizing(root, f"delivery_route: {route}\n")

    reply = _ask(root, writes=["x.py"])
    assert reply["halt"] is None, reply
    assert reply["arm"] == "s"
    assert reply["delivery_route"] == route
    assert calls == []


@pytest.mark.parametrize("coordination_only", [False, True])
def test_a_sizing_with_another_delivery_route_carries_the_diverged_flag(diverged_root, coordination_only) -> None:
    root, calls = diverged_root
    _sizing(root, "delivery_route: repo-write\n")

    reply = _ask(root, writes=["x.py"], coordination_only=coordination_only)
    assert reply["land_ref"]["state"] == "diverged"
    assert not reply["halt"] or REFUSAL not in reply["halt"].get("reason", "")
    assert len(calls) == 1


def test_a_coordination_ask_refusal_names_its_delivery_route(diverged_root) -> None:
    root, calls = diverged_root
    _sizing(root, "delivery_route: peer-handoff\n", status="draft")

    halt = _ask(root, writes=["x.py"])["halt"]

    assert halt["kind"] == "refusal"
    assert halt["route"] == "peer-handoff"
    assert calls == []


def test_a_coordination_route_skips_plan_and_footprint_admission(diverged_root, monkeypatch) -> None:
    root, calls = diverged_root
    _sizing(root, "delivery_route: peer-handoff\n", tshirt="M")
    monkeypatch.setattr(ask_gate, "gate", lambda *args, **kwargs: pytest.fail("planning gate ran"))
    monkeypatch.setattr(ask_gate, "_peer_merge_held_reply", lambda *args: pytest.fail("peer merge gate ran"))
    monkeypatch.setattr(ask_gate, "_drain_one_deferred_halt", lambda *args: pytest.fail("deferred commit ran"))

    reply = _ask(root, writes=["guessed/missing/file.py"], chain_emit=True, stage_act=True)

    assert reply["halt"] is None
    assert reply["delivery_route"] == "peer-handoff"
    assert "chain_emit" not in reply and "stage_reply" not in reply
    assert calls == []


def test_an_engine_without_the_staged_prompt_verifier_can_gate_unstaged_asks(diverged_root, monkeypatch) -> None:
    root, calls = diverged_root
    _sizing(root, "delivery_route: peer-handoff\n")
    monkeypatch.delattr(ask_staged_prompts, "verify", raising=False)
    monkeypatch.delattr(ask_staged_prompts, "StagedBodyRefused", raising=False)

    assert _ask(root, writes=["x.py"])["delivery_route"] == "peer-handoff"
    assert calls == []

    prompts = ask_gate.record_dir(root, RUN_ID) / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "manifest.json").write_text("{}", encoding="utf-8")
    halt = _ask(root, writes=["x.py"])["halt"]
    assert halt["kind"] == "refusal"
    assert halt["route"] == "peer-handoff"
    assert halt["staged_body"] == "manifest.json"
    assert calls == []


@pytest.mark.parametrize("tampered", [False, True], ids=["receipt", "refusal"])
@pytest.mark.parametrize("tshirt", ["M", "XL"])
def test_default_sized_workflow_returns_a_receipt_or_gate_refusal(diverged_root, tampered, tshirt) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    root, checks = diverged_root
    assert git(root, "rev-list", "--left-right", "--count", "HEAD...@{upstream}").split() == ["1", "1"]
    route = "delivery_route: peer-handoff\n" + ("xl_exit: roadmap\n" if tshirt == "XL" else "")
    _sizing(root, route, tshirt=tshirt)
    prompts = ask_gate.record_dir(root, RUN_ID) / "prompts"
    body = "Deliver a peer handoff"
    ask_staged_prompts.write_manifest(prompts, ask_staged_prompts.manifest_of({"handoff": body}))
    (prompts / "handoff.md").write_text(body + (" changed" if tampered else ""), encoding="utf-8", newline="\n")
    gate = _ask(root, writes=["x.py"])
    workflow = _compose(
        repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=RUN_ID,
        writes=["x.py"], in_run_commit=True,
        wrap_stage=lambda *_args, **_kwargs: pytest.fail("planning workflow loaded"),
    )
    harness = """
        const { workflow, gate, runId, sizingPath } = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
        const calls = [];
        const ops = [];
        const body = workflow.replace(/^export const meta/m, 'const meta');
        const run = new AsyncFunction('agent', 'phase', 'log', 'engineOp', body);
        run(async (prompt, options) => {
            calls.push(options.label);
            if (options.label !== 'coordination-delivery') throw Error(options.label);
            if (!prompt.includes('Deliver a peer handoff')) throw Error('no delivery request');
            return { recipients: [{ recipient: 'peer', state: 'delivered', receipt: 'router accepted the handoff' }] };
        }, name => {
            if (name === 'plan' || name === 'commit') throw Error(name);
        }, () => {}, (op, params) => {
            ops.push(op);
            if (op !== 'dispatch.ask_gate' || params.run_id !== runId || params.sizing_path !== sizingPath ||
                params.stage_act || params.chain_emit || params.writes?.join() !== 'x.py') throw Error(op);
            return gate;
        }).then(reply => process.stdout.write(JSON.stringify({ reply, calls, ops })))
            .catch(error => { console.error(error); process.exitCode = 1; });
    """
    completed = subprocess.run(
        [node, "-e", harness], input=json.dumps({
            "workflow": workflow, "gate": gate, "runId": RUN_ID, "sizingPath": SIZING_REL,
        }), capture_output=True, encoding="utf-8",
        timeout=10, **no_console_creationflags(),
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    reply = result["reply"]
    assert result["ops"] == ["dispatch.ask_gate"]
    assert reply["delivery_route"] == "peer-handoff"
    assert REFUSAL not in str(reply)
    assert checks == []
    if not tampered:
        assert result["calls"] == ["coordination-delivery"]
        assert reply["delivery_receipt"] == "peer: router accepted the handoff"
        assert reply["recipients"] == [
            {"recipient": "peer", "state": "delivered", "receipt": "router accepted the handoff", "reply": "", "msg_id": ""}
        ]
    else:
        assert result["calls"] == []
        assert reply["halted_by"]["kind"] == "refusal"
        assert reply["halted_by"]["route"] == "peer-handoff"
        assert reply["halted_by"]["staged_body"] == "handoff"
        assert reply["halted_by"]["staged_body_kind"] == "changed"


def test_the_gate_call_site_delivery_leg_carries_the_em_context_with_a_brief(diverged_root, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR, EmBrief

    root, _calls = diverged_root
    _sizing(root, "delivery_route: peer-handoff\n")
    gate = _ask(root, writes=["x.py"])
    monkeypatch.setattr(ask_compose, "_finish_script", lambda lines, *args, **kwargs: "\n".join(lines))
    brief = EmBrief(text="## EM context (not the PM's words)\nwatch the peers", source="inline", context=())
    workflow = _compose(
        repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=RUN_ID, gate_reply=gate,
        in_run_commit=True, em_brief=brief,
    )
    start = workflow.index("  if ((!_halted && !_gate.halt) &&")
    assert f"{EM_BRIEF_VAR} + 'Perform the requested peer message" in workflow[start:workflow.index("\n  }", start)]


@pytest.mark.parametrize("outcome", ["accepted", "refused", "missing", "raw"])
def test_gate_route_reaches_workflow_delivery_before_planning(diverged_root, monkeypatch, outcome) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    root, calls = diverged_root
    _sizing(root, "delivery_route: peer-handoff\n")
    gate = _ask(root, writes=["x.py"])
    assert calls == []

    monkeypatch.setattr(ask_compose, "_finish_script", lambda lines, *args, **kwargs: "\n".join(lines))
    if outcome == "raw":
        workflow = _compose(repo_root=str(root), prompt="Deliver a peer handoff", run_id=RUN_ID, in_run_commit=True)
        start = workflow.index("  if ((!_halted) &&", workflow.index("const _scoutedRaw"))
        assert start < workflow.index("let _engineAsm")
    else:
        workflow = _compose(
            repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=RUN_ID, gate_reply=gate, in_run_commit=True,
        )
        start = workflow.index("  if ((!_halted && !_gate.halt) &&")
    end = workflow.index("\n  }", start) + len("\n  }")
    assert end < workflow.index("phase('plan')") < workflow.index("phase('commit')")
    leg = workflow[start:end]
    accepted = {"recipients": [{"recipient": "peer", "state": "delivered", "receipt": "router accepted the handoff"}]}
    receipt = {
        "accepted": accepted,
        "refused": {"reason": "peer absent"},
        "missing": {},
        "raw": accepted,
    }[outcome]
    script = f"""
        const _gate = {json.dumps(gate)};
        const _scoutedRaw = {{delivery_route: 'peer-handoff', writes: ['x.py']}};
        const _halted = null;
        const _runId = {json.dumps(RUN_ID)};
        const calls = [];
        const agent = async (prompt, opts) => {{ calls.push(opts.label); return {json.dumps(receipt)}; }};
        async function run() {{
            {leg}
            calls.push('plan');
            calls.push('commit');
        }}
        run().then(reply => console.log(JSON.stringify({{reply, calls}})));
    """
    completed = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    result = json.loads(completed.stdout)
    assert result["calls"] == ["coordination-delivery"]
    assert result["reply"]["delivery_route"] == "peer-handoff"
    if "recipients" in receipt:
        assert result["reply"]["delivery_receipt"] == "peer: router accepted the handoff"
    else:
        assert result["reply"]["halted_by"]["kind"] == "refusal"
        assert result["reply"]["halted_by"]["route"] == "peer-handoff"
