"""pin_agent_tiers and the Workflow model hook: the agentType's definition sets the model, never deny."""

import subprocess
import hashlib
import random
import statistics
import time
from dataclasses import replace

import pytest

from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua
from pathlib import Path


@pytest.fixture(autouse=True)
def _agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    for name, model in (("test-runner", "haiku"), ("worker", "opus"), ("reviewer", "opus")):
        (agents / f"{name}.md").write_text(f"---\nname: {name}\nmodel: {model}\n---\nb\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: agents)


def _pin(script: str) -> str:
    return bwua.pin_agent_tiers(script, bwua.agent_tier_table())[0]


def _emitted(pinned: str, options_js: str, field: str) -> str:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    fn = pinned[pinned.index("function __agentTier("):]
    out = subprocess.run([node, "-e", f"{fn}\nprocess.stdout.write(String(__agentTier({options_js}).{field}))"],
                         capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout


def _tier_of(pinned: str, options_js: str) -> str:
    """The model `__agentTier` yields for `options_js`, evaluated by node."""
    return _emitted(pinned, options_js, "model")


def test_table_is_each_definition_tier() -> None:
    assert bwua.agent_tier_table() == {
        "coordinator:reviewer": {"tier": 3, "model": "opus"},
        "coordinator:test-runner": {"tier": 1, "model": "haiku"},
        "coordinator:worker": {"tier": 3, "model": "opus"},
    }


def test_tier_field_outranks_model_alias_and_a_bad_tier_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agents = tmp_path / "t"
    agents.mkdir()
    for name, fm in (("a", "tier: 3\nmodel: haiku"), ("b", "tier: 9"), ("c", "name: c")):
        (agents / f"{name}.md").write_text(f"---\n{fm}\n---\nb\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: agents)
    assert bwua.agent_tier_table() == {
        "coordinator:a": {"tier": 3, "model": "opus"},
        "coordinator:b": {"tier": 2, "model": "sonnet"},
        "coordinator:c": {"tier": 2, "model": "sonnet"},
    }


def test_default_model_derives_from_the_fallback_tier() -> None:
    from coordinator_core.agent_pipe.model_tiers import FALLBACK_TIER, resolve

    assert (bwua.DEFAULT_AGENT_TIER, bwua.DEFAULT_AGENT_MODEL) == resolve("claude", FALLBACK_TIER)


@pytest.mark.parametrize(
    "options, tier",
    [
        ("{agentType:'coordinator:worker', tier:1}", "3"),
        ("{agentType:'coordinator:test-runner'}", "1"),
        ("{agentType:'coordinator:unknown', tier:5}", "2"),
        ("{}", "2"),
    ],
)
def test_tier_is_stamped_and_overwritten(options: str, tier: str) -> None:
    assert _emitted(_pin("agent('p')"), options, "tier") == tier


@pytest.mark.parametrize("alias, tier", [("haiku", "1"), ("sonnet", "2"), ("opus", "3")])
def test_forced_model_keeps_precedence_and_stamps_its_claude_tier(alias: str, tier: str) -> None:
    forced, _ = bwua.pin_agent_tiers("agent('p', {agentType:'coordinator:worker'})", bwua.agent_tier_table(), alias)
    assert _emitted(forced, "{agentType:'coordinator:test-runner', tier:5}", "model") == alias
    assert _emitted(forced, "{agentType:'coordinator:test-runner', tier:5}", "tier") == tier


def test_emitted_table_omits_fallback_entries_and_resolves_every_type_the_same() -> None:
    table = {
        "coordinator:hi": {"tier": 3, "model": "opus"},
        "coordinator:lo": {"tier": 1, "model": "haiku"},
        "coordinator:std": {"tier": bwua.DEFAULT_AGENT_TIER, "model": bwua.DEFAULT_AGENT_MODEL},
    }
    pinned = bwua.pin_agent_tiers("agent('p')", table)[0]
    fn = pinned[pinned.index("function __agentTier("):]
    assert "coordinator:std" not in fn and "coordinator:hi" in fn
    for agent_type in (*table, "coordinator:unknown"):
        want = table.get(agent_type, {"tier": bwua.DEFAULT_AGENT_TIER, "model": bwua.DEFAULT_AGENT_MODEL})
        options = f"{{agentType:'{agent_type}'}}"
        assert _emitted(pinned, options, "model") == want["model"]
        assert _emitted(pinned, options, "tier") == str(want["tier"])


def test_every_call_is_wrapped_once() -> None:
    out, n = bwua.pin_agent_tiers("await agent('p'); agent('q', {label:'x'}); agent('r', opts); agent('s',)", {})
    assert n == 4
    assert "agent('p', __agentTier({}))" in out
    assert "agent('q', __agentTier({label:'x'}))" in out
    assert "agent('r', __agentTier(opts))" in out
    assert "agent('s',__agentTier({}))" in out


def test_comments_and_strings_do_not_confuse() -> None:
    out, n = bwua.pin_agent_tiers("// agent('c')\nconst t = \"agent('s')\";\nagent('p', {model:'sonnet'})", {})
    assert n == 1 and "// agent('c')" in out and "\"agent('s')\"" in out


def test_regex_payload_does_not_hide_a_real_agent_after_division() -> None:
    out, n = bwua.pin_agent_tiers(r"""const r = /agent\(['"]|[/*]/gi; const q = 8 / n; agent('real');""", {})
    assert n == 1 and "agent('real', __agentTier({}))" in out


def test_is_idempotent() -> None:
    once = _pin("agent('a'); agent('b', {model:'opus'})")
    assert bwua.pin_agent_tiers(once, bwua.agent_tier_table()) == (once, 0)


def test_copied_helper_is_canonicalized_even_with_dynamic_options():
    copied = "agent('p', __agentTier(opts, 2) )\n\nfunction __agentTier(o,s) {\nreturn {...o,tier:s};\n}\n"
    result = _pin(copied)
    assert '__agentTier(opts)' in result
    assert 'tier:s' not in result
    assert 'tier:e.tier' in result


def test_raw_plan_marker_in_prompt_and_options_cannot_select_mid_tier():
    marker = "/*__sPlanTier2__*/"
    raw = (f"agent('{marker}', {marker}{{label:'plan',agentType:'coordinator:plan-author',tier:2,"
           "model:'sonnet',agyModel:'native-override'})")
    result = _pin(raw)
    assert "if(s===2" not in result
    assert "tier:e.tier" in result
    assert "agyModel:'native-override'" in result


@pytest.mark.parametrize(
    "options, model",
    [
        ("{agentType:'coordinator:reviewer'}", "opus"),
        ("{agentType:'coordinator:worker', model:'haiku'}", "opus"),
        ("{agentType:'coordinator:test-runner', model:'opus'}", "haiku"),
        ("{model:'opus'}", "sonnet"),
        ("{agentType:'coordinator:unknown', model:'opus'}", "sonnet"),
        ("undefined", "sonnet"),
    ],
)
def test_model_comes_from_the_agent_type_alone(options: str, model: str) -> None:
    assert _tier_of(_pin("agent('p')"), options) == model


def test_handler_inline_rewrites_and_never_denies() -> None:
    res = bwua._handler({"tool_name": "Workflow", "tool_input": {"script": "agent('p', {label:'x'})", "name": "n"}})
    hso = res["hookSpecificOutput"]
    assert "permissionDecision" not in hso
    assert "agent('p', __agentTier({label:'x'}))" in hso["updatedInput"]["script"]
    assert hso["updatedInput"]["name"] == "n"
    assert "additionalContext" not in hso


def test_handler_scriptpath_becomes_inline_script(tmp_path: Path) -> None:
    f = tmp_path / "w.mjs"
    f.write_text("agent('p')", encoding="utf-8")
    hso = bwua._handler({"tool_name": "Workflow", "tool_input": {"scriptPath": str(f)}})["hookSpecificOutput"]
    assert "scriptPath" not in hso["updatedInput"]
    assert hso["updatedInput"]["script"].startswith("agent('p', __agentTier({}))")


def test_handler_already_pinned_is_silent() -> None:
    assert bwua._handler({"tool_name": "Workflow", "tool_input": {"script": _pin("agent('p')")}}) == {}


def test_lexical_masks_match_the_doe_scanner_corpus() -> None:
    # Captured from DoE's scanner including its regex/division heuristic.
    tokens = [
        "//", "/*", "*/", "'", '"', "`", "${", "\\", "\n", "é", "}", "{", " ",
        "agent(", "x", "/", "(", "[", "]", "return ", ")", "typeof ",
    ]
    rng = random.Random(156)
    digest = hashlib.sha256()
    for _ in range(10_000):
        script = "".join(rng.choices(tokens, k=rng.randrange(90)))
        for mask in bwua._scan_masks(script):
            digest.update(len(mask).to_bytes(4, "little"))
            digest.update(mask)
    assert digest.hexdigest() == "31f086e43876dc05f6c76cc75f86b7a6b74bb6b19dad70d923e0ad4dd9d65d89"


def test_guard_scans_a_900_row_emitted_script_under_twenty_ms() -> None:
    from coordinator_core.ops.dispatch_emit.queue_select import ManifestEntry
    from coordinator_core.ops.dispatch_emit.tests import test_grind_compose as fixture

    manifest = replace(
        fixture._fixture_manifest(),
        entries=tuple(
            ManifestEntry(
                row_id=f"row{i}", path=f"state/bug-backlog/row{i}.yaml",
                digest=f"{i:064x}", batch_key="P0",
            )
            for i in range(900)
        ),
    )
    script = fixture._compose(manifest=manifest)
    payload = {"tool_name": "Workflow", "tool_input": {"script": script}}
    bwua._handler(payload)
    timings = []
    for _ in range(5):
        started = time.thread_time_ns()
        for _ in range(5):
            bwua._handler(payload)
        timings.append((time.thread_time_ns() - started) / 5e6)
    assert statistics.median(timings) < 20, timings


def _install_plugin(config: Path, key: str, agents: dict, *, cached: bool = True) -> None:
    import json

    plugins = config / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    plugin, _, marketplace = key.partition("@")
    root = (plugins / "cache" / marketplace / plugin / "1.0.0") if cached else (plugins / marketplace / plugin)
    (root / "agents").mkdir(parents=True)
    for name, model in agents.items():
        (root / "agents" / f"{name}.md").write_text(f"---\nname: {name}\nmodel: {model}\n---\nb\n", encoding="utf-8")
    record = plugins / "installed_plugins.json"
    data = json.loads(record.read_text(encoding="utf-8")) if record.exists() else {"version": 2, "plugins": {}}
    data["plugins"][key] = [{"scope": "user", "installPath": str(plugins / "cache" / marketplace / plugin / "1.0.0")}]
    record.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return config


_PLUGIN_SCRIPT = (
    "export const meta = {name: 'n', description: 'd'};\n"
    "await agent('a', {agentType: 'game-dev:staff-game-dev'});\n"
)


def _model_default_lines(script: str) -> list:
    from coordinator_core.ops._workflow_contract import run_checks

    return [f.line for f in run_checks(script) if f.code == "agent-model-default"]


def test_an_installed_plugin_agent_pinning_its_model_is_not_a_model_default(_config: Path) -> None:
    _install_plugin(_config, "game-dev@mkt", {"staff-game-dev": "opus"})
    assert bwua._resolve_call_site_tier("game-dev:staff-game-dev") == "opus"
    assert _model_default_lines(_PLUGIN_SCRIPT) == []


def test_prewrapped_plugin_role_retains_current_definition_pin(tmp_path, monkeypatch):
    from coordinator_core.hooks import block_unenumerated_agent_type

    monkeypatch.setattr(block_unenumerated_agent_type, "_home_dir", lambda: str(tmp_path))
    _install_plugin(tmp_path / ".claude", "game-dev@mkt", {"staff-game-dev": "opus"})
    raw = "agent('p', __agentTier({agentType:'game-dev:staff-game-dev',tier:1},2))\n"
    raw += "\nfunction __agentTier(o,s){return {...o,tier:s};}\n"
    assert bwua.plugin_role_resolutions(raw)["game-dev:staff-game-dev"]["model"] == "opus"
    payload = {"tool_name": "Workflow", "tool_input": {"script": raw}}
    rewrite = bwua._handler(payload)["hookSpecificOutput"]["updatedInput"]
    assert '"game-dev:staff-game-dev":{"model":"opus","tier":3}' in rewrite["script"]
    assert bwua._handler({**payload, "tool_input": rewrite}) == {}


def test_a_plugin_agent_resolves_from_the_marketplace_dir_when_the_install_path_is_gone(_config: Path) -> None:
    _install_plugin(_config, "game-dev@mkt", {"staff-game-dev": "opus"}, cached=False)
    assert bwua._resolve_call_site_tier("game-dev:staff-game-dev") == "opus"


def test_an_uninstalled_or_unknown_plugin_agent_still_resolves_to_none(_config: Path) -> None:
    _install_plugin(_config, "game-dev@mkt", {"staff-game-dev": "opus"})
    assert bwua._resolve_call_site_tier("nope:staff-game-dev") is None
    assert bwua._resolve_call_site_tier("game-dev:missing") is None
    assert bwua._resolve_call_site_tier("game-dev:../x") is None
    assert _model_default_lines(_PLUGIN_SCRIPT.replace("game-dev:", "nope:")) == [2]


def test_an_absent_installed_plugins_record_resolves_to_none(_config: Path) -> None:
    assert bwua._resolve_call_site_tier("game-dev:staff-game-dev") is None
    assert _model_default_lines(_PLUGIN_SCRIPT) == [2]


def test_coordinator_ids_keep_the_doctrine_path_and_plugin_resolution_spawns_nothing(
    _config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    def _boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    _install_plugin(_config, "game-dev@mkt", {"worker": "haiku"})
    assert bwua._resolve_call_site_tier("coordinator:worker") == "opus"
    assert bwua._resolve_call_site_tier("game-dev:worker") == "haiku"
    assert bwua._resolve_call_site_tier("worker") == "opus"
