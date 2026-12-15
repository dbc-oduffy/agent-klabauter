"""
coordinator_core.ops.tests.test_group_em_slot_grant_op -- tests for "groupem.slot_grant" and
"groupem.slot_check" (registration, issue refused for a non-holder, check reads one path).
"""

from __future__ import annotations

import dataclasses

from coordinator_core import ipc
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.group_em import nomination, slot_grant
from coordinator_core.group_em.suite_grant import IssueResult
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops import _registry_map
from coordinator_core.ops import group_em_slot_grant as op
from pathlib import Path
import pytest


def test_registration_quad() -> None:
    for key, cls in (
        ("groupem.slot_grant", OpClass.MUTATING),
        ("groupem.slot_check", OpClass.MUTATING),
    ):
        assert ipc._REGISTRY.get(key) is not None
        assert _registry_map.OP_MODULE_MAP[key] == "coordinator_core.ops.group_em_slot_grant"
        assert OP_KEY_SCOPE[key] == "none"
        assert OP_CLASSIFICATION[key] is cls


def test_issue_refused_for_non_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(slot_grant.core, "resolve_session_id", lambda: "imposter")
    monkeypatch.setattr(
        nomination, "box_holder", lambda directory=None, now=None: {"session_id": "gem", "live": True}
    )
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go"}
    )
    assert out["ok"] is False and out["record"] is None
    assert not list(tmp_path.rglob("*.json"))


def test_revoke_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        slot_grant, "revoke_slot_grant", lambda g, r: calls.append((g, r)) or IssueResult(True, "absent", None)
    )
    out = op._groupem_slot_grant({"action": "revoke", "grantee": "s1", "run": "r1"})
    assert out == {"ok": True, "reason": "absent", "record": None}
    assert calls == [("s1", "r1")]


def test_check_reads_one_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(
        slot_grant, "check_slot_grant", lambda sid, run: seen.append((sid, run)) or (True, {"run": run})
    )
    out = op._groupem_slot_check({"session_id": "s1", "run": "r1"})
    assert out == {"granted": True, "record": {"run": "r1"}, "admitted": True, "basis": "grant", "prior_teardown": []}
    assert seen == [("s1", "r1")]


def _vacant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fits: bool = True) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(nomination, "box_holder", lambda directory=None, now=None: None)
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None: None)
    monkeypatch.setattr(
        slot_grant, "_measure_capacity",
        lambda peak: (fits, 8192.0, "" if fits else "capacity: 4096 MB does not fit measured headroom 10 MB"))


def test_check_on_a_vacant_seat_is_ungranted_but_admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _vacant(tmp_path, monkeypatch)
    out = op._groupem_slot_check({"session_id": "s1", "run": "r1"})
    assert (out["granted"], out["admitted"], out["basis"]) == (False, True, "vacant_seat")
    record = out["record"]
    assert record["kind"] == slot_grant.CAPACITY_KIND and record["headroom_mb"] == 8192.0
    assert record["fifo_position"] == 1 and "signature" not in record


def test_check_on_a_vacant_seat_that_does_not_fit_is_a_wait_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _vacant(tmp_path, monkeypatch, fits=False)
    out = op._groupem_slot_check({"session_id": "s1", "run": "r1"})
    assert (out["admitted"], out["basis"]) == (False, "vacant_seat") and "capacity" in out["reason"]


@pytest.mark.parametrize("run", ["agent-klabauter-run-1", "doe-run-1"])
def test_each_repo_owners_run_admits_on_a_vacant_seat_and_a_live_holder_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str
) -> None:
    _vacant(tmp_path, monkeypatch)
    vacant = op._groupem_slot_check({"session_id": "s1", "run": run})
    assert (vacant["admitted"], vacant["basis"]) == (True, "vacant_seat")
    monkeypatch.setattr(
        nomination, "box_holder", lambda directory=None, now=None: {"session_id": "gem", "live": True}
    )
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None: {"session_id": "gem"})
    held = op._groupem_slot_check({"session_id": "s1", "run": run})
    assert held == {"granted": False, "record": None, "admitted": False, "basis": "ungranted", "prior_teardown": []}


@dataclasses.dataclass(frozen=True)
class _Verdict:
    admit: bool
    avail_ok: bool = True

    @property
    def hold_reason(self) -> str:
        return "" if self.admit else "HOLD memory"


def test_amend_refused_for_non_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(slot_grant.core, "resolve_session_id", lambda: "imposter")
    monkeypatch.setattr(
        nomination, "box_holder", lambda directory=None, now=None: {"session_id": "gem", "live": True}
    )
    out = op._groupem_slot_grant({"action": "amend", "grantee": "s1", "run": "r1", "note": "n"})
    assert out["ok"] is False and out["record"] is None
    assert not list(tmp_path.rglob("*.json"))


def _fit_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fit) -> list:
    """An issuing holder, a live grantee, and ``fit`` standing in for ``grant_fit``; returns the issue calls."""
    from types import SimpleNamespace

    from coordinator_core.bash_guards import _heavy_command_class as hcc

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(slot_grant, "_resolve_grantee", lambda grantee: (grantee, None))
    host = SimpleNamespace(
        read_memory_status=lambda: SimpleNamespace(commit_limit=1), admission_file=lambda: tmp_path / "a.jsonl",
        grant_fit=fit,
    )
    monkeypatch.setattr(hcc, "_load_box_memory_host", lambda: host)
    issued: list = []
    monkeypatch.setattr(
        slot_grant, "issue_slot_grant",
        lambda *a, **kw: issued.append(a) or IssueResult(True, "issued", {"run": a[1]}),
    )
    return issued


def test_issue_that_does_not_fit_is_refused_before_any_grant_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(False))
    out = op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go"})
    assert out["ok"] is False and out["reason"] == "does-not-fit"
    assert out["fit"]["admit"] is False and out["fit"]["hold_reason"] == "HOLD memory"
    assert issued == []


def test_issue_that_fits_calls_the_shared_fit_with_grantee_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list = []

    def fit(path, peak_mb, status, **kw):
        seen.append((peak_mb, kw["session_id"], kw["run"]))
        return _Verdict(True)

    issued = _fit_world(tmp_path, monkeypatch, fit)
    out = op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go"})
    assert out["ok"] is True and len(issued) == 1
    assert seen == [(4096, "s1", "r1")]


def test_a_raising_fit_lookup_is_reported_and_writes_no_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a, **kw):
        raise RuntimeError("no counters")

    issued = _fit_world(tmp_path, monkeypatch, boom)
    out = op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go"})
    assert "RuntimeError: no counters" in out["error"] and issued == []


def test_an_invalid_peak_skips_the_fit_and_reaches_issue_slot_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = _fit_world(tmp_path, monkeypatch, lambda *a, **kw: pytest.fail("fit must not run"))
    op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": -5, "note": "go"})
    assert len(issued) == 1


def test_box_id_is_forwarded_and_a_local_box_id_keeps_the_local_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list = []

    def fit(path, peak_mb, status, **kw):
        seen.append(peak_mb)
        return _Verdict(True)

    kws: list = []
    _fit_world(tmp_path, monkeypatch, fit)
    monkeypatch.setattr(
        slot_grant, "issue_slot_grant",
        lambda *a, **kw: kws.append(kw) or IssueResult(True, "issued", {"run": a[1]}),
    )
    local = op.box_registry.local_box_id()
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go", "box_id": local}
    )
    assert out["ok"] is True and kws[0]["box_id"] == local and seen == [4096]


def test_a_remote_box_id_is_forwarded_and_skips_the_local_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kws: list = []
    _fit_world(tmp_path, monkeypatch, lambda *a, **kw: pytest.fail("local fit must not run"))
    monkeypatch.setattr(
        slot_grant, "issue_slot_grant",
        lambda *a, **kw: kws.append(kw) or IssueResult(True, "issued", {"run": a[1]}),
    )
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go", "box_id": "box-remote00"}
    )
    assert out["ok"] is True and kws[0]["box_id"] == "box-remote00"


def test_an_unknown_box_id_reply_carries_the_name_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 4096, "note": "go", "box_id": "box-nope0000"}
    )
    assert out["ok"] is False and out["reason"] == "UNKNOWN_BOX: box-nope0000"
    assert not list(tmp_path.rglob("*.json"))


def test_a_non_str_box_id_is_an_error() -> None:
    out = op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "box_id": 7})
    assert "error" in out


def _amend_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fit, old_peak: float) -> list:
    _fit_world(tmp_path, monkeypatch, fit)
    monkeypatch.setattr(slot_grant, "check_slot_grant", lambda sid, run: (True, {"declared_peak_mb": old_peak}))
    calls: list = []
    monkeypatch.setattr(
        slot_grant, "amend_slot_grant",
        lambda *a, **kw: calls.append((a, kw)) or IssueResult(True, "amended", {"run": a[1]}),
    )
    return calls


def test_amend_without_a_rising_peak_skips_the_fit_and_forwards_run_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _amend_world(tmp_path, monkeypatch, lambda *a, **kw: pytest.fail("fit must not run"), 4096)
    out = op._groupem_slot_grant(
        {"action": "amend", "grantee": "s1", "run": "r1", "run_prefix": "r", "run_set": ["r2"],
         "ttl_minutes": 90, "declared_peak_mb": 2048}
    )
    assert out == {"ok": True, "reason": "amended", "record": {"run": "r1"}}
    assert calls[0][1]["run_prefix"] == "r" and calls[0][1]["run_set"] == ["r2"]
    assert calls[0][1]["ttl_minutes"] == 90 and "test_slot" not in calls[0][1]


def test_amend_rising_peak_non_fit_is_refused_and_fit_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _amend_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(False), 1024)
    out = op._groupem_slot_grant({"action": "amend", "grantee": "s1", "run": "r1", "declared_peak_mb": 4096})
    assert out["ok"] is False and out["reason"] == "does-not-fit" and calls == []


def test_amend_rising_peak_that_fits_is_amended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _amend_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True), 1024)
    out = op._groupem_slot_grant({"action": "amend", "grantee": "s1", "run": "r1", "declared_peak_mb": 4096})
    assert out["ok"] is True and calls[0][1]["declared_peak_mb"] == 4096


def test_issue_forwards_run_prefix_and_run_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kws: list = []
    _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True))
    monkeypatch.setattr(
        slot_grant, "issue_slot_grant",
        lambda *a, **kw: kws.append(kw) or IssueResult(True, "issued", {"run": a[1]}),
    )
    op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "run_prefix": "p", "run_set": ["a"]}
    )
    assert kws[0]["run_prefix"] == "p" and kws[0]["run_set"] == ["a"]


def _gpu_sample(monkeypatch: pytest.MonkeyPatch, gpus: list) -> None:
    from coordinator_core.group_em import capacity_probe

    monkeypatch.setattr(capacity_probe, "sample", lambda *a, **kw: {"box_id": "b", "gpus": gpus})


def test_issue_forwards_declared_vram_mb_and_unknown_keys_are_listed_as_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kws: list = []
    _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True))
    _gpu_sample(monkeypatch, [])
    monkeypatch.setattr(
        slot_grant, "issue_slot_grant",
        lambda *a, **kw: kws.append(kw) or IssueResult(True, "issued", {"run": a[1]}),
    )
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "declared_vram_mb": 10240,
         "zeta": 1, "alpha": 2}
    )
    assert out["ok"] is True and kws[0]["declared_vram_mb"] == 10240
    assert out["ignored"] == ["alpha", "zeta"]


def test_a_call_with_only_accepted_keys_carries_no_ignored_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True))
    out = op._groupem_slot_grant({"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n"})
    assert out["ok"] is True and "ignored" not in out


def test_an_unknown_key_is_listed_even_on_an_error_reply() -> None:
    out = op._groupem_slot_grant({"action": "amend", "grantee": "no-such-session", "run": "vram-probe", "bogus_key": 1})
    assert out["ignored"] == ["bogus_key"] and ("error" in out or out.get("ok") is False)


def test_vram_above_the_freest_gpu_is_refused_and_writes_no_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True))
    _gpu_sample(monkeypatch, [
        {"index": 0, "vram_total_mib": 24000, "vram_used_mib": 20000},
        {"index": 1, "vram_total_mib": 16000, "vram_used_mib": 4000},
    ])
    out = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "declared_vram_mb": 12001}
    )
    assert out["ok"] is False and out["reason"] == "does-not-fit"
    assert out["fit"]["free_vram_mib"] == 12000 and out["fit"]["gpu_index"] == 1 and issued == []
    fits = op._groupem_slot_grant(
        {"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "declared_vram_mb": 12000}
    )
    assert fits["ok"] is True and len(issued) == 1


def test_vram_check_is_skipped_without_gpu_rows_and_for_a_remote_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = _fit_world(tmp_path, monkeypatch, lambda *a, report=None, **kw: _Verdict(True))
    _gpu_sample(monkeypatch, [])
    body = {"grantee": "s1", "run": "r1", "declared_peak_mb": 1, "note": "n", "declared_vram_mb": 10**6}
    assert op._groupem_slot_grant(body)["ok"] is True
    _gpu_sample(monkeypatch, [{"index": 0, "vram_total_mib": 100, "vram_used_mib": 0}])
    monkeypatch.setattr(op, "_fit_refusal", lambda *a: None)
    assert op._groupem_slot_grant({**body, "box_id": "box-remote00"})["ok"] is True
    assert len(issued) == 2


def test_amend_forwards_declared_vram_mb_and_fits_only_a_rising_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _amend_world(tmp_path, monkeypatch, lambda *a, **kw: pytest.fail("memory fit must not run"), 4096)
    _gpu_sample(monkeypatch, [{"index": 0, "vram_total_mib": 16000, "vram_used_mib": 0}])
    monkeypatch.setattr(
        slot_grant, "check_slot_grant", lambda sid, run: (True, {"declared_peak_mb": 4096, "declared_vram_mb": 8000})
    )
    low = op._groupem_slot_grant(
        {"action": "amend", "grantee": "s1", "run": "r1", "declared_vram_mb": 4000}
    )
    assert low["ok"] is True and calls[0][1]["declared_vram_mb"] == 4000
    rising = op._groupem_slot_grant(
        {"action": "amend", "grantee": "s1", "run": "r1", "declared_vram_mb": 20000}
    )
    assert rising["ok"] is False and rising["reason"] == "does-not-fit" and len(calls) == 1


def test_invalid_params_return_error() -> None:

    assert "error" in op._groupem_slot_grant({"grantee": "s1"})
    assert "error" in op._groupem_slot_grant({"action": "x", "grantee": "s1", "run": "r"})
    assert "error" in op._groupem_slot_check({"session_id": "s1"})


def test_check_reply_carries_the_reconciled_prior_teardown_and_still_admits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.group_em import prior_teardown

    _vacant(tmp_path, monkeypatch)
    seen = []
    flag = [{"run": "old", "reconciled": True, "reason": "pids_dead"}]
    monkeypatch.setattr(
        prior_teardown, "reconcile_prior_teardowns", lambda repo, run, **kw: seen.append((repo, run)) or flag
    )
    out = op._groupem_slot_check({"session_id": "s1", "run": "r1", "repo": "goalnet"})
    assert out["admitted"] is True and out["prior_teardown"] == flag
    assert seen == [("goalnet", "r1")]
    assert op._groupem_slot_check({"session_id": "s1", "run": "r1", "repo": "goalnet"})["prior_teardown"] == flag
