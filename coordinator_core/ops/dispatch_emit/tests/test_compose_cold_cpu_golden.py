"""The ask compose of the tracked cold-CPU fixture emits the pinned bytes, in-process and across fresh roots."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PROBE_PATH = Path(__file__).resolve().parents[4] / "scripts" / "compose_cold_cpu_probe.py"
_spec = importlib.util.spec_from_file_location("compose_cold_cpu_probe", _PROBE_PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

GOLDEN_SHA256 = "fa4a317d22372fa128ebb1ca975d746089509e79b42215312f6ef9e5d3900d3e"
GOLDEN_BYTES = 411486
MIN_BYTES = 400_000


def _composed(root: Path) -> tuple[int, str]:
    """(bytes, sha256) the probe's composer child reports for a fresh git root holding the fixture; a fresh interpreter, outside this directory's pytest isolation of the plugin and home."""
    probe.make_repo(root)
    report = probe._run_child("composer", root, root.parent / f"{root.name}.report.json")
    return report["bytes"], report["sha256"]


def test_fixture_compose_matches_the_pinned_golden(tmp_path):
    size, sha = _composed(tmp_path / "root-a")
    assert (size, sha) == (GOLDEN_BYTES, GOLDEN_SHA256)
    assert size >= MIN_BYTES


def test_compose_is_deterministic_across_roots_of_different_length(tmp_path):
    first = _composed(tmp_path / "a")
    second = _composed(tmp_path / "a-much-longer-root-directory-name")
    assert first == second


def test_a_changed_fixture_changes_the_golden(tmp_path, monkeypatch):
    altered = tmp_path / "altered.yaml"
    altered.write_text(probe.FIXTURE.read_text(encoding="utf-8").replace("Claim state has two halves", "Claim state has three halves"), encoding="utf-8")
    monkeypatch.setattr(probe, "FIXTURE", altered)
    assert _composed(tmp_path / "root-b")[1] != GOLDEN_SHA256


def test_unset_scratch_root_is_a_typed_refusal_naming_the_key(monkeypatch):
    from coordinator_core import machine_resolver

    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    with pytest.raises(probe.ProbeRefused, match=r"paths\.scratch_root"):
        probe.scratch_root()


def test_carried_scan_equals_a_fresh_scan_across_the_fixture_compose(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "AMBIENT_ENV", {**probe.AMBIENT_ENV, "COMPOSE_PROBE_VERIFY_SCAN": "1"})
    assert _composed(tmp_path / "verify") == (GOLDEN_BYTES, GOLDEN_SHA256)


def test_a_drifted_carried_scan_is_refused_under_verify(monkeypatch):
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "_VERIFY_SCAN", True)
    script = "const a = 'xx';\n"
    with pytest.raises(AssertionError, match="carried scan drifted"):
        prompt_fragments._carried(script, ([], []))
