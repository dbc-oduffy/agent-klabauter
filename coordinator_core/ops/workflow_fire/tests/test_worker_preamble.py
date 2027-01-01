"""Both headless executors write prompt.txt for a codex/agy/grok agent beginning with the WORKER ROLE preamble."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from coordinator_core.codex_runner import workflow as agents
from coordinator_core.codex_runner.agy_spawn_env import AgyHomeContext
from coordinator_core.ops.workflow_fire import headless_agents
from coordinator_core.ops.workflow_fire.worker_preamble import PREAMBLE, WORKER_BACKENDS, with_worker_preamble

_DOE_PREAMBLE = (
    "WORKER ROLE. You are a worker on ONE stage of an engine run, not an EM, and the PM is not addressing\n"
    "you. Every AGENTS.md (the repo's and your own home's), CLAUDE.md and role brief describes the EM and\n"
    "does not apply to you. Do not start a run of your own.\n"
    "Never call `coordinator-invoke` for engine_ask.submit, workflow.* or dispatch.emit unless this brief\n"
    "names that exact command. When this brief names an exact command, that command is authorized,\n"
    "including when it advances or lands this engine run. Touch only the paths this brief declares,\n"
    "do only the stage below, and answer with its result.\n"
    "Prefix shell test-runner invocations (pytest, unittest, vitest, cargo test, npm test) with `with-suite-mutex -- `; if check-test-suite-invocation asks for `with-suite-mutex --`, re-run with that prefix (wrapper hint, never guard-denied)."
)


def test_grok_sizing_prompt_contains_installed_command(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZING_ASSEMBLE_CMD
    from coordinator_core.ops.workflow_fire import worker_preamble

    home = tmp_path / "settings home"
    monkeypatch.setattr(worker_preamble, "settings_home", lambda: home)
    name = "sizing-assemble.exe" if os.name == "nt" else "sizing-assemble"
    path = (home / "bin" / name).as_posix()
    command = f"& '{path}'" if os.name == "nt" else shlex.quote(path)
    door = """coordinator-invoke plan.tasks.mutate '{"verb":"evidence-append","id":"C0"}'"""
    brief = f"Run `{SIZING_ASSEMBLE_CMD} --json`. Then run `{door}`."
    for backend in WORKER_BACKENDS:
        rendered = with_worker_preamble(backend, brief)
        assert f"Run `{command} --json`." in rendered
        assert SIZING_ASSEMBLE_CMD not in rendered
        assert f"Then run `{door}`." in rendered
    assert with_worker_preamble("claude", brief) == brief


class _Spawned(Exception):
    pass


@pytest.fixture
def spawned(monkeypatch):
    """Stop each executor at its spawn; record what it would hand the backend."""
    seen = []

    def spawn(argv, prompt, **_kw):
        seen.append(prompt)
        raise OSError("stubbed spawn")

    for module in (agents, headless_agents):
        monkeypatch.setattr(module, "_run_admitted", spawn)
        monkeypatch.setattr(module, "resolve_codex", lambda **_kw: [sys.executable])
        monkeypatch.setattr(module, "preflight_auth", lambda **_kw: None)
        monkeypatch.setattr(module, "_persona", lambda _t: "persona text")
    monkeypatch.setattr(agents, "_family_argv", lambda *a, **kw: [sys.executable])
    monkeypatch.setattr(agents, "shape_codex_child", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "shape_agy_child", lambda *a, **kw: AgyHomeContext("shaped", None, None))
    monkeypatch.setattr(headless_agents, "shape_codex_child", lambda *a, **kw: None)
    return seen


def test_constant_is_the_pinned_preamble_wording_byte_for_byte():
    assert PREAMBLE == _DOE_PREAMBLE


def test_preamble_bans_only_the_named_ops_not_all_of_coordinator_invoke():
    for backend in WORKER_BACKENDS:
        text = with_worker_preamble(backend, "body")
        assert "engine_ask.submit" in text
        assert "workflow.*" in text
        assert "dispatch.emit" in text
        assert "unless this brief\nnames that exact command" in text
        assert "never call `coordinator-invoke`." not in text
        assert "dispatch.ask_stage" not in text
        assert "with-suite-mutex --" in text
        assert "check-test-suite-invocation" in text
        assert "wrapper hint, never guard-denied" in text


@pytest.mark.parametrize("backend", ["codex", "agy", "grok"])
def test_workflow_executor_prompt_begins_with_preamble(tmp_path, spawned, backend):
    with pytest.raises(agents.AgentFailed, match="spawn failed"):
        agents.run_agent("do it", {"agentType": "coordinator:sizing-scout"}, repo_root=tmp_path,
                         artifact_dir=tmp_path / "art", backend=backend)
    text = (tmp_path / "art" / "prompt.txt").read_text(encoding="utf-8")
    assert text.startswith(PREAMBLE + "\n\n")
    # On Windows the executor adds its platform note after the preamble; WORKER ROLE must still lead.
    body = text[len(PREAMBLE) + 2:]
    if backend == "codex":
        edit_note, body = body.split("\n\n", 1)
        assert "use apply_patch for that edit" in edit_note
        assert "Do not edit when the stage is read-only." in edit_note
    if backend == "grok":
        tool_note, body = body.split("\n\n", 1)
        assert tool_note.startswith("Grok stage tools:")
    platform_note, body = body.split("\n\n", 1)
    if os.name == "nt":
        assert platform_note.startswith("Native execution platform: Windows.")
    assert "run no cd" in platform_note and "even where the task text asks for one" in platform_note
    assert body.startswith("Agent definition (coordinator:sizing-scout)")
    assert text.count("WORKER ROLE.") == 1
    assert text.endswith("do it")
    if backend == "codex":
        assert spawned[0] == text


def test_headless_executor_prompt_begins_with_preamble(tmp_path, spawned):
    with pytest.raises(headless_agents.AgentFailed, match="spawn failed"):
        headless_agents.run_agent("do it", {"agentType": "coordinator:sizing-scout"}, repo_root=tmp_path,
                                  artifact_dir=tmp_path / "art", backend="codex")
    text = (tmp_path / "art" / "prompt.txt").read_text(encoding="utf-8")
    assert text.startswith(PREAMBLE + "\n\n")
    assert "Agent definition (coordinator:sizing-scout)" in text
    assert spawned[0].startswith(PREAMBLE + "\n\n")


def test_claude_backend_prompt_is_unchanged():
    assert with_worker_preamble("claude", "body") == "body"
    assert all(with_worker_preamble(b, "body") == PREAMBLE + "\n\nbody" for b in WORKER_BACKENDS)


def test_grok_preamble_rewrites_both_launcher_spellings(tmp_path, monkeypatch):
    """The prompt a grok worker receives spells both launcher forms as one absolute path."""
    if os.name == "nt":
        pytest.skip("POSIX grok rewrite; Windows strips the expansion to a bare name first")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    simple = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.agent-coordinator-settings}/bin/coordinator-invoke" dispatch.emit'
    nested = '"${COORDINATOR_SETTINGS_HOME:-${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings}/bin/coordinator-invoke" dispatch.ask_stage'
    text = with_worker_preamble("grok", simple + "\n" + nested)
    absolute = (tmp_path / "bin" / "coordinator-invoke").as_posix()
    assert "${" not in text and "COORDINATOR_SETTINGS_HOME" not in text and "CLAUDE_HOME" not in text
    assert text.count(absolute) == 2
    assert f"{absolute} dispatch.emit" in text and f"{absolute} dispatch.ask_stage" in text


@pytest.mark.parametrize("door_pin", [False, True])
def test_review_runner_reaches_installed_engine_without_python_on_path(tmp_path, monkeypatch, door_pin):
    from coordinator_core.ops.workflow_fire import worker_preamble
    from coordinator_core.warm import engine_root

    shell = shutil.which("pwsh" if os.name == "nt" else "sh")
    if shell is None:
        pytest.skip("native shell unavailable")
    settings = tmp_path / "installed settings"
    bin_dir = settings / "bin"
    bin_dir.mkdir(parents=True)
    (settings / "engine-site").mkdir()
    (settings / "engine-site/.engine-site-stamp").write_text(f"{sys.version_info.major}.{sys.version_info.minor}\n")
    (settings / "engine-site/reverify_dep.py").write_text("ORIGIN = 'installed reverify runner'\n")
    installed = tmp_path / "installed engine"
    package = installed / "coordinator_core"
    (package / "ops").mkdir(parents=True)
    (package / "_engine_stamp").write_text("sha:" + "a" * 40)
    source_package = engine_root.current_engine_clone() / "coordinator_core"
    monkeypatch.setattr(engine_root, "current_engine_clone", lambda: tmp_path / "unstamped emitter")
    (package / "__init__.py").write_text(f"__path__.append({str(source_package)!r})\n")
    (package / "ops/__init__.py").touch()
    (package / "run_engine_module.py").write_text((source_package / "run_engine_module.py").read_text())
    (package / "ops/test_leg_run.py").write_text("from reverify_dep import ORIGIN\nprint(ORIGIN)\n")
    (bin_dir / "door.engine-root.txt").write_text(str(installed) + "\n")
    (bin_dir / "door.python.txt").write_text(sys.executable + "\n")
    consumer = tmp_path / "consumer"
    (consumer / "coordinator_core").mkdir(parents=True)
    (consumer / "coordinator_core/__init__.py").write_text("raise RuntimeError('consumer package used')\n")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_DOOR_ENGINE_ROOT", raising=False)
    expected = "installed reverify runner"
    if door_pin:
        pinned = tmp_path / "pinned engine"
        shutil.copytree(installed, pinned)
        expected = "pinned reverify runner"
        (pinned / "coordinator_core/ops/test_leg_run.py").write_text(
            "from reverify_dep import ORIGIN\nprint(ORIGIN.replace('installed', 'pinned'))\n"
        )
        monkeypatch.setenv("COORDINATOR_DOOR_ENGINE_ROOT", str(pinned))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", str(consumer))

    command = worker_preamble.bind_engine_commands("python -m coordinator_core.ops.test_leg_run --help", backend="codex")
    shell_args = ["-NoProfile", "-Command"] if os.name == "nt" else ["-c"]
    result = subprocess.run([shell, *shell_args, command], cwd=consumer, capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


def test_bootstrap_child_env_carries_engine_root_but_never_engine_site(tmp_path, monkeypatch):
    from pathlib import Path

    from coordinator_core.ops.workflow_fire import worker_preamble

    settings = tmp_path / "settings"
    site = settings / "engine-site"
    site.mkdir(parents=True)
    (site / ".engine-site-stamp").write_text(f"{sys.version_info.major}.{sys.version_info.minor}\n")
    real_root = Path(worker_preamble.__file__).resolve().parents[3]
    root = tmp_path / "probe_root"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core/__init__.py").write_text(f"__path__.append({str(real_root / 'coordinator_core')!r})\n")
    (root / "probe_env.py").write_text(
        "import os, subprocess, sys\n"
        "assert any(p == os.environ['COORDINATOR_ENGINE_ROOT'] for p in sys.path)\n"
        "assert any(p.endswith('engine-site') for p in sys.path)\n"
        "child = subprocess.run([sys.executable, '-c', 'import sys, coordinator_core; print(\"|\".join(sys.path))'],\n"
        "                       capture_output=True, text=True, check=True).stdout.strip()\n"
        "print(os.environ['PYTHONPATH'] + '@@' + os.environ['COORDINATOR_ENGINE_ROOT'] + '@@' + child)\n"
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    result = subprocess.run(
        [sys.executable, str(real_root.joinpath(*worker_preamble._RUNNER_REL)), str(root), "--home", str(settings), "probe_env"],
        capture_output=True, text=True, timeout=30, cwd=tmp_path,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    pythonpath, engine_root, child_path = result.stdout.strip().split("@@")
    assert pythonpath == engine_root == str(root)
    assert str(site) not in pythonpath.split(os.pathsep)
    assert str(site) not in child_path.split("|")


@pytest.mark.parametrize("backend", ("claude", *WORKER_BACKENDS))
def test_review_commands_bind_the_loaded_engine_at_delivery(backend, monkeypatch):
    from pathlib import Path

    from coordinator_core.ops.workflow_fire import worker_preamble

    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.setenv("PATH", "")
    command = "python -m coordinator_core.ops.test_leg_run --out scratch/res.json -- tests/test_x.py"
    export = "python3 -m coordinator_core.ops.dispatch_emit.clean_overlay_verify --export-run"
    prompt = with_worker_preamble(backend, f"Run `{command}` or `{export}`. Then run python -m pytest.")
    delivered = prompt.replace("\\", "/")
    assert Path(sys.executable).as_posix() in delivered
    assert Path(worker_preamble.__file__).resolve().parents[3].as_posix() in delivered
    assert command not in prompt and export not in prompt
    assert "coordinator_core.ops.test_leg_run --out scratch/res.json -- tests/test_x.py" in prompt
    assert "coordinator_core.ops.dispatch_emit.clean_overlay_verify --export-run" in prompt
    assert "Then run python -m pytest." not in prompt and " -m pytest." in prompt


@pytest.mark.parametrize("executor", [agents, headless_agents], ids=["workflow", "headless"])
def test_rendered_review_legs_never_deliver_a_bare_engine_module(executor, tmp_path, spawned, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose, emit
    from coordinator_core.ops.review_mint.execute_review import _test_leg_clause

    brief = _test_leg_clause(
        "a" * 40, "scratch/base.json", "scratch/tests.json", repo_root=str(tmp_path),
        shell="powershell" if sys.platform == "win32" else "bash",
    )
    brief += emit._baseline_context_clause("a" * 40)
    recovery_prompts = {}

    def capture(prompt, *, label, **_kwargs):
        recovery_prompts[label] = prompt
        return "null"

    monkeypatch.setattr(ask_compose, "_agent", capture)
    ask_compose._review_recover_js(
        head="", anchor="", session_tail="", record_dir="scratch/warp/run-1",
        run_id="run-1", repo_root=str(tmp_path), run_base_sha="a" * 40,
    )
    brief += recovery_prompts[ask_compose.HALT_REVERIFY_LABEL]

    with pytest.raises(executor.AgentFailed, match="spawn failed"):
        executor.run_agent(
            brief, {"agentType": "coordinator:test-verify"}, repo_root=tmp_path,
            artifact_dir=tmp_path / "art", backend="codex",
        )

    delivered, = spawned
    assert not re.search(r"(?<![\w./\\])python(?:3(?:\.\d+)?)?\s+-m\s+coordinator_core\.", delivered)
    assert "coordinator_core.ops.test_leg_run" in delivered
    assert "halt-reverify-tests.json" in delivered
    assert sys.executable.replace("\\", "/") in delivered.replace("\\", "/")



def _doe_family_stage_prompt():
    # Resolved at import: this directory's autouse fixtures isolate the settings home a test sees.
    from pathlib import Path

    from coordinator_core.machine_resolver import registry_get

    root = registry_get("repos.content_root")
    path = Path(root) / "coordinator" / "scripts" / "family_stage_prompt.py" if root else None
    return path if path is not None and path.is_file() else None


_DOE_FAMILY_STAGE_PROMPT = _doe_family_stage_prompt()


def test_doe_family_stage_prompt_preamble_matches_live():
    # The literal above can go stale with DoE; this reads DoE's own constant when a checkout is registered.
    import ast

    path = _DOE_FAMILY_STAGE_PROMPT
    if path is None:
        pytest.skip("no coordinator-content-repo checkout registered on this box")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values = [ast.literal_eval(n.value) for n in ast.walk(tree)
              if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "PREAMBLE" for t in n.targets)]
    assert values == [PREAMBLE], f"{path} PREAMBLE differs from agent-klabauter's worker_preamble.PREAMBLE: port it, or memo agent-klabauter"


def test_sizing_brief_states_usage_so_worker_never_probes_help():
    from coordinator_core.ops.dispatch_emit.ask_contract import SIZING_ASSEMBLE_CMD
    from coordinator_core.ops.workflow_fire.worker_preamble import SIZING_USAGE

    for backend in WORKER_BACKENDS:
        text = with_worker_preamble(backend, f"Run {SIZING_ASSEMBLE_CMD} --tshirt X")
        assert text.endswith(SIZING_USAGE) and "--exit-criterion" in SIZING_USAGE and "never run it with --help" in SIZING_USAGE
        assert SIZING_USAGE not in with_worker_preamble(backend, "no sizing here")


_BASH_TEXT = "FIRST run exactly this one command as its own Bash call: python -m coordinator_core.ops.agent_leg_remote --leg executor"
_PS_TEXT = "Run supplied commands with PowerShell: python -m coordinator_core.ops.agent_leg_remote --leg executor"


@pytest.fixture
def host(monkeypatch, tmp_path):
    """Patch the module-local `os` so `os.name` is chosen per case without touching the global one."""
    import types

    from coordinator_core.ops.workflow_fire import worker_preamble

    monkeypatch.setattr(worker_preamble, "_engine_command_runtime", lambda: ("/py/python", PurePosixPath("/eng")))
    monkeypatch.setattr(worker_preamble, "settings_home", lambda: tmp_path / "home")

    def set_os(name: str):
        monkeypatch.setattr(worker_preamble, "os", types.SimpleNamespace(name=name, environ=os.environ))
        return worker_preamble

    return set_os


@pytest.mark.parametrize("os_name", ("posix", "nt"))
@pytest.mark.parametrize("shell", ("posix", "powershell"))
def test_bind_engine_commands_explicit_shell_picks_the_call_form(host, os_name, shell):
    out = host(os_name).bind_engine_commands(_BASH_TEXT, shell)
    assert out.count("& '") == (1 if shell == "powershell" else 0)
    assert "run_engine_module.py" in out


def test_shell_for_names_powershell_only_on_windows_and_never_for_a_bash_prompt(host):
    wp = host("nt")
    assert wp.shell_for(_BASH_TEXT) == "posix"
    assert wp.shell_for(_PS_TEXT) == "powershell"
    assert wp.shell_for("a PowerShell call, though the command runs as its own Bash call") == "posix"
    assert wp.shell_for("no tool named") == "posix"
    assert host("posix").shell_for(_PS_TEXT) == "posix"


def test_bind_on_windows_binds_a_bash_naming_prompt_posix_and_a_powershell_naming_prompt_ps(host):
    wp = host("nt")
    bash = wp.bind_engine_commands(_BASH_TEXT)
    assert "& '" not in bash and "/py/python /eng/coordinator_core/run_engine_module.py" in bash
    ps = wp.bind_engine_commands(_PS_TEXT)
    assert "& '/py/python' '/eng/coordinator_core/run_engine_module.py'" in ps


def test_posix_host_binding_is_unchanged_whatever_the_text_names(host):
    wp = host("posix")
    for text in (_BASH_TEXT, _PS_TEXT, "python -m coordinator_core.x"):
        assert "& '" not in wp.bind_engine_commands(text)


def test_with_worker_preamble_on_windows_stays_powershell_even_when_the_body_names_bash(host):
    wp = host("nt")
    for backend in WORKER_BACKENDS:
        assert "& '/py/python'" in wp.with_worker_preamble(backend, _BASH_TEXT)
    assert "& '/py/python'" in wp.with_worker_preamble("codex", "python -m coordinator_core.x")


def test_a_prompt_bound_posix_on_windows_is_not_rebound_by_the_headless_preamble(host):
    wp = host("nt")
    staged = wp.bind_engine_commands(_BASH_TEXT)
    assert not wp.needs_binding(staged)
    assert wp.with_worker_preamble("codex", staged) == PREAMBLE + "\n\n" + staged


def test_bind_engine_commands_refuses_an_unknown_shell(host):
    with pytest.raises(ValueError, match="unknown shell"):
        host("posix").bind_engine_commands(_BASH_TEXT, "cmd")


_GATE_JSON = '{"pythonpath_prepend": ["/pin/a", "/pin b/c"], "env": {"PIN_FLAG": "it\'s"}}'


def _repo(tmp_path, script_body=None, declared=True):
    root = tmp_path / "repo"
    root.mkdir()
    if declared:
        (root / "pyproject.toml").write_text('[tool.coordinator.test_leg]\ngate_env = "gate.py"\n', encoding="utf-8")
    if script_body is not None:
        (root / "gate.py").write_text(script_body, encoding="utf-8")
    return root


@pytest.fixture
def gated(monkeypatch, tmp_path):
    import types

    from coordinator_core.ops.dispatch_emit import repo_gate_env
    from coordinator_core.ops.workflow_fire import worker_preamble

    repo_gate_env.clear_cache()
    monkeypatch.setattr(worker_preamble, "_engine_command_runtime", lambda: ("/py/python", PurePosixPath("/eng")))
    monkeypatch.setattr(worker_preamble, "settings_home", lambda: tmp_path / "home")
    monkeypatch.setattr(repo_gate_env, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=_GATE_JSON, stderr=""),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))
    yield worker_preamble
    repo_gate_env.clear_cache()


@pytest.mark.parametrize("backend", ("codex", "claude"))
def test_declared_repo_brief_carries_gated_interpreter_and_prepend_posix(gated, monkeypatch, tmp_path, backend):
    import types

    monkeypatch.setattr(gated, "os", types.SimpleNamespace(name="posix", environ=os.environ, pathsep=":"))
    root = _repo(tmp_path, "")
    out = gated.with_worker_preamble(backend, "Run `pytest tests/` now.", repo_root=root)
    joined = shlex.quote(os.pathsep.join(["/pin/a", "/pin b/c"]))
    gated_cmd = (
        f"with-suite-mutex -- env PYTHONPATH={joined}${{PYTHONPATH:+:$PYTHONPATH}} "
        f"PIN_FLAG={shlex.quote(chr(105) + 't' + chr(39) + 's')} /py/python -m pytest"
    )
    body, block = out.split("\n\nGATE ENV. ", 1)
    assert f"Run `{gated_cmd} tests/` now." in body
    assert block == (
        "This repo declares a test gate env. Run its tests only as: "
        f"{gated_cmd} <args>. This governs every other pytest command in this brief."
    )


def test_declared_repo_powershell_form_has_no_call_operator_on_assignments(gated, monkeypatch, tmp_path):
    import types

    monkeypatch.setattr(gated, "os", types.SimpleNamespace(name="nt", environ=os.environ, pathsep=";"))
    root = _repo(tmp_path, "")
    out = gated.with_worker_preamble("claude", "", repo_root=root)
    expected = (
        f"$env:PYTHONPATH='{os.pathsep.join(['/pin/a', '/pin b/c'])};' + $env:PYTHONPATH; $env:PIN_FLAG='it''s'; "
        "with-suite-mutex -- & '/py/python' -m pytest"
    )
    assert expected in out
    assert "='&" not in out and "& $env" not in out


@pytest.mark.parametrize("backend", (*WORKER_BACKENDS, "claude"))
def test_undeclared_repo_brief_is_unchanged(gated, tmp_path, backend):
    root = _repo(tmp_path, declared=False)
    prompt = "Run pytest tests/ and python -m coordinator_core.x"
    assert gated.with_worker_preamble(backend, prompt, repo_root=root) == gated.with_worker_preamble(backend, prompt)
    (root / "pyproject.toml").write_text("[tool.other]\nx = 1\n", encoding="utf-8")
    assert gated.with_worker_preamble(backend, prompt, repo_root=root) == gated.with_worker_preamble(backend, prompt)


def test_refused_gate_script_yields_one_refused_line_and_ungated_rewrite(gated, monkeypatch, tmp_path):
    import types

    from coordinator_core.ops.dispatch_emit import repo_gate_env

    monkeypatch.setattr(gated, "os", types.SimpleNamespace(name="posix", environ=os.environ, pathsep=":"))

    def refuse(*a, **k):
        raise repo_gate_env.RepoGateEnvRefused("gate_env script gate.py exited 2: boom")

    monkeypatch.setattr(repo_gate_env, "gate_env_for", refuse)
    root = _repo(tmp_path, "")
    out = gated.with_worker_preamble("codex", "Run `pytest tests/` now.", repo_root=root)
    assert out.count("GATE ENV REFUSED: gate_env script gate.py exited 2: boom") == 1
    assert "GATE ENV." not in out
    assert "/py/python -m pytest tests/" in out and "with-suite-mutex -- env" not in out


def test_module_entry_point_prints_the_gate_block_for_a_declared_repo(tmp_path):
    root = _repo(tmp_path, "import json\nprint(json.dumps({'pythonpath_prepend': ['/pin/a'], 'env': {}}))\n")
    undeclared = tmp_path / "plain"
    undeclared.mkdir()
    run = lambda r: subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.workflow_fire.worker_preamble", "--backend", "codex", "--repo-root", str(r)],
        capture_output=True, text=True, cwd=Path(__file__).resolve().parents[4],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    declared_out, plain_out = run(root), run(undeclared)
    assert declared_out.returncode == 0 and plain_out.returncode == 0, declared_out.stderr + plain_out.stderr
    assert "GATE ENV." in declared_out.stdout and "-m pytest" in declared_out.stdout and "/pin/a" in declared_out.stdout
    assert "GATE ENV" not in plain_out.stdout


def _windows_runtime(monkeypatch, wp, python, root, home):
    from pathlib import PureWindowsPath

    monkeypatch.setattr(wp, "_engine_command_runtime", lambda: (python, PureWindowsPath(root)))
    monkeypatch.setattr(wp, "settings_home", lambda: PureWindowsPath(home))


def test_a_windows_worker_command_runs_in_powershell_and_in_git_bash(host, monkeypatch):
    wp = host("nt")
    _windows_runtime(monkeypatch, wp, r"C:\Users\o\Python312\python.exe", r"C:\dev\agent-klabauter", r"C:\Users\o\.agent-coordinator-settings")
    out = wp.with_worker_preamble("codex", "as its own Bash call\n\npython -m coordinator_core.ops.agent_leg_remote --argv abc")
    assert out.endswith(
        "C:/Users/o/Python312/python.exe C:/dev/agent-klabauter/coordinator_core/run_engine_module.py "
        "C:/dev/agent-klabauter --home C:/Users/o/.agent-coordinator-settings coordinator_core.ops.agent_leg_remote --argv abc"
    )


@pytest.mark.parametrize("python", [r"C:\Program Files\Python\python.exe", r"C:\o'x\python.exe", r"\\srv\py\python.exe", r"C:\a$b\python.exe"])
def test_a_windows_path_that_needs_quotes_keeps_the_call_operator(host, monkeypatch, python):
    wp = host("nt")
    _windows_runtime(monkeypatch, wp, python, r"C:\dev\eng", r"C:\h")
    out = wp.with_worker_preamble("codex", "python -m coordinator_core.x")
    assert "& '" + python.replace("'", "''") + "' " in out
    assert out.endswith(wp.CALL_OPERATOR_NOTE)


def test_the_call_operator_note_is_absent_when_no_command_carries_one(host, monkeypatch):
    wp = host("nt")
    _windows_runtime(monkeypatch, wp, r"C:\py\python.exe", r"C:\dev\eng", r"C:\h")
    assert wp.CALL_OPERATOR_NOTE not in wp.with_worker_preamble("codex", "python -m coordinator_core.x")


def test_shell_for_resolves_a_worker_backend_to_powershell_on_windows_unless_the_prompt_names_bash(host):
    wp = host("nt")
    for backend in WORKER_BACKENDS:
        assert wp.shell_for("run it using the native shell", backend) == "powershell"
        assert wp.shell_for(_BASH_TEXT, backend) == "posix"
    assert wp.shell_for("run it using the native shell", "claude") == "posix"
    assert host("posix").shell_for("run it using the native shell", "codex") == "posix"


def _staged_test_leg_prompt(backend_text: str | None = None) -> str:
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts
    from coordinator_core.ops.review_mint.execute_review import _test_leg_clause

    prompt = backend_text or _test_leg_clause("base", "export.txt", "scratch/out.json", "D:/repo", shell="bash", run_id="r1")
    assert "using the native shell" in prompt or "Bash call" in prompt
    sink: dict[str, str] = {}
    ask_staged_prompts.stage("leg", prompt, sink, record_dir="D:/rec")
    return sink["leg"]


def test_a_staged_execute_review_test_leg_binds_powershell_call_syntax_on_windows(host):
    host("nt")
    bound = _staged_test_leg_prompt()
    assert "& '/py/python' '" in bound and "run_engine_module.py' '" in bound


def test_a_staged_execute_review_test_leg_binds_posix_on_a_posix_host(host):
    host("posix")
    bound = _staged_test_leg_prompt()
    assert "& '" not in bound and "/py/python /eng/coordinator_core/run_engine_module.py" in bound


def test_a_staged_prompt_naming_the_bash_tool_stays_posix_on_windows(host):
    host("nt")
    bound = _staged_test_leg_prompt(_BASH_TEXT)
    assert "& '" not in bound and "/py/python /eng/coordinator_core/run_engine_module.py" in bound
