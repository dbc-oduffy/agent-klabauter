"""halt_resume_build: every staged prompt the recomposed resume script names exists under <record_dir>/prompts/."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_resume_build as hrb, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import MANIFEST_FILE, PROMPTS_DIR, verify

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    halted_run.write_halt_marker(record_dir(tmp_path, RUN), halted="criterion", sizing_rel=REL, run_base_sha=BASE)
    return tmp_path


def test_the_resume_build_writes_each_staged_prompt_under_the_record_dir(repo: Path) -> None:
    record = hrb.build(repo, RUN)
    fragments = record["hoisted_fragments"]
    assert fragments, "the composed resume script stages at least one prompt body"
    staged = record_dir(repo, RUN) / PROMPTS_DIR
    for name, digest in fragments.items():
        assert hashlib.sha256((staged / f"{name}.md").read_bytes()).hexdigest() == digest
    assert json.loads((staged / MANIFEST_FILE).read_text(encoding="utf-8")) == fragments
    assert verify(record_dir(repo, RUN)) is None


def test_every_prompt_file_the_recomposed_script_names_exists_after_the_build(repo: Path) -> None:
    record = hrb.build(repo, RUN)
    script = (repo / record["composed_script_rel"]).read_text(encoding="utf-8")
    named = set(re.findall(rf"{PROMPTS_DIR}/([\w.\-]+)\.md", script))
    assert named, "the recomposed script references staged prompt files"
    staged = record_dir(repo, RUN) / PROMPTS_DIR
    assert [n for n in sorted(named) if not (staged / f"{n}.md").is_file()] == []


def test_the_gate_the_resume_script_runs_first_refuses_a_changed_or_missing_staged_body(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    hrb.build(repo, RUN)
    params = {"run_id": RUN}
    assert ask_gate._staged_body_refusal(params, repo) is None
    staged = record_dir(repo, RUN) / PROMPTS_DIR
    victim = sorted(staged.glob("*.md"))[0]
    original = victim.read_bytes()
    victim.write_text("altered", encoding="utf-8")
    changed = ask_gate._staged_body_refusal(params, repo)
    assert changed["halt"]["kind"] == "refusal"
    assert (changed["halt"]["staged_body"], changed["halt"]["staged_body_kind"]) == (victim.stem, "changed")
    victim.write_bytes(original)
    assert ask_gate._staged_body_refusal(params, repo) is None
    victim.unlink()
    missing = ask_gate._staged_body_refusal(params, repo)
    assert (missing["halt"]["staged_body"], missing["halt"]["staged_body_kind"]) == (victim.stem, "missing")


def test_a_run_with_no_staging_manifest_is_not_refused_by_the_gate(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    assert ask_gate._staged_body_refusal({"run_id": RUN}, repo) is None


def _verify_cli(record: Path) -> subprocess.CompletedProcess:
    root = Path(__file__).resolve().parents[4]
    return subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.ask_staged_prompts", "verify", str(record)],
        cwd=root, capture_output=True, text=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_the_halt_resume_recompose_republishes_a_tampered_body_and_the_verify_cli_then_passes(repo: Path) -> None:
    hrb.build(repo, RUN)
    record = record_dir(repo, RUN)
    victim = next((record / PROMPTS_DIR).glob("*.md"))
    victim.write_text("tampered review body", encoding="utf-8")
    refused = _verify_cli(record)
    assert refused.returncode == 1
    assert "changed" in refused.stderr
    built = hrb.build(repo, RUN)
    assert hashlib.sha256(victim.read_bytes()).hexdigest() == built["hoisted_fragments"][victim.stem]
    recovered = _verify_cli(record)
    assert (recovered.returncode, recovered.stdout.strip()) == (0, "verify: ok")


def test_a_rebuild_over_existing_prompt_files_keeps_them_current(repo: Path) -> None:
    hrb.build(repo, RUN)
    staged = record_dir(repo, RUN) / PROMPTS_DIR
    victim = next(staged.glob("*.md"))
    victim.write_text("stale", encoding="utf-8")
    record = hrb.build(repo, RUN)
    assert hashlib.sha256(victim.read_bytes()).hexdigest() == record["hoisted_fragments"][victim.stem]
