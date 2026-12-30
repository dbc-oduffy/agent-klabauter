"""Every composed ask script shape stays within one byte ceiling under the Workflow runner's cap; a failure names the largest component and its bytes."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, compose_size, emit, fan_launcher, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_script_under_cap import (
    _PLUGIN_ROOT,
    _STUB_BLITZ,
    _STUB_ROADMAP,
    _assets,
    _bytes,
)

_CAP = emit._WORKFLOW_SCRIPT_BYTE_CAP
#: 2026-12-10: raised 460800 to 461400 for 065550a99e (measured base plus largest stage pair 461169, under the 471859 ceiling);
#: APM ruling 2026-12-10-ask-script-base-margin-data-values-repin (amended, option A); ask-20261210T180709-fac1eb restores 460800.
_BUDGET = 461400
#: Headroom ratchet, not a consumer limit: _BUDGET binds the full script. Re-pinned 2026-11-16 from 270000
#: to the measured 303_962 (bare relayed, stage prompts stubbed) plus ~2%, after two cut attempts failed:
#: 55df77d7cf (prose dedupe, -4K) and 0021f1ae6a (moving logic into an op was falsified: the weight is
#: inline agent prompt prose). APM ruling: state/apm-rulings/2026-11-16-ask-script-base-margin-repin.md.
#: Trap: a one-time re-pin. The next red needs a fresh ruling, with moving prompts out of the script the
#: default option; never raise this number again by reflex.
#: 2026-11-19: condition 3's default remedy (B, prompts out of the script) is production's staging; the
#: base is now measured on the staged shape (280_482) and the margin lowered to it plus 4096; condition 2 holds.
#: invariant: a ratchet at the measured bare-relayed base; it was re-baselined upward once (284578 to 312248) and is lowered with every cut after that.
#: 2026-12-10: +129 to 312378 (1 byte varies with test order), bytes the stager had saved by staging object-literal data values (a run's own
#: script_path reached land_run as a pointer sentence and its token was refused); never a cut to win back.
#: 2026-12-10: lowered 312378 to 312377 (min of measured base 309974 + 4096 and 312377) after the base-stage cut.
#: 2026-12-10: lowered 312377 to 312000 (measured base 311022) after the residual-run floor went 150 to 70 bytes.
#: 2026-12-10: held at 312000 (measured base 311754, min of 312000 and base + 4096) after the residual-run floor went 70 to 50 for prose-like runs only, winning back the 313713 base; plan docs/plans/2026-12/2026-12-10-ask-script-base-winback-fac1eb.md; APM ruling: state/apm-rulings/2026-12-10-ask-script-base-margin-data-values-repin.md.
#: 2026-12-10: raised 312000 to 317300 (measured base 317127) for 065550a99e: staging now leaves data values (ids, paths,
#: object-literal values) inline, because staged data handed ops pointer sentences as run_id and params (example-game-repo-0b). About 153K of
#: headroom remains under ASK_SCRIPT_CEILING_BYTES (471859), enough for the largest stage pair. APM ruling:
#: state/apm-rulings/2026-12-10-ask-script-base-margin-data-values-repin.md; win-back by staging more prose: ask-20261210T180709-fac1eb.
#: 2026-12-10: merged #7.2 into the win-back line; margin 317300 measured on the merged tree.
#: 2026-12-10: lowered 317300 to 317270 (measured base 317270, stable across checkout and temp paths) after the review re-measure
#: helpers were shortened and the measurement fixed on one root and one settings-home path length; ask-20261210T185637-a2ce56.
#: 2026-12-10: raised 317270 to 317308 (measured base 317308) after the review re-verify `typeof engineOp` guards were restored;
#: ask-20261210T185637-a2ce56. The cap is 317358 (_BUDGET - _LARGEST_STAGE_PAIR).
#: 2026-12-23: 317308 to 364894 (measured base 362846 + 2048) on the tree of the commit that sets it, whose parent is c1e91c69e1c:
#: bare relayed, stage prompts stubbed, `staged_out` on, installed plan-blitz and roadmap-blitz assets for the full shapes.
#: APM ruling state/apm-rulings/2026-12-23-ask-script-size-lines.md (ceiling for this pin 365158). It only goes down; up needs a fresh ruling.
_BASE_MARGIN = 364894
#: The largest real stage-prompt pair measured 2026-11-16: the refire shape, 424_123 full minus 280_081 base.
#: Re-measured 2026-12-23: 112_084 (launcher child, 469_315 minus 357_231); the higher figure stays as the room to keep.
_LARGEST_STAGE_PAIR = 144_042
#: Bytes the base and the largest stage pair must fit in together; same ruling, Question 2 condition 2. `_BUDGET` binds the full shapes.
_BASE_PLUS_PAIR_ROOM = 511242
_SIZING_REL = "state/sizings/2026-10-26-budget-probe.yaml"
_RUN_ID = "ask-20261026T000000-aaaaaa"
_CHILDREN_PREFIX = "const CHILDREN = "
_BARE_ASK = "Fix: a short engine-ask without context is refused as over the Workflow script cap."


@pytest.fixture
def _production_inputs(monkeypatch):
    """Hoisting on, the installed plugin's review roster, and the vitest worker clause a capped box adds."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS

    assert _PLUGIN_ROOT, "plugin root did not resolve; plan-blitz and roadmap-blitz are unreachable, so no size pin can run"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    patched = machine_resolver.registry_get
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else patched(key)
    )


#: Every spelling of the repo root is counted at this length, so a byte count never depends on where the
#: checkout lives (pytest's tmp root, the stamp clone and the installed copy all differ). The longest
#: real root measured is a 66-char scratch candidate clone under the repo.
_REF_ROOT_LEN = 66


def _root_spellings(root: Path) -> list[str]:
    """The root as the composed script and the written launcher embed it: native, posix, and one and two levels of JSON escape (a JSON string inside a JSON string)."""
    native = str(root)
    once = json.dumps(native)[1:-1]
    spellings = {native, root.as_posix(), once, json.dumps(once)[1:-1]}
    return sorted(spellings, key=len, reverse=True)


#: The composed script embeds the settings-home path of a failed example-retrieval-repo health read; the test home lives under
#: pytest's temp root, so its length follows the temp root, not the script.
_SETTINGS_HOME_PATH = re.compile(r"(?<=directory: \\')[^']*?(?=[/\\]\.coordinator-claude-settings)")


#: The engine checkout the composing code was loaded from: the composed script embeds it (the run-engine launcher
#: command), and it is the live repo, a baseline export or a long review clone depending on where the suite runs.
_ENGINE_ROOT = Path(ask_compose.__file__).resolve().parents[3]


#: The engine root is counted at the length of the live checkout the base was pinned from.
_ENGINE_REF_LEN = 30


def _replace_root(text: str, root: Path, mark: str, length: int) -> str:
    """Each spelling of `root` becomes `length` `mark` characters; the hoister can split a fragment just after a posix root's leading slash, so that bare tail becomes one character fewer."""
    for spelling in _root_spellings(root):
        text = text.replace(spelling, mark * length)
        if spelling.startswith("/"):
            text = text.replace(spelling[1:], mark * (length - 1))
    return text


def _measured(text: str, root: Path) -> int:
    """UTF-8 bytes of `text` with `root`, the engine checkout and the embedded settings-home path each replaced by a fixed-length placeholder, so the figure is the same from any checkout."""
    text = _replace_root(text, root, "R", _REF_ROOT_LEN)
    text = _replace_root(text, _ENGINE_ROOT, "E", _ENGINE_REF_LEN)
    return _bytes(_SETTINGS_HOME_PATH.sub("H" * _REF_ROOT_LEN, text))


def _write_sizing(root: Path) -> None:
    path = root / _SIZING_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"estimate": {"tshirt": "M"}, "route": "plan", "status": "routed", "intent": "budget probe"}),
        encoding="utf-8",
    )


def _write_launcher(root: Path) -> str:
    child = fan_launcher.LaunchChild(
        run_id=_RUN_ID,
        sizing_rel=_SIZING_REL,
        emit_params={"ask": True, "sizing_path": _SIZING_REL, "reserved_run_id": _RUN_ID},
    )
    reply = {"path": f"scratch/warp/{_RUN_ID}.workflow.mjs", "run_id": _RUN_ID, "fire_args": {}}
    # external-constraint: fan_launcher.write_launcher refuses an existing target, so each call takes a fresh parent id.
    n = 0
    while (root / "scratch" / "warp" / f"ask-budget-parent{n}.launcher.workflow.mjs").exists():
        n += 1
    return fan_launcher.write_launcher(root, f"ask-budget-parent{n}", [child], None, [reply]).read_text(encoding="utf-8")


def _launcher_child_params(written: str) -> dict:
    """The first child's sizing and run id exactly as the written launcher carries them."""
    line = next(ln for ln in written.splitlines() if ln.startswith(_CHILDREN_PREFIX))
    child = json.loads(line[len(_CHILDREN_PREFIX):].rstrip(";"))[0]
    return {"sizing_path": child["sizing_rel"], "reserved_run_id": child["run_id"]}


def _compose(root: Path, shape: str, **stubs) -> str:
    common = dict(repo_root=str(root), session_id=None, script_path="scratch/warp/x.mjs", **stubs)
    if shape == "bare_relayed":
        return ask_compose.compose_ask_script(
            prompt=_BARE_ASK, sizing_rel=None, run_id="run-1", ask_source="relayed", **common
        )
    if shape == "raw":
        return ask_compose.compose_ask_script(
            prompt="add a writes field to a schema", sizing_rel=None, run_id="run-1", **common
        )
    if shape == "refire":
        return ask_compose.compose_ask_script(prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", **common)
    params = _launcher_child_params(_write_launcher(root))
    return ask_compose.compose_ask_script(
        prompt=None,
        sizing_rel=params["sizing_path"],
        run_id=params["reserved_run_id"],
        in_run_commit=True,
        launcher_child=True,
        **common,
    )


def _breakdown(root: Path, shape: str, assets: dict, monkeypatch) -> str:
    """Bytes with the cap lifted, and each embedded stage's share as the difference against a stubbed twin."""
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    full = _measured(_compose(root, shape, staged_out={}, **assets), root)
    no_blitz = _measured(
        _compose(root, shape, staged_out={}, **_STUB_BLITZ, roadmap_blitz_text=assets["roadmap_blitz_text"]), root
    )
    base = _measured(_compose(root, shape, staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP), root)
    parts = {
        "base_script": "x" * base,
        "plan_blitz_stage": "x" * (full - no_blitz),
        "roadmap_blitz_stage": "x" * (no_blitz - base),
    }
    return (
        f"{shape} script is {full} bytes (budget {_BUDGET}); "
        + compose_size.cap_refusal(full, _CAP, compose_size.component_sizes(parts))
    )


#: The base pins compose under a root of exactly `_REF_ROOT_LEN` characters: the stager's keep-inline decisions read a
#: literal run's length, so a checkout path of another length would change the script before any normalising could.
_PIN_ROOT = Path("/" + "r" * (_REF_ROOT_LEN - 1))


def _base_bytes(root: Path, shape: str, monkeypatch) -> int:
    """Bytes of the production staged script (`staged_out` sink, as dispatch.emit always passes) with both embedded stage prompts stubbed, composed under `_PIN_ROOT` so the figure never depends on where the checkout lives."""
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return _measured(_compose(_PIN_ROOT, shape, staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP), _PIN_ROOT)


@pytest.mark.parametrize("shape", ["bare_relayed", "raw", "refire", "launcher_child"])
def test_composed_script_fits_the_byte_ceiling(shape, tmp_path, monkeypatch, _production_inputs):
    _write_sizing(tmp_path)
    assets = _assets()
    try:
        size = _measured(deliver_script(_compose(tmp_path, shape, staged_out={}, **assets)), tmp_path)
    except ask_compose.AskComposeRefused:
        raise AssertionError(_breakdown(tmp_path, shape, assets, monkeypatch)) from None
    assert size <= _BUDGET, _breakdown(tmp_path, shape, assets, monkeypatch)


@pytest.mark.parametrize("shape", ["bare_relayed", "raw", "refire", "launcher_child"])
def test_a_delivered_script_keeps_no_settings_home_expansion(shape, tmp_path, monkeypatch, _production_inputs):
    """The hoister shares launcher text between literals; a cut inside the expansion would hide it from delivery's binding."""
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    _write_sizing(tmp_path)
    composed = _compose(tmp_path, shape, staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP)
    assert "COORDINATOR_SETTINGS_HOME:-" in composed
    assert "COORDINATOR_SETTINGS_HOME:-" not in deliver_script(composed)


def test_bare_relayed_script_weight_over_stage_prompt_baseline_is_pinned(tmp_path, monkeypatch, _production_inputs):
    base = _base_bytes(tmp_path, "bare_relayed", monkeypatch)
    assert base <= _BASE_MARGIN, (
        f"bare relayed script minus both stage prompts is {base} bytes (margin {_BASE_MARGIN}); "
        "the pin is a downward-only ratchet, and the structural cut back toward 284578 is the EM-filed follow-up ask that stages more of the composed script out of the inline body"
    )


def test_base_bytes_are_identical_when_the_engine_checkout_root_differs(monkeypatch, _production_inputs):
    """Composed as if the engine were checked out at a short and at a long path, the base differs by less than one uncounted path would add.

    The hoister weighs a shared fragment by its real length, so a longer path may be cut elsewhere (100 bytes on 2026-12-23); that is a
    choice, not a path counted at its own length."""
    from coordinator_core.ops.dispatch_emit import engine_command

    here = sys.modules[__name__]
    raw: dict[str, int] = {}
    measured: dict[str, int] = {}
    for label, width in (("short", 24), ("long", 150)):
        engine = Path("/" + "e" * width)
        monkeypatch.setattr(engine_command, "__file__", str(engine / "coordinator_core/ops/dispatch_emit/engine_command.py"))
        monkeypatch.setattr(here, "_ENGINE_ROOT", engine)
        monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
        script = _compose(_PIN_ROOT, "bare_relayed", staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP)
        assert engine.as_posix() in script, "the composed script no longer embeds the engine root; the normalising has nothing to cover"
        raw[label] = _bytes(script)
        measured[label] = _measured(script, _PIN_ROOT)
    assert raw["long"] > raw["short"], "the two engine roots must change the raw script, or this test proves nothing"
    assert abs(measured["short"] - measured["long"]) < 150 - 24, (
        f"base is {measured['short']} bytes under a short engine root and {measured['long']} under a long one; "
        "an absolute checkout path is still counted at its own length"
    )


_MAX_PIN_SLACK = 4096


def test_base_margin_tracks_the_measured_base_so_a_cut_lowers_the_pin(tmp_path, monkeypatch, _production_inputs):
    base = _base_bytes(tmp_path, "bare_relayed", monkeypatch)
    assert _BASE_MARGIN - base <= _MAX_PIN_SLACK, (
        f"margin {_BASE_MARGIN} sits {_BASE_MARGIN - base} bytes above the measured base {base}; "
        f"lower _BASE_MARGIN to the measured base plus at most {_MAX_PIN_SLACK}"
    )


def test_base_margin_leaves_room_for_the_largest_stage_prompt_pair():
    assert _BASE_PLUS_PAIR_ROOM - _BASE_MARGIN >= _LARGEST_STAGE_PAIR, (
        f"margin {_BASE_MARGIN} leaves {_BASE_PLUS_PAIR_ROOM - _BASE_MARGIN} bytes under {_BASE_PLUS_PAIR_ROOM}, less than the "
        f"{_LARGEST_STAGE_PAIR}-byte largest stage-prompt pair: the margin no longer protects stage-prompt room"
    )


_SCHEMA = '{"properties": {"alpha": {"type": "string"}, "beta": {"type": "number"}}, "required": ["alpha"], "type": "object"}'


def _hoist(src: str) -> str:
    return prompt_fragments.hoist_repeated_fragments("// anchor\n" + src, anchor="// anchor")


def test_repeated_json_literal_in_code_becomes_one_const(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    src = f"agent(p, {{ schema: {_SCHEMA} }});\nagent(q, {{ schema: {_SCHEMA} }});\n"
    out = _hoist(src)
    assert out.count(_SCHEMA) == 1
    assert prompt_fragments.resolve_fragment_refs(out) == "// anchor\n" + src


def test_json_inside_a_template_literal_is_left_alone(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    src = f"const c = `{_SCHEMA}`;\nconst d = `{_SCHEMA}`;\n"
    assert _hoist(src) == "// anchor\n" + src


def test_json_below_the_floor_is_left_alone(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    tiny = '{"a": 1}'
    src = f"f({tiny});\n" * 60
    assert _hoist(src) == "// anchor\n" + src


def test_repeated_term_pairs_merge_and_resolve_back(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    one = "The first sentence is long enough to be a shared fragment of the script. "
    two = "The second sentence is also long enough to be a shared fragment of it. "
    src = "".join(f"x{k}('{one}{two}' + v{k} + '{one}' + '{two}');\n" for k in range(4))
    out = _hoist(src)
    assert len(out) < len("// anchor\n" + src)
    assert prompt_fragments.resolve_fragment_refs(out) == prompt_fragments.fold_literals("// anchor\n" + src)


def test_a_term_run_ending_in_a_method_call_is_not_merged(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    one = "The first sentence is long enough to be a shared fragment of the script. "
    two = "The second sentence is also long enough to be a shared fragment of it. "
    src = "".join(f"x{k}(v{k} + '{one}' + _w{k}.length + '{two}'.trim());\n" for k in range(4))
    out = _hoist(src)
    assert prompt_fragments.resolve_fragment_refs(out) == prompt_fragments.fold_literals("// anchor\n" + src)
    assert ".trim()" in out and "'.trim()" not in out


def test_launcher_script_fits_the_byte_ceiling(tmp_path):
    size = _measured(_write_launcher(tmp_path), tmp_path)
    assert size <= _BUDGET, f"launcher script is {size} bytes (budget {_BUDGET})"


def test_residual_window_stages_short_prose_but_never_a_pattern_or_a_path():
    prose = "the executor returned a null or empty reply twice on row "
    assert ask_compose._RESIDUAL_MIN_BODY_BYTES <= len(prose) < 70
    assert ask_compose._residual_window(prose, False, False) == (0, len(prose))
    pattern = "\\s*[=:]\\s*(.+?)(?=\\s*[|;]\\s*(?:rule_id|threshold|observed)\\s*[=:]|$)"
    path = ".coordinator-local/workflow-sidecars/ask/run-1/halt-fix/"
    assert ask_compose._residual_window(pattern, False, False) is None
    assert ask_compose._residual_window(path, False, False) is None
