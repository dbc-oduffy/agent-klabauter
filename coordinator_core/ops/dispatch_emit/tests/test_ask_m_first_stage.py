"""Raw M ask through the ask arm: the brief reaches every agent, plan-blitz included, and no PM detent precedes execute."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, cli, op, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_brief import EM_BRIEF_VAR
from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.tests._node_support import literal_script_text
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

def _resolve_plugin_root():
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        return os.environ["CLAUDE_PLUGIN_ROOT"]
    from coordinator_core.warm.caller_context import resolve_caller_context

    return resolve_caller_context().plugin_root


_PLUGIN_ROOT = _resolve_plugin_root()  # resolved at import, before conftest clears the env var
# A haiku op-relay runs one literal engine command and returns its JSON; it has no judgement to brief.
_OP_RELAY_MARK = "Run this one engine command exactly and return its bare JSON reply"
_ALLOWED_PRE_EXECUTE_HALTS = {"usage_limit", "refusal", "design-review", "parked", "split", "research", "indeterminate"}  # indeterminate: a gate -32004 timeout the one refire did not clear; research: the replan-capped hand-back; design-review: the PM-requested canvas halt; parked: workflow.revise stop_after=plan; split: a resumed pull whose revise leg recommends splitting
# Failure halts of the scout, delivery, plan and build stages; none is a PM detent.
_ALLOWED_PRE_EXECUTE_HALTS |= {
    "needs_context", "scout_no_shell_call", "exec_refused", "incomplete", "reviewer_unready",
    "no_dispatchable_executor", "ledger-check", "stage_agent_refused", "example_retrieval_repo_not_serving", "ue_corpus_gap",
}
# Helpers whose halt kind comes from an op reply, so the script holds no literal for it.
_RELAYED_HALT_KINDS = {"_ragGate": {"example_retrieval_repo_not_serving", "ue_corpus_gap"}}
_HALT_KIND = r"""halted: ['"]([\w-]+)['"]"""


@pytest.fixture
def blitz_text():
    try:
        return ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT)
    except ask_plan_blitz.AskPlanBlitzRefused:
        pytest.skip("plugin root unresolved")


def _emit_m_ask(repo, capsys, blitz_text, monkeypatch):
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: blitz_text)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS)
    # These tests read the composed source spelling, not the delivered compaction; size is pinned by test_ask_script_byte_headroom.
    monkeypatch.setattr(op, "deliver_script", lambda js: js)
    literal_script_text(monkeypatch)
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "ctx.md").write_text("context", encoding="utf-8")
    rc = cli.main(
        ["--ask", "add a small thing to the engine", "--brief", "be careful", "--context", "docs/ctx.md",
         "--repo-root", str(repo)]
    )
    assert rc == 0
    return Path(json.loads(capsys.readouterr().out)["path"]).read_text(encoding="utf-8")


_BLINDED_REVIEWER_TAIL = "' -- read it completely, then execute it as written.'"
_CHECKPOINT_COMMITTER_MARK = "On commit-failed, put the verbatim refusal in `reason`."
_VERDICT_WRITER_TAIL = "holding exactly this text and nothing else: ' + JSON.stringify(_v) + '. Return the path you wrote."
# Legs that relay a command or a file verbatim, or re-ask a finished row for its status line: no judgement to brief.
_RELAY_AGENT_TYPE = "agentType: 'coordinator:op-relay'"
_FILE_RELAY_MARK = "return its exact content as `text`, verbatim"
_REPLY_REASK_MARKS = ("Do no new work.", "this turn asks only for its contract status line")


def _agent_prompts(script: str) -> list[str]:
    out = []
    for m in re.finditer(r"(?<![\w.])agent\(", script):
        end = script.index("label:", m.end()) if "label:" in script[m.end():] else m.end() + 200
        # The window stops at the next call, so a neighbouring relay never exempts this one.
        if _RELAY_AGENT_TYPE not in script[end:end + 200].split("agent(")[0]:
            out.append(script[m.end():end])
    # The blinded falsifier-integrity reviewer and its verdict-write writer carry no EM brief by design;
    # so does the mechanical checkpoint committer, whose whole task is the declared path list.
    return [
        p for p in out
        if not any(m in p for m in (
            _VERDICT_WRITER_TAIL, _BLINDED_REVIEWER_TAIL, _CHECKPOINT_COMMITTER_MARK, _OP_RELAY_MARK,
            _FILE_RELAY_MARK, *_REPLY_REASK_MARKS,
        ))
    ]


def test_the_relay_exemption_does_not_cover_a_neighbouring_judgement_leg():
    script = "agent(judge, { label: 'a' }); agent(cmd, { label: 'b', " + _RELAY_AGENT_TYPE + " })"
    assert _agent_prompts(script) == ["judge, { "]


def _balanced_function(script: str, name: str) -> str:
    start = script.index(f"async function {name}(")
    depth, i = 0, script.index("{", start)
    for j in range(i, len(script)):
        depth += script[j] == "{"
        depth -= script[j] == "}"
        if depth == 0:
            return script[start:j + 1]
    raise AssertionError("unbalanced")


def test_every_agent_in_the_emitted_script_is_reached_by_the_brief(
    repo, capsys, blitz_text, monkeypatch  # noqa: F811
):
    script = _emit_m_ask(repo, capsys, blitz_text, monkeypatch)
    blitz = _balanced_function(script, "planBlitz")
    assert blitz.split("\n", 2)[1].strip() == f"const agent = (p, o) => _askAgent({EM_BRIEF_VAR} + p, o);"
    outside = script.replace(blitz, "")
    prompts = _agent_prompts(outside)
    assert len(prompts) >= 9
    # The execute rows' prompt is built once in `_rowPrompt`, and `_groupPrompt` concatenates it per member, so
    # the call sites name a builder, not the brief; the brief must ride each builder's definition.
    row_prompt_def = re.search(r"const _rowPrompt = \(r\) => (.*?);\n", outside, re.S)
    assert row_prompt_def and EM_BRIEF_VAR in row_prompt_def.group(1)
    group_prompt_def = re.search(r"function _groupPrompt\(g\) \{(.*?)\n  \}", outside, re.S)
    assert group_prompt_def and "_rowPrompt(m)" in group_prompt_def.group(1)
    # The re-verify leg concatenates `_reviewPrompt`, whose definition opens with the brief.
    assert f"const _reviewPrompt = {EM_BRIEF_VAR} + " in outside
    via_builder = {"_rowPrompt(r)", "_groupPrompt(r.group)", "_famStart(r) + _rowPrompt(r)", "_p + _rowPrompt(r)"}
    assert [
        p for p in prompts
        if EM_BRIEF_VAR not in p
        and "+ _reviewPrompt +" not in p
        and p.strip().rstrip("{").strip().rstrip(",") not in via_builder
        and not p.strip().startswith("_rowPrompt(")
    ] == []
    assert _agent_prompts(blitz.split("\n", 2)[2])  # plan-blitz agents exist and ride the shadow


def test_halts_before_execute_are_only_the_named_kinds_and_none_precedes_size(
    repo, capsys, blitz_text, monkeypatch  # noqa: F811
):
    script = _emit_m_ask(repo, capsys, blitz_text, monkeypatch)
    size_at = script.index("phase('size')")
    execute_at = script.index("phase('Execute')")
    assignments = [m for m in re.finditer(r"_halted = \{", script) if m.start() < execute_at]
    assert assignments
    assert [
        script[m.start() - 200:m.start() + 80] for m in assignments
        if m.start() < size_at and not _inside_helper(script, m.start())
    ] == []
    assert set(re.findall(_HALT_KIND, script[size_at:execute_at])) <= _ALLOWED_PRE_EXECUTE_HALTS
    assert _disallowed_helper_halts(script, execute_at) == {}
    assert "(_gate.halt && _gate.halt.kind)" in script  # room / touchpoint ride the gate verdict
    assert "plan-blitz reported no ready plan" in script[size_at:execute_at]


def _helper_spans(script: str) -> dict[str, tuple[int, int, int]]:
    """Run-level helper functions as name -> (start, body start, end)."""
    spans = {}
    for head in re.finditer(r"^  (?:async )?function (\w+)\(.*$", script, re.M):
        end = head.end()
        if not head.group().endswith("}"):
            close = re.compile(r"^  \}", re.M).search(script, end)
            end = close.end() if close else len(script)
        spans[head.group(1)] = (head.start(), head.end() if end > head.end() else head.start(1) + len(head.group(1)), end)
    return spans


def _inside_helper(script: str, at: int) -> bool:
    """True when `at` sits in a run-level helper function, which halts only when something calls it."""
    return any(start <= at < end for start, _, end in _helper_spans(script).values())


def _disallowed_helper_halts(script: str, before: int) -> dict[str, set[str]]:
    """Halting helpers reachable from top-level code ahead of `before` whose kinds are unknown or not allowed."""
    spans = _helper_spans(script)

    def called(text: str) -> set[str]:
        return {n for n in spans if re.search(rf"(?<![\w.]){n}\b(?!\s*:)", text)}

    top, at = [], 0
    for start, _, end in sorted(spans.values()):
        top.append(script[at:min(start, before)])
        at = max(at, end)
    top.append(script[at:before])
    todo, seen, bad = list(called("\n".join(top))), set(), {}
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        _, body_at, end = spans[name]
        body = script[body_at:end]
        todo += called(body)
        if not re.search(r"_halted = ", body):
            continue
        kinds = set(re.findall(_HALT_KIND, body)) | _RELAYED_HALT_KINDS.get(name, set())
        if not kinds or kinds - _ALLOWED_PRE_EXECUTE_HALTS:
            bad[name] = kinds - _ALLOWED_PRE_EXECUTE_HALTS
    return bad


def test_a_top_level_halt_is_not_inside_a_helper():
    for script in ("  function f() {\n  }\n  _halted = {", "  function f() { return 1; }\n  _halted = {", "  _halted = {"):
        assert not _inside_helper(script, script.index("_halted"))
    for script in ("  function f() {\n    _halted = {", "  function f() { if (x) _halted = {"):
        assert _inside_helper(script, script.index("_halted"))


def test_a_helper_halt_counts_only_when_reachable_and_only_if_its_kind_is_disallowed():
    def script(kind: str, call: str) -> str:
        return f"  function f() {{\n    _halted = {{ halted: '{kind}' }};\n  }}\n  function g() {{ f(); }}\n  {call}\n"

    for call in ("f();", "g();", "p.catch(f);"):
        src = script("touchpoint", call)
        assert _disallowed_helper_halts(src, len(src)) == {"f": {"touchpoint"}}
    for src in (script("touchpoint", "x();"), script("usage_limit", "g();")):
        assert _disallowed_helper_halts(src, len(src)) == {}


def _git_init(repo):
    (repo / ".git").mkdir(exist_ok=True)


def test_ceo_mode_m_plan_route_gates_with_no_touchpoint(repo):  # noqa: F811
    _git_init(repo)
    _put(repo, tshirt="M", route="plan", mode="ceo")
    v = gate(repo, REL)
    assert v.halt is None or v.halt["kind"] != "touchpoint"
    assert v.arm == "m_plus" or v.halt is not None  # an engine-mint refusal is not a touchpoint


def test_resumed_m_sizing_passes_its_unfired_plan_as_the_baton_plan_path(
    repo, capsys, blitz_text, monkeypatch  # noqa: F811
):
    _git_init(repo)
    _put(repo, tshirt="M", route="plan", mode="ceo", plan=PLAN_REL)
    _plan(repo)
    v = gate(repo, REL)
    assert v.halt is None, v.halt
    assert v.resume_plan == PLAN_REL
    script = _emit_m_ask(repo, capsys, blitz_text, monkeypatch)
    assert "planPath: _gate.resume_plan ?? _spineFallback ?? null" in script
