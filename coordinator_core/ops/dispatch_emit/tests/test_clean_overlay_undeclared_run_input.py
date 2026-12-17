"""A failing run test that reads an untracked file the overlay lacks yields cause `overlay_incomplete` naming the undeclared run input, uncounted as a product failure; peer hunks left in a run-touched file are listed as unresolved, never merged silently."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, clean_overlay_verify as cov, halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit import test_count_citation as tcc
from coordinator_core.win_portability import no_console_creationflags

def _node_halt(source: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run([node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


_FOUND = [{"path": "A.py", "lines": "3-5", "run": "ask-peer"}]


def _file_missing(path: str) -> str:
    return f"E   FileNotFoundError: [Errno 2] No such file or directory: '{path}'\n1 failed in 0.1s\n"


def test_the_incomplete_cause_is_one_string_across_verify_compose_remedy_and_count_citation() -> None:
    assert cov.OVERLAY_INCOMPLETE == cov.CAUSE_OVERLAY_INCOMPLETE == "overlay_incomplete"
    assert ask_compose.OVERLAY_INCOMPLETE_CAUSE == cov.OVERLAY_INCOMPLETE == tcc.CAUSE_OVERLAY_INCOMPLETE
    assert cov.OVERLAY_INCOMPLETE in tcc.UNCOUNTED_CAUSES
    kind, remedy = hrc.HALT_REMEDY[ask_compose.OVERLAY_INCOMPLETE_HALT]
    assert kind == hrc.MECHANICAL and remedy != hrc.RED_FIX_REMEDY


def test_an_overlay_incomplete_verdict_is_not_citable_as_a_test_count() -> None:
    verdict = cov.OverlayVerdict("inconclusive", "overlay_incomplete: undeclared run input: s/p.py", (), cause=cov.OVERLAY_INCOMPLETE)

    assert verdict.cause in tcc.UNCOUNTED_CAUSES
    assert cov.OVERLAY_INSEPARABLE not in tcc.UNCOUNTED_CAUSES


def test_the_export_run_stderr_names_an_untracked_live_input_the_export_lacks(tmp_path, monkeypatch) -> None:
    live, dest = tmp_path / "live", tmp_path / "dest"
    (live / "scratch").mkdir(parents=True)
    dest.mkdir()
    (live / "scratch" / "prep.py").write_text("x")
    from coordinator_core.ops.dispatch_emit import test_reach

    monkeypatch.setattr(test_reach, "_tracked", lambda _root: set())
    ran = subprocess.CompletedProcess(["pytest"], 1, _file_missing("scratch/prep.py"), "")

    out = cov._with_incomplete_line(ran, dest, live)

    assert f"{cov.OVERLAY_INCOMPLETE}: undeclared run input: scratch/prep.py" in out.stderr and out.returncode == 1


def test_a_failure_on_a_tracked_or_nonexistent_file_adds_no_incomplete_line(tmp_path, monkeypatch) -> None:
    live, dest = tmp_path / "live", tmp_path / "dest"
    live.mkdir()
    dest.mkdir()
    (live / "tracked.txt").write_text("x")
    from coordinator_core.ops.dispatch_emit import test_reach

    monkeypatch.setattr(test_reach, "_tracked", lambda _root: {"tracked.txt"})
    ran = subprocess.CompletedProcess(["pytest"], 1, _file_missing("tracked.txt") + _file_missing("never/made.txt"), "")

    assert cov._with_incomplete_line(ran, dest, live) is ran


def test_an_incomplete_verdict_lists_the_unresolved_peer_hunks_in_its_detail(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: list(_FOUND))
    verdict = cov.OverlayVerdict("inconclusive", "overlay_incomplete: undeclared run input: s/p.py", (), cause=cov.OVERLAY_INCOMPLETE)

    out = cov.name_inseparable(tmp_path, "run", verdict, ["A.py"])

    assert out.cause == cov.OVERLAY_INCOMPLETE
    assert "undeclared run input: s/p.py" in out.detail
    assert "unresolved peer hunk: A.py lines 3-5 (run ask-peer)" in out.detail


def test_an_incomplete_verdict_with_no_peer_hunk_is_unchanged(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: [])
    verdict = cov.OverlayVerdict("inconclusive", "overlay_incomplete: undeclared run input: s/p.py", (), cause=cov.OVERLAY_INCOMPLETE)

    assert cov.name_inseparable(tmp_path, "run", verdict, ["A.py"]) == verdict


def test_a_red_with_failing_tests_is_never_renamed_incomplete_or_inseparable(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cov, "inseparable_peer_hunks", lambda *_a, **_k: list(_FOUND))
    verdict = cov.OverlayVerdict("red", "1 failed", failing=("t::x",))

    assert cov.name_inseparable(tmp_path, "run", verdict, ["A.py"]) == verdict


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_review_reverify_halt_renders_the_undeclared_input_and_next_action() -> None:
    reverify = {"tests_run": 0, "status_before": "indeterminate", "zero_run_cause": ask_compose.OVERLAY_INCOMPLETE_CAUSE,
                "reverify_error": "overlay_incomplete: undeclared run input: scratch/prep.py (absent from the overlay)"}
    halted = _node_halt(
        f"let _halted = null; const _runId = 'r'; const _sizingRel = null; let _reviewReverify = {json.dumps(reverify)};\n"
        + ask_compose._review_test_infra_halt_js(None) + "\nconsole.log(JSON.stringify(_halted));\n"
    )

    assert halted["halted"] == ask_compose.OVERLAY_INCOMPLETE_HALT
    assert "scratch/prep.py" in halted["detail"] and "not product failures" in halted["detail"]
    assert "Declare the named path(s)" in halted["next_action"]
