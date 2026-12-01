"""A ue-territory trigger whose engine lacks is_ue_repo answers cannot-tell with one advisory, never a crash."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "plugin_review_signals_engine_missing", Path(__file__).resolve().parent.parent / "plugin_review_signals.py"
)
prs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(prs)


def _no_symbol(writes, root):
    raise ImportError("cannot import name 'is_ue_repo' from 'coordinator_core.ue_project_detection'")


def test_missing_engine_symbol_is_unfired_with_one_advisory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(prs, "ue_signal_for_writes", _no_symbol)
    monkeypatch.setattr(prs, "_ENGINE_ADVISED", [])
    sig = {"id": "unreal", "write_triggers": [{"kind": "ue-territory"}, {"kind": "path-suffix", "value": ".uplugin"}]}
    assert prs.signals_for_writes([sig, sig], ["docs/a.md"], tmp_path) == []
    assert prs.signals_for_writes([sig], ["X/Foo.uplugin"], tmp_path) == ["unreal"]
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "is_ue_repo" in err[0] and "publish or refresh the engine" in err[0]
