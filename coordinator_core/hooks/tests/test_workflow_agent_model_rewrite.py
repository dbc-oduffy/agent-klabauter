"""pin_agent_tiers and the Workflow model hook: the agentType's definition sets the model, never deny."""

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


def _tier_of(pinned: str, options_js: str) -> str:
    """The model `__agentTier` yields for `options_js`, evaluated by node."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    fn = pinned[pinned.index("function __agentTier("):]
    out = subprocess.run([node, "-e", f"{fn}\nprocess.stdout.write(__agentTier({options_js}).model)"],
                         capture_output=True, text=True, check=True)
    return out.stdout


def test_table_is_each_definition_tier() -> None:
    assert bwua.agent_tier_table() == {
        "coordinator:reviewer": "opus", "coordinator:test-runner": "haiku", "coordinator:worker": "opus",
    }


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
    assert bwua.pin_agent_tiers(once, {}) == (once, 0)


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
