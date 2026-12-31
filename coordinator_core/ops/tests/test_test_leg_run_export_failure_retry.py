"""A leg whose clean export failed is re-exported once inside the remaining budget; other zero-test legs keep their semantics."""
from __future__ import annotations

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

KW = dict(base_sha=None, head_sha="HEAD", base_export_out=None, cwd=".")


def _failed(**extra):
    return {"tests_run": 0, "over_budget": False, "failing": [], tlr.EXPORT_FAILED_KEY: "clone unavailable: timed out",
            **extra}


def _scripted(monkeypatch, results):
    calls = []

    def fake(targets, **kw):
        calls.append(kw)
        return dict(results[len(calls) - 1])

    monkeypatch.setattr(tlr, "_run_once", fake)
    return calls


def test_export_failure_is_retried_and_marked(monkeypatch):
    calls = _scripted(monkeypatch, [_failed(), {"tests_run": 3, "over_budget": False, "failing": []}])
    out = tlr.run(["t.py"], budget_s=100.0, touched=["a.py"], **KW)
    assert len(calls) == 2 and out["tests_run"] == 3
    assert out[tlr.LEG_RETRIED_KEY]["export_retry"] is True
    assert out[tlr.LEG_RETRIED_KEY]["first_cause"] == tlr.EXPORT_RETRY_CAUSE
    assert not calls[1].get("in_place")


def test_measured_leg_is_re_exported_not_run_in_place(monkeypatch):
    calls = _scripted(monkeypatch, [_failed(), _failed()])
    out = tlr.run(["t.py"], budget_s=100.0, measured=True, **KW)
    assert len(calls) == 2 and calls[1]["measured"] is True and not calls[1].get("in_place")
    assert out[tlr.EXPORT_FAILED_KEY] and out[tlr.LEG_RETRIED_KEY]["export_retry"] is True


def test_exhausted_budget_does_not_retry(monkeypatch):
    calls = _scripted(monkeypatch, [_failed()])
    monkeypatch.setattr(tlr.time, "monotonic", lambda: 500.0 if calls else 0.0)
    out = tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 1 and tlr.LEG_RETRIED_KEY not in out


def test_a_clean_leg_and_a_ran_leg_are_not_export_retried(monkeypatch):
    calls = _scripted(monkeypatch, [{"tests_run": 2, "failing": [], "over_budget": False}])
    tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 1
    assert not tlr._export_retryable({"tests_run": 2, tlr.EXPORT_FAILED_KEY: "x"})
    assert not tlr._export_retryable({"tests_run": 0, "over_budget": True, tlr.EXPORT_FAILED_KEY: "x"})


def test_mirror_export_failure_stamps_export_failed_but_foreign_split_does_not(monkeypatch, tmp_path):
    def boom(exc):
        def raiser(*a, **k):
            raise exc
        return raiser

    for exc, stamped in ((cov.ExportError("clean export timed out: x"), True),
                         (cov.ForeignSplitError("i.py", "t.py", ["n"]) if _split_args_ok() else None, False)):
        if exc is None:
            continue
        monkeypatch.setattr(tlr, "_foreign_aware_clone", boom(exc))
        out = tlr._run_once(["t.py"], budget_s=50.0, touched=["a.py"], **{**KW, "cwd": str(tmp_path)})
        assert bool(out.get(tlr.EXPORT_FAILED_KEY)) is stamped


def _split_args_ok():
    try:
        cov.ForeignSplitError("i.py", "t.py", ["n"])
    except TypeError:
        return False
    return True
