"""A phase child gets its args positionally and refuses to start without them; a throwing child ends in a recorded halt."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose_split, ask_phase_children
from coordinator_core.ops.dispatch_emit.ask_phase_children import PhaseGroup, child_js, driver_js

_NODE = shutil.which("node")
_RECORD = "state/warp/run-1"
_AF = "Object.getPrototypeOf(async function(){}).constructor"
_NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_the_driver_passes_args_as_the_second_positional_argument():
    js = driver_js()
    assert "}, await _phaseCross(childArgs));" in js
    assert "args: childArgs" not in js


def test_a_child_refuses_to_start_without_an_args_object():
    child = child_js(PhaseGroup("stage-1", "const x = a;", ("a",), ("x",)))
    lines = child.splitlines()
    take = lines.index("let { a } = _phaseTake(args);")
    assert "started without its args" in lines[take - 1]


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
@pytest.mark.parametrize("args_literal", ["null", "undefined"])
def test_a_child_started_with_no_args_throws_a_named_error(args_literal):
    body = child_js(PhaseGroup("stage-1", "const x = a;", ("a",), ("x",))).split("\n", 1)[1]
    code = f"new ({_AF})('args', {json.dumps(body)})({args_literal}).then(()=>console.log('RAN'),(e)=>console.log(e.message));"
    done = subprocess.run([_NODE, "-e", code], capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE)
    assert done.stdout.strip() == "ask-phase-stage-1 started without its args"


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_promises_cross_a_phase_as_promises_and_other_non_json_values_are_refused_by_name():
    first = child_js(PhaseGroup("stage-1", (
        "const down = Object.assign(new Error('agent down'), { name: 'UsageLimit' });\n"
        "const rows = { a: Promise.resolve('DONE'), b: Promise.reject(down), c: 3 };\nconst leg = Promise.resolve(null);\n"
        "const gone = Promise.reject(down);"
    ), (), ("rows", "leg", "gone")))
    second = child_js(PhaseGroup("stage-2", (
        "const seen = [await rows.a, await rows.b.catch((e) => e.name + ':' + e.message), rows.c, await leg.catch(() => 'x'), "
        "await gone.catch((e) => e.message)];"
    ), ("rows", "leg", "gone"), ("seen",)))
    bad = {v: child_js(PhaseGroup("stage-1", f"const held = {{ v: {v} }};", (), ("held",)))
           for v in ("() => 1", "new Set([1])", "new Map()", "/x/", "new Error('e')", "[Promise.resolve(1)]")}
    strip = [t.split("\n", 1)[1] for t in (first, second, *bad.values())]
    code = (
        f"const [a, b, ...bad] = {json.dumps(strip)}.map((t) => new ({_AF})('args', t));"
        "(async () => { const seen = JSON.parse(await b(JSON.parse(await a({})))).seen; const refused = [];"
        "for (const f of bad) refused.push(await f({}).then(() => 'crossed', (e) => e.message));"
        "console.log(JSON.stringify({ seen, refused })); })();"
    )
    done = subprocess.run([_NODE, "-e", code], capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["seen"] == ["DONE", "UsageLimit:agent down", 3, None, "agent down"]
    assert out["refused"] == ["phase state held holds a value JSON cannot carry"] * len(bad)


_PREFIX = (
    "export const meta = { name: 'x' };\n"
    "let _halted = null;\n"
    "const _runId = 'run-1';\n"
    "const _sizingRel = 'state/sizings/s.yaml';\n"
    "function _refireNextAction() { if (_halted && !_halted.next_action) _halted.next_action = { kind: 'refire' }; }\n"
    "async function _recordHaltNoToken() { globalThis.__recorded = _halted; return { committed: true }; }\n"
)


def _throwing_script(pad: int = 20_000) -> str:
    body = [f"let _acc = 0;"] + [f"_acc = _acc + '{'p' * pad}'.length * 0 + {i};" for i in range(6)]
    body += ["throw new Error('child exploded');", "return JSON.stringify({ acc: _acc });"]
    return _PREFIX + "\n".join(body) + "\n"


def _run_parent(tmp_path: Path, text: str, files: dict[str, str]) -> dict:
    for rel, child in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(child, encoding="utf-8")
    parent = tmp_path / "parent.mjs"
    parent.write_text(text, encoding="utf-8")
    runner = (
        "const fs=require('fs');"
        f"const AF={_AF};"
        "const strip=(t)=>t.replace(/^export const meta/m,'const meta');"
        "globalThis.workflow=async({scriptPath},args)=>new AF('args',strip(fs.readFileSync(scriptPath,'utf8')))(args);"
        "new AF('args',strip(fs.readFileSync(process.argv[1],'utf8')))(JSON.parse(process.argv[2]))"
        ".then((r)=>console.log(JSON.stringify({r,recorded:globalThis.__recorded??null})),"
        "(e)=>console.log(JSON.stringify({error:String(e.message)})));"
    )
    done = subprocess.run(
        [_NODE, "-e", runner, str(parent), json.dumps({"repo_root": tmp_path.as_posix()})],
        capture_output=True, text=True, timeout=60, creationflags=_NO_CONSOLE,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip())


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_throwing_phase_child_returns_a_recorded_run_failed_halt(monkeypatch, tmp_path):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    result = ask_compose_split.split_over_cap(_throwing_script(), {}, _RECORD, repo_root=tmp_path.as_posix(), cap=60_000)
    assert len(result.children) >= 2

    out = _run_parent(tmp_path, result.parent, result.children)

    halt = out["r"]["halted_by"]
    assert halt["halted"] == "run_failed" and "child exploded" in halt["reason"]
    assert out["r"]["run_id"] == "run-1" and out["r"]["sizing"] == "state/sizings/s.yaml"
    assert halt["next_action"] == {"kind": "refire"}
    assert out["r"]["halt_commit"] == {"committed": True}
    assert out["recorded"]["halted"] == "run_failed"


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_script_without_the_halt_state_keeps_the_original_error(monkeypatch, tmp_path):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    bare = _throwing_script().replace("let _halted = null;\n", "").replace("const _runId = 'run-1';\n", "")
    bare = bare.replace("_halted", "_hh")
    result = ask_compose_split.split_over_cap(bare, {}, _RECORD, repo_root=tmp_path.as_posix(), cap=60_000)

    out = _run_parent(tmp_path, result.parent, result.children)

    assert "child exploded" in out["error"]


def _aliased_regex_script() -> str:
    body = ["const _RX1 = /gate-blocker:\\s*[a-z]+/i;", "const _BLOCKED_RE = _RX1;", "const _BLOCKED_TOO = _BLOCKED_RE;", "let _acc = 0;"]
    body += [f"_acc = _acc + '{'p' * 20_000}'.length * 0 + (_BLOCKED_RE.test('gate-blocker: x') && _BLOCKED_TOO.test('GATE-BLOCKER: y') ? 1 : 0);" for _ in range(6)]
    return _PREFIX + "\n".join([*body, "return JSON.stringify({ acc: _acc });"]) + "\n"


def test_an_alias_of_a_regex_const_is_redeclared_in_the_child_never_carried(monkeypatch):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    result = ask_compose_split.split_over_cap(_aliased_regex_script(), {}, _RECORD, repo_root="/r", cap=60_000)
    assert len(result.children) >= 2
    for child in result.children.values():
        take = next(line for line in child.splitlines() if line.startswith("let {"))
        assert "_BLOCKED_RE" not in take and "_BLOCKED_TOO" not in take and "_RX1" not in take
        assert child.index("_RX1") < child.index("_BLOCKED_RE")


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_a_split_run_tests_an_aliased_regex_in_every_child(monkeypatch, tmp_path):
    monkeypatch.setattr(ask_phase_children, "ASK_CHILD_CEILING_BYTES", 40_000)
    result = ask_compose_split.split_over_cap(
        _aliased_regex_script(), {}, _RECORD, repo_root=tmp_path.as_posix(), cap=60_000
    )
    out = _run_parent(tmp_path, result.parent, result.children)
    assert json.loads(out["r"])["acc"] == 6
