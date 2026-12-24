"""`xs_prompt_scope` keeps every staged body an XS run can read and drops the rest, without breaking `verify`."""

from __future__ import annotations

import hashlib

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_staged_prompts as asp, xs_prompt_scope as scope
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

OPEN, CLOSE = scope.XS_UNREACHABLE_OPEN, scope.XS_UNREACHABLE_CLOSE
READER = "const _readStagedPrompt = (n) => 'Read /r/prompts/' + n + '.md in full.';\n"
DELIVERED_READER = "const _a='md in full.';const _ZR=(n)=>'Read /r/prompts/'+n+'.'+_a;"


def _sink(*names: str) -> dict[str, str]:
    return {name: f"body of {name}" for name in names}


@pytest.mark.parametrize(
    "script",
    [
        READER + "await agent(_readStagedPrompt('p-aaaa1111'), {});\n",
        DELIVERED_READER + "await agent(_ZR('p-aaaa1111'),{});",
        "await agent('Read /r/prompts/p-aaaa1111.md in full.', {});\n",
        "const _x='Read /r/prompts/p-aaaa1111.md';agent(_x);",
        'const p = {"body":"p-aaaa1111"};\n',
        READER + "const _PF1 = _readStagedPrompt('p-aaaa1111');\nconst _PF2 = _PF1 + 'x';\nagent(_PF2);\n",
        DELIVERED_READER + "const _b=_ZR('p-aaaa1111'),_c=()=>_b;agent(_c());",
        "const _d='/r/prompts/p-aa',_e='aa1111.md';agent(_d+_e);",
    ],
)
def test_each_reference_form_is_reached(script: str) -> None:
    assert scope.reachable_names(script, ["p-aaaa1111", "p-bbbb2222"]) == {"p-aaaa1111"}


@pytest.mark.parametrize("name", ["review-wave", "review-reverify", "revise-notes", "review-wave-2", "verdict~2"])
def test_a_name_outside_the_hash_form_is_reached_by_path_and_is_not_confused_with_a_longer_one(name: str) -> None:
    names = [name, f"{name}-9", name.split("-")[0]]
    assert scope.reachable_names(f"agent('Read /r/prompts/{name}.md now');\n", names) == {name}


def test_a_hoisted_const_used_only_inside_a_region_does_not_count() -> None:
    script = (
        READER
        + "const _PF1 = _readStagedPrompt('p-planning');\n"
        + "const _PF2 = 'x' + _PF1;\n"
        + "const _PF3 = _readStagedPrompt('p-executor');\n"
        + f"{OPEN}\nawait agent(_PF2, {{}});\nawait agent(_readStagedPrompt('p-inregion'), {{}});\n{CLOSE}\n"
        + "await agent(_PF3, {});\n"
    )
    assert scope.reachable_names(script, ["p-planning", "p-executor", "p-inregion"]) == {"p-executor"}


@pytest.mark.parametrize(
    "marks",
    [(OPEN, ""), ("", CLOSE), (OPEN, f"{OPEN}\n{CLOSE}")],
)
def test_an_unpaired_or_nested_marker_drops_nothing(marks: tuple[str, str]) -> None:
    script = f"{marks[0]}\nagent('/r/prompts/p-aaaa1111.md');\n{marks[1]}\n"
    assert scope.reachable_names(script, ["p-aaaa1111"]) == {"p-aaaa1111"}


@pytest.mark.parametrize(
    "script",
    [
        ask_compose.XS_NO_LEG_DECL_JS + "\n" + READER
        + "const _PF1 = _readStagedPrompt('p-refused2');\n"
        + "await _xsNoAgent(_readStagedPrompt('p-refused1') + _PF1, { label: 'size' });\n"
        + "await agent(_readStagedPrompt('p-executor'), {});\n",
        "const _T=async(label)=>{throw new Error('no '+label);};const _bD=(_p,opts)=>_T(String((opts&&opts.label)??'agent'));"
        + DELIVERED_READER
        + "const _n=_ZR('p-refused2');await _bD(_ZR('p-refused1')+_n,{label:'size'});await agent(_ZR('p-executor'),{});",
    ],
    ids=["composed", "delivered"],
)
def test_a_refused_call_s_prompt_does_not_count(script: str) -> None:
    assert scope.reachable_names(script, ["p-refused1", "p-refused2", "p-executor"]) == {"p-executor"}


def test_kept_bodies_and_phase_children_name_further_bodies_to_a_fixed_point() -> None:
    text = "agent('/r/prompts/p-deeper01.md');\n"
    sha = hashlib.sha256(text.encode()).hexdigest()
    child = f"state/warp/run/phases/build.phase-{sha}.workflow.mjs"
    sink = {
        child: text,
        "p-deeper01": "Read /r/prompts/p-deeper02.md in full.",
        "p-deeper02": "leaf",
        "p-orphan01": "Read /r/prompts/p-orphan02.md",
        "p-orphan02": "leaf",
    }
    script = f'const _PHASE_MANIFEST = {{"children":[{{"rel":"{child}"}}]}};\nrun(_PHASE_MANIFEST);\n'
    assert list(scope.narrow(sink, script)) == [child, "p-deeper01", "p-deeper02"]


def test_the_composed_xs_script_keeps_the_bodies_its_reader_calls_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    sink: dict[str, str] = {}
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="ask-20260101T000000-abcdef",
        session_id=None, wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return {};\n  }", ["Plan"]),
        plan_blitz_text="stub", script_path="x.mjs", in_run_commit=True, staged_out=sink, **REVIEW_KW,
    )
    for text in (script, asp.deliver_script(script)):
        kept = scope.narrow(sink, text)
        assert kept
        refusal = [n for n, body in sink.items() if body.startswith("the XS minimal route")]
        assert set(refusal) <= set(kept)


def _publish(prompts, sink: dict[str, str]) -> None:
    asp.publish_bodies(prompts, sink)


def test_a_reader_verifies_between_the_manifest_replace_and_the_unlinks_and_after(tmp_path, monkeypatch) -> None:
    prompts = tmp_path / "prompts"
    _publish(prompts, _sink("p-keep0001", "p-drop0001"))
    real_write = asp.write_manifest
    seen: list[bool] = []

    def write_then_read(target, manifest) -> None:
        real_write(target, manifest)
        assert (prompts / "p-drop0001.md").exists()
        asp.verify(tmp_path)
        seen.append(True)

    monkeypatch.setattr(asp, "write_manifest", write_then_read)
    assert scope.narrow_published(prompts, "agent('/r/prompts/p-keep0001.md');") == ["p-drop0001"]
    asp.verify(tmp_path)
    assert seen == [True]
    assert not (prompts / "p-drop0001.md").exists()
    assert list(asp._read_manifest(prompts)) == ["p-keep0001"]


def test_narrow_published_drops_nothing_without_a_manifest_or_when_nothing_would_be_kept(tmp_path) -> None:
    prompts = tmp_path / "prompts"
    assert scope.narrow_published(prompts, "") == []
    _publish(prompts, _sink("p-drop0001"))
    assert scope.narrow_published(prompts, "agent('nothing staged');") == []
    assert (prompts / "p-drop0001.md").exists()


@pytest.mark.parametrize("init, kept", [
    ("_f() + 'NAME'", False),
    ("_f() + (_c ? 'x' : _d + 'NAME')", False),
    ("_v.join('x') + 'NAME'", False),
    ("_f('NAME') + 'x'", True),
    ("['NAME'].map((n) => agent(n))", True),
    ("(_n = 'NAME') + _f()", True),
    ("(() => { agent('NAME'); return _f(); })()", True),
])
def test_a_name_beside_a_call_is_dead_until_its_const_is_used_and_live_when_the_call_can_see_it(init: str, kept: bool) -> None:
    script = f"const _t = {init.replace('NAME', '/r/prompts/p-only0001.md')}; agent('/r/prompts/p-keep0001.md');"
    names = scope.reachable_names(script, ["p-only0001", "p-keep0001"])
    assert names == ({"p-only0001", "p-keep0001"} if kept else {"p-keep0001"})
    assert scope.reachable_names(script + " agent(_t);", ["p-only0001", "p-keep0001"]) == {"p-only0001", "p-keep0001"}


def test_a_call_in_a_dead_const_keeps_the_names_its_helper_reads() -> None:
    script = "const _g = () => agent('/r/prompts/p-help0001.md'); const _t = _g() + '/r/prompts/p-only0001.md';"
    assert scope.reachable_names(script, ["p-help0001", "p-only0001"]) == {"p-help0001"}


@pytest.mark.parametrize("wrap", [
    "const _r = await (async () => {{ {body} }})();",
    "const _leg = async () => {{ const _r = await (async () => {{ {body} }})(); return _r; }}; await _leg();",
    "async function _leg() {{ {body} }} await _leg();",
])
def test_a_dead_const_inside_live_code_is_dead_too(wrap: str) -> None:
    body = "const _t = _f() + '/r/prompts/p-only0001.md'; {use}return agent('/r/prompts/p-keep0001.md');"
    names = ["p-only0001", "p-keep0001"]
    assert scope.reachable_names(wrap.format(body=body.format(use="")), names) == {"p-keep0001"}
    assert scope.reachable_names(wrap.format(body=body.format(use="agent(_t); ")), names) == set(names)
