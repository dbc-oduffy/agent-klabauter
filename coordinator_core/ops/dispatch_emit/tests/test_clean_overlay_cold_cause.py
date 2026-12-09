"""Every cold fill in `_prepare` names its `ColdCause`; a timeout names it and the budget's source on either entry."""
from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

SHA = "a" * 40
COMPUTED = "TEST_TIMEOUT_S x load scale + per-path"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.delenv(cov.EXPORT_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(cov, "_check_overlay_imports", lambda *a, **k: None)
    monkeypatch.setattr(cov, "_state_write", lambda *a, **k: None)
    monkeypatch.setattr(cov, "_drop", lambda *a, **k: None)
    monkeypatch.setattr(cov, "_ensure_commit", lambda *a, **k: None)


def _recording_leg():
    notes: list = []

    @contextmanager
    def leg(name):
        extra: dict = {}
        yield extra
        notes.append((name, extra))

    return leg, notes


def _clone_on_disk(tmp_path):
    (tmp_path / "m" / tmp_path.resolve().name / ".git").mkdir(parents=True)
    return tmp_path / "m"


def _stub(monkeypatch, *, fill=lambda *a, **k: 3, advance=lambda *a, **k: 0, build=None):
    monkeypatch.setattr(cov, "_build", build or (lambda root, mroot, leg, scoped: mroot / root.resolve().name))
    monkeypatch.setattr(cov, "_fill", fill)
    monkeypatch.setattr(cov, "_advance", advance)
    monkeypatch.setattr(cov, "_extend", lambda *a, **k: 0)
    monkeypatch.setattr(cov, "_widen_to_full", lambda *a, **k: 0)
    monkeypatch.setattr(cov, "_resumable", lambda *a, **k: False)

    def unreadable(dest, mroot):
        raise cov._MirrorStale("index unreadable")

    monkeypatch.setattr(cov, "_rederive_closure", unreadable)


def _checkout_note(notes):
    return next(extra for name, extra in notes if name == "checkout")


def test_no_state_is_named(tmp_path, monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_state_read", lambda mroot: None)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, tmp_path / "m", SHA, leg)

    assert _checkout_note(notes)["cold_cause"] == "no-state"


def test_a_missing_clone_is_named(tmp_path, monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_state_read", lambda mroot: SHA)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, tmp_path / "m", SHA, leg)

    assert _checkout_note(notes)["cold_cause"] == "no-clone"


def test_an_unreadable_closure_is_named(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)

    def stale(m):
        raise cov._MirrorStale("digest mismatch")

    monkeypatch.setattr(cov, "_mirror_closure", stale)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure={"a.py"})

    assert _checkout_note(notes)["cold_cause"] == "closure-unreadable"


def test_a_closure_to_full_request_is_a_warm_repair_not_a_cold_fill(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    widened = []
    _stub(monkeypatch, fill=lambda *a, **k: pytest.fail("a closure-to-full request must not fill"))
    monkeypatch.setattr(cov, "_widen_to_full", lambda *a, **k: widened.append(a) or 0)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: frozenset({"a.py"}))
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure=None)

    note = _checkout_note(notes)
    assert note["warm_repair"] == "closure-to-full" and "cold_cause" not in note and len(widened) == 1


def test_a_resumable_full_slot_is_a_warm_repair_named_no_state(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    resumed = []
    _stub(monkeypatch, fill=lambda *a, **k: pytest.fail("a resumable slot must not fill"))
    monkeypatch.setattr(cov, "_resumable", lambda *a: True)
    monkeypatch.setattr(cov, "_resume_full", lambda *a: resumed.append(a) or 0)
    monkeypatch.setattr(cov, "_state_read", lambda m: None)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure=None)

    note = _checkout_note(notes)
    assert note["warm_repair"] == "no-state" and "cold_cause" not in note and len(resumed) == 1


def test_a_scoped_request_never_resumes_a_slot_left_at_null(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_resumable", lambda *a: True)
    monkeypatch.setattr(cov, "_state_read", lambda m: None)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure={"a.py"})

    assert _checkout_note(notes)["cold_cause"] == "no-state"


@pytest.mark.parametrize("entry", ["_prepare", "_prepare_guarded"])
def test_a_repair_timeout_names_the_repair_and_no_cold_cause(tmp_path, monkeypatch, entry):
    mroot = _clone_on_disk(tmp_path)

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(["git", "ls-tree"], 240.0)

    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_widen_to_full", slow)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: frozenset({"a.py"}))

    with pytest.raises(cov.ExportError) as err:
        getattr(cov, entry)(tmp_path, mroot, SHA, cov._no_leg, closure=None)

    text = str(err.value)
    assert "warm_repair=closure-to-full" in text and "cold_cause" not in text and COMPUTED in text, text


def test_a_re_derived_closure_continues_warm(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    _stub(monkeypatch, fill=lambda *a, **k: pytest.fail("a re-derivable closure must not fill"))
    monkeypatch.setattr(cov, "_rederive_closure", lambda dest, m: frozenset({"a.py"}))
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)

    def stale(m):
        raise cov._MirrorStale("digest mismatch")

    monkeypatch.setattr(cov, "_mirror_closure", stale)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure={"a.py"})

    note = _checkout_note(notes)
    assert note["warm_repair"] == "closure-unreadable" and "cold_cause" not in note


def test_a_rebuild_after_a_stale_advance_is_named(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    calls = []

    def advance(*a, **k):
        calls.append(1)
        raise cov._MirrorStale("moved")

    _stub(monkeypatch, advance=advance)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: None)
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg)

    assert calls == [1]
    assert _checkout_note(notes)["cold_cause"] == "rebuild-after-stale"


def test_a_warm_advance_carries_no_cold_cause(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)
    _stub(monkeypatch)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: frozenset({"a.py"}))
    leg, notes = _recording_leg()

    cov._prepare(tmp_path, mroot, SHA, leg, closure={"a.py"})

    assert "cold_cause" not in _checkout_note(notes)


def test_a_failed_rebuild_names_its_cause_in_the_export_error(tmp_path, monkeypatch):
    mroot = _clone_on_disk(tmp_path)

    def stale(*a, **k):
        raise cov._MirrorStale("gone")

    _stub(monkeypatch, fill=stale, advance=stale)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: None)
    leg, _notes = _recording_leg()

    with pytest.raises(cov.ExportError) as err:
        cov._prepare(tmp_path, mroot, SHA, leg)

    assert "cold_cause=rebuild-after-stale" in str(err.value)


def test_a_plain_fill_failure_names_its_cause(tmp_path, monkeypatch):
    def failed(*a, **k):
        raise cov.ExportError("overlay checkout failed: boom")

    _stub(monkeypatch, fill=failed)
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.ExportError) as err:
        cov._prepare(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    assert str(err.value) == "overlay checkout failed: boom (cold_cause=no-state)"


def test_a_clone_failure_names_its_cause(tmp_path, monkeypatch):
    def failed(*a, **k):
        raise cov.ExportError("overlay clone failed: timed out")

    _stub(monkeypatch, build=failed)
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.ExportError) as err:
        cov._prepare(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    assert str(err.value) == "overlay clone failed: timed out (cold_cause=no-state)"


def test_a_typed_export_error_passes_unchanged(tmp_path, monkeypatch):
    typed = cov.OwnDeltaMissing("r1", "a.py", "name")

    def fill(*a, **k):
        raise typed

    _stub(monkeypatch, fill=fill)
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.OwnDeltaMissing) as err:
        cov._prepare(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    assert err.value is typed


def _timing_out(budget):
    def fill(dest, mroot, sha, closure=None):
        raise subprocess.TimeoutExpired(["git", "read-tree"], budget)

    return fill


@pytest.mark.parametrize("entry", ["_prepare", "_prepare_guarded"])
def test_a_cold_timeout_names_the_cause_and_the_computed_budget_on_either_entry(tmp_path, monkeypatch, entry):
    _stub(monkeypatch, fill=_timing_out(240.0))
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.ExportError) as err:
        getattr(cov, entry)(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    text = str(err.value)
    assert "timed out after 240s" in text and "cold_cause=no-state" in text, text
    assert COMPUTED in text and cov.EXPORT_TIMEOUT_ENV not in text, text


@pytest.mark.parametrize("entry", ["_prepare", "_prepare_guarded"])
def test_a_cold_timeout_names_the_env_key_when_its_value_is_the_budget(tmp_path, monkeypatch, entry):
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, "5")
    _stub(monkeypatch, fill=_timing_out(5.0))
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.ExportError) as err:
        getattr(cov, entry)(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    text = str(err.value)
    assert f"{cov.EXPORT_TIMEOUT_ENV}=5 narrows" in text and "cold_cause=no-state" in text, text


@pytest.mark.parametrize("entry", ["_prepare", "_prepare_guarded"])
def test_an_env_above_the_computed_budget_is_not_named(tmp_path, monkeypatch, entry):
    computed = cov.export_step_timeout_s()
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, str(computed * 10))
    _stub(monkeypatch, fill=_timing_out(computed))
    monkeypatch.setattr(cov, "_state_read", lambda m: None)

    with pytest.raises(cov.ExportError) as err:
        getattr(cov, entry)(tmp_path, tmp_path / "m", SHA, cov._no_leg)

    text = str(err.value)
    assert COMPUTED in text and cov.EXPORT_TIMEOUT_ENV not in text, text


@pytest.mark.parametrize("entry", ["_prepare", "_prepare_guarded"])
def test_a_warm_timeout_names_the_advance_step_and_no_cold_cause(tmp_path, monkeypatch, entry):
    mroot = _clone_on_disk(tmp_path)

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(["git", "diff-tree"], 240.0)

    _stub(monkeypatch, advance=slow)
    monkeypatch.setattr(cov, "_state_read", lambda m: SHA)
    monkeypatch.setattr(cov, "_mirror_closure", lambda m: frozenset({"a.py"}))

    with pytest.raises(cov.ExportError) as err:
        getattr(cov, entry)(tmp_path, mroot, SHA, cov._no_leg, closure={"a.py"})

    text = str(err.value)
    assert "step advance" in text and "cold_cause" not in text, text


def test_the_full_fill_budget_stays_flat(tmp_path, monkeypatch):
    seen = {}

    def spy(argv, cwd, timeout, **kw):
        seen[argv[1]] = timeout
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cov, "_run", spy)

    cov._fill(tmp_path, tmp_path, SHA, None)

    assert seen["read-tree"] == cov.export_step_timeout_s()


@pytest.mark.parametrize("env,expected", [("900", None), ("3", 3.0), ("  7.5 ", 7.5)])
def test_the_env_override_only_narrows(monkeypatch, env, expected):
    computed = cov.export_step_timeout_s(5000)
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, env)

    got = cov.export_step_timeout_s(5000)

    assert got == (computed if expected is None else expected)
    assert got <= computed


def test_the_env_cannot_raise_the_inflight_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv(cov.EXPORT_TIMEOUT_ENV, str(10 * cov.INFLIGHT_TTL_S))
    marker = tmp_path / "overlay-inflight"
    marker.write_text(str(os.getpid()), encoding="ascii")
    old = marker.stat().st_mtime - cov.INFLIGHT_TTL_S - 5
    os.utime(marker, (old, old))

    assert not cov._inflight_held(marker)
