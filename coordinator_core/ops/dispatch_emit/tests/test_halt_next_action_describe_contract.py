"""Every halt next_action the composer renders names only params its target op declares.

The scan reads the composed script text (after f-string substitution) and drives the next_action
statements in node, so a key written through a Python constant cannot slip past a source regex.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys

import pytest

from coordinator_core import ipc
from coordinator_core.ops.dispatch_emit import ask_compose, ask_contract
from coordinator_core.ops.dispatch_emit.tests.conftest import shared_decls
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose
from coordinator_core.win_portability import no_console_creationflags

_REVISE = "workflow.revise"
pytestmark = pytest.mark.usefixtures("readable_compose")

_NOT_REVISE = ask_compose._NOT_REVISE_NA_JS
_ASSIGN = re.compile(r"_nextAction\.params\.([A-Za-z_]\w*)\s*=(?!=)")
_LITERAL_START = "op: 'workflow.revise', params: {"
_KEY = re.compile(r"(?:^|,)\s*([A-Za-z_]\w*)\s*:")
_HALT_KIND = re.compile(r"""halted: ["']([A-Za-z][\w-]*)["']""")
_NODE = shutil.which("node")


def declared_fields(op: str) -> set[str]:
    """The op's declared input fields: its handler's module `_PARAMS`, resolved through the op registry."""
    handler = ipc.get_op_handler(op)
    assert handler is not None, f"{op} is not registered"
    return {f.name for f in sys.modules[handler.__module__]._PARAMS}


def _scripts() -> dict[str, str]:
    return {
        "in_run_commit": _compose(in_run_commit=True, script_path="x.mjs"),
        "no_commit": _compose(),
    }


def _brace_body(text: str, open_at: int) -> str:
    """The text inside the `{...}` whose opening brace is at `open_at`, nested braces balanced."""
    depth = 0
    for i in range(open_at, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[open_at + 1 : i]
    raise AssertionError("unbalanced params literal")


def _top_level_keys(body: str) -> set[str]:
    flat, depth = [], 0
    for ch in body:
        depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(ch, 0)
        flat.append(ch if depth == 0 else " ")
    return set(_KEY.findall("".join(flat)))


def rendered_revise_keys(script: str) -> set[str]:
    """Params keys a rendered script can put on a `workflow.revise` next_action: the literal's own keys plus every
    `_nextAction.params.X =` assignment not guarded against a revise next_action."""
    keys: set[str] = set()
    at = script.find(_LITERAL_START)
    while at != -1:
        keys |= _top_level_keys(_brace_body(script, at + len(_LITERAL_START) - 1))
        at = script.find(_LITERAL_START, at + 1)
    for line in script.split("\n"):
        if _NOT_REVISE in line:
            continue
        keys.update(_ASSIGN.findall(line))
    return keys


@pytest.mark.parametrize("name", ["in_run_commit", "no_commit"])
def test_rendered_revise_next_action_keys_are_declared_by_the_op(name):
    script = _scripts()[name]
    keys = rendered_revise_keys(script + "\n" + ask_compose.REVISE_NEXT_ACTION_JS)
    assert {"run_id", "note"} <= keys
    stray = keys - declared_fields(_REVISE)
    assert not stray, f"rendered {name} script can send {sorted(stray)} to {_REVISE}, which does not declare them"


def test_the_scan_sees_an_unguarded_resume_ledger_assignment():
    line = "  if (_nextAction.params && _resumeLedger) { _nextAction.params.resume_ledger = {}; }"
    assert "resume_ledger" in rendered_revise_keys(line)
    assert "resume_ledger" not in rendered_revise_keys(line.replace("_nextAction.params &&", f"_nextAction.params && {_NOT_REVISE} &&"))


_HARNESS = """
let _runId = 'r', _planRel = 'p.md', _sizingRel = 's.yaml', _manifest = {rulable_ids: ['R3']};
let _halted = %s, _resumeLedger = true, _emptyStageResume = true;
let _recoveryWithheld = ['C1'], _recoveryRecordDoc = {C1: 'x'};
let _gate = {resume_ledger: {halt_sha: 'a'.repeat(40), blocking: ['R3'], revise_notes: [], remaining: {}}};
%s
let _nextAction = %s;
%s
console.log(JSON.stringify(_nextAction));
"""


def _attachment_lines(script: str) -> list[str]:
    return [
        ln for ln in script.split("\n")
        if _NOT_REVISE in ln and _ASSIGN.search(ln) and ln.lstrip().startswith("if (")
    ]


def _drive(script: str, halted: dict, next_action_js: str) -> dict:
    lines = _attachment_lines(script)
    assert len(lines) == 4, lines
    program = _HARNESS % (json.dumps(halted), shared_decls(script), next_action_js, "\n".join(lines))
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout
    return json.loads(out)


def _halt_kinds() -> list[str]:
    kinds = {k for s in _scripts().values() for k in _HALT_KIND.findall(s)}
    kinds |= {
        v for n, v in vars(ask_contract).items()
        if n.startswith("HALT_") and isinstance(v, str) and re.fullmatch(r"[a-z][\w-]*", v)
    }
    kinds.add(ask_contract.HALT_REFUSAL)
    return sorted(kinds)


@pytest.mark.skipif(_NODE is None, reason="node absent")
@pytest.mark.parametrize("kind", _halt_kinds())
def test_a_revise_next_action_for_every_halt_kind_carries_only_declared_params(kind):
    script = _scripts()["in_run_commit"]
    na = _drive(script, {"halted": kind, "reason": "r"}, ask_compose.REVISE_NEXT_ACTION_JS)
    assert na["op"] == _REVISE
    stray = set(na["params"]) - declared_fields(_REVISE)
    assert not stray, f"halt kind {kind!r}: revise next_action params carry {sorted(stray)}"


@pytest.mark.skipif(_NODE is None, reason="node absent")
def test_a_terminal_commit_next_action_still_carries_the_resume_ledger():
    script = _scripts()["in_run_commit"]
    na = _drive(script, {"halted": "x"}, "{ kind: 'terminal_commit', op: 'dispatch.terminal_commit', params: {} }")
    assert na["params"][ask_contract.TERMINAL_RESUME_LEDGER_PARAM]["blocking"] == ["R3"]
    assert na["params"]["recovery_withheld"] == ["C1"]


@pytest.mark.skipif(_NODE is None, reason="node absent")
def test_register_rows_unclaimed_remedy_round_trips_through_revise(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    script = _scripts()["in_run_commit"]
    halted = {
        "halted": ask_contract.HALT_REFUSAL,
        "reason": f"{ask_contract.REGISTER_ROWS_UNCLAIMED_REFUSAL}: register row(s) [\"R3\"] still unclaimed",
    }
    na = _drive(script, halted, ask_compose.REVISE_NEXT_ACTION_JS)
    assert na["op"] == _REVISE and set(na["params"]) == {"run_id", "note"}
    (tmp_path / ".git").mkdir()
    reply = requirements_ledger._handler(dict(na["params"]), repo_root=tmp_path)
    assert "is not accepted" not in str(reply.get("error", "")), reply


def test_bind_plan_alongside_note_is_refused_so_the_remedy_never_carries_it(tmp_path):
    from coordinator_core.ops.dispatch_emit import requirements_ledger

    (tmp_path / ".git").mkdir()
    reply = requirements_ledger._handler(
        {"run_id": "r", "note": "halted: x", "bind_plan": "docs/plans/p.md"}, repo_root=tmp_path
    )
    assert "bind_plan takes only run_id" in str(reply.get("error", "")), reply
