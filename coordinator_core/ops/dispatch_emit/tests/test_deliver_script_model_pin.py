"""Every engine-written run script fixes each agent()'s model from its agentType's definition tier."""

from __future__ import annotations

import json
import hashlib
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua
from coordinator_core.ops.dispatch_emit import ask_compose, emit, halt_resume_build, op, reverify_delivery, script_tier_admission as admission
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.em_family import bind_recorded_family
from coordinator_core.ops.dispatch_emit.small_ask_lane import S_PLAN_AUTHOR_SITE_MARKER
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.agent_pipe import model_tiers


def test_deliver_script_pins_every_agent_call(tmp_path, monkeypatch):
    (tmp_path / "staff-eng.md").write_text("---\nname: staff-eng\nmodel: opus\n---\nb\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: tmp_path)
    out = deliver_script("await agent('p', {model:'opus'})\n")
    assert "agent('p', __agentTier({model:'opus'}))" in out
    assert '{"coordinator:staff-eng":{"model":"opus","tier":3}}' in out
    assert deliver_script(out) == out


def test_copied_tier_helper_cannot_select_the_plan_tier():
    source = "agent('p', __agentTier({agentType:'coordinator:plan-author',model:'sonnet'},2))\n"
    source += "\nfunction __agentTier(o,s){return {...o,model:o.model,tier:s};}\n"
    pinned = deliver_script(source)
    assert 'tier:s' not in pinned
    assert '},2)' not in pinned


def test_every_script_write_site_uses_deliver_script():
    for mod in (op, halt_resume_build, reverify_delivery):
        assert mod.deliver_script is deliver_script


@pytest.fixture
def composed_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "state/sizings").mkdir(parents=True)
    monkeypatch.setattr(admission, "engine_record_dir", lambda root: tmp_path / "private" / Path(root).name)
    alias_tiers = {alias: tier for tier, alias in model_tiers.CLAUDE_ALIASES.items()}
    definitions = {role.removeprefix("coordinator:"): alias_tiers[alias] for role, alias in emit._AGENT_MODELS.items()}
    monkeypatch.setattr(model_tiers, "agent_tiers", lambda: definitions)
    monkeypatch.setattr(bwua, "agent_tiers", lambda: definitions)
    rel = "state/sizings/s.yaml"
    sizing = {"schema": "sizing-object", "intent": "fixture", "estimate": {"tshirt": "S"},
              "route": "spec-dispatch", "status": "sized", "interaction_mode": "pm",
              "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes"}}}
    (repo / rel).write_text(yaml.safe_dump(sizing), encoding="utf-8")
    return repo, rel


def _compose(repo, rel, family):
    sizing = yaml.safe_load((repo / rel).read_text())
    gate = {"arm": ask_compose._known_arm(str(repo), rel), "tshirt": sizing["estimate"]["tshirt"],
            "route": sizing["route"]}
    with bind_recorded_family(family):
        return ask_compose.compose_ask_script(
            repo_root=str(repo), sizing_rel=rel, prompt=None, run_id="run-1", session_id=None,
            wrap_stage=lambda _, **kw: ("async function planBlitz(args) { return {ready: []}; }", ["Plan"]),
            plan_blitz_text="stub", script_path="ask.mjs", **REVIEW_KW,
            roadmap_blitz_text="export const meta = {name: 'rb', phases: [{title: 'Synthesize', detail: 'x'}]};\nreturn {};",
            gate_reply=gate,
        )


@pytest.mark.parametrize("family", ["claude", "agy", "grok", "codex", "muse"])
def test_composed_default_s_survives_delivery_and_matching_path(composed_repo, family):
    from coordinator_core.hooks import preuse_workflow_dispatch as chain

    repo, rel = composed_repo
    source = _compose(repo, rel, family)
    assert admission.compiler_marker(source), (type(source), ask_compose._known_arm(str(repo), rel), source.count("/*__sPlanTier2__*/"))
    delivered = deliver_script(source)
    assert delivered.count("?2:0)") == 2
    gates = re.findall(r"\b([\w$]+)\.tshirt==='S'\?2:0\)", delivered)
    assert len(gates) == 2 and gates[0] == gates[1]
    assert re.search(rf"\blet {re.escape(gates[0])}\s*=", delivered)
    arm_gates = re.findall(r"""\b([\w$]+)\.arm\s*===\s*['"]s['"]""", delivered)
    assert gates[0] in arm_gates
    assert "if(s===2)return {...t,tier:2}" in delivered
    assert model_tiers.resolve(family, 2)[1] in delivered
    assert deliver_script(delivered) == delivered
    assert "?2:0)" not in deliver_script(str(source))
    inline = bwua._handler({"tool_name": "Workflow", "tool_input": {"script": str(delivered)}})
    assert "?2:0)" not in inline["hookSpecificOutput"]["updatedInput"]["script"]
    path = repo / "ask.mjs"
    content = delivered.encode()
    path.write_bytes(content)
    admission.publish(path, delivered, content)
    payload = {"tool_name": "Workflow", "cwd": str(repo), "tool_input": {"scriptPath": str(path)}}
    assert bwua._handler(payload)["hookSpecificOutput"]["updatedInput"]["script"] == delivered
    path.with_name(path.name + ".emitted.json").write_text(json.dumps({"sha256": hashlib.sha256(content).hexdigest()}))
    hso = chain._handler(payload, repo)["hookSpecificOutput"]
    assert hso["updatedInput"] == payload["tool_input"]
    assert hso.get("permissionDecision") != "deny"
    relative = {"scriptPath": "./ask.mjs", "args": {"a": 1}}
    hso = chain._handler({**payload, "tool_input": relative}, repo)["hookSpecificOutput"]
    assert hso["updatedInput"] == relative
    mixed = {**payload["tool_input"], "script": str(delivered)}
    hso = chain._handler({**payload, "tool_input": mixed}, repo)["hookSpecificOutput"]
    assert "scriptPath" not in hso["updatedInput"]
    assert "?2:0)" not in hso["updatedInput"]["script"]
    forced = bwua._handler({**payload, "env": {bwua.FORCED_MODEL_KEY: "haiku"}})
    assert "model:'haiku',tier:1" in forced["hookSpecificOutput"]["updatedInput"]["script"]
    forced = chain._handler({**payload, "env": {bwua.FORCED_MODEL_KEY: "haiku"}}, repo)
    assert "model:'haiku',tier:1" in forced["hookSpecificOutput"]["updatedInput"]["script"]
    copied = repo / "copy.mjs"
    copied.write_bytes(content)
    copied.with_name(copied.name + ".emitted.json").write_text(json.dumps({"sha256": hashlib.sha256(content).hexdigest()}))
    payload["tool_input"]["scriptPath"] = str(copied)
    hso = chain._handler(payload, repo)["hookSpecificOutput"]
    assert "scriptPath" not in hso["updatedInput"]
    assert "?2:0)" not in hso["updatedInput"]["script"]
    rewritten = bwua._handler(payload)["hookSpecificOutput"]["updatedInput"]["script"]
    assert "?2:0)" not in rewritten
    assert "tier:e.tier" in rewritten
    payload["tool_input"]["scriptPath"] = copied.name
    rewritten = bwua._handler(payload)["hookSpecificOutput"]["updatedInput"]["script"]
    assert "?2:0)" not in rewritten
    assert "tier:e.tier" in rewritten


def test_minified_plan_tiers_bind_the_runtime_arm_gate(composed_repo, monkeypatch):
    repo, rel = composed_repo
    monkeypatch.setattr(ask_compose._prompt_fragments, "HOIST_ENABLED", True)
    delivered = deliver_script(_compose(repo, rel, "claude"))
    gates = re.findall(r"\b([\w$]+)\.tshirt==='S'\?2:0\)", delivered)
    assert len(gates) == 2 and gates[0] == gates[1]
    name = re.escape(gates[0])
    assert re.search(rf"\blet {name}\s*=", delivered)
    assert re.search(rf"""\b{name}\.arm\s*===\s*['"]s['"]""", delivered)


def test_l_spec_dispatch_uses_definition_tier(composed_repo):
    repo, rel = composed_repo
    path = repo / rel
    sizing = yaml.safe_load(path.read_text())
    sizing["estimate"]["tshirt"] = "L"
    path.write_text(yaml.safe_dump(sizing))
    delivered = deliver_script(_compose(repo, rel, "agy"))
    assert "?2:0)" not in delivered
    assert "if(s===2" not in delivered


def test_initial_emitter_binds_real_hook_snapshot_and_raw_overwrite_removes_it(composed_repo, monkeypatch):
    from coordinator_core import locked_write
    from coordinator_core.hooks import preuse_workflow_dispatch as chain

    repo, rel = composed_repo
    monkeypatch.setattr(locked_write, "_machine_lock_dir", lambda: repo / "locks")
    monkeypatch.setattr(op, "resolve_script_agent_types", lambda script, **kw: (str(script), None))
    monkeypatch.setattr(op, "check_agent_types_resolve", lambda *a, **kw: None)
    monkeypatch.setattr(op, "check_runner_agent_definitions", lambda *a, **kw: None)
    monkeypatch.setattr(op, "_run_checks_memoized", lambda script: [])
    path = repo / "ask.mjs"

    def emit(source):
        return op._emit_script_file(path, source, receipt_plan_path=None, params={"force": True, "session_id": "session"},
                                    receipt_extras=None, plan_findings=[], session_id="session",
                                    agent_type_host=None, before_write=lambda: None, ask_run=True)

    source = _compose(repo, rel, "agy")
    publish = admission.publish

    def check_before_admission(target, delivered, data):
        if admission.is_delivered(delivered):
            assert admission.admitted_content(repo, target) is None
            unadmitted = bwua._handler({"tool_name": "Workflow", "cwd": str(repo),
                                       "tool_input": {"scriptPath": str(target)}})
            assert "?2:0)" not in unadmitted["hookSpecificOutput"]["updatedInput"]["script"]
        publish(target, delivered, data)

    monkeypatch.setattr(admission, "publish", check_before_admission)
    emitted = emit(source)
    content = path.read_bytes()
    assert emitted["sha256"] == hashlib.sha256(content).hexdigest()
    assert admission.admitted_content(repo, path) == content
    payload = {"tool_name": "Workflow", "cwd": str(repo), "session_id": "session",
               "tool_input": {"scriptPath": str(path), "args": {"value": 1}}}
    unchanged = chain._handler(payload, repo)["hookSpecificOutput"]
    assert unchanged["updatedInput"] == payload["tool_input"]
    assert "Receipt verifies" in unchanged["additionalContext"]
    load = chain._load_handler
    foreign = dict(chain.LEGS)["block_workflow_foreign_emission"]
    monkeypatch.setattr(chain, "LEGS", tuple(leg for leg in chain.LEGS if leg[0] in {
        "block_workflow_foreign_emission", "block_workflow_unmodeled_agent", "allow_emitted_workflow_fire"}))

    replace_script = lambda: path.write_bytes(b"agent('changed')")

    def replacing_loader(module):
        handler = load(module)
        if module != foreign:
            return handler

        def replace(payload):
            result = handler(payload)
            replace_script()
            return result

        return replace

    monkeypatch.setattr(chain, "_load_handler", replacing_loader)
    result = chain._handler(payload, repo)["hookSpecificOutput"]
    assert "Receipt verifies" in result["additionalContext"]
    assert result["updatedInput"] == {"script": content.decode(), "args": {"value": 1}}
    assert admission.admitted_content(repo, path) is None

    emit(source)
    verified = path.read_bytes()
    failures = []

    def publish_raw():
        try:
            emit(str(source))
        except Exception as exc:
            failures.append(exc)

    def concurrent_publish():
        worker = threading.Thread(target=publish_raw)
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive() and not failures

    replace_script = concurrent_publish
    result = chain._handler(payload, repo)["hookSpecificOutput"]
    assert result["updatedInput"]["script"] == verified.decode()
    assert "scriptPath" not in result["updatedInput"]
    assert admission.admitted_content(repo, path) is None
    assert b"?2:0)" not in path.read_bytes()


@pytest.mark.parametrize("reason", ["expired", "slot collision"])
@pytest.mark.parametrize("during_chain", [False, True])
def test_admission_expiry_and_collision_use_definition_tiers(composed_repo, monkeypatch, capsys, reason, during_chain):
    from coordinator_core.hooks import preuse_workflow_dispatch as chain
    from coordinator_core.hooks.allow_emitted_workflow_fire import HAND_ROLLED_WARNING

    repo, rel = composed_repo
    delivered = deliver_script(_compose(repo, rel, "claude"))
    path = repo / "ask.workflow.mjs"
    path.write_bytes(delivered.encode())
    path.with_name(path.name + ".emitted.json").write_text(json.dumps({"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}))
    admission.publish(path, delivered, path.read_bytes())
    slot = admission._slot(repo, path)
    record = json.loads(slot.read_bytes())

    def revoke():
        changed = {"issued": record["issued"] - admission.TTL_SECONDS - 1} if reason == "expired" else {"path": "other"}
        slot.write_text(json.dumps({**record, **changed}))

    if during_chain:
        load = chain._load_handler
        final_leg = dict(chain.LEGS)["allow_emitted_workflow_fire"]

        def loader(module):
            handler = load(module)
            if module != final_leg:
                return handler

            def late(payload):
                result = handler(payload)
                revoke()
                return result

            return late

        monkeypatch.setattr(chain, "_load_handler", loader)
    else:
        revoke()

    payload = {"tool_name": "Workflow", "cwd": str(repo), "tool_input": {"scriptPath": str(path)}}
    hso = chain._handler(payload, repo)["hookSpecificOutput"]
    assert hso.get("permissionDecision") != "deny"
    effective = hso["updatedInput"]
    assert "scriptPath" not in effective
    assert "?2:0)" not in effective["script"] and "tier:e.tier" in effective["script"]
    assert hso.get("additionalContext", "").count(HAND_ROLLED_WARNING) <= 1
    assert capsys.readouterr().err.splitlines().count(f"[script_tier_admission] {reason}; using definition tiers") == 1


def test_record_boundary_stale_foreign_and_malformed(composed_repo, monkeypatch):
    repo, rel = composed_repo
    source = deliver_script(_compose(repo, rel, "claude"))
    path = repo / "ask.mjs"
    content = source.encode()
    path.write_bytes(content)
    admission.publish(path, source, content)
    slot = admission._slot(repo, path)
    record = json.loads(slot.read_bytes())

    def canonicalized(target, cwd=repo):
        result = bwua._handler({"tool_name": "Workflow", "cwd": str(cwd), "tool_input": {"scriptPath": str(target)}})
        script = result["hookSpecificOutput"]["updatedInput"]["script"]
        assert "if(s===2" not in script
        assert "tier:e.tier" in script

    for changed in ({"run": "other"}, {"repo": "other"}, {"path": "other"}, {"issued": 10**309},
                    {"issued": record["issued"] - admission.TTL_SECONDS - 1}, {"sites": ["plan"]}):
        slot.write_text(json.dumps({**record, **changed}), encoding="utf-8")
        assert admission.admitted_content(repo, path) is None
        canonicalized(path)
    for malformed in (b"not json", b"x" * (admission.MAX_RECORD_BYTES + 1)):
        slot.write_bytes(malformed)
        assert admission.admitted_content(repo, path) is None
        canonicalized(path)
    slot.write_text(json.dumps(record), encoding="utf-8")
    foreign = repo.parent / "foreign-repo"
    (foreign / ".git").mkdir(parents=True)
    canonicalized(path, foreign)
    alias = repo / "alias.mjs"
    try:
        alias.symlink_to(path)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    assert admission.admitted_content(repo, alias) is None
    canonicalized(alias)
    assert admission.admitted_content(repo, path) == content


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_admitted_snapshot_byte_cap(composed_repo, delta):
    repo, rel = composed_repo
    source = deliver_script(_compose(repo, rel, "claude"))
    path = repo / "ask.mjs"
    content = source.encode()
    path.write_bytes(content)
    admission.publish(path, source, content)
    slot = admission._slot(repo, path)
    record = json.loads(slot.read_bytes())
    padded = content + b" " * (admission.MAX_SCRIPT_BYTES + delta - len(content))
    path.write_bytes(padded)
    slot.write_text(json.dumps({**record, "sha256": hashlib.sha256(padded).hexdigest()}), encoding="utf-8")
    assert (admission.admitted_content(repo, path) == padded) is (delta <= 0)


def test_interrupted_admission_falls_back_to_definition_tier(composed_repo, monkeypatch):
    repo, rel = composed_repo
    delivered = deliver_script(_compose(repo, rel, "grok"))
    path = repo / "ask.mjs"
    content = delivered.encode()
    path.write_bytes(content)
    admission.publish(path, delivered, content)
    assert admission.admitted_content(repo, path) == content
    admission.invalidate(path)

    def interrupted(*args, **kw):
        raise OSError("private record write interrupted")

    monkeypatch.setattr(admission, "atomic_write_bytes", interrupted)
    admission.publish(path, delivered, content)
    assert admission.admitted_content(repo, path) is None
    result = bwua._handler({"tool_name": "Workflow", "cwd": str(repo), "tool_input": {"scriptPath": str(path)}})
    assert "if(s===2" not in result["hookSpecificOutput"]["updatedInput"]["script"]


def test_reader_observes_invalidation_during_script_read(composed_repo, monkeypatch):
    repo, rel = composed_repo
    delivered = deliver_script(_compose(repo, rel, "claude"))
    path = repo / "ask.mjs"
    content = delivered.encode()
    path.write_bytes(content)
    admission.publish(path, delivered, content)
    read = admission._read_regular

    def interrupt(target, maximum):
        result = read(target, maximum)
        if target == path:
            admission.invalidate(path)
        return result

    with monkeypatch.context() as isolated:
        isolated.setattr(admission, "_read_regular", interrupt)
        assert admission.admitted_content(repo, path) is None
    assert admission.admitted_content(repo, path) is None
    admission.publish(path, delivered, content)
    assert admission.admitted_content(repo, path) == content


@pytest.mark.parametrize("size,route", [("XS", "dispatch"), ("S", "spec-dispatch"), ("M", "plan"),
                                       ("L", "plan"), ("L", "spec-dispatch"), ("XL", "plan"),
                                       ("XL", "roadmap"), ("XXL", "roadmap")])
def test_delivery_cap_across_supported_routes(composed_repo, size, route, monkeypatch):
    repo, rel = composed_repo
    path = repo / rel
    sizing = yaml.safe_load(path.read_text())
    sizing["estimate"]["tshirt"] = size
    sizing["route"] = route
    path.write_text(yaml.safe_dump(sizing))
    for family in ("claude", "agy", "grok", "codex", "muse"):
        start = time.process_time()
        source = _compose(repo, rel, family)
        composed_ms = (time.process_time() - start) * 1000
        spawned = []

        def no_spawn(*a, **kw):
            spawned.append(True)
            raise AssertionError("delivery and admission must be spawn-free")

        with monkeypatch.context() as isolated:
            isolated.setattr(subprocess, "Popen", no_spawn)
            start = time.process_time()
            delivered = deliver_script(source)
            delivered_ms = (time.process_time() - start) * 1000
            start = time.process_time()
            target = repo / "ask.mjs"
            admission.invalidate(target)
            content = delivered.encode()
            target.write_bytes(content)
            admission.publish(target, delivered, content)
            record_ms = (time.process_time() - start) * 1000
            start = time.process_time()
            fired = bwua._handler({"tool_name": "Workflow", "cwd": str(repo),
                                   "tool_input": {"scriptPath": str(target)}})
            hook_ms = (time.process_time() - start) * 1000
        assert not spawned
        if size == "S":
            assert fired["hookSpecificOutput"]["updatedInput"]["script"] == delivered
        size_bytes = len(delivered.encode())
        assert size_bytes <= admission.MAX_SCRIPT_BYTES
        assert ("if(s===2" in delivered) == (size == "S" and route == "spec-dispatch")
        default = {"tier": bwua.DEFAULT_AGENT_TIER, "model": bwua.DEFAULT_AGENT_MODEL}
        table = {k: v for k, v in bwua.agent_tier_table().items() if v != default}
        generic = deliver_script(str(source).replace(S_PLAN_AUTHOR_SITE_MARKER, ""))
        assert bwua._count_agent_modeled_with_types(delivered)[0] == bwua._count_agent_modeled_with_types(generic)[0]
        legacy_spacing = generic.replace(json.dumps(table, sort_keys=True, separators=(",", ":")),
                                         json.dumps(table, sort_keys=True))
        byte_delta = size_bytes - len(legacy_spacing.encode())
        print(f"{size}-{route} {family}: {size_bytes} bytes, {byte_delta:+} vs definition wrapper; "
              f"compose {composed_ms:.1f} ms; delivery {delivered_ms:.1f} ms; record {record_ms:.1f} ms; hook {hook_ms:.1f} ms; 0 spawns")
        assert byte_delta <= 0
