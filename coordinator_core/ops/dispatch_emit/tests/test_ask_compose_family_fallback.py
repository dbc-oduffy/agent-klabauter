"""The emitted family leg: one family attempt, one claude fallback on a read-only role (never on a write row), both results kept.

Most assertions read the emitted JS text; the fallback-reply tests execute the emitted `_familyRun` in node."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, family_invoke_record, stage_family
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_RUN = "run-1"
_OPTED = {"stage_families": {"review": "codex"}}


def _script(monkeypatch, sizing: dict | None, sizing_rel: str | None = "sizing.yaml") -> str:
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: sizing)
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None if sizing_rel else "add a thing", sizing_rel=sizing_rel, run_id=_RUN, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW,
    )


def _family_fn(script: str) -> str:
    start = script.index("  async function _familyRun(r) {")
    return script[start : script.index("\n  }\n", start)]


def test_opted_in_script_carries_the_family_arm_in_the_row_loop_and_the_late_loop(monkeypatch):
    script = _script(monkeypatch, _OPTED)
    assert script.count("r.family ? _familyRun(r) : ") == 1
    assert "r.kept_from ? _keptRun(r) : r.family ? _familyRun(r) : r.group && !_contOf[r.id] ? _groupRun(r)" in script
    assert "for (const r of _manifest.rows.filter((x) => x.wave === w)) _launchRow(r);" in script
    assert "for (const r of _lateRows.filter((x) => x.wave === w)) _launchRow(r);" in script


def test_non_opted_in_script_carries_no_family_bytes(monkeypatch):
    for sizing, rel in (({}, "sizing.yaml"), ({"stage_families": {}}, "sizing.yaml"), ({"stage_families": {"review": "claude"}}, "sizing.yaml")):
        script = _script(monkeypatch, sizing, rel)
        assert "_familyRun" not in script and "_FAMILY_RESULT_SCHEMA" not in script


def test_non_opted_in_script_equals_the_script_with_the_leg_disabled(monkeypatch):
    plain = _script(monkeypatch, {})
    monkeypatch.setattr(ask_compose, "_family_enabled", lambda *a: False)
    assert _script(monkeypatch, _OPTED) == plain


def test_retired_binding_key_keeps_the_leg_and_is_refused_at_stage_time(monkeypatch):
    assert "async function _familyRun(r)" in _script(monkeypatch, {"stage_family_binding": "elsewhere"})


def test_family_leg_reruns_on_claude_only_for_blocked_failed_or_unresolved(monkeypatch):
    fn = _family_fn(_script(monkeypatch, _OPTED))
    for verdict in stage_family.FALLBACK_VERDICTS:
        assert f"_fam.verdict === '{verdict}'" in fn
    assert "'OK'" in fn and "OK" not in stage_family.FALLBACK_VERDICTS
    # the family attempt runs once, on the runner; the fallback once, on the claude brief
    assert fn.count("await agent(") == 2
    assert "agentType: r.agent_type" in fn and "agentType: r.fallback_agent_type" in fn
    assert "brief_path: r.fallback_brief_path" in fn
    assert "schema: _FAMILY_RESULT_SCHEMA" in fn


def test_unparseable_reply_synthesizes_the_failed_family_attempt_before_the_fallback(monkeypatch):
    fn = _family_fn(_script(monkeypatch, _OPTED))
    synth = fn.index("if (!_fam) _fam = { family: r.family, stage: r.stage_role, exit_code: -1, output_path: '', verdict: 'FAILED', blocked_reason: 'family-stage-runner reply missing or unparseable' }")
    assert synth < fn.index("r.fallback_agent_type")


def test_record_keys_match_stage_family_stage_record(monkeypatch):
    fn = _family_fn(_script(monkeypatch, _OPTED))
    fam = {"family": "agy", "stage": "research", "exit_code": 1, "output_path": "scratch/x", "verdict": "FAILED", "blocked_reason": "out of credits"}
    fb = {"family": "claude", "stage": "research", "exit_code": 0, "output_path": "", "verdict": "OK"}
    rec = stage_family.stage_record("research", fam, fb)
    for key in rec:
        assert re.search(rf"\b{key}:", fn), key
    assert "fallback_for: _fam.family" in fn
    assert rec["attempts"][1]["fallback_for"] == "agy" and rec["reported_family"] == "claude"
    # a result that kept the family never claims claude; one that fell back never claims the family
    assert "reported_family: _fam.family" in fn
    assert "reported_family: 'claude'" in fn or 'reported_family: "claude"' in fn
    schema_keys = re.search(r"_FAMILY_RESULT_SCHEMA = (\{.*\});", _script(monkeypatch, _OPTED)).group(1)
    for key in stage_family._RESULT_KEYS:
        assert f'"{key}"' in schema_keys


def test_fallback_failure_is_blocked_and_still_keeps_both_attempts(monkeypatch):
    fn = _family_fn(_script(monkeypatch, _OPTED))
    assert "(_fbOk ? 'DONE: ' : 'BLOCKED: ')" in fn
    assert "attempts: [_fam, { ..._fb, fallback_for: _fam.family }]" in fn


@pytest.mark.parametrize("bad", ["", None])
def test_bare_prompt_run_carries_the_leg_because_its_sizing_is_minted_at_run_time(monkeypatch, bad):
    script = _script(monkeypatch, _OPTED, sizing_rel=bad)
    assert "async function _familyRun(r)" in script
    assert script.count("r.family ? _familyRun(r) : ") == 1


def test_sizing_family_without_binding_carries_the_leg(monkeypatch):
    # ask_stage routes rows to the family runner on a bare `family:`; the compose gate must agree.
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: {"family": "codex"})
    assert ask_compose._family_enabled("REPO", "sizing.yaml") is True


def test_sizing_with_neither_opt_in_omits_the_leg(monkeypatch):
    monkeypatch.setattr(ask_compose, "load_sizing", lambda root, rel: {})
    assert ask_compose._family_enabled("REPO", "sizing.yaml") is False


def test_row_without_a_fallback_brief_keeps_the_family_attempt_and_never_reruns_on_an_empty_brief(monkeypatch):
    fn = _family_fn(_script(monkeypatch, {"family": "codex"}))
    guard = fn.index("if ((r.stage_role === 'write' && !_paid) || !r.fallback_brief_path) {")
    assert guard < fn.index("brief_path: r.fallback_brief_path")
    assert "return 'BLOCKED: ' + r.id + ' via ' + _fam.family" in fn[guard : fn.index("brief_path: r.fallback_brief_path")]
    assert fn.count("await agent(") == 2


def test_row_without_a_prompt_brief_never_spawns_the_cli_or_dispatches_an_agent(monkeypatch):
    fn = _family_fn(_script(monkeypatch, {"family": "codex"}))
    first = fn.index("if (!r.fallback_brief_path) return 'BLOCKED: '")
    assert first < fn.index("await agent(") and first < fn.index("_famStart(r)")
    assert "family_authored:false" in fn[first : fn.index("let _fam = null;")]


_NODE = shutil.which("node")
_FAILED_FAMILY = {"family": "codex", "stage": "impl", "exit_code": 1, "output_path": "", "verdict": "FAILED", "blocked_reason": "no stage work"}
_ROW = {"id": "C1", "family": "codex", "stage_role": "impl", "fallback_brief_path": "b.md", "agent_type": "a", "fallback_agent_type": "b", "model": "m"}


def _hoisted_consts(script: str, body: str) -> str:
    """The script's `const _PF...` fragment lines that `body` reads, directly or through another fragment, in script order."""
    decls = {m.group(1): m.group(0) for m in re.finditer(r"^\s*const (_PFC?\d+) ?= ?.*$", script, re.M)}
    need, todo = set(), re.findall(r"\b_PFC?\d+\b", body)
    while todo:
        name = todo.pop()
        if name in decls and name not in need:
            need.add(name)
            todo += re.findall(r"\b_PFC?\d+\b", decls[name].split("=", 1)[1])
    return "\n".join(line for name, line in decls.items() if name in need)


def _run_family(monkeypatch, tmp_path, fallback_reply: dict, *, row: dict = _ROW, family_reply: dict = _FAILED_FAMILY) -> tuple[str, dict]:
    """Execute the emitted `_familyRun` in node: the family attempt answers `family_reply`, the fallback `fallback_reply`.
    The returned record also carries `calls`, the number of `agent()` dispatches the leg made."""
    script = _script(monkeypatch, _OPTED)
    body = script[script.index("  const _FAMILY_RESULT_SCHEMA = ") : script.index("\n  }\n", script.index("  async function _familyRun(r) {")) + 4]
    prog = (
        "const _rowPrompt = () => 'P'; const log = () => {}; const _famOk = {}; let _halted = null; const _runId = 'r';\n"
        f"const _replies = [{json.dumps({'v': family_reply})}, {json.dumps(fallback_reply)}]; let _n = 0;\n"
        "async function agent() { const x = _replies[_n++]; if (x.throw) throw new Error(x.throw); return x.v; }\n"
        f"{_hoisted_consts(script, body)}\n{body}\n_familyRun({json.dumps(row)}).then((r) => console.log(r + ' ' + JSON.stringify({{ calls: _n }})));\n"
    )
    path = tmp_path / "family.js"
    path.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        [_NODE, str(path)], capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()
    head, _, rest = out.partition(" {")
    rec, _, calls = ("{" + rest).rpartition(" {")
    return head, {**json.loads(rec), **json.loads("{" + calls)}


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_done_fallback_reply_is_consumed_as_an_ok_attempt(monkeypatch, tmp_path):
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "DONE: C1\nStatus: DONE"})
    fb = rec["attempts"][1]
    assert head.startswith("DONE: C1 via claude fallback after codex FAILED")
    assert (fb["verdict"], fb["exit_code"], fb["fallback_for"]) == ("OK", 0, "codex") and "blocked_reason" not in fb


@pytest.mark.skipif(_NODE is None, reason="node not installed")
@pytest.mark.parametrize(
    "reply, cause",
    [
        ({"throw": "boom"}, "dispatch threw: boom"),
        ({"v": None}, "reply missing (dispatch returned nothing)"),
        ({"v": {"x": 1}}, "reply was not text (object)"),
        ({"v": "  \n"}, "reply was empty"),
        ({"v": "PARTIAL: C1\nStatus: PARTIAL\ngate-blocker: codex worker performed no stage work\n"}, "replied PARTIAL, gate-blocker: codex worker performed no stage work"),
        ({"v": "**BLOCKED:** C1 cannot read the brief\nmore"}, "replied **BLOCKED:** C1 cannot read the brief"),
    ],
)
def test_non_done_fallback_reply_records_its_actual_cause(monkeypatch, tmp_path, reply, cause):
    head, rec = _run_family(monkeypatch, tmp_path, reply)
    fb = rec["attempts"][1]
    assert head.startswith("BLOCKED: C1 via claude fallback after codex FAILED")
    assert fb["verdict"] == "FAILED" and fb["blocked_reason"] == f"claude fallback {cause}"


def test_unminted_sizing_path_carries_the_leg(monkeypatch):
    def _missing(root, rel):
        raise FileNotFoundError(rel)

    monkeypatch.setattr(ask_compose, "load_sizing", _missing)
    assert ask_compose._family_enabled("REPO", "sizing.yaml") is True


def test_family_attempt_runs_the_row_start_snapshot_first(monkeypatch):
    script = _script(monkeypatch, _OPTED)
    fn = _family_fn(script)
    assert "await agent(_famStart(r) + _rowPrompt(r)," in fn
    start = script[script.index("  const _famStart = (r) => "):]
    assert f"-m {ask_compose.FAMILY_CREDIT_MODULE} start --root REPO --run-id {_RUN} --row ' + r.id + " in start[:800]


def test_checkpoint_message_names_the_family_ok_rows_from_the_commit_scope(monkeypatch):
    """One `_famOk`, declared beside `_landed`, the map the row loop already writes from the same scope
    the family leg runs in: a second or nested declaration shadows it and drops the line silently."""
    script = _script(monkeypatch, _OPTED)
    assert script.count("const _famOk = {};") == 1
    assert "  const _landed = {};\n  const _famOk = {};" in script
    assert "if (typeof _famOk === 'object') _famOk[r.id] = _fam.verdict === 'OK';" in _family_fn(script)
    assert "'\\nCheckpoint-Family-Ok: ' + done.filter((i) => _famOk[i]).join(', ')" in script


_AUTHORED_OK = {"family": "codex", "stage": "write", "exit_code": 0, "output_path": "", "verdict": "OK", "family_authored": True, "vendor_model": "gpt-x"}
_WRITE_ROW = {**_ROW, "stage_role": "write", "writes": ["pkg/a.py"]}


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_result_schema_requires_family_authored_boolean(monkeypatch):
    script = _script(monkeypatch, _OPTED)
    decl = re.search(r"const _FAMILY_RESULT_SCHEMA = \{.*\};", script).group(0)
    out = subprocess.run(
        [_NODE, "-e", f"{_hoisted_consts(script, decl)}\n{decl}\nconsole.log(JSON.stringify(_FAMILY_RESULT_SCHEMA));"],
        capture_output=True, text=True, timeout=30, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    schema = json.loads(out)
    assert schema["required"] == [*stage_family._RESULT_KEYS, stage_family.FAMILY_AUTHORED_KEY]
    assert schema["properties"][stage_family.FAMILY_AUTHORED_KEY] == {"type": "boolean"}


def test_runner_brief_names_the_engine_invoker_as_the_only_vendor_route(monkeypatch):
    script = _script(monkeypatch, _OPTED)
    start = script[script.index("  const _famStart = (r) => ") : script.index("  async function _familyRun(r) {")]
    assert f"-m {family_invoke_record.INVOKE_MODULE} --root REPO --run-id {_RUN} --row ' + r.id + ' --family ' + r.family" in start
    assert "' --stage ' + r.stage_role" in start and "' --prompt ' + r.fallback_brief_path" in start and "r.writes.map((w) => JSON.stringify(String(w))).join(' ')" in start
    assert "only vendor call" in start and "Never edit or write a file yourself" in start
    assert start.index(ask_compose.FAMILY_CREDIT_MODULE) < start.index(family_invoke_record.INVOKE_MODULE)


@pytest.mark.skipif(_NODE is None, reason="node not installed")
@pytest.mark.parametrize("authored", [{},{"family_authored": False}, {"family_authored": "true"}])
def test_write_row_without_family_authored_true_halts_blocked_and_never_calls_the_fallback(monkeypatch, tmp_path, authored):
    reply = {k: v for k, v in _AUTHORED_OK.items() if k != "family_authored"} | authored
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "DONE: C1\nStatus: DONE"}, row=_WRITE_ROW, family_reply=reply)
    assert head.startswith("BLOCKED: C1 via codex BLOCKED (family_authored:false: ")
    assert "no claude fallback" in head
    assert rec["calls"] == 1 and rec["reported_family"] == "codex" and len(rec["attempts"]) == 1
    assert rec["attempts"][0]["family_authored"] is False
    assert rec["attempts"][0]["blocked_reason"].startswith("family_authored:false: ")


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_write_row_family_failure_never_calls_the_fallback_whatever_the_verdict(monkeypatch, tmp_path):
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "DONE: C1\nStatus: DONE"}, row=_WRITE_ROW)
    assert head.startswith("BLOCKED: C1 via codex FAILED (family_authored:false: no stage work)")
    assert rec["calls"] == 1 and rec["reported_family"] == "codex"


_PAYMENT = {**_FAILED_FAMILY, "stage": "write", "blocked_reason": "family_authored:false: HTTP 402", "cli_failure": {"kind": "payment", "stderr_line": "HTTP 402"}}


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_write_row_payment_failure_with_a_brief_falls_back_to_claude(monkeypatch, tmp_path):
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "DONE: C1\nStatus: DONE"}, row=_WRITE_ROW, family_reply=_PAYMENT)
    assert head.startswith("DONE: C1 via claude fallback after codex FAILED")
    assert rec["calls"] == 2 and rec["reported_family"] == "claude" and len(rec["attempts"]) == 2


@pytest.mark.skipif(_NODE is None, reason="node not installed")
@pytest.mark.parametrize("kind", ["auth", "launch", "exit"])
def test_write_row_non_payment_cli_failure_still_halts_without_fallback(monkeypatch, tmp_path, kind):
    reply = {**_PAYMENT, "cli_failure": {"kind": kind, "stderr_line": "x"}}
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "unused"}, row=_WRITE_ROW, family_reply=reply)
    assert "no claude fallback" in head and rec["calls"] == 1


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_write_row_payment_failure_without_a_brief_still_blocks(monkeypatch, tmp_path):
    row = {**_WRITE_ROW, "fallback_brief_path": ""}
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "unused"}, row=row, family_reply=_PAYMENT)
    assert head.startswith("BLOCKED: C1") and rec["calls"] == 0


def test_result_schema_names_payment_as_a_cli_failure_kind(monkeypatch):
    assert '"enum": ["auth", "launch", "exit", "payment"]' in _script(monkeypatch, _OPTED)


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_write_row_authored_ok_is_done_with_its_model(monkeypatch, tmp_path):
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "unused"}, row=_WRITE_ROW, family_reply=_AUTHORED_OK)
    assert head.startswith("DONE: C1 via codex")
    assert rec["calls"] == 1 and rec["attempts"][0]["family_authored"] is True and rec["attempts"][0]["vendor_model"] == "gpt-x"


@pytest.mark.skipif(_NODE is None, reason="node not installed")
def test_read_only_role_still_falls_back_on_an_unauthored_ok_result(monkeypatch, tmp_path):
    reply = {**_AUTHORED_OK, "stage": "research", "family_authored": False}
    head, rec = _run_family(monkeypatch, tmp_path, {"v": "DONE: C1\nStatus: DONE"}, row={**_ROW, "stage_role": "research"}, family_reply=reply)
    assert head.startswith("DONE: C1 via claude fallback after codex BLOCKED")
    assert rec["calls"] == 2 and rec["attempts"][0]["blocked_reason"].startswith("family_authored:false")


def _family_resolver(monkeypatch):
    seen = []

    def stub(agent_type, override=None):
        seen.append((agent_type, override))
        return "haiku"

    monkeypatch.setattr(ask_compose._emit, "resolve_agent_model", stub)
    return seen


def test_gate_wait_leg_model_is_the_resolver_answer_not_the_raw_table(monkeypatch):
    seen = _family_resolver(monkeypatch)
    agent_type, model = ask_compose.gate_agent_for_session(None)
    assert model == "haiku" and seen == [(agent_type, None)]


def test_declared_effort_reads_the_resolver_answer_not_the_raw_table(monkeypatch):
    seen = _family_resolver(monkeypatch)
    effort = ask_compose._declared_effort("some-label", "coordinator:code-reviewer", None)
    assert effort == ask_compose._MECHANICAL_EFFORT and seen == [("coordinator:code-reviewer", None)]


def test_declared_effort_keeps_a_refused_override_for_the_model_opt_to_refuse():
    effort = ask_compose._declared_effort("some-label", "coordinator:executor", "haiku")
    assert effort == ask_compose._MECHANICAL_EFFORT
    with pytest.raises(ask_compose._emit.MalformedAgentOverrideError):
        ask_compose._agent("p", label="l", phase="p", agent_type="coordinator:executor", schema={}, agent_model="haiku")


def test_route_model_of_asks_the_resolver_for_a_table_type_an_override_and_a_definition_pin(monkeypatch):
    from coordinator_core.ops.dispatch_emit import agent_route

    seen = _family_resolver(monkeypatch)
    defs = {"acme:custom": {"model": "mistral-large-4"}}
    monkeypatch.setattr("coordinator_core.hooks.block_unenumerated_agent_type.declared_model_pin", lambda fm: fm["model"])
    assert agent_route._model_of("coordinator:code-reviewer", {}) == "haiku"
    assert agent_route._model_of("acme:custom", defs, "zai-glm-5-3") == "haiku"
    assert agent_route._model_of("acme:custom", defs) == "haiku"
    assert seen == [("coordinator:code-reviewer", None), ("acme:custom", "zai-glm-5-3"), ("acme:custom", "mistral-large-4")]


@pytest.mark.parametrize("pin", ["zai-glm-5-3", "mistral-large-4"])
def test_route_model_of_keeps_a_claude_em_on_claude_for_an_off_family_definition_pin(monkeypatch, pin):
    from coordinator_core.ops.dispatch_emit import agent_route

    monkeypatch.setattr(ask_compose._emit._em_family, "em_family", lambda _root: "claude")
    monkeypatch.setattr("coordinator_core.hooks.block_unenumerated_agent_type.declared_model_pin", lambda fm: fm["model"])
    assert agent_route._model_of("acme:custom", {"acme:custom": {"model": pin}}) in ("haiku", "sonnet", "opus")
    assert agent_route._model_of("acme:custom", {}, pin) in ("haiku", "sonnet", "opus")


def test_route_model_of_keeps_a_table_type_pinned_to_its_family_pin_for_a_claude_em(monkeypatch):
    from coordinator_core.ops.dispatch_emit import agent_route

    monkeypatch.setattr(ask_compose._emit._em_family, "em_family", lambda _root: "claude")
    assert agent_route._model_of("coordinator:code-reviewer", {}) == ask_compose._emit._AGENT_MODELS["coordinator:code-reviewer"]
