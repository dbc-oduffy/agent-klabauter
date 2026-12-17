"""A round refuses to push when the target's thin test manifest is red in the destination tree;
an absent manifest skips the gate; `--no-publish` still runs it."""
from __future__ import annotations

import pytest

from coordinator_core.percolate import thin_test_gate

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _stub(monkeypatch: pytest.MonkeyPatch, *, manifest, failed=(), passed=3):
    import test_percolate_round as base  # same-directory harness

    calls: list[dict] = []

    def fake_run(dest_root, rels, **kw):
        calls.append({"dest_root": dest_root, "rels": rels, **kw})
        return thin_test_gate.ThinGateResult(True, passed, list(failed), 1.5, "test failures" if failed else "")

    monkeypatch.setattr(thin_test_gate, "load_manifest", lambda target: manifest)
    monkeypatch.setattr(thin_test_gate, "run_thin_gate", fake_run)
    monkeypatch.setattr(base._mod, "_engine_import_failures", lambda repo_root, pathspec: None)
    monkeypatch.setattr(base._mod, "_write_round_failure_marker", lambda *a, **k: None)
    monkeypatch.setattr(base.Path, "exists", lambda self: True)
    base._install_commit_pipeline_stub(monkeypatch)
    return base, calls


def _pushed(spy, base) -> bool:
    return bool([c for c in spy.calls if c and str(c[0]) == "git" and "push" in [str(x) for x in c]])


def test_red_thin_gate_fails_the_round_and_names_the_node_id(tmp_path, monkeypatch, capsys) -> None:
    base, calls = _stub(monkeypatch, manifest=["tests/test_a.py"], failed=["tests/test_a.py::test_x"])

    rc, out, spy, dest = base._run_round(tmp_path, monkeypatch)

    assert rc == base._mod._EXIT_FAIL
    assert " — FAIL" in out and " — PASS" not in out
    assert "thin-test-gate:" in out and "tests/test_a.py::test_x" in out
    assert not _pushed(spy, base)
    assert len(calls) == 1 and calls[0]["rels"] == ["tests/test_a.py"]


def test_green_thin_gate_passes_and_prints_summary_to_stderr(tmp_path, monkeypatch, capsys) -> None:
    base, calls = _stub(monkeypatch, manifest=["tests/test_a.py"])

    rc, out, spy, dest = base._run_round(tmp_path, monkeypatch)
    err = capsys.readouterr().err

    assert rc == base._mod._EXIT_OK
    assert " — PASS" in out and " — FAIL" not in out
    assert "THIN-GATE-WORKERS" in err and "THIN-GATE-SUMMARY passed=3 failed=0" in err
    assert "THIN-GATE" not in out
    assert len(calls) == 1


def test_absent_manifest_skips_and_passes(tmp_path, monkeypatch, capsys) -> None:
    base, calls = _stub(monkeypatch, manifest=None)

    rc, out, spy, dest = base._run_round(tmp_path, monkeypatch)
    err = capsys.readouterr().err

    assert rc == base._mod._EXIT_OK
    assert "THIN-GATE skipped: no manifest setup/alpha-thin-tests.txt" in err
    assert "THIN-GATE" not in out
    assert " — PASS" in out
    assert calls == []


def test_no_publish_still_runs_the_thin_gate(tmp_path, monkeypatch) -> None:
    base, calls = _stub(monkeypatch, manifest=["tests/test_a.py"], failed=["tests/test_a.py::test_x"])

    rc, out, spy, dest = base._run_round(tmp_path, monkeypatch, no_publish=True)

    assert len(calls) == 1
    assert rc == base._mod._EXIT_FAIL
    assert "tests/test_a.py::test_x" in out


def test_refusal_reason_carries_the_thin_gate_failure() -> None:
    import test_percolate_round as base

    reason = base._mod._round_refusal_reason(
        real_returncode=0, declined_paths=[], has_review_warnings=False, thin_gate_failure="red"
    )
    assert reason == "red"
    assert base._mod._round_refusal_reason(
        real_returncode=0, declined_paths=[], has_review_warnings=False
    ) is None
