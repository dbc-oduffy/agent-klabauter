"""Pins for the single test-verdict writer."""
from __future__ import annotations

import pytest

from coordinator_core.completion_receipts.test_verdict import (
    RECORD_VERB,
    TestVerdictRefused,
    bind_sidecar,
    derive_verdict,
    record_test_verdict,
)
from pathlib import Path

SIDECAR = "---\nagent_type: coordinator:test-runner\nstatus: complete\ntarget_plan: null\n---\nbody\n"


def _res(**kw):
    base = {"status": "pass", "tests_run": 5, "tests_failed": 0, "sidecar_path": "sc.md"}
    base.update(kw)
    return base


def test_constants() -> None:
    assert RECORD_VERB == "test-verdict record"


@pytest.mark.parametrize("kw,want", [
    ({}, "pass"),
    ({"status": "fail", "tests_failed": 2}, "fail"),
    ({"status": "error", "tests_run": 0}, "errored"),
])
def test_derive_ok(kw, want) -> None:
    assert derive_verdict(_res(**kw)) == want


@pytest.mark.parametrize("kw", [
    {"tests_run": 0},
    {"status": "fail", "tests_failed": 0},
    {"status": "bogus"},
    {"tests_run": True},
    {"tests_run": "5"},
    {"tests_failed": -1},
    {"status": "pass", "tests_failed": 1},
])
def test_derive_refuses(kw) -> None:
    with pytest.raises(TestVerdictRefused):
        derive_verdict(_res(**kw))


def _write(tmp_path, text=SIDECAR, name: str = "sc.md"):
    p = tmp_path / name
    p.write_bytes(text.encode())
    return p


def test_record_writes_once(tmp_path: Path) -> None:
    p = _write(tmp_path)
    out = record_test_verdict(tmp_path, _res(), plan_path="docs/plans/x.md")
    assert out == p.resolve()
    t = p.read_text()
    assert "test_verdict: pass\n" in t and "run: 5\n" in t and "failed: 0\n" in t
    assert "target_plan: docs/plans/x.md" in t and "status: complete" in t
    assert t.endswith("---\nbody\n")
    before = p.read_bytes()
    with pytest.raises(TestVerdictRefused):
        record_test_verdict(tmp_path, _res())
    assert p.read_bytes() == before


def test_record_preserves_crlf(tmp_path: Path) -> None:
    p = _write(tmp_path, SIDECAR.replace("\n", "\r\n"))
    record_test_verdict(tmp_path, _res())
    b = p.read_bytes()
    assert b"\r\n" in b and b.replace(b"\r\n", b"").count(b"\n") == 0


def test_record_never_overwrites_bound_keys(tmp_path: Path) -> None:
    p = _write(tmp_path, SIDECAR.replace("target_plan: null", "target_plan: keep.md"))
    record_test_verdict(tmp_path, _res(), plan_path="other.md")
    assert "target_plan: keep.md" in p.read_text()


@pytest.mark.parametrize("text", [None, "no frontmatter\n", SIDECAR.replace("---\nbody", "test_verdict: pass\n---\nbody"),
                                  SIDECAR.replace("coordinator:test-runner", "coordinator:executor")])
def test_record_refusals_leave_bytes(tmp_path: Path, text) -> None:
    p = _write(tmp_path, text) if text is not None else tmp_path / "sc.md"
    before = p.read_bytes() if p.exists() else None
    with pytest.raises(TestVerdictRefused):
        record_test_verdict(tmp_path, _res())
    assert (p.read_bytes() if p.exists() else None) == before


def test_record_allows_passed_agent_type_equal(tmp_path: Path) -> None:
    p = _write(tmp_path, SIDECAR.replace("coordinator:test-runner", "host-native"))
    record_test_verdict(tmp_path, _res(), agent_type="host-native")
    assert "test_verdict: pass" in p.read_text()


def test_bind_sidecar(tmp_path: Path) -> None:
    p = _write(tmp_path, SIDECAR.replace("---\nbody", "test_verdict: pass\n---\nbody"))
    assert bind_sidecar(tmp_path, "sc.md", plan_path="docs/plans/x.md") is True
    t = p.read_text()
    assert "target_plan: docs/plans/x.md" in t and "status: complete" in t
    assert bind_sidecar(tmp_path, "sc.md", plan_path="docs/plans/y.md") is False
    assert bind_sidecar(tmp_path, "missing.md", plan_path="z") is False


def _effective(p):
    import yaml
    from coordinator_core.completion_receipts import verdict
    from coordinator_core.frontmatter.primitives import split_frontmatter
    fm = yaml.safe_load(split_frontmatter(p.read_text()).fm_text)
    return fm, verdict.effective_test_verdict(fm)


def _failres(method, caused=(), log=None):
    baseline = {"pre_existing": ["a.py::t1", "a.py::t2"], "caused": list(caused), "unverified": []}
    if log is not None:
        baseline["evidence"] = ["a.py::t1", "a.py::t2"]
        baseline["base_log"] = str(log)
    return _res(status="fail", tests_failed=2, baseline_method=method, baseline=baseline)


def _base_log(tmp_path):
    """A base-export pytest log re-finding both pre-existing ids red, as the clearing gate requires."""
    log = tmp_path / "base.log"
    log.write_text("FAILED a.py::t1 - boom\nFAILED a.py::t2 - boom\n", encoding="utf-8")
    return log


def test_baseline_export_all_pre_existing_is_pass(tmp_path: Path) -> None:
    p = _write(tmp_path)
    record_test_verdict(tmp_path, _failres("export", log=_base_log(tmp_path)))
    fm, eff = _effective(p)
    assert fm["test_verdict"] == "fail" and fm["baseline_method"] == "export"
    assert fm["baseline"]["pre_existing"] == ["a.py::t1", "a.py::t2"]
    assert eff == "pass"


def test_baseline_with_caused_stays_fail(tmp_path: Path) -> None:
    p = _write(tmp_path)
    record_test_verdict(tmp_path, _failres("export", caused=["a.py::t3"]))
    assert _effective(p)[1] == "fail"


def test_baseline_export_without_evidence_stays_fail(tmp_path: Path) -> None:
    p = _write(tmp_path)
    record_test_verdict(tmp_path, _failres("export"))
    assert _effective(p)[1] == "fail"


def test_baseline_heuristic_stays_fail(tmp_path: Path) -> None:
    p = _write(tmp_path)
    record_test_verdict(tmp_path, _failres("heuristic"))
    assert _effective(p)[1] == "fail"


def test_no_baseline_keys_absent(tmp_path: Path) -> None:
    p = _write(tmp_path)
    record_test_verdict(tmp_path, _res(baseline=None, baseline_method=None))
    t = p.read_text()
    assert "baseline" not in t
