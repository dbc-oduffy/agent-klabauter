"""An over-cap production-shape ask externalizes more prompt bodies under the real cap instead of refusing."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, emit, prompt_fragments
from coordinator_core.warm.caller_context import resolve_caller_context

_REPO_ROOT = str(Path(ask_compose.__file__).resolve().parents[3])
_PLUGIN_ROOT = resolve_caller_context().plugin_root
_RUN_ID = "run-1"
_DEFAULT_FLOOR = 600

pytestmark = pytest.mark.skipif(
    not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz and roadmap-blitz are unreachable"
)


@pytest.fixture
def _production_inputs(monkeypatch):
    """Hoisting on, the installed plugin's review roster, and the vitest worker clause a capped box adds.

    The default staging floor is pinned to the one the overflow floors descend from.
    """
    token = ask_compose._STAGE_FLOOR.set(_DEFAULT_FLOOR)
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    patched = machine_resolver.registry_get
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else patched(key)
    )
    yield
    ask_compose._STAGE_FLOOR.reset(token)


def _compose_shape(staged_out: dict | None) -> str:
    return ask_compose.compose_ask_script(
        repo_root=_REPO_ROOT,
        prompt="Fix: a short ask.",
        sizing_rel=None,
        run_id=_RUN_ID,
        session_id=None,
        script_path="x.mjs",
        staged_out=staged_out,
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
    )


def _bytes(script: str) -> int:
    """The script's size as the cap measures it: its delivered form."""
    return len(ask_compose.deliver_script(script).encode("utf-8"))


def _pointer_paths(script: str) -> list[str]:
    return re.findall(r"Read ([^\s'+]+\.md) in full and follow it as the rest of this brief", script)


def test_over_cap_compose_stages_more_bodies_under_the_cap(_production_inputs, monkeypatch):
    first: dict = {}
    first_script = _compose_shape(first)
    cap = _bytes(first_script) - 1
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)

    second: dict = {}
    script = _compose_shape(second)

    assert _bytes(script) <= cap
    assert len(set(second.values())) > len(set(first.values()))
    prompts_dir = f"{Path(_REPO_ROOT).as_posix()}/{ask_compose.RECORD_DIR_ROOT}/{_RUN_ID}/prompts/"
    before = set(_pointer_paths(first_script))
    assert before and all(path.startswith(prompts_dir) for path in before)
    assert prompts_dir in script or "/prompts/" in script
    assert any(repr(name) in script or f"/{name}.md" in script for name in set(second) - set(first))


def test_over_cap_compose_without_a_sink_still_refuses(_production_inputs, monkeypatch):
    n = _bytes(_compose_shape({}))
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", n - 1)
    with pytest.raises(ask_compose.AskComposeRefused) as exc:
        _compose_shape(None)
    assert f"{n - 1}-byte cap" in str(exc.value)


def test_cap_below_every_floors_reach_refuses_with_a_sink(_production_inputs, monkeypatch):
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1000)
    sink: dict = {}
    with pytest.raises(ask_compose.AskComposeRefused) as exc:
        _compose_shape(sink)
    assert "1000-byte cap" in str(exc.value)


def _compose_at_floor(floor: int) -> tuple[dict, str]:
    token = ask_compose._STAGE_FLOOR.set(floor)
    try:
        sink: dict = {}
        return sink, _compose_shape(sink)
    finally:
        ask_compose._STAGE_FLOOR.reset(token)


def test_cap_between_the_two_floors_steps_to_the_lower_floor(_production_inputs, monkeypatch):
    high_floor, low_floor = ask_compose._OVERFLOW_STAGE_FLOORS
    high_sink, high_script = _compose_at_floor(high_floor)
    low_sink, low_script = _compose_at_floor(low_floor)
    assert _bytes(low_script) < _bytes(high_script)
    cap = _bytes(high_script) - 1
    assert _bytes(low_script) <= cap
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    # The near-cap spill would shrink this script further; the floor step is what is pinned here.
    monkeypatch.setattr(ask_compose, "_NEAR_CAP_BYTES", 0)

    sink: dict = {}
    script = _compose_shape(sink)

    assert script == low_script
    assert sink == low_sink
    assert len(set(sink.values())) > len(set(high_sink.values()))


def test_compact_staging_reuses_one_body_across_prompt_and_template_sites():
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import compact_staging, stage_literal_runs

    sink: dict[str, str] = {}
    stager, decl = compact_staging(sink, "/repo/state/warp/run")
    body = "Preserve each verbatim requirement. " * 15
    literal = stage_literal_runs(repr(body), "a-leg", stager, floor=150)
    template = stage_literal_runs(f"`{body}`", "another-leg", stager, floor=150)

    assert len(sink) == 1
    name, staged_body = next(iter(sink.items()))
    assert staged_body == body
    assert "Read /repo/state/warp/run/prompts/" in decl
    assert literal == f"_readStagedPrompt({name!r})"
    assert template == "`${" + literal + "}`"
    assert stager("a-leg", body + "More.") != literal
    assert len(sink) == 2


@pytest.mark.parametrize("last_refused", [False, True])
def test_overflow_keeps_the_smallest_usable_script_and_its_files(monkeypatch, last_refused):
    monkeypatch.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", (300, 150))
    token = ask_compose._STAGE_FLOOR.set(_DEFAULT_FLOOR)

    @ask_compose._overflow_tier
    def compose(*, staged_out):
        floor = ask_compose._STAGE_FLOOR.get()
        staged_out[str(floor)] = "prompt"
        if floor == 600:
            raise ask_compose._OverCap("try for headroom", (19, "// usable\n" + " " * 9))
        if floor == 300 or last_refused:
            raise ask_compose._OverCap("over the hard cap")
        return "// larger but usable\n"

    sink = {"existing": "keep"}
    try:
        assert compose(staged_out=sink) == "// usable\n" + " " * 9
    finally:
        ask_compose._STAGE_FLOOR.reset(token)
    assert sink == {"existing": "keep", "600": "prompt"}
