"""The plan-path script pipelines review and awaits the original Verify invocations."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.pathspec import terminal_test_scope
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.ops.review_mint.post_exec_tail import group_slice_prefix

pytestmark = pytest.mark.complete

_PAST_FORMER_WINDOW_S = 301

_ROOT = Path(__file__).resolve().parents[4]
_GOLDEN = _ROOT / "coordinator_core" / "benchmarks" / "fixtures" / "emit_full_path_plan.expected.script.mjs"
_BARRIER = "await Promise.all(Object.values(_rows));"
_WAKE_DIGEST_SCHEMA = _ROOT / "coordinator_core" / "contract" / "wake-digest.schema.json"

_SERIAL_TAIL = (
    "  const _rows = {};\n  _rows['C1'] = _runRow('C1');\n  " + _BARRIER + "\n"
    "  phase('Review prep');\n  phase('Review wave');\n  phase('Review re-verify');\n  phase('Verify');\n"
    "  if (!_halted) {\n  phase('Verify');\n  const _verifyReply = await agent('verify');\n  }\n"
)


def _golden() -> str:
    return _GOLDEN.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _waits(text: str, rows: str) -> list[list[str]]:
    return [
        re.findall(rf"{re.escape(rows)}\['([^']+)'\]", m.group(1))
        for m in re.finditer(r"[\w$]+\[\d+\] = \(async \(\) => \{ await Promise\.all\(\[(.*?)\]\)\.catch", text)
    ]


def _ac1(text: str) -> None:
    """The reference script is minified, so each binding is found by its shape, not its name."""
    found = re.search(r"await Promise\.all\(Object\.values\(([\w$]+)\)\);", text)
    assert found, "no all-rows barrier"
    barrier, rows = found.start(), found.group(1)
    launches = [m.start() for m in re.finditer(r"[\w$]+\[\d+\] = \(async \(\) => \{ await Promise\.all\(\[", text)]
    assert launches and all(at < barrier for at in launches), "a review group launches after the all-rows barrier"
    every_row = set(re.findall(rf"{re.escape(rows)}\['([^']+)'\] = ", text))
    waits = _waits(text, rows)
    assert len(waits) == len(launches)
    assert all(w and set(w) <= every_row for w in waits), "a group awaits a row no launch declares"
    assert text.index("phase('Review prep')") > barrier


def _ac2(text: str) -> None:
    judge = text.index("phase('Verify')")
    verify = re.match(r"phase\('Verify'\);\s*([\w$]+) = await ([\w$]+);", text[judge:])
    assert verify, "Verify does not open by awaiting the test run already launched"
    result, run = verify.groups()
    launch = re.search(rf"let {re.escape(run)} = null;", text)
    assert launch, "the test run is not declared ahead of its launch"
    assert launch.start() < text.index("phase('Review prep')") < text.index("phase('Review wave')")
    reverify = text.index("phase('Review re-verify')")
    assert reverify < judge
    review = re.search(r"([\w$]+) = [\w$]+ \? null : await [\w$]+\(\);", text[reverify:judge])
    assert review, "the re-verify result is not bound before Verify"
    block = text[judge:]
    assert f"JSON.stringify({result})" in block and f"JSON.stringify({review.group(1)})" in block


def _ac3(text: str) -> None:
    assert "verify budget exceeded" not in text
    assert "_falsifierResult = await _judgeCall;" in text
    guard = text.index("  if (!_halted) {\n  phase('Verify');")
    assert text.index("_testResult = await _verifyTestRun;") > guard
    assert "_testResult = await _verifyTestRun;" not in text[:guard]
    assert text.index("    _verifyTestRun = ") > text.index("let _verifyTestRun = null;\n  if (!_halted) {")


def test_the_golden_pipelines_review_and_overlaps_verify():
    text = _golden()
    _ac1(text)
    _ac2(text)


def test_fresh_compose_awaits_verify_agents_without_an_observer_deadline():
    _ac3(_compose())


@pytest.mark.parametrize("check", [_ac1, _ac2])
def test_each_assertion_reads_red_on_the_serial_tail(check):
    with pytest.raises((AssertionError, ValueError)):
        check(_SERIAL_TAIL)


def test_the_orphan_record_adds_no_wake_digest_key():
    schema = json.loads(_WAKE_DIGEST_SCHEMA.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False and schema["properties"]["tests"]["additionalProperties"] is False
    assert "orphan" not in _WAKE_DIGEST_SCHEMA.read_text(encoding="utf-8").lower()


def _row(row_id: str, writes: list[str], depends_on: list[str] | None = None) -> WaveRow:
    return WaveRow(
        id=row_id, title=f"title-{row_id}", surface="dispatch_emit", writes=writes, reads=[],
        depends_on=depends_on or [], agent_type=None, agent_model=None,
    )


_SHARED = "coordinator_core/ops/dispatch_emit/wave_map.py"
_OTHER = "coordinator_core/ops/dispatch_emit/pathspec.py"
_WAVES = [
    [_row("C1", [_SHARED])],
    [_row("C2", [_OTHER], ["C1"])],
    [_row("C3", [_SHARED], ["C2"])],
]


def _compose(waves=_WAVES, plan_path="docs/plans/p.md", **kwargs) -> str:
    from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _v5_fragment

    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {
            "kind": "judge",
            "agents": [{"agentType": "coordinator:exit-criterion-judge", "model": "sonnet", "effort": "low", "schema": "judge-result"}],
        }
    )
    return emit.compose_script(
        waves, name="wf", description="d", review_roster_fragment=fragment,
        review_stage_schemas={**_STAGE_SCHEMAS, "judge-result": {"type": "object"}},
        plan_path=plan_path, run_base_sha="a" * 40, repo_root=_ROOT, session_id="9d860631-c114-462a-a6ee-f685cc671ced",
        **kwargs,
    )


def test_a_group_whose_file_a_later_wave_rewrites_waits_for_that_row():
    text = _compose()
    _ac1(text)
    first, second, third = _waits(text, "_rows")
    assert first == ["C1", "C3"]
    assert second == ["C2"] and "C3" in third


def test_the_surface_no_row_declares_goes_to_the_last_group_which_waits_for_every_row():
    text = _compose()
    first, second, third = _waits(text, "_rows")
    assert sorted(third) == ["C1", "C2", "C3"]
    found = [m.group(1) for m in re.finditer(r'"slice_prefix":"[^"]+","paths":(\[[^\]]*\])', text)]
    paths = [json.loads(p) for p in found if "<" not in p]
    assert _SHARED in paths[0] and not any(p.endswith("pathspec.py") for p in paths[0])
    assert len(paths[2]) > 1


def test_the_groups_block_follows_the_row_launches_and_precedes_the_barrier():
    text = _compose()
    assert text.rindex("_rows['C3'] = _runRow(") < text.index("phase('Review groups')") < text.index(_BARRIER)
    assert "Review groups" in text.split("phases: [", 1)[1].split("]", 1)[0]


def test_reverify_names_a_call_per_group_prefix_and_the_main_prefix_and_reverts_each_with_one_failing_set():
    text = _compose()
    block = text[text.index("phase('Review re-verify')") : text.index("phase('Verify')")]
    block = block[block.index("Re-verify the edits") :]
    key = "9d860631-p"
    for i in range(3):
        assert f'"slice_prefix":"{group_slice_prefix(key, i, "a" * 40)}"' in block
    assert "for EVERY prefix" in block and "<all failing node ids>" in block
    assert "owns" not in block and "unattributed only when every prefix reports it so" in block
    assert block.count("review.reverify") >= 4


def test_two_plans_emitted_in_one_session_mint_disjoint_group_slice_ids_carrying_their_stems():
    def prefixes(plan_path: str) -> set[str]:
        text = _compose(plan_path=plan_path)
        return set(re.findall(r'"slice_prefix":"([^"]+)"', text))

    first = {p for p in prefixes("docs/plans/alpha plan.md") if ".g" in p}
    second = {p for p in prefixes("docs/plans/beta.md") if ".g" in p}
    assert first and second and first.isdisjoint(second)
    assert all("alpha-plan" in p for p in first) and all("beta" in p for p in second)
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in first | second)


def test_the_rerun_set_is_widened_and_the_verify_scope_is_unchanged():
    text = _compose()
    block = text[text.index("phase('Review re-verify')") : text.index("phase('Verify')")]
    mapped = terminal_test_scope([[_row("C1", [_SHARED])]], repo_root=_ROOT)
    assert mapped and f'"{_SHARED}": {json.dumps(mapped)}' in block
    scope = terminal_test_scope(_WAVES, repo_root=_ROOT)
    leg = text[text.index("Run the scoped test targets: [") :].split("]", 1)[0]
    assert all(target in leg for target in emit.collapse_test_scope(scope, _ROOT))


def test_a_serial_review_carries_the_verify_scope_into_the_host_test_leg_params():
    text = _compose(chatty=True)
    mapped = terminal_test_scope([[_row("C1", [_SHARED])]], repo_root=_ROOT)
    assert mapped and f'"verify_scope_targets": {{"{_SHARED}": {json.dumps(mapped)}' in text


def test_a_run_with_writes_under_or_chatty_keeps_the_serial_review():
    chatty = _compose(chatty=True)
    assert "phase('Review groups')" not in chatty and "Review groups" not in chatty.split("phases: [", 1)[1].split("]", 1)[0]
    assert "phase('Review prep')" in chatty


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    return node


def _run_tail(*, halted: str = "null", lose: str = "") -> dict:
    script = (
        "(async () => {\n"
        f"let _halted = {halted}; let _reviewReverify = null; let _testResult = null; let _falsifierResult = null;\n"
        "const calls = []; const logs = []; const log = (s) => logs.push(s); const phase = () => {};\n"
        "const pending = {}; let closed = false; let now = 0; const timers = new Map();\n"
        "const setTimeout = (fn, delay) => { const id = Symbol(); timers.set(id, [fn, now + delay]); return id; };\n"
        "const clearTimeout = (id) => timers.delete(id);\n"
        f"const advance = async () => {{ now += {1000 * _PAST_FORMER_WINDOW_S}; "
        "for (const [id, [fn, at]] of timers) if (at <= now) { timers.delete(id); fn(); } "
        "await new Promise(resolve => setImmediate(resolve)); };\n"
        "const agent = (p, o) => { calls.push(o.label); return new Promise((resolve, reject) => { "
        "pending[o.label] = { resolve, reject }; }); };\n"
        f"const lose = {json.dumps(lose)}; "
        "const reply = (label, result) => { if (lose === label) pending[label].reject(new Error('codex agent exited 1')); "
        "else pending[label].resolve(result); };\n"
        "const close = (async () => {\n"
        + emit._verify_test_launch_js("agent('t', { label: 'test:terminal' })")
        + "\n  if (!_halted) {\n"
        + emit._verify_judge_block_js(emit._never_stranding_criterion("agent('j', { label: 'judge' })"))
        + "\n  }\n"
        "closed = true; })();\n"
        "let testPending = false, judgePending = false;\n"
        "if (!_halted) {\n"
        "  await advance(); testPending = !closed && calls.length === 1;\n"
        "  reply('test:terminal', { status: 'pass', tests_run: 3, tests_failed: 0 });\n"
        "  await advance(); judgePending = !closed && calls.length === 2;\n"
        "  if (pending.judge) reply('judge', { status: 'met', differs_from_baseline: true });\n"
        "}\n"
        "await close;\n"
        "console.log(JSON.stringify({ calls, logs, testPending, judgePending, halted: _halted, "
        "test: _testResult, judge: _falsifierResult }));\n"
        "})();"
    )
    out = subprocess.run(
        [_node(), "-e", script], capture_output=True, text=True, check=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return json.loads(out)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_closeout_awaits_the_same_scoped_test_and_judge_past_the_old_budget():
    got = _run_tail()
    assert got["testPending"] and got["judgePending"]
    assert got["calls"] == ["test:terminal", "judge"]
    assert got["test"]["status"] == "pass" and got["test"]["tests_run"] == 3
    assert got["judge"]["status"] == "met"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_judge_harness_loss_is_indeterminate():
    got = _run_tail(lose="judge")
    assert got["test"]["status"] == "pass"
    assert got["judge"]["status"] == "indeterminate" and got["judge"]["differs_from_baseline"] is None
    assert got["judge"]["observation"] == "unjudged: harness-loss"
    assert "codex agent exited 1" in got["judge"]["reason"]


@pytest.mark.spawns_process
def test_scoped_test_harness_loss_is_reported_before_judging():
    got = _run_tail(lose="test:terminal")
    assert got["calls"] == ["test:terminal"]
    assert got["test"]["status"] == "error" and got["test"]["tests_run"] == 0
    assert "harness-loss" in got["test"]["summary"] and "codex agent exited 1" in got["test"]["summary"]
    assert got["test"]["summary"] in got["halted"]["detail"]
    assert got["judge"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_stop_rule_halt_before_launch_starts_no_verify_agent_and_binds_nothing():
    got = _run_tail(halted="'C2'")
    assert got["calls"] == [] and got["test"] is None and got["judge"] is None
