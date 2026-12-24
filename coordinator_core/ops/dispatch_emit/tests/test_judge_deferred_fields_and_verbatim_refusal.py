"""A judge `deferred` item lacking its three fields is re-asked once, and a judge `deferred` on a pm_verbatims row is refused."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import (
    _LEDGER_CHECK_SCHEMA,
    UNMET_ROWS_DETAIL_JS,
    VERIFY_EMPTY_RETRY_JS,
    VERIFY_OWED_IDS_JS,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_verify_leg_empty_retry import (
    _SIZING,
    _halt_region,
    _script,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.usefixtures("readable_compose")

_FIELDS = {"deferred_by": "apm", "deferral_reason": "waits on run 7", "blocking_run_ids": ["run-7"]}


def _drive(monkeypatch: pytest.MonkeyPatch, verdicts: list, ledger_ids: list, pm_verbatim_ids: list) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    region = _halt_region(_script(monkeypatch))
    source = (
        "let _halted = null; let _ledger = null; let _verify = null; let _calls = 0; const _logs = [];\n"
        f"const log = (m) => _logs.push(m); const _runId = 'r1'; const _sizingRel = {_SIZING!r}; const _planRel = 'docs/plans/p.md';\n"
        f"const _manifest = {json.dumps({'ledger_item_ids': ledger_ids, 'withheld_ids': []})};\n"
        "const _gate = {}; const _verifyLateIds = []; const _lateIds = []; const _recoveryWithheld = [];\n"
        "const _blockedChunks = []; const _incompleteChunks = []; const _lateUnplanned = []; const _ledgerSc = null;\n"
        "const _ledgerBlocking = (l) => (l?.items ?? []).filter((i) => i && i.status === 'not_met');\n"
        f"const _pmVerbatimIds = {json.dumps(pm_verbatim_ids)};\n"
        f"const _verdicts = {json.dumps(verdicts)};\n"
        "let _vMissing = ''; const _asks = [];\n"
        "const _runVerify = async () => { _calls += 1; _asks.push(_vMissing); "
        "_verify = JSON.parse(JSON.stringify(_verdicts[Math.min(_calls - 1, _verdicts.length - 1)])); return _verify; };\n"
        + VERIFY_OWED_IDS_JS
        + "\nconst _reqText = {};\nconst _sandboxDischarge = {};\n"
        + UNMET_ROWS_DETAIL_JS
        + "\n(async () => {\n"
        "_verify = await _runVerify();\n"
        + VERIFY_EMPTY_RETRY_JS
        + "\n_ledger = (_verify && Array.isArray(_verify.items)) ? { all_of_pm_ask: false, items: _verify.items, conflicts: [] } : null;\n"
        + region
        + "\nconsole.log(JSON.stringify({ halted: _halted, calls: _calls, ledger: _ledger, asks: _asks }));\n"
        "})();\n"
    )
    proc = subprocess.run(
        [node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _deferred_branch() -> dict:
    return _LEDGER_CHECK_SCHEMA["properties"]["items"]["items"]["allOf"][0]


def test_schema_requires_the_three_fields_when_status_is_deferred() -> None:
    item = _LEDGER_CHECK_SCHEMA["properties"]["items"]["items"]
    for key in _FIELDS:
        assert key in item["properties"]
    branch = _deferred_branch()
    assert branch["if"]["properties"]["status"] == {"const": "deferred"}
    assert set(branch["then"]["required"]) == set(_FIELDS)
    assert "deferred" in item["properties"]["status"]["enum"]
    assert item["required"] == ["id", "status"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_deferred_without_the_fields_is_re_asked_once_not_committed(monkeypatch: pytest.MonkeyPatch) -> None:
    bare = {"items": [{"id": "R1", "status": "deferred"}]}
    good = {"items": [{"id": "R1", "status": "deferred", **_FIELDS}]}
    out = _drive(monkeypatch, [bare, good], ["R1"], [])
    assert out["calls"] == 2
    assert "R1" in out["asks"][1] and "deferred_by" in out["asks"][1]
    assert out["ledger"]["items"][0]["status"] == "deferred"
    assert out["halted"] is None or "deferred without" not in json.dumps(out["halted"])


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_deferred_still_missing_fields_after_the_re_ask_becomes_not_met_never_deferred(monkeypatch: pytest.MonkeyPatch) -> None:
    bare = {"items": [{"id": "R1", "status": "deferred", "deferred_by": "apm"}]}
    out = _drive(monkeypatch, [bare], ["R1"], [])
    assert out["calls"] == 2
    assert out["ledger"]["items"][0]["status"] == "not_met"
    assert "deferral_reason" in out["ledger"]["items"][0]["evidence"]
    assert "deferred" not in {i["status"] for i in out["ledger"]["items"]}


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_deferred_with_the_fields_passes_untouched_on_a_non_verbatim_row(monkeypatch: pytest.MonkeyPatch) -> None:
    good = {"items": [{"id": "R1", "status": "deferred", **_FIELDS}]}
    out = _drive(monkeypatch, [good], ["R1"], ["R9"])
    assert out["calls"] == 1
    assert out["ledger"]["items"][0]["status"] == "deferred"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_deferred_on_a_pm_verbatims_row_is_refused_at_the_judge_with_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    full = {"items": [{"id": "R1", "status": "deferred", **_FIELDS}]}
    out = _drive(monkeypatch, [full], ["R1"], ["R1"])
    assert out["calls"] == 2
    assert "pm_verbatims" in out["asks"][1]
    item = out["ledger"]["items"][0]
    assert item["status"] == "not_met"
    assert "pm_verbatims" in item["evidence"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_met_and_not_met_on_a_pm_verbatims_row_are_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _drive(monkeypatch, [{"items": [{"id": "R1", "status": "met", "evidence": "x"}]}], ["R1"], ["R1"])
    assert out["calls"] == 1
    assert out["ledger"]["items"][0]["status"] == "met"


def test_emitted_script_declares_the_verbatim_ids_before_the_first_judge_guard_call(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    declared = script.index("const _pmVerbatimIds =")
    first_guard = min(i for i in (script.find("_vEmptyRetry()"), script.find("_vBad()")) if i >= 0)
    assert declared < first_guard
