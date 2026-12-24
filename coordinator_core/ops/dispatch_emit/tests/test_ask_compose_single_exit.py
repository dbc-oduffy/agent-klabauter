"""The composed M+ ask script returns outside function bodies only at the allowlisted early exits and the terminal one."""

from __future__ import annotations

from collections import Counter
from pathlib import PurePath

import pytest

from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import _REVIEW_SLICES_GUARD, compose_ask_script
from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT, PREP_BUSY_HALT, PREP_MALFORMED_HALT, REVIEW_MISSING_HALT, REVIEW_REJECTED_HALT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.session.record_homes import record_path

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _m_plus_script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    # These tests read source spelling, which the renamer and minifier rewrite.
    monkeypatch.setattr(ask_compose._script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(ask_compose._script_minify, "minify_code", lambda script, _protected: script)
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel=PurePath(record_path("", "sizings", "x.yaml")).as_posix(),
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )


def _top_level_returns(script: str) -> list[int]:
    """Offsets of `return` keywords outside any `function` body or arrow-function body."""
    positions: list[int] = []
    n = len(script)
    i = 0
    depth = 0
    skip_until_depth: list[int] = []  # brace depths at which a function body opened
    pending_body = False
    while i < n:
        c = script[i]
        if c in "'\"`":
            q = c
            i += 1
            while i < n and script[i] != q:
                i += 2 if script[i] == "\\" else 1
            i += 1
            continue
        if script.startswith("//", i):
            i = script.find("\n", i)
            i = n if i < 0 else i
            continue
        if script.startswith("/*", i):
            j = script.find("*/", i)
            i = n if j < 0 else j + 2
            continue
        if c == "/" and (script[:i].rstrip()[-1:] in "(!,=:{[;&|?" or script[max(0, i - 8) : i].rstrip().endswith("return")):
            i += 1
            in_class = False
            while i < n and (in_class or script[i] != "/"):
                if script[i] == "\\":
                    i += 1
                elif script[i] == "[":
                    in_class = True
                elif script[i] == "]":
                    in_class = False
                i += 1
            i += 1
            continue
        if c == "{":
            depth += 1
            if pending_body:
                skip_until_depth.append(depth)
                pending_body = False
        elif c == "}":
            if skip_until_depth and skip_until_depth[-1] == depth:
                skip_until_depth.pop()
            depth -= 1
        elif script.startswith("=>", i):
            j = i + 2
            while script[j].isspace():
                j += 1
            pending_body = script[j] == "{"
            i += 2
            continue
        elif script.startswith("get ", i) and script[i - 1] in " ,{" and script[i + 4 :].lstrip()[:1].isalpha():
            j = script.index("{", script.index(")", i))
            pending_body = True
            i = j
            continue
        elif script.startswith("function", i) and not (script[i - 1].isalnum() or script[i - 1] == "_"):
            j = script.index("{", script.index(")", i))
            pending_body = True
            i = j
            continue
        elif (
            not skip_until_depth
            and script.startswith("return", i)
            and not (script[i - 1].isalnum() or script[i - 1] == "_")
            and not (script[i + 6].isalnum() or script[i + 6] == "_")
        ):
            positions.append(i)
        i += 1
    return positions


# Every top-level return the script may hold, by prefix, with how many of each.
_ALLOWED_RETURNS = {
    # coordination delivery
    "return { ...result, recipients, delivery_receipt:": 1,
    "return { ...result, recipients, delivery_pending:": 1,
    "return { ...result, recipients, halted_by:": 1,
    "return { ...result, halted_by:": 1,
    # coordination halt route
    "return { run_id: _runId, delivery_route: _gate.halt.route,": 1,
    "return { stage_pending:": 1,
    "return { cancelled: true,": 1,
    # hand-off to a chained script
    "return (_chained !== null": 1,
    # terminal
    "return { arm:": 1,
}


def test_m_plus_script_returns_only_at_the_allowlisted_exits_and_the_terminal_one(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _m_plus_script(monkeypatch)
    found = _top_level_returns(script)
    seen: Counter[str] = Counter()
    for p in found:
        seen[next((prefix for prefix in _ALLOWED_RETURNS if script.startswith(prefix, p)), script[p : p + 80])] += 1
    assert seen == _ALLOWED_RETURNS
    assert script[found[-1] :].startswith("return { arm:")


def test_m_plus_prep_is_one_review_prep_call_and_the_no_op_exit_is_still_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _m_plus_script(monkeypatch)
    assert "review.prep" in script and "review.partition_slices" not in script
    assert "freeze-review-diff" not in script
    assert "return { halted: 'no-op'," not in script
    assert "_halted = { halted: 'no-op'," in script


def test_prep_busy_and_review_missing_exits_assign_halted_and_skip_the_prep_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _m_plus_script(monkeypatch)
    assert "return { halted:" not in script
    for halt in (PREP_BUSY_HALT, PREP_MALFORMED_HALT, REVIEW_MISSING_HALT):
        assert f"_halted = {{ halted: '{halt}'" in script
    assert "if (!_halted) _reviewPrep = (() => {" in script
    assert "if (!_halted && _waveRaw.some(" in script


def test_drifted_prep_busy_exit_refuses_composition() -> None:
    blocks = [
        "return { halted: 'no-op', wave: null, integration: null }; }\n" + _REVIEW_SLICES_GUARD
    ]
    with pytest.raises(ask_compose.AskComposeRefused):
        ask_compose._single_exit_review(blocks)


def test_the_live_review_prep_block_is_rewritten_and_a_block_missing_a_halt_exit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = ask_compose._single_exit_review

    def spy(blocks) -> str:
        seen.append(blocks[0])
        return real(blocks)

    monkeypatch.setattr(ask_compose, "_single_exit_review", spy)
    _m_plus_script(monkeypatch)
    live = seen[0]
    assert "return { halted:" in live
    drifted = live.replace(f"return {{ halted: '{PREP_BUSY_HALT}'", "// gone")
    with pytest.raises(ask_compose.AskComposeRefused):
        real([drifted])
    rejected = f"return {{ halted: '{REVIEW_REJECTED_HALT}'"
    assert live.count(rejected) == 1
    with pytest.raises(ask_compose.AskComposeRefused):
        real([live.replace(rejected, "// gone")])
    assert f"_halted = {{ halted: '{REVIEW_REJECTED_HALT}'" in real([live])


def test_m_plus_script_validates_with_zero_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    findings = run_checks(_m_plus_script(monkeypatch))
    assert [f for f in findings if f.severity is Severity.ERROR] == []


def _merge_and_guard_fragment(script: str) -> str:
    start = script.index("  if (!_halted) _reviewPrep = (() => {")
    end_marker = "_halted = { halted: _prepHead"
    end = script.index("\n", script.index(end_marker, start))
    return script[start:end]


def test_ask_no_slices_guard_is_array_guarded_and_follows_the_slice_id_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    fragment = _merge_and_guard_fragment(_m_plus_script(monkeypatch))
    rebuild = fragment.index("id.split('+')")
    guard = fragment.index("if (!_halted && (!_reviewPrep ||")
    assert rebuild < guard
    guard_line = fragment[guard:]
    assert "Array.isArray(_reviewPrep.slices)" in guard_line
    assert "(_reviewPrep.slices ?? [])" not in guard_line


def test_single_exit_gates_the_later_review_blocks_on_an_already_delivered_close(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _m_plus_script(monkeypatch)
    assert "if (!_halted && !_alreadyDelivered) {" in script
    assert "await _alreadyDeliveredClose()" in script


_DOCS_ONLY_PATHS = ["docs/plans/p.evidence.yaml"]
_PRODUCT_PATHS = ["docs/plans/p.evidence.yaml", "pkg/mod.py"]
_NO_PRODUCT_REPLIES = {
    "null relay reply": [],
    "degraded reply": [{"verdict": None, "basis": "", "error": None, "product_files": 0, "slices": [], "excluded": []}],
    "errored reply": [{"verdict": None, "basis": "", "error": "freeze failed", "product_files": 0, "slices": []}],
}
_ZERO_FILE_REPLY = [{"verdict": None, "basis": "worktree", "error": None, "product_files": 0, "slices": [], "foreign_claims": []}]
