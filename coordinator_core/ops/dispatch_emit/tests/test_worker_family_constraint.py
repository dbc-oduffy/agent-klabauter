"""Tests for worker_family_constraint: file, env and ask sources, reroute, refusal, fail-closed parsing."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import worker_family_constraint as wfc


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(wfc.FORBID_ENV, raising=False)


def _write(root, doc):
    path = root / wfc.WORKER_FAMILIES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")


def test_no_constraint_forbids_nothing(tmp_path):
    assert wfc.forbidden_families(tmp_path) == frozenset()
    assert wfc.forbidden_families(None) == frozenset()
    assert wfc.allowed("codex", tmp_path)
    assert wfc.constrain("codex", tmp_path) == ("codex", None)


def test_file_forbid_reroutes_to_claude(tmp_path):
    _write(tmp_path, {"forbid": ["codex"]})
    assert wfc.forbidden_families(tmp_path) == frozenset({"codex"})
    assert not wfc.allowed("codex", tmp_path)
    assert wfc.allowed("claude", tmp_path)
    fam, reason = wfc.constrain("codex", tmp_path)
    assert fam == "claude"
    assert reason == "worker-family-forbidden: codex by .coordinator/worker-families.json"
    assert wfc.constrain("claude", tmp_path) == ("claude", None)


def test_native_only_mode_forbids_every_non_claude(tmp_path):
    from coordinator_core.ops.dispatch_emit.stage_family import FAMILIES

    _write(tmp_path, {"mode": "native-only"})
    assert wfc.forbidden_families(tmp_path) == frozenset(f for f in FAMILIES if f != "claude")


def test_env_source_and_union(tmp_path, monkeypatch):
    _write(tmp_path, {"forbid": ["codex"]})
    monkeypatch.setenv(wfc.FORBID_ENV, "grok, agy")
    assert wfc.forbidden_families(tmp_path) == frozenset({"codex", "grok", "agy"})
    assert wfc.constrain("grok", tmp_path)[1].endswith(f"by {wfc.FORBID_ENV}")


def test_ask_binding_scopes_and_resets(tmp_path):
    with wfc.bind_ask_forbid(["codex"]):
        assert wfc.forbidden_families(tmp_path) == frozenset({"codex"})
        assert wfc.constrain("codex", tmp_path)[1].endswith("by ask worker_families")
        with wfc.bind_ask_forbid({"forbid": ["grok"]}):
            assert wfc.forbidden_families(tmp_path) == frozenset({"codex", "grok"})
        assert wfc.forbidden_families(tmp_path) == frozenset({"codex"})
    assert wfc.forbidden_families(tmp_path) == frozenset()
    with wfc.bind_ask_forbid(None):
        assert wfc.forbidden_families(tmp_path) == frozenset()


def test_ask_binding_resets_on_exception(tmp_path):
    with pytest.raises(RuntimeError):
        with wfc.bind_ask_forbid(["codex"]):
            raise RuntimeError("boom")
    assert wfc.forbidden_families(tmp_path) == frozenset()


def test_no_allowed_family_refuses(tmp_path):
    _write(tmp_path, {"forbid": ["codex", "claude"]})
    with pytest.raises(wfc.WorkerFamilyForbidden) as err:
        wfc.constrain("codex", tmp_path)
    assert err.value.code == "worker-family-forbidden"
    assert isinstance(err.value, ValueError)


def test_preference_picks_first_allowed(tmp_path):
    _write(tmp_path, {"forbid": ["codex", "claude"]})
    assert wfc.constrain("codex", tmp_path, preference=("claude", "grok"))[0] == "grok"


@pytest.mark.parametrize(
    "doc",
    [
        "{not json",
        "[]",
        '"codex"',
        {"forbid": "codex"},
        {"forbid": ["nope"]},
        {"forbid": [3]},
        {"mode": "other"},
        {"unknown": 1},
    ],
)
def test_malformed_file_fails_closed(tmp_path, doc):
    _write(tmp_path, doc)
    with pytest.raises(wfc.WorkerFamilyForbidden):
        wfc.forbidden_families(tmp_path)
    with pytest.raises(wfc.WorkerFamilyForbidden):
        wfc.allowed("claude", tmp_path)
    with pytest.raises(wfc.WorkerFamilyForbidden):
        wfc.constrain("claude", tmp_path)


def test_unknown_env_and_ask_family_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(wfc.FORBID_ENV, "bogus")
    with pytest.raises(wfc.WorkerFamilyForbidden):
        wfc.forbidden_families(tmp_path)
    monkeypatch.delenv(wfc.FORBID_ENV)
    with pytest.raises(wfc.WorkerFamilyForbidden):
        with wfc.bind_ask_forbid(["bogus"]):
            pass
