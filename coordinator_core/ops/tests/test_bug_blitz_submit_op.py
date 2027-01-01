"""bug_blitz.submit the way a Codex EM calls it: `python -m coordinator_core.invoke` as a subprocess with
CODEX_THREAD_ID set and no CLAUDE* variable, plus the op's refusals and fire hand-off in process.

The subprocess case seeds the Codex EM's registration on disk under the tmp COORDINATOR_SETTINGS_HOME through
`external_registry.register_current`; the registered host is the test process's parent, which stays live for
the test, so the child's identity resolves from the on-disk row alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import bug_blitz_submit as op
from coordinator_core.session import external_registry
from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo, tmp_git

pytestmark = [pytest.mark.spawns_process]

THREAD_ID = "01a223e7-4e18-7972-9314-d23bcbc2244b"
TARGETS = "failing-tests: pkg/test_a.py::test_one"
_ENGINE_ROOT = Path(op.__file__).resolve().parents[2]
_FIXTURE_PROFILE = (
    _ENGINE_ROOT / "coordinator_core" / "ops" / "dispatch_emit" / "tests" / "fixtures" / "queue-profiles" / "fixture.yaml"
)
_IDENTITY_VARS = (
    "COORDINATOR_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "GROK_SESSION_ID", "COORDINATOR_AGENT_SESSION",
    "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER",
    "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_PROVIDER", "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN",
)


_CONTENT_ROOT: list[str] = []


@pytest.fixture(autouse=True)
def _capture_content_root() -> None:
    """The content root the harness resolves before a test repoints the settings home."""
    from coordinator_core.content_root import read_content_root

    _CONTENT_ROOT[:] = [read_content_root()]


def _seed_content_root(settings: Path) -> None:
    """Point the tmp settings home at the harness content root, as an install does."""
    pointer = settings / "machine-local" / ".coordinator-content-root"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(_CONTENT_ROOT[0], encoding="utf-8")


def _codex_env(settings: Path) -> dict[str, str]:
    """The child environment: every CLAUDE*/CODEX* and identity variable removed, then the Codex thread set."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "CODEX")) and k not in _IDENTITY_VARS}
    _seed_content_root(settings)
    home = settings.parent / "home"
    plugin = home / ".claude" / "plugins" / "agent-coordinator"
    (plugin / "snippets").mkdir(parents=True, exist_ok=True)
    (plugin / "queue-profiles").mkdir(parents=True, exist_ok=True)
    (plugin / "queue-profiles" / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    env.update(COORDINATOR_SETTINGS_HOME=str(settings), CODEX_THREAD_ID=THREAD_ID, HOME=str(home),
               COORDINATOR_AGENT_TYPE_HOST="coordinator",
               USERPROFILE=str(home),
               PYTHONPATH=os.pathsep.join(filter(None, [str(_ENGINE_ROOT), env.get("PYTHONPATH")])))
    return env


def _repo(tmp_path: Path, branch: str = "work/box/2026-12-21") -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    init_tmp_git_repo(root)
    # A target whose file is not on disk is declined, and a submission of declined targets alone is denied.
    (root / "pkg").mkdir()
    (root / "pkg" / "test_a.py").write_text("def test_one():\n    assert False\n", encoding="utf-8")
    if branch != "main":
        tmp_git(root, "checkout", "-q", "-b", branch)
    return root


def _seed_codex_em(settings: Path, cwd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write the Codex EM row to disk with the real constructor, hosted by this process's live parent."""
    for var in [v for v in os.environ if v.startswith(("CLAUDE", "CODEX"))] + list(_IDENTITY_VARS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    parent = os.getppid()
    monkeypatch.setattr(external_registry, "_is_codex_host", lambda process: process.pid == parent)
    from coordinator_core.session import agent_role

    monkeypatch.setattr(agent_role, "observed_cli_launch",
                        lambda argv: {"native_main": True, "exec_worker": False, "native_role": "em"})
    external_registry.register_current(
        {"session_id": THREAD_ID, "provider": "codex", "cwd": str(cwd), "hook_event_name": "SessionStart",
         "source": "startup"})
    assert external_registry.lookup(THREAD_ID) is not None


def _invoke(root: Path, settings: Path, params: dict, *, raw: bool = False) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "bug_blitz.submit", json.dumps(params)],
        cwd=str(root), env=_codex_env(settings), capture_output=True, text=True, timeout=240,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.stdout.strip(), (done.returncode, done.stderr[-2000:])
    envelope = json.loads(done.stdout)
    if raw:
        return envelope
    assert "result" in envelope, (envelope, done.stderr[-2000:])
    return envelope["result"]


def test_subprocess_codex_em_submits_and_reads_back_run_handle(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path)
    settings = tmp_path / "settings"
    _seed_codex_em(settings, root, monkeypatch)

    result = _invoke(root, settings, {"targets": TARGETS, "fire": False})

    assert "refused" not in result, result
    script = Path(result["script_path"])
    assert script.is_file()
    assert result["run_id"] == script.parent.name
    assert result["sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
    assert (script.parent / "decisions.json").is_file()
    assert "fire" not in result


def test_subprocess_without_a_registered_codex_em_is_refused_unresolved(tmp_path) -> None:
    root = _repo(tmp_path)
    reply = _invoke(root, tmp_path / "settings", {"targets": TARGETS, "fire": False}, raw=True)
    assert reply["refused"] == "bad-request" and "Identity unresolved" in reply["fact"], reply


@pytest.fixture
def em(tmp_path, monkeypatch):
    """In-process EM identity: the op's bound-identity step answers a fixed session."""
    import types

    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    state = types.SimpleNamespace(root=_repo(tmp_path))
    monkeypatch.setattr("coordinator_core.ops.engine_ask_submit._with_bound_identity",
                        lambda params, repo_root: {"session_id": THREAD_ID, "cwd": str(state.root)})
    return state


def test_unknown_arg_is_refused_bad_request(em) -> None:
    result = op._bug_blitz_submit({"targets": TARGETS, "bogus": 1}, em.root)
    assert result["refused"] == "bad-request" and "bogus" in result["reason"], result


def test_main_branch_is_refused_with_the_branch_reason(tmp_path, monkeypatch) -> None:
    root = _repo(tmp_path, branch="main")
    monkeypatch.setattr("coordinator_core.ops.engine_ask_submit._with_bound_identity",
                        lambda params, repo_root: {"session_id": THREAD_ID, "cwd": str(root)})
    result = op._bug_blitz_submit({"targets": TARGETS, "fire": False}, root)
    assert result["refused"] == "gate-refused" and "default branch" in result["reason"], result


def test_agent_id_is_refused(em) -> None:
    result = op._bug_blitz_submit({"targets": TARGETS, "fire": False, "agent_id": "sub-1"}, em.root)
    assert "refused" in result and "run_id" not in result, result


def test_default_fire_passes_expected_sha_and_the_hooks_fire_args(em, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import op as fire_op

    calls: list[dict] = []
    monkeypatch.setattr(fire_op, "_workflow_fire", lambda params, root: calls.append(params) or {"fire_id": "f" * 32})
    from coordinator_core.hooks import submit_bug_blitz as hook

    profiles = em.root.parent / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(hook, "_profile_dir", lambda: str(profiles))
    result = op._bug_blitz_submit({"targets": TARGETS}, em.root)

    assert "refused" not in result, result
    assert result["fire"] == {"fire_id": "f" * 32} and "fire_error" not in result
    assert len(calls) == 1
    assert calls[0]["expected"] == result["sha256"]
    assert calls[0]["args"] == result["fire_args"]
    assert calls[0]["script_path"] == result["script_path"] and calls[0]["run_id"] == result["run_id"]


@pytest.mark.parametrize("fired", [{"refused": "sha-mismatch", "reason": "x"}, {}, RuntimeError("boom")])
def test_failed_fire_keeps_the_run_handle_and_names_fire_error(em, monkeypatch, fired) -> None:
    from coordinator_core.hooks import submit_bug_blitz as hook
    from coordinator_core.ops.workflow_fire import op as fire_op

    def _fire(params, root):
        if isinstance(fired, Exception):
            raise fired
        return fired

    monkeypatch.setattr(fire_op, "_workflow_fire", _fire)
    profiles = em.root.parent / "queue-profiles"
    profiles.mkdir()
    (profiles / "bug.yaml").write_text(_FIXTURE_PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(hook, "_profile_dir", lambda: str(profiles))

    result = op._bug_blitz_submit({"targets": TARGETS}, em.root)

    assert "refused" not in result and result["run_id"] and result["sha256"], result
    assert result["fire_error"], result
