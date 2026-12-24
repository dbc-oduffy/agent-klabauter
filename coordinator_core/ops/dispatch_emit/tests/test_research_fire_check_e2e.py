"""An emitted research script, run by the real headless runtime, halts before Scout when its fire_check stage refuses the fire's backend."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.dispatch_emit as _pkg
from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.testing.node_host import host

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

_PROBE_ROOT = Path(__file__).parent / "fixtures" / "pipeline_research_probe"
_RUNTIME = Path(__file__).resolve().parents[2] / "workflow_fire" / "runtime.mjs"
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ASK = "Which top-level keys exist in the Claude config file?"
_CHECK_SCHEMA = {
    "type": "object",
    "required": ["ok", "remedy"],
    "properties": {"ok": {"type": "boolean"}, "remedy": {"type": "array", "items": {"type": "string"}}},
}
_REMEDY = "fire this research on a backend whose transcripts can be read"


@pytest.fixture
def repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_pkg, "admission", type("_A", (), {"await_admission": staticmethod(lambda *a, **k: {"verdict": "disabled"})}), raising=False)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "sess-fire-check-e2e")
    return tmp_path


def _content_root(tmp_path: Path, *, with_check: bool) -> Path:
    root = tmp_path / "content"
    shutil.copytree(_PROBE_ROOT, root)
    if with_check:
        directory = root / "pipelines" / "deep-research"
        path = directory / "scouts.manifest.yaml"
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        check = {
            "id": "check", "phase": "Check", "agent_type": "general-purpose", "model": "haiku",
            "template": "scouts-fire-check-template.md", "fire_check": True, "halts_unless": "ok",
            "schema": _CHECK_SCHEMA, "output": "{{scratch_dir}}/fire-check.md",
        }
        doc["stages"][0]["depends_on"] = ["check"]
        doc["stages"].insert(0, check)
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        (directory / "scouts-fire-check-template.md").write_text("Fire backend: {{fire_backend}}. Answer ok.", encoding="utf-8")
    return root


def _emit(monkeypatch, repo, capsys, content_root: Path) -> tuple[Path, Path | None]:
    monkeypatch.setattr(op_module, "_pipeline_content_root", lambda: content_root)
    assert cli_module.main(["--research", "--ask", _ASK]) == cli_module.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    script = Path(out["path"])
    args = out.get("args_path") or out.get("args_file") or out.get("args")
    return script, (Path(args) if isinstance(args, str) else None)


def _fire(script: Path, args: Path | None, backend: str | None, tmp_path: Path) -> list[dict]:
    """Run the real runtime over its stdin/stdout broker; the stub answers the check from the backend named in its prompt."""
    command = ["node", str(_RUNTIME), str(script)]
    if args is not None:
        command.append(str(args))
    if backend is not None:
        command += ["--backend", backend]
    child = host().open(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", creationflags=_NOWIN, cwd=tmp_path,
    )
    events: list[dict] = []
    try:
        for line in child.stdout:
            event = json.loads(line)
            events.append(event)
            if event["type"] in ("agent", "invoke"):
                child.stdin.write(json.dumps({"id": event["id"], "result": _answer(event)}) + "\n")
                child.stdin.flush()
        child.wait(timeout=30)
        assert child.returncode == 0, child.stderr.read()
        return events
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()


def _answer(event: dict):
    label = (event.get("options") or {}).get("label", "")
    if label == "check":
        backend = event["prompt"].split("Fire backend: ")[1].split(".")[0]
        return {"ok": backend != "codex", "remedy": [_REMEDY] if backend == "codex" else []}
    return "done"


def _labels(events: list[dict]) -> list[str]:
    return [(e.get("options") or {}).get("label", "") for e in events if e["type"] == "agent"]


def _result(events: list[dict]) -> dict:
    return next(e for e in reversed(events) if e["type"] == "result")["result"]


def test_a_refused_backend_halts_before_any_scout_and_returns_the_check_remedy(monkeypatch, repo, capsys, tmp_path):
    script, args = _emit(monkeypatch, repo, capsys, _content_root(tmp_path, with_check=True))
    events = _fire(script, args, "codex", tmp_path)
    labels = _labels(events)
    assert "check" in labels and not any(label.startswith("scout") for label in labels)
    halt = _result(events)["segment_halts"][0]
    assert halt["halted"].endswith(".check") and halt["decision_required"] == [_REMEDY]


def test_a_passed_backend_dispatches_the_scouts(monkeypatch, repo, capsys, tmp_path):
    script, args = _emit(monkeypatch, repo, capsys, _content_root(tmp_path, with_check=True))
    events = _fire(script, args, "claude", tmp_path)
    labels = _labels(events)
    assert labels.index("check") < next(i for i, label in enumerate(labels) if label.startswith("scout"))
    assert not _result(events).get("segment_halts")


def test_a_fire_with_no_backend_flag_tells_the_check_unknown(monkeypatch, repo, capsys, tmp_path):
    script, args = _emit(monkeypatch, repo, capsys, _content_root(tmp_path, with_check=True))
    events = _fire(script, args, None, tmp_path)
    prompt = next(e["prompt"] for e in events if e["type"] == "agent" and e["options"].get("label") == "check")
    assert "Fire backend: unknown." in prompt


def test_the_unmodified_fixture_makes_no_check_call(monkeypatch, repo, capsys, tmp_path):
    script, args = _emit(monkeypatch, repo, capsys, _content_root(tmp_path, with_check=False))
    text = script.read_text(encoding="utf-8")
    assert "FIRE_BACKEND" not in text
    events = _fire(script, args, "codex", tmp_path)
    labels = _labels(events)
    assert "check" not in labels and any(label.startswith("scout") for label in labels)
