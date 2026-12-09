"""A co_tenant halt names every claimant run with its state and routes to `dispatch.land_run` closure_of."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import (
    ask_compose,
    co_tenant_owner,
    halted_withheld_index,
    own_edit_journal,
    test_reach,
)
from coordinator_core.ops.dispatch_emit.ask_compose import _test_verdict_empty_halt_js
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

ME = "ask-20261121T100000-aaaaaa"
HELD_A = "ask-20261121T102000-cccccc"
HELD_B = "ask-20261121T103000-dddddd"
PARKED = "ask-20261121T104000-eeeeee"
MY_SOURCE = "coordinator_core/ops/dispatch_emit/x.py"
SUPPLIER = "diagnostics/module_pico_proof.py"
TRACKED_PEER = "coordinator_core/ops/dispatch_emit/engine_member_signature.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(test_reach, "_tracked", lambda _root: frozenset({MY_SOURCE, TRACKED_PEER}))
    return root


def _claim(repo: Path, run_id: str, claims, *, halted: bool = True) -> None:
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    if halted:
        (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    for path in claims:
        own_edit_journal.append(rd, path, "write", "", "x = 1\n", run_id=run_id)
    if halted:
        halted_withheld_index.add_run(repo, run_id, list(claims), sizing_rel="state/sizings/2026-11/p-cccccc.yaml")


def _exc(peer: str) -> SimpleNamespace:
    return SimpleNamespace(importer=MY_SOURCE, peer=peer, symbol="module_pico_proof", module="diagnostics.module_pico_proof", missing="module")


def test_untracked_supplier_resolve_names_every_claimant_and_the_closure_remedy(repo) -> None:
    _claim(repo, HELD_A, [SUPPLIER])
    _claim(repo, HELD_B, [SUPPLIER])
    resolved = co_tenant_owner.resolve(repo, ME, _exc(SUPPLIER))
    assert resolved["cause"] == "foreign_untracked_parked"
    assert {c["run_id"] for c in resolved["claimants"]} == {HELD_A, HELD_B}
    assert {c["state"] for c in resolved["claimants"]} == {"held"}
    assert sorted(resolved["peer_runs"]) == [HELD_A, HELD_B]
    assert resolved["remedy"] == co_tenant_owner.closure_remedy(ME)


def test_a_claimant_with_no_halt_marker_is_parked_not_held(repo) -> None:
    _claim(repo, PARKED, [SUPPLIER], halted=False)
    assert co_tenant_owner.claimant_states(repo, [PARKED]) == [{"run_id": PARKED, "state": "parked"}]


def test_tracked_peer_path_claimed_by_non_live_runs_names_them_and_still_halts_typed(repo) -> None:
    _claim(repo, HELD_A, [TRACKED_PEER])
    resolved = co_tenant_owner.resolve(repo, ME, _exc(TRACKED_PEER))
    assert resolved["cause"] == co_tenant_owner.CAUSE_TYPED
    assert [c["run_id"] for c in resolved["claimants"]] == [HELD_A]
    assert resolved["remedy"] == co_tenant_owner.closure_remedy(ME)


def test_a_path_nobody_claims_keeps_the_bare_typed_halt(repo) -> None:
    resolved = co_tenant_owner.resolve(repo, ME, _exc(TRACKED_PEER))
    assert resolved["cause"] == co_tenant_owner.CAUSE_TYPED
    assert "claimants" not in resolved and "remedy" not in resolved


_PROGRAM = """
const _TEST_GUARD = true;
let _halted = null, _runId = %s, _testResult = %s;
let _reviewReverify = null;
%s
console.log(JSON.stringify(_halted));
"""


@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_composed_halt_names_claimant_runs_and_the_closure_call_never_no_live_run_holds() -> None:
    remedy = co_tenant_owner.closure_remedy(ME)
    co_tenant = json.dumps({
        "owner": None, "module": "diagnostics.module_pico_proof", "symbol": "module_pico_proof", "importer": "a.py",
        "claimants": [{"run_id": HELD_A, "state": "held"}, {"run_id": PARKED, "state": "parked"}], "remedy": remedy,
    })
    verdict = f"{{ status: 'error', sidecar_path: 'a.md', tests_run: 0, zero_run_cause: 'co_tenant_dependency', co_tenant: {co_tenant} }}"
    decl = f"const {ask_compose._TEST_RAN_FN} = () => {ask_compose._TEST_RAN_JS};\n"
    body = decl + _test_verdict_empty_halt_js("state/sizings/x.yaml").replace("TEST_GUARD", "_TEST_GUARD")
    out = subprocess.run(
        [shutil.which("node"), "-"], input=_PROGRAM % (json.dumps(ME), verdict, body),
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()
    halted = json.loads(out)
    assert halted["halted"] == "co_tenant_dependency"
    assert f"{HELD_A} (held)" in halted["detail"] and f"{PARKED} (parked)" in halted["detail"]
    assert "no live run holds" not in halted["detail"] + halted["next_action"]
    assert "closure_of" in halted["next_action"] and remedy in halted["next_action"]
