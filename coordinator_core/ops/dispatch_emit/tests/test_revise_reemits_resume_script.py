"""`workflow.revise` on a halted run recomposes nothing: it records the revision and stamps the halt marker, and the
resume (`halt_resume_build.recompose_script`) recomposes the script once, when it finds the stamp newer than the kept
script's record. A live (non-halted) run's revise path does not stamp either.

Each case drives the `workflow.revise` handler; `build` is replaced by a recorder that fails the test if called.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "ask-20261214T000000-abc123"
REL = "state/sizings/2026-12-14-reemit.yaml"
NOTE = "revision-marker-7f3a"


@pytest.fixture
def run_dir(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    doc = {
        "schema": "sizing-object", "intent": "x", "estimate": {"tshirt": "S", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "do x"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN, all_of_pm_ask=False)
    rl.bind(tmp_path, RUN, REL, ask_text="a raw ask")
    rd = tmp_path / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    return tmp_path, rd


def _halt(rd: Path) -> None:
    (rd / "halted.json").write_text(
        json.dumps({"status": "halted", "run_base_sha": "a" * 40, "plan": None, "sizing_rel": REL}),
        encoding="utf-8",
    )


def _no_build(monkeypatch: pytest.MonkeyPatch, calls: list) -> None:
    def fake_build(r, run_id):
        calls.append(run_id)
        raise AssertionError("revise must not recompose the resume script")

    monkeypatch.setattr(halt_resume_build, "build", fake_build)


def test_revise_on_halted_run_records_the_revision_without_recomposing(run_dir, monkeypatch) -> None:
    root, rd = run_dir
    _halt(rd)
    stale = rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    stale.write_text("// stale script", encoding="utf-8")
    calls: list = []
    _no_build(monkeypatch, calls)
    reply = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=root)
    assert "error" not in reply, reply
    assert calls == []
    assert stale.read_text(encoding="utf-8") == "// stale script"
    assert halted_run.revised_halt(rd)
    assert NOTE in (rd / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")
    assert "resume_script_reemit_failed" not in reply


def test_revise_on_live_run_does_not_stamp_or_recompose(run_dir, monkeypatch) -> None:
    root, rd = run_dir
    calls: list = []
    _no_build(monkeypatch, calls)
    reply = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=root)
    assert "error" not in reply, reply
    assert calls == []
    assert not (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).exists()
    assert halted_run.revised_halt(rd) is None
