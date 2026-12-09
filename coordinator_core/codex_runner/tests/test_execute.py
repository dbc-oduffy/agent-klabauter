"""Tests for codex_runner.execute against the fake codex (never the real CLI)."""
import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.codex_runner import codex_spawn_env, execute
from coordinator_core.codex_runner.contract import RunRequest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import Popen

FIXTURES = Path(__file__).parent / "fixtures"
FAKE = str(FIXTURES / "fake_codex.py")

PLAN = """---
title: t
---
# Plan

## Tasks

```yaml plan-tasks
- id: C1
  title: "Edit things"
  surface: src
  writes:
    - src/a.py
    - src/sub/b.py
  body: |
    Make the edit.
  disposition: open
- id: C2
  title: "No writes"
  surface: src
  body: nothing
  disposition: open
- id: C3
  title: "Already done"
  surface: src
  writes:
    - src/c.py
  disposition: coded
```
"""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "repo"
    root.mkdir()
    plan = root / "plan.md"
    plan.write_text(PLAN, encoding="utf-8")
    monkeypatch.setattr(execute, "resolve_codex", lambda: [sys.executable, FAKE])
    argv_out = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_CODEX_ARGV_OUT", str(argv_out))
    (tmp_path / "chome").mkdir()
    (tmp_path / "chome" / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "chome"))
    monkeypatch.delenv("CODEX_RUNNER_ALLOW_API_KEY", raising=False)
    real_env = execute._build_env

    def env_with_fake_knobs(*a, **kw) -> dict[str, str]:
        out = real_env(*a, **kw)
        if not a and "environ" not in kw:
            out.update({k: v for k, v in os.environ.items() if k.startswith("FAKE_CODEX_")})
        return out

    monkeypatch.setattr(execute, "_build_env", env_with_fake_knobs)
    return root, plan, argv_out, tmp_path, monkeypatch


def _jsonl(tmp_path, monkeypatch, paths, extra=()) -> None:
    changes = [{"path": p, "kind": "update"} for p in paths]
    lines = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}]
    if paths:
        for phase in ("in_progress", "completed"):
            lines.append({
                "type": "item.started" if phase == "in_progress" else "item.completed",
                "item": {"id": "i", "type": "file_change", "changes": changes, "status": phase},
            })
    lines.extend(extra)
    lines.append({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 1}})
    f = tmp_path / "events.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_JSONL", str(f))


def _req(root, plan, chunk) -> RunRequest:
    return RunRequest(mode="execute", repo_root=str(root), plan=str(plan), chunk=chunk)


def _run(root, plan, chunk, tmp_path):
    pids = []
    res = execute.run(_req(root, plan, chunk), tmp_path / "run1", pids.append)
    return res, pids


def test_in_scope_file_change_is_ok(env) -> None:
    root, plan, argv_out, tmp_path, mp = env
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py"), str(root / "src" / "sub" / "b.py")])
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok", res.error
    assert res.scope == {"breached": False, "paths": [], "changed": ["src/a.py", "src/sub/b.py"]}
    assert res.usage == {"input_tokens": 3, "output_tokens": 1}
    assert pids == [res.codex_pid]


def test_execute_drains_full_stdout_before_child_exit(env) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [], extra=[{"type": "output", "text": "x" * (1024 * 1024)}])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok", res.error
    assert res.usage == {"input_tokens": 3, "output_tokens": 1}
    assert (tmp_path / "run1" / "events.jsonl").stat().st_size > 1024 * 1024


def test_spawn_form_is_unrestricted_in_shared_tree(env) -> None:
    root, plan, argv_out, tmp_path, mp = env
    _jsonl(tmp_path, mp, [])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok"
    argv = json.loads(argv_out.read_text())
    assert argv[:3] == ["exec", "--json", "--dangerously-bypass-approvals-and-sandbox"]
    assert "--sandbox" not in argv
    from coordinator_core.agent_pipe.start_context import reduction
    keep = list(reduction("codex", "code"))
    assert keep and argv[-1 - len(keep):-1] == keep
    prompt = argv[-1]
    assert "Edit things" in prompt and "Make the edit." in prompt
    assert "- src/a.py" in prompt and "Write only these files" in prompt


def test_out_of_writes_path_is_scope_breach_naming_it(env) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py"), str(root / "src" / "evil.py")])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "scope_breach"
    assert res.scope["paths"] == ["src/evil.py"]
    assert "src/evil.py" in res.error


def test_path_outside_repo_root_is_breach(env) -> None:
    root, plan, _, tmp_path, mp = env
    outside = tmp_path / "elsewhere" / "a.py"
    _jsonl(tmp_path, mp, [str(outside)])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "scope_breach"
    assert len(res.scope["paths"]) == 1


def test_backslash_declared_write_matches(env) -> None:
    root, plan, _, tmp_path, mp = env
    assert execute.audit_scope(
        [{"item": {"type": "file_change", "changes": [{"path": str(root / "src" / "sub" / "b.py")}]}}],
        ["src\\sub\\b.py"],
        str(root),
    )["breached"] is False


@pytest.mark.parametrize("chunk,why", [
    ("C2", "declares no writes"),
    ("C3", "is not open"),
    ("C9", "not found"),
])
def test_refused_before_spawn(env, chunk, why) -> None:
    root, plan, argv_out, tmp_path, mp = env
    _jsonl(tmp_path, mp, [])
    res, pids = _run(root, plan, chunk, tmp_path)
    assert res.status == "failed"
    assert res.error.startswith("refused:") and why in res.error
    assert pids == []
    assert not argv_out.exists()


def test_limit_exhausted_detected(env) -> None:
    root, plan, _, tmp_path, mp = env
    mp.setenv("FAKE_CODEX_JSONL", str(FIXTURES / "limit_exhausted.jsonl"))
    mp.setenv("FAKE_CODEX_EXIT", "1")
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "limit_exhausted"


def test_nonzero_exit_without_events_is_failed(env) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [])
    mp.setenv("FAKE_CODEX_EXIT", "2")
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "failed"
    assert "2" in res.error


@pytest.mark.parametrize("line", [
    "Guard: deny-kill-by-port-or-tree.\n",
    "hook denied.\n\nGuard: `deny-kill-by-port-or-tree`.\n",
])
def test_stderr_guard_denial_is_policy_denial_naming_guard(env, line) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    mp.setenv("FAKE_CODEX_STDERR", line)
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "policy_denial"
    assert "deny-kill-by-port-or-tree" in res.error
    assert res.codex_pid is not None


def test_stderr_guard_denial_wins_over_nonzero_exit_status(env) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [])
    mp.setenv("FAKE_CODEX_EXIT", "1")
    mp.setenv("FAKE_CODEX_STDERR", "Guard: deny-kill-by-port-or-tree.\n")
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "policy_denial"


def test_clean_stderr_keeps_prior_status(env) -> None:
    root, plan, _, tmp_path, mp = env
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    mp.setenv("FAKE_CODEX_STDERR", "warning: something unrelated\n")
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok", res.error


def test_codex_unavailable_is_failed(env) -> None:
    root, plan, _, tmp_path, mp = env

    def boom():
        raise execute.CodexUnavailable("nope")

    mp.setattr(execute, "resolve_codex", boom)
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == "failed" and "unavailable" in res.error and pids == []


def test_api_key_login_refused_before_spawn(env) -> None:
    root, plan, _, tmp_path, mp = env
    (tmp_path / "chome" / "auth.json").write_text('{"auth_mode": "apikey"}', encoding="utf-8")
    mp.setattr(execute.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == "failed" and "API key" in res.error and pids == []


def test_api_key_login_accepted_with_flag_and_env_scrubbed_otherwise(env) -> None:
    root, plan, _, tmp_path, mp = env
    (tmp_path / "chome" / "auth.json").write_text('{"auth_mode": "apikey"}', encoding="utf-8")
    mp.setenv("OPENAI_API_KEY", "sk-x")
    seen = {}
    real = execute.subprocess.Popen

    def spy(argv, **kw) -> "Popen[str]":
        seen.update(kw["env"])
        return real(argv, **kw)

    mp.setattr(execute.subprocess, "Popen", spy)
    mp.setenv("CODEX_RUNNER_ALLOW_API_KEY", "1")
    _jsonl(tmp_path, mp, ["src/a.py"])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok" and seen.get("OPENAI_API_KEY") == "sk-x"
    seen.clear()
    mp.delenv("CODEX_RUNNER_ALLOW_API_KEY")
    (tmp_path / "chome" / "auth.json").write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    _run(root, plan, "C1", tmp_path / "second")
    assert "OPENAI_API_KEY" not in seen and "PATH" in seen


def test_request_flag_admits_api_key_login_and_env(env) -> None:
    root, plan, _, tmp_path, mp = env
    (tmp_path / "chome" / "auth.json").write_text('{"auth_mode": "apikey"}', encoding="utf-8")
    mp.setenv("OPENAI_API_KEY", "sk-x")
    seen = {}
    real = execute.subprocess.Popen

    def spy(argv, **kw) -> "Popen[str]":
        seen.update(kw["env"])
        return real(argv, **kw)

    mp.setattr(execute.subprocess, "Popen", spy)
    _jsonl(tmp_path, mp, ["src/a.py"])
    req = RunRequest(mode="execute", repo_root=str(root), plan=str(plan), chunk="C1", allow_api_key=True)
    res = execute.run(req, tmp_path / "run1", lambda _pid: None)
    assert res.status == "ok" and seen.get("OPENAI_API_KEY") == "sk-x"


def test_unelevated_unproven_root_runs_without_a_sandbox_probe(env) -> None:
    from coordinator_core.codex_runner import sandbox_preflight as sp
    root, plan, argv_out, tmp_path, mp = env
    (tmp_path / "chome" / "config.toml").write_text('[windows]\nsandbox = "unelevated"\n', encoding="utf-8")
    mp.setattr(sp, "_is_windows", lambda: True)
    mp.setattr(codex_spawn_env, "check_pwsh_launchable", lambda env: None)
    mp.setattr(sp, "check_workspace_write", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probed")))
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    res, pids = _run(root, plan, "C1", tmp_path)
    assert not (res.error or "").startswith("refused:") and pids
    assert not (root / sp.WARMUP_RELPATH).exists()


def test_unelevated_proven_root_still_runs(env) -> None:
    import json as _json
    from coordinator_core.codex_runner import sandbox_preflight as sp
    root, plan, argv_out, tmp_path, mp = env
    (tmp_path / "chome" / "config.toml").write_text('[windows]\nsandbox = "unelevated"\n', encoding="utf-8")
    mp.setattr(sp, "_is_windows", lambda: True)
    mp.setattr(codex_spawn_env, "check_pwsh_launchable", lambda env: None)
    rec = root / sp.PROVEN_ROOTS_RELPATH
    rec.parent.mkdir(parents=True)
    rec.write_text(_json.dumps([str(root)]), encoding="utf-8")
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    res, _ = _run(root, plan, "C1", tmp_path)
    assert not (res.error or "").startswith("refused:")


def test_windowsapps_pwsh_refused_before_spawn(env) -> None:
    import subprocess
    from coordinator_core.codex_runner import sandbox_preflight as sp
    root, plan, argv_out, tmp_path, mp = env
    store = tmp_path / "Microsoft" / "WindowsApps"
    store.mkdir(parents=True)
    (store / "pwsh.exe").write_text("", encoding="utf-8")
    mp.setattr(sp, "_is_windows", lambda: True)
    mp.setenv("ProgramFiles", str(tmp_path))
    mp.setattr(execute, "_child_env", lambda requested: {"Path": str(store), "ProgramFiles": str(tmp_path)})
    mp.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == execute.STATUS_FAILED
    assert "WindowsApps" in res.error and str(tmp_path / "PowerShell" / "7") in res.error
    assert pids == []


def test_popen_receives_the_helper_env_with_writable_temp(env) -> None:
    import subprocess
    root, plan, argv_out, tmp_path, mp = env
    built = []

    def fake_shape(child, *, writable_root, **kw):
        child["SHAPED"] = "1"
        built.append(child)
        return child

    calls = []

    def counting_child_env(requested) -> dict[str, str]:
        calls.append(requested)
        return {"PATH": os.environ.get("PATH", "")}

    mp.setattr(execute, "shape_codex_child", fake_shape)
    mp.setattr(execute, "_child_env", counting_child_env)
    real_popen = subprocess.Popen
    seen = []

    def spy(*a, **k) -> "Popen[str]":
        seen.append(k["env"])
        return real_popen(*a, **k)

    mp.setattr(subprocess, "Popen", spy)
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    _run(root, plan, "C1", tmp_path)
    assert len(calls) == 1 and len(built) == 1
    assert seen and seen[0] is built[0]


def test_real_shape_sets_temp_under_repo_scratch(env) -> None:
    import subprocess
    root, plan, argv_out, tmp_path, mp = env
    real_popen = subprocess.Popen
    seen = []

    def spy(*a, **k) -> "Popen[str]":
        seen.append(k["env"])
        return real_popen(*a, **k)

    mp.setattr(subprocess, "Popen", spy)
    mp.setattr(codex_spawn_env, "check_pwsh_launchable", lambda env: None)
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    _run(root, plan, "C1", tmp_path)
    want = str(root / "scratch" / "codex-tmp")
    assert seen and seen[0]["TEMP"] == want and seen[0]["TMP"] == want
    assert (root / "scratch" / "codex-tmp").is_dir()


def test_execute_carries_no_fixed_codex_wall_bound():
    assert not hasattr(execute, "EXECUTE_TIMEOUT_S")


_CORE = ("pickup", "sizing", "handoff", "workstream-complete")


def _blob(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _plugin(root: Path, names=_CORE) -> Path:
    files = {f"skills/{n}/SKILL.md": f"{n}\n" for n in names}
    files["skills/codex-core-skills.txt"] = "# core\n" + "".join(f"{n}\n" for n in names)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="")
    (root / ".coordinator").mkdir(exist_ok=True)
    (root / ".coordinator" / "expected-manifest.json").write_text(
        json.dumps({"schema": 1, "paths": {rel: _blob(text.encode()) for rel, text in files.items()}}), encoding="utf-8")
    return root


@pytest.fixture
def projecting(env):
    """execute.run through the real shape_codex_child with the published pin bound to a full four-skill plugin."""
    root, plan, argv_out, tmp_path, mp = env
    full = _plugin(tmp_path / "full")
    pin = {"coordinator": "182bd4cceeae",
           "manifest_blob": _blob((full / ".coordinator" / "expected-manifest.json").read_bytes()),
           "required": list(_CORE), "files": {}}
    mp.setattr(codex_spawn_env, "_load_pin", lambda: pin)
    mp.setattr(codex_spawn_env, "check_pwsh_launchable", lambda env: None)
    _jsonl(tmp_path, mp, [str(root / "src" / "a.py")])
    real_child_env = execute._child_env

    def bind(plugin: Path) -> None:
        mp.setattr(
            execute, "_child_env",
            lambda requested: {**real_child_env(requested), "CLAUDE_PLUGIN_ROOT": str(plugin)})

    return root, plan, tmp_path, full, bind


def test_run_pinned_source_receipt_projected_all_four(projecting) -> None:
    root, plan, tmp_path, full, bind = projecting
    bind(full)
    res, _ = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok", res.error
    assert res.skills_projection["status"] == "projected"
    assert res.skills_projection["skills"] == list(_CORE) and res.skills_projection["missing"] == []
    assert res.skills_projection["pin"] == "182bd4cceeae" and res.skills_projection["root"] == str(full)
    assert res.to_dict()["skills_projection"] == res.skills_projection
    from coordinator_core.codex_runner.contract import RunResult
    assert RunResult.from_dict(json.loads(json.dumps(res.to_dict()))) == res


def test_run_stale_source_receipt_names_missing(projecting) -> None:
    root, plan, tmp_path, full, bind = projecting
    bind(_plugin(tmp_path / "stale", names=("pickup", "sizing")))
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok", res.error
    assert pids == [res.codex_pid]
    receipt = res.skills_projection
    assert receipt["status"] == "stale" and receipt["missing"] == ["handoff", "workstream-complete"]
    assert receipt["reason"] and receipt["pin"] == "182bd4cceeae"


def test_run_with_no_root_launches_and_records_unavailable(projecting) -> None:
    root, plan, tmp_path, full, bind = projecting
    res, pids = _run(root, plan, "C1", tmp_path)
    assert res.status == "ok" and pids == [res.codex_pid]
    assert res.skills_projection["status"] == "unavailable" and res.skills_projection["reason"] == "plugin-root-missing"


@pytest.mark.parametrize("reason,status", [("drift", "drift"), ("failed", "failed"), ("hash-mismatch", "unavailable")])
def test_receipt_status_is_in_the_shared_vocabulary(reason, status) -> None:
    projection = codex_spawn_env.SkillsProjection(codex_spawn_env.UNAVAILABLE, reason)
    got = codex_spawn_env.projection_receipt(projection)["status"]
    assert got == status and got in codex_spawn_env.PROJECTION_STATUSES


def test_headless_dispatch_receipt_copies_the_launch_projection(projecting, monkeypatch) -> None:
    import subprocess

    from coordinator_core.ops.workflow_fire import headless_agents as agents

    root, plan, tmp_path, full, bind = projecting
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": os.environ.get("PATH", ""), "CLAUDE_PLUGIN_ROOT": str(full)})
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: ["codex"])

    def spawn(argv, prompt, *, artifact_dir, **_kw):
        (artifact_dir / "last.txt").write_text("done", encoding="utf-8")
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        child.wait()
        return child

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    agents.run_agent("x", {}, repo_root=root, artifact_dir=tmp_path / "agent", parent_session_id="sid")
    receipt = json.loads((tmp_path / "agent" / "process.json").read_text(encoding="utf-8"))["skills_projection"]
    assert receipt["status"] == "projected" and receipt["skills"] == list(_CORE)


def _attempt_rig(projecting, monkeypatch, exit_codes):
    import subprocess
    import time

    from coordinator_core.ops.workflow_fire import headless_agents as agents

    root, plan, tmp_path, full, bind = projecting
    monkeypatch.setattr(agents, "_environment", lambda: {"PATH": os.environ.get("PATH", ""), "CLAUDE_PLUGIN_ROOT": str(full)})
    monkeypatch.setattr(agents, "preflight_auth", lambda **_kw: None)
    monkeypatch.setattr(agents, "resolve_codex", lambda **_kw: ["codex"])
    codes = iter(exit_codes)

    def spawn(argv, prompt, *, artifact_dir, stderr, **_kw):
        code = next(codes)
        (artifact_dir / "last.txt").write_text("done", encoding="utf-8")
        if code:
            stderr.write(b"Error: Mistral stream error (1110): The model stream was interrupted "
                         b"before it completed.\n")
            stderr.flush()
        time.sleep(0.02)
        child = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({code})"])
        child.birth_epoch = agents._child_birth(child.pid)
        child.wait()
        return child

    monkeypatch.setattr(agents, "_run_admitted", spawn)
    agents.run_agent("x", {}, repo_root=root, artifact_dir=tmp_path / "agent", parent_session_id="sid")
    return json.loads((tmp_path / "agent" / "process.json").read_text(encoding="utf-8"))


def test_retry_records_every_attempt_linked_to_one_projection(projecting, monkeypatch) -> None:
    receipt = _attempt_rig(projecting, monkeypatch, [1, 0])
    attempts, projection = receipt["attempts"], receipt["skills_projection"]
    assert [a["attempt"] for a in attempts] == [1, 2] and [a["exit_code"] for a in attempts] == [1, 0]
    assert attempts[0]["pid"] != attempts[1]["pid"] and attempts[0]["pid"] and attempts[1]["pid"]
    assert attempts[0]["birth"] != attempts[1]["birth"]
    assert {a["launch_id"] for a in attempts} == {projection["launch_id"]} and projection["launch_id"]
    assert {a["generation"] for a in attempts} == {projection["generation"]}
    assert receipt["pid"] == attempts[1]["pid"]


def test_single_attempt_records_one_attempt(projecting, monkeypatch) -> None:
    receipt = _attempt_rig(projecting, monkeypatch, [0])
    assert len(receipt["attempts"]) == 1 and receipt["attempts"][0]["birth"] is not None
    assert receipt["attempts"][0]["launch_id"] == receipt["skills_projection"]["launch_id"]
