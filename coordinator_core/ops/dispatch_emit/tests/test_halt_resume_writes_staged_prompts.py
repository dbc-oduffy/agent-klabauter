"""halt_resume_build: every staged prompt the recomposed resume script names exists under <record_dir>/prompts/."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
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


@pytest.fixture
def ordinary_resume(repo: Path) -> Path:
    sizing = repo / REL
    fields = yaml.safe_load(sizing.read_text(encoding="utf-8"))
    fields["estimate"]["tshirt"] = "S"
    fields["route"] = "spec-dispatch"
    fields["status"] = "routed"
    sizing.write_text(yaml.safe_dump(fields), encoding="utf-8")
    rd = record_dir(repo, RUN)
    hrb.build(repo, RUN)
    return rd


def _embedded_gate(script: str) -> tuple[bool, bool, str | None]:
    gate = script.split("phase('gate');", 1)[1].split("if((!", 1)[0]
    arm = re.search(r"\barm:([^,}]+)", gate)
    halt = re.search(r"\bhalt:(null|\{)", gate)
    kind = re.search(r'\bstaged_body_kind:"([^"]+)"', gate)
    assert arm is not None and halt is not None
    return arm[1] != "null", halt[1] != "null", kind[1] if kind else None


@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.parametrize("explicit_build", [True, False], ids=["build", "recompose"])
def test_first_recovery_returns_and_reuses_the_corrected_gate(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, damage: str, explicit_build: bool,
) -> None:
    rd = ordinary_resume
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    if damage == "missing":
        victim.unlink()
    else:
        victim.write_text("tampered", encoding="utf-8")
    if explicit_build:
        record = hrb.build(repo, RUN)
        script = (repo / record["composed_script_rel"]).read_text(encoding="utf-8")
    else:
        script, reason = hrb.recompose_script(repo, RUN)
        assert script is not None, reason
    assert verify(rd) is None
    assert _embedded_gate(script) == (True, False, None)
    with monkeypatch.context() as cache_check:
        cache_check.setattr(hrb, "build", lambda *args: pytest.fail("first corrected script was recomposed"))
        assert hrb.recompose_script(repo, RUN) == (script, "")

    second = hrb.build(repo, RUN)
    rebuilt = (repo / second["composed_script_rel"]).read_text(encoding="utf-8")
    assert _embedded_gate(rebuilt) == _embedded_gate(script)
    assert verify(rd) is None
    monkeypatch.setattr(hrb, "build", lambda *args: pytest.fail("verified script was recomposed"))
    assert hrb.recompose_script(repo, RUN) == (rebuilt, "")


@pytest.mark.parametrize("damage", ["missing", "changed", "malformed"])
def test_recompose_drops_a_damaged_prior_entry_and_opens_the_first_gate(
    repo: Path, ordinary_resume: Path, damage: str,
) -> None:
    rd = ordinary_resume
    manifest = rd / PROMPTS_DIR / MANIFEST_FILE
    if damage == "malformed":
        manifest.write_text("invalid manifest", encoding="utf-8")
    else:
        entries = json.loads(manifest.read_bytes())
        entries["foreign-body"] = hashlib.sha256(b"expected bytes").hexdigest()
        manifest.write_text(json.dumps(entries), encoding="utf-8")
        if damage == "changed":
            (manifest.parent / "foreign-body.md").write_text("tampered", encoding="utf-8")

    script, reason = hrb.recompose_script(repo, RUN)
    assert script is not None, reason
    assert verify(rd) is None
    assert "foreign-body" not in json.loads(manifest.read_bytes())
    assert _embedded_gate(script) == (True, False, None)


def test_missing_body_is_rebuilt_even_when_the_old_engine_recorded_a_different_digest(
    repo: Path, ordinary_resume: Path,
) -> None:
    rd = ordinary_resume
    manifest = rd / PROMPTS_DIR / MANIFEST_FILE
    victim = sorted(manifest.parent.glob("*.md"))[0]
    body = victim.read_bytes()
    entries = json.loads(manifest.read_bytes())
    assert entries[victim.stem] == hashlib.sha256(body).hexdigest()
    entries[victim.stem] = hashlib.sha256(b"earlier engine").hexdigest()
    manifest.write_text(json.dumps(entries), encoding="utf-8")
    victim.unlink()

    script, reason = hrb.recompose_script(repo, RUN)
    assert script is not None, reason
    assert victim.read_bytes() == body
    assert verify(rd) is None
    assert _embedded_gate(script) == (True, False, None)


@pytest.mark.parametrize("damage", ["empty-fragments", "bad-publication"])
def test_unrepaired_bodies_refuse_with_backoff_and_without_a_script(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    from coordinator_core.ops.dispatch_emit import op

    rd = ordinary_resume
    sorted((rd / PROMPTS_DIR).glob("*.md"))[0].unlink()
    if damage == "empty-fragments":
        monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: "unusable")
    else:
        monkeypatch.setattr(op, "_write_staged_prompt", lambda path, data: path.write_bytes(b"wrong"))

    start = time.time()
    record = hrb.build(repo, RUN)
    assert record["composed_script_rel"] is None
    assert record["hoisted_fragments"] == {}
    assert record["gate_verdict"]["halt"]["staged_body_kind"] == (
        "missing" if damage == "empty-fragments" else "changed"
    )
    assert record["retry_not_before"] >= start + hrb.REFUSAL_BACKOFF_S
    assert not (rd / hrb.COMPOSED_SCRIPT_FILE).exists()


def test_failed_publication_cannot_return_the_old_cached_script(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import op

    rd = ordinary_resume
    manifest = rd / PROMPTS_DIR / MANIFEST_FILE
    prior = manifest.read_bytes()
    victim = sorted(manifest.parent.glob("*.md"))[0]
    victim.unlink()

    def fail_write(path: Path, data: bytes) -> None:
        assert not (rd / hrb.COMPOSED_SCRIPT_FILE).exists()
        raise OSError("staged write failed")

    monkeypatch.setattr(op, "_write_staged_prompt", fail_write)
    assert hrb.recompose_script(repo, RUN) == (None, "OSError: staged write failed")
    assert manifest.read_bytes() == prior
    assert not victim.exists()


def _compose_with_a_child(monkeypatch: pytest.MonkeyPatch, repo: Path) -> tuple[str, str]:
    """Make the compose put a prompt and a phase child in its sink; returns the child's sink key and text."""
    from coordinator_core.ops.dispatch_emit.ask_phase_children import child_rel
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import body_sha256

    text = "export const child = 1;\n"
    key = child_rel(record_dir(repo, RUN).relative_to(repo).as_posix(), "stage-a", body_sha256(text))
    real = ask_compose.compose_ask_script

    def compose(**kwargs):
        script = real(**kwargs)
        kwargs["staged_out"]["p-extra"] = "extra prompt body"
        kwargs["staged_out"][key] = text
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    return key, text


def test_the_resume_build_writes_and_verifies_a_phase_child_under_phases(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key, text = _compose_with_a_child(monkeypatch, repo)
    record = hrb.build(repo, RUN)
    child = record_dir(repo, RUN) / "phases" / Path(key).name
    assert child.read_text(encoding="utf-8") == text
    assert not (record_dir(repo, RUN) / PROMPTS_DIR / f"{Path(key).name}.md").exists()
    assert f"phases/{child.name}" in record["hoisted_fragments"]
    assert verify(record_dir(repo, RUN)) is None
    child.write_text("altered", encoding="utf-8")
    with pytest.raises(Exception, match="changed"):
        verify(record_dir(repo, RUN))


def test_compose_only_reports_each_phase_child_with_its_bytes_and_leaves_the_record_dir_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    key, text = _compose_with_a_child(monkeypatch, repo)
    out = tmp_path / "out"
    result = hrb.compose_only(repo, RUN, out)
    name = f"phases/{Path(key).name}"
    assert result["children"] == [{"name": name, "bytes": len(text.encode("utf-8")), "under_cap": True}]
    assert (out / name).read_text(encoding="utf-8") == text
    assert verify(out) is None
    assert not (record_dir(repo, RUN) / "phases").exists()
