"""The XS lane's leg set and tier stay minimal, and its size and X1 row prompts stay under a byte budget."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import (
    ask_compose, ask_stage, emit, prompt_fragments, reply_sidecar, script_minify, script_rename,
)
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE
from coordinator_core.ops.dispatch_emit.lane_agent_opts import HEAVY_AGENT_TYPES, LEAN_EDITOR_AGENT_TYPE
from coordinator_core.ops.dispatch_emit.run_end_validation import landed_line
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_halt_commits_record as _full
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_run_end_validation as _run_end
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_xs_minimal_script as _minimal
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_script_under_cap import _STUB_BLITZ, _STUB_ROADMAP
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import (  # noqa: F401
    _PIN_ROOT,
    _compose as _size_budget_compose,
    _measured,
    _production_inputs,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_xs_plan_less_stage_e2e import (
    SIZING_REL as _XS_SIZING_REL,
    WRITES as _XS_WRITES,
    _composed_stage_params,
)

#: Ceilings in bytes, each set to the measured figure so a cut ratchets down and growth fails.
XS_SIZE_PROMPT_BUDGET = 14783
XS_ROW_PROMPT_BUDGET = 20139

_XS_VERIFY_BRANCH = re.compile(r"if \(_xsFast\) \{ try \{.*?_verify=_x\}", re.S)


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """Composed scripts stay formatted text, as the tests below read their anchors out of it."""
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def _keep_source_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose unhoisted and unminified, so a pin can read a script by its source names."""
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)
    monkeypatch.setattr(ask_compose, "_alias_code_idioms", lambda script: script)


def _function_slice(script: str) -> str:
    """The text of `function _runEndValidation() {...}`, found by brace matching."""
    start = script.index("function _runEndValidation()")
    code = script_rename._split(script)[0]
    depth = 0
    for i in range(code.index("{", start), len(code)):
        depth += {"{": 1, "}": -1}.get(code[i], 0)
        if depth == 0:
            return script[start : i + 1]
    raise AssertionError("_runEndValidation has no closing brace")


def _first_staged_exprs(monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]) -> dict[str, str]:
    """name -> the first prompt expression `_stage_expr` received under it, recorded before staging."""
    seen: dict[str, str] = {}
    real = ask_compose._stage_expr

    def record(expr: str, name: str, stager=None) -> str:
        if name in names:
            seen.setdefault(name, expr)
        return real(expr, name, stager)

    monkeypatch.setattr(ask_compose, "_stage_expr", record)
    return seen


def xs_size_prompt_bytes(script_prompts: dict[str, str]) -> int:
    """UTF-8 bytes of the size leg's composed prompt expression, root-normalised as the script-size pin counts."""
    return _measured(script_prompts["scout"], _PIN_ROOT)


def xs_row_prompt_bytes(script_prompts: dict[str, str], brief_text: str) -> int:
    """UTF-8 bytes of the X1 row prompt expression plus the X1 brief file text, root-normalised."""
    return _measured(script_prompts["row-prompt"], _PIN_ROOT) + _measured(brief_text, _PIN_ROOT)


@pytest.fixture
def _xs_prompts(monkeypatch: pytest.MonkeyPatch, _production_inputs) -> dict[str, str]:
    """The raw-ask script composed as production does (staged, both stage prompts stubbed); its size and row prompt expressions."""
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    seen = _first_staged_exprs(monkeypatch, ("scout",))
    real = ask_compose._xs_row_prompt_expr

    def record(**kwargs) -> str:
        expr = real(**kwargs)
        literals = ask_compose._XS_ROW_LITERALS.get()
        placement = ask_compose._XS_PLACEMENT_RULE
        for n, text in enumerate(literals):
            # The placement rule is measured apart: this budget never counted the `_placeLeg` prefix.
            if text in placement:
                placement = placement.replace(text, "", 1)
                text = ""
            expr = expr.replace(f"__XSROW{n}__", emit._js_string_literal(text)[1:-1])
        assert "__XSROW" not in expr and not placement
        seen["row-prompt"] = expr
        return expr

    monkeypatch.setattr(ask_compose, "_xs_row_prompt_expr", record)
    script = _size_budget_compose(_PIN_ROOT, "raw", staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP)
    assert re.search(r"label: ?'size'", script), "the raw ask no longer composes a size leg; the size measure has nothing to cover"
    assert set(seen) == {"scout", "row-prompt"}, sorted(seen)
    return seen


@pytest.fixture
def _xs_brief(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The X1 brief file text the plan-less XS stage writes, read back from disk."""
    for d in (".git", "state/sizings", "src"):
        (tmp_path / d).mkdir(parents=True)
    doc = {"intent": "Fix x", "exit_criterion": {"statement": "x works"}, "deliverable_id": "dlv-xs-plan-less-abc123"}
    (tmp_path / _XS_SIZING_REL).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)  # the stage params are read out of the unhoisted script
    params = _composed_stage_params(monkeypatch)
    reply = ask_stage._handler(params, repo_root=tmp_path)
    assert "error" not in reply, reply
    (row,) = reply_sidecar.read_reply(tmp_path, reply["manifest_handle"])["rows"]
    assert row["id"] == "X1" and set(_XS_WRITES) <= set(row["writes"])
    return (tmp_path / row["brief_path"]).read_text(encoding="utf-8").replace(str(tmp_path), str(_PIN_ROOT))


def test_the_xs_minimal_script_dispatches_the_lean_editor_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _minimal._compose(monkeypatch, "xs")
    assert len(list(AGENT_CALL_RE.finditer(script))) == _minimal._XS_SITES
    launch = next(ln for ln in script.splitlines() if "_placeLeg('executor'" in ln)
    dispatched = _minimal._DISPATCHED_TYPE_RE.search(launch, launch.index("_placeLeg('executor'"))
    assert dispatched is not None and dispatched.group(2) == LEAN_EDITOR_AGENT_TYPE
    assert dispatched.group(2) not in HEAVY_AGENT_TYPES
    assert "label: 'verify'" not in script and "label: 'size'" not in script


def test_the_xs_zero_doc_verify_branch_spawns_no_agent_and_the_test_leg_is_haiku(monkeypatch: pytest.MonkeyPatch) -> None:
    _keep_source_spelling(monkeypatch)
    script = _full._compose(monkeypatch, in_run_commit=True)
    branch = _XS_VERIFY_BRANCH.search(script)
    assert branch is not None, "the XS zero-doc verdict branch moved; re-anchor this pin"
    text = branch.group(0)
    assert ask_compose.XS_VERIFY_VERDICT_OP in text
    (relay,) = AGENT_CALL_RE.finditer(text)
    opts = text[relay.end():]
    assert "label: 'blitz-stage-read'" in opts and "model: 'haiku'" in opts
    assert not re.search(r"model: '(?!haiku')|label: '(?:verify|vask)", opts)
    test_leg = re.search(r"label: 'verify-tests'[^}]*?model: '([^']+)'", script)
    assert test_leg is not None and test_leg.group(1) == "haiku"


def test_the_xs_completion_reply_carries_one_landed_line_with_the_full_sha_and_the_verifying_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    targets = ["tests/test_a.py", "tests/test_b.py::test_x"]
    landed = landed_line(sha, targets, "pass", 3)
    _keep_source_spelling(monkeypatch)
    monkeypatch.setattr(_run_end, "_slice", _function_slice)
    block = _run_end._validation(
        monkeypatch,
        f"_commit = {{ committed: true, sha: {json.dumps(sha)}, landed: {json.dumps(landed)} }}; "
        "_testResult = { status: 'pass', tests_run: 3, tests_failed: 0 };",
    )
    assert [i for i in block["ran"] if "landed" in i] == [f"landed {sha}; verified by tests/test_a.py, tests/test_b.py::test_x (pass, 3 run)"]


def test_the_xs_size_prompt_is_under_its_budget(_xs_prompts: dict[str, str]) -> None:
    size = xs_size_prompt_bytes(_xs_prompts)
    assert size <= XS_SIZE_PROMPT_BUDGET, f"the XS size prompt is {size} bytes (budget {XS_SIZE_PROMPT_BUDGET})"


def test_the_xs_x1_row_prompt_and_brief_are_under_their_budgets(_xs_prompts: dict[str, str], _xs_brief: str) -> None:
    total = xs_row_prompt_bytes(_xs_prompts, _xs_brief)
    assert total <= XS_ROW_PROMPT_BUDGET, (
        f"the X1 row prompt plus brief is {total} bytes (budget {XS_ROW_PROMPT_BUDGET}); "
        f"prompt {_measured(_xs_prompts['row-prompt'], _PIN_ROOT)}, brief {_measured(_xs_brief, _PIN_ROOT)}"
    )
