"""The ask compose of the tracked cold-CPU fixture emits the pinned bytes, in-process and across fresh roots."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PROBE_PATH = Path(__file__).resolve().parents[4] / "scripts" / "compose_cold_cpu_probe.py"
_spec = importlib.util.spec_from_file_location("compose_cold_cpu_probe", _PROBE_PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

PLUGIN_COPY = Path(__file__).parent / "fixtures" / "plugin_compose"


@pytest.fixture(autouse=True)
def _tracked_plugin(monkeypatch):
    """The plugin text the composer embeds is the tracked copy, not what this box has installed."""
    monkeypatch.setattr(probe, "AMBIENT_ENV", {**probe.AMBIENT_ENV, "CLAUDE_PLUGIN_ROOT": str(PLUGIN_COPY)})


# The pin covers committed engine code and the tracked plugin copy: a change to either moves it.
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
#
# Then 445123 -> 444559 (-564 bytes), no change in behaviour, measured with the previous ask_compose.py on the same tree:
#   the pivot test on a pulled plan-blitz, spelled four times, is one shared arrow
#
# Then 444559 -> 444849 (+290 bytes), intended (APM ruling 2026-12-23, never-built tests, section 11):
#   a row that misses only its report file is asked once whether other work is open, and its own reply lands
#
# Then 444849 -> 444846 (-3 bytes), intended: the lost-reply question opens with the clause that outranks relayed chat
#
# Then 444846 -> 444832 (-14 bytes), intended (APM ruling 2026-12-23, never-built tests, section 9):
#   a halt after a fix leg names only reds measured on the current tree; nine try/catch blocks share one helper
#
# Then 444832 -> 444829 (-3 bytes), intended:
#   a red the fix leg removed halts whichever path separator each report used
#
# Then 444829 -> 444657 (-172 bytes), no engine change: the plugin text is the tracked copy and the settings folder's
# name a token, measured at the commit of the previous pin (0b5dd904b17).
#
# Then 444657 -> 445120 (+463 bytes) over the commits after 0b5dd904b17, each measured against its parent:
#   223ace93b02  only delivered work and a real judgment turn not_met into met            +1833
#   8bc583ffb28  a row is continued only from its own, new checkpoint                      +796
#   e0605aa88b3  a re-planned manifest is adopted only with a valid handle                 +644
#   fe61677253e  a planned row that stops at its context ceiling is continued              +474
#   d690a5c43b8  what a re-verification still owes                                         +456
#   368e257f6c6  a halt fix is re-tested in every file it wrote                            +416
#   0b9cb9349f7  every emit records one run base, and both legs measure from it            +280
#   b52869e4bba  names what the script spells twice, drops what a repo cannot use         -3715
#   b0ac1f5dad8  the bare ask script under its size pin                                   -1042
#   04e5b1c0e9d  plan-review rounds are counted over all runs of an ask                    -953
#   a1b31c0af57  one fresh question when a delivery or a green test answers a not_met      -609
#   d1a44d965cc  a text the raw script holds twice is held once                            -527
#   the other commits and the merges together                                             +2410
#
# Then 445120 -> 444978 (-142 bytes), no engine change: the paths of the box and of the checkout are tokens, measured at
# the commit of the previous pin (a6d1036dfb8).
#
# Then 444978 -> 445480 (+502 bytes), intended:
#   d20ee219918  a refused gate is passed on for the row it names                          +502
GOLDEN_SHA256 = "487aa6773d72e83f8258b5f8194d9e8428b4f31bbccb03abe298712ebec82b18"
GOLDEN_BYTES = 445480
MIN_BYTES = 400_000


def _composed(root: Path) -> tuple[int, str]:
    """(bytes, sha256) the probe's composer child reports for a fresh git root holding the fixture; a fresh interpreter, outside this directory's pytest isolation of the home."""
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
