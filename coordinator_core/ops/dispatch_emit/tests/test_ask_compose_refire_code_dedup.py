"""`_share_arrow_clones` names the arrow-function elements a container repeats but for their string and integer values, and keeps every agent() call as it was.

The synthetic scripts run under node with a recording `agent`; the fixture rows run the production compose over the
865282 and 612e96 refire shapes, where the pass is what lets the refire compose smaller.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import ASK_MANIFEST_MARKER, _share_arrow_clones
from coordinator_core.ops.dispatch_emit.tests import _overcap_5d1c33_fixtures as fx
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.warm.caller_context import resolve_caller_context

_NODE = shutil.which("node")
_RUN = (
    "const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8');"
    "const calls = [];"
    "const agent = async (p, o) => { calls.push([p, o]); return 'r:' + String(p).length; };"
    "const Fn = Object.getPrototypeOf(async function () {}).constructor;"
    "new Fn('agent', 'log', src)(agent, (s) => calls.push(['log', s])).then((out) => console.log(JSON.stringify([out, calls])));"
)


def _thunk(i: int, tail: str = "") -> str:
    return (
        f"() => (async () => {{ try {{ return await agent(_head() + 'prompt body number {i} read in full' + _tail + {i}, "
        f"{{label: 'review:r{i}', agentType: 'plug{i}:r{i}', effort: 'medium'}}); }} "
        f"catch (e) {{ _notRun.push({{slot: -{i + 1}, reason: 'rejected: ' + String(e && e.message || e)}}); return null; }} }})(){tail}"
    )


def _script(*thunks: str, after: str = "") -> str:
    head = "const a = 1;\n" + ASK_MANIFEST_MARKER + "m.json\n"
    body = (
        "const _head = () => 'H:'; const _tail = ' T'; const _notRun = [];\n"
        f"const _ts = [\n{','.join(thunks)}\n];\n{after}"
        "const _out = await Promise.all(_ts.map((f) => f()));\nreturn [_out, _notRun];\n"
    )
    return head + body


def _run(script: str) -> str:
    assert _NODE is not None
    env = {"SRC_FILE": payload_file(script)}
    done = subprocess.run([_NODE, "-e", _RUN], env=env, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    return done.stdout


needs_node = pytest.mark.skipif(_NODE is None, reason="node not on PATH")


@needs_node
def test_a_family_of_arrow_elements_is_declared_once_and_calls_the_same_agents() -> None:
    src = _script(*(_thunk(i) for i in range(6)))
    out = _share_arrow_clones(src)
    assert len(out) < len(src)
    assert out.count("agent(") == 1
    assert out.index("let _CL0") < out.index(ASK_MANIFEST_MARKER)
    assert _run(out) == _run(src)


@needs_node
def test_the_copies_keep_their_own_values_and_a_later_throw_is_caught_per_copy() -> None:
    src = _script(*(_thunk(i) for i in range(5)))
    out = _share_arrow_clones(src)
    assert _run(out) == _run(src)
    calls = json.loads(_run(out))[1]
    assert [c[1]["label"] for c in calls] == [f"review:r{i}" for i in range(5)]
    assert [c[1]["agentType"] for c in calls] == [f"plug{i}:r{i}" for i in range(5)]


def test_a_script_with_one_copy_or_without_the_marker_is_left_alone() -> None:
    one = _script(_thunk(0))
    assert _share_arrow_clones(one) == one
    bare = "\n".join(_thunk(i) for i in range(4))
    assert _share_arrow_clones(bare) == bare


def test_copies_that_differ_in_code_are_not_one_family() -> None:
    odd = _thunk(1).replace("return await agent(", "return await agent(1 + ")
    src = _script(_thunk(0), odd)
    assert _share_arrow_clones(src) == src


def test_a_container_that_awaits_between_the_copies_stays_as_written() -> None:
    thunks = [_thunk(0), _thunk(1), "await _wait(), " + _thunk(2), _thunk(3)]
    src = _script(*thunks).replace("const _ts = [", "const _wait = async () => 1;\nconst _ts = [")
    assert _share_arrow_clones(src) == src


def test_an_object_key_is_syntax_and_never_becomes_an_argument() -> None:
    out = _share_arrow_clones(_script(*(_thunk(i).replace("{label:", "{'label':") for i in range(5))))
    assert "'label':" in out and "_CL0" in out


def test_the_pass_runs_in_the_finish_chain_after_the_body_blocks() -> None:
    names = ask_compose._finish_script_pass.__code__.co_names
    assert names.index("_share_body_blocks") < names.index("_share_arrow_clones") < names.index("_share_overflow_text")


_PLUGIN_ROOT = resolve_caller_context().plugin_root


@pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz is unreachable")
@pytest.mark.parametrize("fixture", fx.FIXTURES, ids=lambda f: f.name)
def test_the_refire_fixture_composes_strictly_below_its_pinned_base(fixture: fx.OvercapFixture) -> None:
    outcome = fx.compose_fixture(fixture, _PLUGIN_ROOT)
    row = fx.result_row(outcome)
    assert 0 < row["bytes"] < fixture.base_bytes, row.get("over_cap_refusal")
