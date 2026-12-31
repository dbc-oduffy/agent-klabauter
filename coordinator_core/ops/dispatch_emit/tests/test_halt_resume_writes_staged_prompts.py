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


def test_s_resume_publishes_admission_but_compose_only_does_not(repo: Path, monkeypatch, tmp_path_factory) -> None:
    from coordinator_core import locked_write
    from coordinator_core.ops.dispatch_emit import script_tier_admission as admission
    from coordinator_core.hooks import block_workflow_unmodeled_agent as tier_hook

    private = tmp_path_factory.mktemp("private-records")
    monkeypatch.setattr(admission, "engine_record_dir", lambda root: private)
    monkeypatch.setattr(locked_write, "_machine_lock_dir", lambda: repo / "locks")
    sizing_path = repo / REL
    sizing = yaml.safe_load(sizing_path.read_text())
    sizing["estimate"]["tshirt"] = "S"
    sizing["route"] = "spec-dispatch"
    sizing_path.write_text(yaml.safe_dump(sizing), encoding="utf-8")
    monkeypatch.setattr(tier_hook, "agent_tiers", lambda: {"plan-author": 3})
    capture = repo / "capture"
    hrb.compose_only(repo, RUN, capture)
    assert not (private / "script-tier-admission").exists()
    record = hrb.build(repo, RUN)
    path = repo / record["composed_script_rel"]
    content = path.read_bytes()
    assert content.count(b"?2:0)") == 2
    assert admission.admitted_content(repo, path) == content
    result = tier_hook._handler({"tool_name": "Workflow", "cwd": str(repo), "tool_input": {"scriptPath": str(path)}})
    assert result["hookSpecificOutput"]["updatedInput"]["script"] == content.decode()

    from coordinator_core.hooks import block_workflow_foreign_emission as foreign_hook
    from coordinator_core.hooks import preuse_workflow_dispatch as dispatch_hook

    original_handler = foreign_hook._handler

    def replace_after_receipt(payload):
        result = original_handler(payload)
        assert result == {}
        replacement = path.with_name("replacement.mjs")
        replacement.write_text("export const unverified = true;\n", encoding="utf-8")
        replacement.replace(path)
        return result

    monkeypatch.setattr(foreign_hook, "_handler", replace_after_receipt)
    result = dispatch_hook._handler({
        "tool_name": "Workflow", "cwd": str(repo), "env": {},
        "tool_input": {"scriptPath": str(path), "args": {"resume": True}},
    }, repo_root=repo)
    output = result["hookSpecificOutput"]
    assert "Receipt verifies:" in output["additionalContext"]
    assert output["updatedInput"] == {"script": content.decode(), "args": {"resume": True}}
    assert admission.admitted_content(repo, path) is None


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


@pytest.mark.parametrize("damage", ["missing", "changed", "manifest", "entry-and-body"])
@pytest.mark.parametrize("explicit_build", [True, False], ids=["build", "recompose"])
def test_first_recovery_returns_and_reuses_the_corrected_gate(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, damage: str, explicit_build: bool,
) -> None:
    rd = ordinary_resume
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    original = victim.read_bytes()
    manifest = rd / PROMPTS_DIR / MANIFEST_FILE
    if damage == "manifest":
        manifest.unlink()
        victim.unlink()
    elif damage == "entry-and-body":
        entries = json.loads(manifest.read_bytes())
        del entries[victim.stem]
        manifest.write_text(json.dumps(entries))
        victim.unlink()
    elif damage == "missing":
        victim.unlink()
    else:
        victim.write_text("tampered", encoding="utf-8")
    real = ask_compose.compose_ask_script
    calls = []

    def count(**kwargs):
        calls.append(1)
        return real(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", count)
    if explicit_build:
        record = hrb.build(repo, RUN)
        script = (repo / record["composed_script_rel"]).read_text(encoding="utf-8")
    else:
        script, reason = hrb.recompose_script(repo, RUN)
        assert script is not None, reason
    assert calls == [1]
    assert victim.read_bytes() == original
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
    previous = hrb.hrr.read(rd, 1000)["hoisted_fragments"]
    sorted((rd / PROMPTS_DIR).glob("*.md"))[0].unlink()
    if damage == "empty-fragments":
        monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: "unusable")
    else:
        monkeypatch.setattr(op, "_write_staged_prompt", lambda path, data: path.write_bytes(b"wrong"))

    start = time.time()
    record = hrb.build(repo, RUN)
    assert record["composed_script_rel"] is None
    assert record["hoisted_fragments"] == previous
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
    script, reason = hrb.recompose_script(repo, RUN)
    assert script is None and "staged write failed" in reason
    assert hrb.hrr.in_backoff(hrb.hrr.read(rd, 1000), time.time())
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
    child.unlink()
    manifest = record_dir(repo, RUN) / PROMPTS_DIR / MANIFEST_FILE
    surviving = json.loads(manifest.read_bytes())
    del surviving[f"phases/{child.name}"]
    manifest.write_text(json.dumps(surviving))

    script, reason = hrb.recompose_script(repo, RUN)
    assert script is not None, reason
    assert child.read_text(encoding="utf-8") == text
    assert verify(record_dir(repo, RUN)) is None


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


@pytest.mark.parametrize("bad", ["stale", "malformed", "absent-source", "untrusted-name"])
def test_old_inventory_never_overrules_a_fresh_composition(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, bad: str,
) -> None:
    rd = ordinary_resume
    stored = hrb.hrr.read(rd, 1000)
    inventory = stored["hoisted_fragments"]
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    original = victim.read_bytes()
    if bad == "absent-source":
        inventory["obsolete-prompt"] = "0" * 64
    elif bad == "untrusted-name":
        inventory["../outside"] = "0" * 64
    else:
        inventory[victim.stem] = "wrong digest" if bad == "malformed" else "0" * 64
    hrb.hrr.write(rd, stored)
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()
    victim.unlink()
    real = ask_compose.compose_ask_script
    calls = []

    def compose(**kwargs):
        calls.append(1)
        return real(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    script, reason = hrb.recompose_script(repo, RUN)
    assert script and not reason and _embedded_gate(script) == (True, False, None)
    assert hrb.recompose_script(repo, RUN) == (script, "")
    assert calls == [1] and victim.read_bytes() == original
    fresh = hrb.hrr.read(rd, 1000)["hoisted_fragments"]
    assert fresh[victim.stem] == hashlib.sha256(original).hexdigest()
    assert "obsolete-prompt" not in fresh and "../outside" not in fresh


@pytest.mark.parametrize("failure", ["compose", "publish", "record"])
@pytest.mark.parametrize("persistent", [False, True])
def test_one_retry_of_the_failed_step_then_backoff_only_on_persistent_failure(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, failure: str, persistent: bool,
) -> None:
    rd = ordinary_resume
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    original = victim.read_bytes()
    victim.unlink()
    prior = hrb.hrr.read(rd, 1000)["hoisted_fragments"]
    compose = ask_compose.compose_ask_script
    publish = hrb.asp.publish_bodies
    attempts = []

    def sometimes(step, call):
        def run(*args, **kwargs):
            attempts.append(step)
            if step == failure and (persistent or attempts.count(step) == 1):
                raise OSError(f"{step} unavailable")
            return call(*args, **kwargs)

        return run

    write_record = hrb.hrr.write

    def write(rd, record):
        if record.get("composed_script_rel"):
            return sometimes("record", write_record)(rd, record)
        return write_record(rd, record)

    with monkeypatch.context() as fault:
        fault.setattr(hrb.hrr, "write", write)
        fault.setattr(ask_compose, "compose_ask_script", sometimes("compose", compose))
        fault.setattr(hrb.asp, "publish_bodies", sometimes("publish", publish))
        script, reason = hrb.recompose_script(repo, RUN)
        assert attempts.count(failure) == 2
        if failure == "publish":
            assert attempts == ["compose", "publish", "publish"] + ([] if persistent else ["record"])
        if failure == "record":
            assert attempts == ["compose", "publish", "record", "record"]
        assert not hrb.building(repo, RUN)
        if persistent:
            assert script is None and f"{failure} unavailable" in reason
            assert not (rd / hrb.COMPOSED_SCRIPT_FILE).exists()
            record = hrb.hrr.read(rd, 1000)
            assert record["gate_verdict"]["halt"]["kind"] == "refusal"
            assert record["hoisted_fragments"] == prior and hrb.hrr.in_backoff(record, time.time())
            before = attempts.copy()
            assert hrb.recompose_script(repo, RUN) == (None, reason)
            assert attempts == before
            record["retry_not_before"] = 0
            hrb.hrr.write(rd, record)
        else:
            assert script and not reason and _embedded_gate(script) == (True, False, None)
    restored, reason = hrb.recompose_script(repo, RUN)
    assert restored and not reason and _embedded_gate(restored) == (True, False, None)
    assert victim.read_bytes() == original and verify(rd) is None


def test_prompt_lock_stall_sets_no_refusal_or_backoff(repo, ordinary_resume, monkeypatch):
    rd = ordinary_resume
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()

    def busy(*args, **kwargs):
        raise hrb.LockTimeout("prompts still locked")

    with monkeypatch.context() as m:
        m.setattr(hrb.asp, "publish_bodies", busy)
        script, reason = hrb.recompose_script(repo, RUN)
    assert script is None and reason.startswith(hrb.PUBLICATION_STALL_PREFIX)
    assert not hrb.hrr.in_backoff(hrb.hrr.read(rd, 1000), time.time())
    restored, reason = hrb.recompose_script(repo, RUN)
    assert restored and not reason and verify(rd) is None


def test_modern_build_whose_record_vanished_cannot_reuse_the_script(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rd = ordinary_resume
    built = hrb.hrr.read(rd, 1000)
    (rd / hrb.hrr.RESUME_FILE).unlink()
    monkeypatch.setattr(hrb, "build", lambda *args: built)
    script, reason = hrb.recompose_script(repo, RUN)
    assert script is None and "changed during publication" in reason and hrb.retry_notice(reason)


def test_recovery_defers_only_its_body_check_and_preserves_a_held_gate(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    rd = ordinary_resume
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    other = repo / "other"
    other_body = record_dir(other, RUN)
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    asp.publish_bodies(other_body / PROMPTS_DIR, {victim.stem: "original"})
    asp.body_path(other_body / PROMPTS_DIR, victim.stem).unlink()
    victim.unlink()

    real = ask_compose.compose_ask_script

    def checked(**kwargs):
        assert ask_gate._staged_body_refusal({"run_id": RUN}, other)["halt"]["staged_body_kind"] == "missing"
        with monkeypatch.context() as held:
            held.setattr(ask_gate, "_peer_merge_held_reply", lambda *a: {"held": "branch held", "held_by": "peer"})
            return real(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", checked)
    text, reason = hrb.recompose_script(repo, RUN)
    assert text is not None, reason
    assert _embedded_gate(text) == (False, True, None)
    assert "branch held" in text
    victim.unlink()
    assert ask_gate._staged_body_refusal({"run_id": RUN}, repo)["halt"]["staged_body_kind"] == "missing"


def test_a_reader_declines_reuse_during_each_publication_step(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp, op

    monkeypatch.setattr(hrb.asp, "PUBLISH_LOCK_TIMEOUT_S", 0.01)
    rd = ordinary_resume
    manifest = rd / PROMPTS_DIR / MANIFEST_FILE
    entries = json.loads(manifest.read_bytes())
    entries["unreferenced"] = hashlib.sha256(b"lost extra").hexdigest()
    manifest.write_text(json.dumps(entries))
    seen = set()

    def around(label, real, *, matches=lambda args: True):
        def write(*args, **kwargs):
            if not matches(args):
                return real(*args, **kwargs)
            assert hrb.recompose_script(repo, RUN)[0] is None
            result = real(*args, **kwargs)
            assert hrb.recompose_script(repo, RUN)[0] is None
            seen.add(label)
            return result

        return write

    monkeypatch.setattr(op, "_write_staged_prompt", around("body", op._write_staged_prompt))
    monkeypatch.setattr(asp, "write_manifest", around("manifest", asp.write_manifest))
    monkeypatch.setattr(hrb, "atomic_write_bytes", around("script", hrb.atomic_write_bytes))
    monkeypatch.setattr(hrb.hrr, "write", around("record", hrb.hrr.write, matches=lambda args: args[1]["composed_script_rel"]))
    script, reason = hrb.recompose_script(repo, RUN)
    assert script is not None, reason
    assert seen == {"body", "manifest", "script", "record"}
    assert "unreferenced" not in json.loads(manifest.read_bytes())
    assert _embedded_gate(script) == (True, False, None)


def test_two_builders_and_a_snapshot_never_mix_script_and_record(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    rd = ordinary_resume
    after_script, release, waiting = Event(), Event(), Event()
    real_compose = ask_compose.compose_ask_script
    real_lock = hrb._generation_lock
    real_write = hrb.hrr.write
    calls = []

    def gate(rd, *, timeout):
        if timeout and after_script.is_set():
            waiting.set()
        return real_lock(rd, timeout=timeout)

    def compose(**kwargs):
        calls.append(len(calls) + 1)
        return real_compose(**kwargs)

    def write(rd, record):
        if record["composed_script_rel"] and not after_script.is_set():
            after_script.set()
            assert release.wait(2)
        return real_write(rd, record)

    delivered = hrb.deliver_script
    monkeypatch.setattr(hrb, "_generation_lock", gate)
    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    monkeypatch.setattr(hrb, "deliver_script", lambda text: f"// generation {calls[-1]}\n" + delivered(text))
    monkeypatch.setattr(hrb.hrr, "write", write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(hrb.build, repo, RUN)
        try:
            assert after_script.wait(2)
            second = pool.submit(hrb.build, repo, RUN)
            assert waiting.wait(2)
            assert calls == [1]
            monkeypatch.setattr(hrb.asp, "PUBLISH_LOCK_TIMEOUT_S", 0.01)
            text, reason = hrb.recompose_script(repo, RUN)
            assert text is None and reason.startswith(hrb.PUBLICATION_STALL_PREFIX)
        finally:
            release.set()
        assert first.result(timeout=3)["composed_script_rel"]
        assert second.result(timeout=3)["composed_script_rel"]
    assert calls == [1, 2]
    kept = (rd / hrb.COMPOSED_SCRIPT_FILE).read_text()
    assert "generation 2" in kept and "generation 1" not in kept
    assert hrb.recompose_script(repo, RUN) == (kept, "")


def test_a_write_error_after_manifest_replacement_leaves_no_reusable_script(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp

    rd = ordinary_resume
    prior = hrb.hrr.read(rd, 1000)["hoisted_fragments"]
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()
    original = asp.write_manifest

    def broken(prompts, inventory):
        original(prompts, inventory)
        raise OSError("failure after manifest replacement")

    monkeypatch.setattr(asp, "write_manifest", broken)
    script, reason = hrb.recompose_script(repo, RUN)
    assert script is None and "failure after manifest replacement" in reason
    assert (rd / PROMPTS_DIR / MANIFEST_FILE).is_file()
    record = hrb.hrr.read(rd, 1000)
    assert record["hoisted_fragments"] == prior and hrb.hrr.in_backoff(record, time.time())
    assert not (rd / hrb.COMPOSED_SCRIPT_FILE).exists()


@pytest.mark.twin_needs_script
def test_staged_twin_reads_the_recovered_kept_script(repo: Path, ordinary_resume: Path) -> None:
    from coordinator_core.ops.dispatch_emit import launcher_staged_twin as twin

    rd = ordinary_resume
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()
    victim = sorted((rd / PROMPTS_DIR).glob("*.md"))[0]
    original = victim.read_bytes()
    victim.unlink()
    raw = b'{"rows":[]}'
    handle = {"path": (rd / "manifest.json").relative_to(repo).as_posix(),
              "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    assert twin.ensure_twin(repo, handle["path"], raw, handle, max_bytes=10_000_000, refuse=ValueError) is None
    assert victim.read_bytes() == original
    assert _embedded_gate((rd / hrb.COMPOSED_SCRIPT_FILE).read_text()) == (True, False, None)


def test_a_writer_cannot_publish_between_the_snapshot_record_and_script_reads(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    rd = ordinary_resume
    original = (rd / hrb.COMPOSED_SCRIPT_FILE).read_text()
    reader = get_ident()
    attempted = Event()
    initial_read = hrb.hrr.read
    initial_lock = hrb._generation_lock
    deliver = hrb.deliver_script

    def lock(rd, *, timeout):
        if get_ident() != reader:
            attempted.set()
        return initial_lock(rd, timeout=timeout)

    monkeypatch.setattr(hrb, "_generation_lock", lock)
    monkeypatch.setattr(hrb, "deliver_script", lambda text: "// rebuilt snapshot\n" + deliver(text))
    with ThreadPoolExecutor(max_workers=1) as pool:
        writers = []

        def read(*args, **kwargs):
            record = initial_read(*args, **kwargs)
            if get_ident() == reader and not writers:
                writers.append(pool.submit(hrb.build, repo, RUN))
                assert attempted.wait(2)
            return record

        monkeypatch.setattr(hrb.hrr, "read", read)
        assert hrb.recompose_script(repo, RUN) == (original, "")
        assert writers[0].result(timeout=3)["composed_script_rel"]
    current = (rd / hrb.COMPOSED_SCRIPT_FILE).read_text()
    assert current.startswith("// rebuilt snapshot\n")
    assert _embedded_gate(current) == _embedded_gate(original)
    assert hrb.recompose_script(repo, RUN) == (current, "")


def test_missing_during_composition_is_repaired_before_the_gate_is_served(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rd = ordinary_resume
    body = next((rd / PROMPTS_DIR).glob("*.md"))
    original = body.read_bytes()
    compose = ask_compose.compose_ask_script
    calls = []

    def remove_then_compose(**kwargs):
        calls.append(1)
        body.unlink()
        return compose(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", remove_then_compose)
    record = hrb.build(repo, RUN)
    script = (repo / record["composed_script_rel"]).read_text(encoding="utf-8")
    assert body.read_bytes() == original and calls == [1]
    assert _embedded_gate(script) == (True, False, None)
    assert hrb.recompose_script(repo, RUN) == (script, "")


@pytest.mark.parametrize("damage", ["script", "receipt", "malformed", "missing", "crlf", "empty"])
def test_cached_script_uses_the_existing_receipt_and_records_replacement(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    from coordinator_core.ops.dispatch_emit import emission_receipt

    rd = ordinary_resume
    kept = rd / hrb.COMPOSED_SCRIPT_FILE
    receipt = emission_receipt.emission_receipt_path(kept)
    compose = ask_compose.compose_ask_script
    calls = []

    def count(**kwargs):
        calls.append(1)
        return compose(**kwargs)

    monkeypatch.setattr(ask_compose, "compose_ask_script", count)
    if damage == "script":
        kept.write_bytes(b"// hand edit\r\n")
    elif damage == "receipt":
        receipt.write_text(json.dumps({"sha256": "0" * 64}), encoding="utf-8")
    elif damage == "malformed":
        receipt.write_bytes(b"{")
    elif damage in {"missing", "empty"}:
        receipt.unlink()
        if damage == "empty":
            kept.write_bytes(b"")
    else:
        crlf = kept.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        kept.write_bytes(crlf)
        extras = {"inventory_sha256": json.loads(receipt.read_bytes())["inventory_sha256"]}
        assert emission_receipt._write_emission_receipt(kept, None, {}, extras=extras)
    old = hashlib.sha256(kept.read_bytes()).hexdigest()
    script, reason = hrb.recompose_script(repo, RUN)
    assert script and not reason and _embedded_gate(script) == (True, False, None)
    assert hrb.recompose_script(repo, RUN) == (script, "")
    assert calls == ([] if damage == "crlf" else [1])
    record = hrb.hrr.read(rd, 1000)
    new = hashlib.sha256(kept.read_bytes()).hexdigest()
    if old != new:
        assert record["script_replacements"] == [f"sha256 {old} -> {new}"]
    if damage in {"script", "empty"}:
        assert old != new and "hand edit" not in script
        again = hrb.build(repo, RUN)
        assert again["script_replacements"][0] == f"sha256 {old} -> {new}"
    if damage == "crlf":
        assert old == new


def test_miswritten_script_retries_publication_without_recomposing(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rd = ordinary_resume
    script = rd / hrb.COMPOSED_SCRIPT_FILE
    script.unlink()
    write = hrb.atomic_write_bytes
    compose = ask_compose.compose_ask_script
    events = []

    def write_once_badly(path, data):
        events.append("write")
        return write(path, b"cut short" if events.count("write") == 1 else data)

    monkeypatch.setattr(hrb, "atomic_write_bytes", write_once_badly)
    monkeypatch.setattr(ask_compose, "compose_ask_script", lambda **kw: events.append("compose") or compose(**kw))
    result, reason = hrb.recompose_script(repo, RUN)
    assert result and not reason and _embedded_gate(result) == (True, False, None)
    assert events == ["compose", "write", "write"]
    assert script.read_bytes() == result.encode("utf-8")


def test_record_storage_unavailable_names_the_error_without_returning_a_script(
    repo: Path, ordinary_resume: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rd = ordinary_resume
    (rd / PROMPTS_DIR / MANIFEST_FILE).unlink()
    calls = []

    def storage_error(path, record):
        calls.append(record.get("retry_not_before"))
        raise OSError("record drive full")

    monkeypatch.setattr(hrb.hrr, "write", storage_error)
    script, reason = hrb.recompose_script(repo, RUN)
    assert not script and "record drive full" in reason and "could not save the retry time" in reason
    assert not (rd / hrb.COMPOSED_SCRIPT_FILE).exists()
    assert len(calls) == 3 and calls[:2] == [None, None] and calls[2] is not None


@pytest.mark.parametrize("reader", ["resume", "submit"])
@pytest.mark.parametrize("damage", [
    "missing-from-both", "no-manifest-or-inventory", "no-manifest-empty-inventory",
    "changed-body-and-both", "changed-body-only", "missing-receipt", "missing-binding", "missing-format",
    "failed-receipt-write", "reordered", "empty", "empty-missing-key", "legacy",
])
def test_resume_inventory_receipt(repo, monkeypatch, reader, damage):
    from coordinator_core.hooks import submit_engine_ask
    from coordinator_core.ops.dispatch_emit import emission_receipt
    from coordinator_core.ops.review_mint.execute_review import _SLICE_FILTER_CLAUSE

    rd = record_dir(repo, RUN)
    kept = rd / hrb.COMPOSED_SCRIPT_FILE
    prompts = rd / PROMPTS_DIR
    manifest = prompts / MANIFEST_FILE
    receipt = emission_receipt.emission_receipt_path(kept)
    name = "review-wave-2"
    body = prompts / (name + ".md")
    corpus = {name: _SLICE_FILTER_CLAUSE, "gate": "check\n"}
    if damage == "missing-from-both":
        corpus.update({f"part-{i}": str(i) for i in range(234)})
    if damage in {"empty", "empty-missing-key", "legacy"}:
        corpus.clear()
    built = []

    def compose(**kwargs):
        built.append(1)
        kwargs["staged_out"].update(corpus)
        if not corpus:
            return "return {};\n"
        return "return slices.length ? prefix+'/prompts/review-wave-2.md' : '';\n"

    monkeypatch.setattr(ask_compose, "compose_ask_script", compose)
    record = hrb.build(repo, RUN)
    inventory = record["hoisted_fragments"]
    assert inventory == hrb.asp.manifest_of(corpus)
    delivered = kept.read_bytes()
    proof = json.loads(receipt.read_bytes())
    if damage == "legacy":
        record.pop("inventory_receipt", None)
        receipt.unlink()
    elif damage == "empty":
        assert proof.get("inventory_sha256") == hashlib.sha256(b"[]").hexdigest()
    elif damage == "empty-missing-key":
        del record["hoisted_fragments"]
    elif damage == "missing-from-both":
        body.unlink()
        del inventory[name]
        hrb.asp.write_manifest(prompts, inventory)
    elif damage.startswith("no-manifest"):
        body.unlink()
        manifest.unlink()
        if damage == "no-manifest-or-inventory":
            del record["hoisted_fragments"]
        else:
            inventory.clear()
    elif damage.startswith("changed-body"):
        body.write_bytes(b"replacement\n")
        if damage == "changed-body-and-both":
            inventory[name] = hashlib.sha256(body.read_bytes()).hexdigest()
            hrb.asp.write_manifest(prompts, inventory)
    elif damage == "missing-receipt":
        receipt.unlink()
    elif damage == "missing-format":
        record.pop("inventory_receipt", None)
    elif damage == "missing-binding":
        proof.pop("inventory_sha256", None)
        receipt.write_text(json.dumps(proof), encoding="utf-8")
    elif damage == "failed-receipt-write":
        def fail(*args, **kwargs):
            raise OSError("read-only receipt")
        with monkeypatch.context() as patch:
            patch.setattr(emission_receipt, "atomic_write_bytes", fail)
            record = hrb.build(repo, RUN)
            assert hrb._kept_snapshot(repo, rd, record) == delivered.decode()
        assert json.loads(receipt.read_bytes()) == proof
    elif damage == "reordered":
        record["hoisted_fragments"] = dict(reversed(list(inventory.items())))
    hrb.hrr.write(rd, record)
    assert kept.read_bytes() == delivered
    reusable = damage in {"reordered", "empty", "legacy"}
    built.clear()
    if reader == "submit":
        spawned = []
        monkeypatch.setattr(submit_engine_ask, "_spawn_recompose", lambda root, run: spawned.append(run) or True)
        monkeypatch.setattr(submit_engine_ask, "_resume_fire_args", lambda *args: {})
        envelope, fire = submit_engine_ask._resume_route(repo, REL, {}, {}, None, None, defer=True)
        assert envelope is None
        assert spawned == ([] if reusable else [RUN])
        assert (fire and fire["path"]) == (str(kept) if reusable else None)
    else:
        assert hrb.recompose_script(repo, RUN) == (delivered.decode(), "")
        assert built == ([] if reusable else [1])
        assert hrb.hrr.read(rd, 1000)["hoisted_fragments"] == hrb.asp.manifest_of(corpus)
        if corpus:
            assert body.read_bytes() == corpus[name].encode()
        assert hrb.recompose_script(repo, RUN) == (delivered.decode(), "")
        assert len(built) == int(not reusable)
