"""`workflow.revise` on a halted run regenerates its resume-script.workflow.mjs through
`halt_resume_build.build`; a live (non-halted) run's revise path does not touch it.

Each case drives the `workflow.revise` handler; `build` is replaced by a recorder that writes the
script it would compose, so the assertion reads the file the refire would run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_resume_build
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


def _recorder(monkeypatch: pytest.MonkeyPatch, root: Path, rd: Path, calls: list) -> None:
    def fake_build(r, run_id):
        calls.append(run_id)
        ledger_text = (rd / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8") if (rd / rl.LEDGER_VIEW_FILE).is_file() else ""
        target = rd / halt_resume_build.COMPOSED_SCRIPT_FILE
        target.write_text("// resume script\n" + ledger_text, encoding="utf-8")
        return {"composed_script_rel": target.relative_to(root).as_posix()}

    monkeypatch.setattr(halt_resume_build, "build", fake_build)


def test_revise_on_halted_run_rewrites_resume_script_with_revision(run_dir, monkeypatch) -> None:
    root, rd = run_dir
    _halt(rd)
    stale = rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    stale.write_text("// stale script", encoding="utf-8")
    calls: list = []
    _recorder(monkeypatch, root, rd, calls)
    reply = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=root)
    assert "error" not in reply, reply
    assert calls == [RUN]
    text = stale.read_text(encoding="utf-8")
    assert text != "// stale script"
    assert NOTE in text
    assert "resume_script_reemit_failed" not in reply


def test_revise_on_live_run_does_not_reemit(run_dir, monkeypatch) -> None:
    root, rd = run_dir
    calls: list = []
    _recorder(monkeypatch, root, rd, calls)
    reply = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=root)
    assert "error" not in reply, reply
    assert calls == []
    assert not (rd / halt_resume_build.COMPOSED_SCRIPT_FILE).exists()


def test_failed_reemit_keeps_revision_and_reports_reason(run_dir, monkeypatch) -> None:
    root, rd = run_dir
    _halt(rd)

    def boom(r, run_id):
        raise RuntimeError("compose exploded")

    monkeypatch.setattr(halt_resume_build, "build", boom)
    reply = rl._handler({"run_id": RUN, "verbatim": NOTE}, repo_root=root)
    assert "error" not in reply, reply
    assert "compose exploded" in reply["resume_script_reemit_failed"]
    assert NOTE in (rd / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")
