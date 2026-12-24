"""The ask compose of the tracked cold-CPU fixture emits the pinned bytes, in-process and across fresh roots."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PROBE_PATH = Path(__file__).resolve().parents[4] / "scripts" / "compose_cold_cpu_probe.py"
_spec = importlib.util.spec_from_file_location("compose_cold_cpu_probe", _PROBE_PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

# The pin covers committed engine code AND the installed plugin's workflows/plan-blitz.mjs: a change to either moves it.
#
# Growth from the previous pin, 408542 -> 445387 (+36845 bytes). Parts 1-6 are sized before identifier shortening:
#   1. installed plugin's plan-blitz.mjs body                                +540
#   2. engine edits inside the embedded planBlitz function                   +739
#   3. shared reply-schema and prompt-sentence consts (ledger verdicts etc.) +9450
#   4. stage driver statements (gate, plan, execute, test and review legs)   +20184
#   5. helper functions (cancel check, zero-change close, wave tests, etc.)  +9272
#   6. minifier alias consts                                                 +1200
#   7. identifier shortening saves more on the larger script                 -2464
#   8. previous pin minus the nearest committed compose (406466), which no
#      commit reproduces exactly                                             -2076
# Parts 1-7 are intended behaviour and size passes.
#
# Then 445387 -> 445573 (+186 bytes), all intended:
#   6ac70b183d6  overlay_incomplete counts as a zero-run test leg            +78
#   e1c55e62d90  credited_files and tests_credited in the test reply schema  +74
#   4d270741b72  prompts_narrow_skipped in the stage reply schema            +34
# The fixture composes no commit stage, so an edit to that stage does not move the pin.
#
# Then 445573 -> 445373 (-200 bytes): no script change. The probe now replaces the engine checkout and the
# interpreter path by a token; before, the pin held only for one checkout folder and one python on PATH.
#
# Then 445373 -> 445039 (-334 bytes), each part measured by composing at that commit:
#   the probe fixes example-retrieval-repo's health as healthy; the script embedded this box's health text  -182
#   8f3a58281f9  two source comments in execute_review.py no longer shipped                      -264
#   a3e7f4e8b40  a BLOCKED reply naming a denied test run is booked as owed                      +112
#
# Then 445039 -> 445123 (+84 bytes) at the Machine-b merge, both intended, each measured against its parent:
#   141da04739d  land_run runs a plan's falsifier itself when it closes the run                 -647
#   5cea85976b9  an empty re-plan is asked once more; recorded test results are reused          +732
#   identifier shortening over the merged script                                                  -1
GOLDEN_SHA256 = "01c1cf7986202f5880f4a0de9e3bebbc9f9a09598edd7a06176dc49104b4db0a"
GOLDEN_BYTES = 445123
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
