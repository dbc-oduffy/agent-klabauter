"""headless-em-launch: an EM launch writes a grant that passes require_fire_authority; refusals write none."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import headless_em_grant as g

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("headless_em_launch", BIN / "headless-em-launch.py")
hel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hel)

_IDENTITY_VARS = ("COORDINATOR_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                  "COORDINATOR_AGENT_SESSION", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                  "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", g.HEADLESS_EM_TOKEN_ENV)


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in _IDENTITY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(g.SETTINGS_HOME_KEY, str(tmp_path / "settings"))
    user_home = tmp_path / "user-home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    monkeypatch.delenv("npm_config_prefix", raising=False)
    monkeypatch.chdir(tmp_path)
    for fam in ("CODEX", "AGY", "GROK"):
        monkeypatch.delenv(f"COORDINATOR_{fam}_CLI", raising=False)
    (tmp_path / "settings" / "unimatrix" / "agy-plugin" / "skills").mkdir(parents=True)  # agy_grant_guard grants an existing dir only
    (tmp_path / "settings" / "bin").mkdir()
    return tmp_path / "settings"


CODEX_EM_EFFORT = ["-c", 'model_reasoning_effort="medium"']


def _add_dir() -> list[str]:
    from coordinator_core.locked_write import _machine_lock_dir

    return ["--add-dir", str(_machine_lock_dir().parent)]


_GROK_OPS = ("engine_ask.submit", "workflow.fire", "workflow.fire_status", "workflow.fire_wait",
             "workflow.revise")


def _grok_head(platform="linux", settings_home=None, *, model=True, effort=True) -> list[str]:
    exe = Path(settings_home or Path.home() / ".agent-coordinator-settings") / "bin" / (
        "coordinator-invoke.exe" if platform == "win32" else "coordinator-invoke")
    bin_dir = exe.parent
    suffix = ".exe" if platform == "win32" else ""
    workers = [a for n in ("sizing-assemble", "coordinator-doc-new")
               for a in ("--allow", f"Bash({bin_dir / (n + suffix)}:*)")]
    from coordinator_core.agent_pipe.model_tiers import GROK_EM_EFFORT, resolve

    body = ["--permission-mode", "auto",
            *[a for op in _GROK_OPS for a in ("--allow", f"Bash({exe} {op}:*)")], *workers]
    if model:
        body += ["--model", resolve("grok", 3)[1]]
    if effort:
        body += ["--reasoning-effort", GROK_EM_EFFORT]
    return body


def test_grok_workers_may_run_only_named_engine_executables() -> None:
    args = hel._grok_launch_args([], {}, "linux")
    allows = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--allow"]
    bin_dir = Path.home() / ".agent-coordinator-settings" / "bin"
    assert f"Bash({bin_dir / 'sizing-assemble'}:*)" in allows
    assert f"Bash({bin_dir / 'coordinator-doc-new'}:*)" in allows
    assert not any(r in ("Bash(*)", "Bash") or r.startswith("Bash(*") for r in allows)
    assert all(str(bin_dir) in r for r in allows)


def _agy_unimatrix(settings_home=None) -> str:
    return str(Path(settings_home or os.environ[g.SETTINGS_HOME_KEY]) / "unimatrix")


def _agy_bin(settings_home=None) -> str:
    return str(Path(settings_home or os.environ[g.SETTINGS_HOME_KEY]) / "bin")


def _agy_head(cwd=None, settings_home=None, *, model=True, effort=True, print_mode: bool = False,
              sandboxed: bool = False) -> list[str]:
    from coordinator_core.agent_pipe.model_tiers import AGY_EM_EFFORT, LAUNCH_TIERS, resolve

    head = ["--add-dir", cwd or os.getcwd()]
    if sandboxed:
        head += ["--add-dir", str(Path.home() / ".coordinator"),
                 "--add-dir", _agy_bin(settings_home), "--add-dir", _agy_unimatrix(settings_home)]
    else:
        head.append("--dangerously-skip-permissions")
    if model:
        head += ["--model", resolve("agy", LAUNCH_TIERS["em"])[1]]
    if effort:
        head += ["--effort", AGY_EM_EFFORT]
    if print_mode:
        head += ["--disable-slash-commands"]
    return head


def _run(family="codex", env=None, **kw):
    """Launch with a recording spawn; returns (rc, [(cli, argv)], the child's env, else the caller's env)."""
    calls, env = [], {} if env is None else env
    seen = {}

    def spawn(cmd, child_env):
        calls.append((cmd[0], cmd))
        seen.update(child_env)
        return code

    code = kw.pop("code", 0)
    kw.setdefault("open_runs", lambda root, sid: [])
    rc = hel.launch(family, list(kw.pop("extra", ())), which=lambda n: f"/bin/{n}",
                    spawn=spawn, environ=env, **{"platform": "linux", **kw})
    return rc, calls, (dict(seen) if calls else env)


def _fire(monkeypatch, child_env):
    """Run require_fire_authority as the child: its env becomes the process env."""
    for k, v in child_env.items():
        monkeypatch.setenv(k, v)
    return authority.require_fire_authority("s.py", None, cwd=None, native=True, backend="codex")


EXEC_FAMILIES = tuple(f for f in hel.FAMILIES if f != "claude")

#: Mistral's CLI binary is `vibe` (host_registry), not a `mistral` executable.
_CLI_NAME = {"mistral": "vibe"}


@pytest.mark.parametrize("family", EXEC_FAMILIES)
def test_launched_em_passes_require_fire_authority(family, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, env = _run(family, extra=["-m", "x"])
    assert rc == 0
    head = {"codex": [*CODEX_EM_EFFORT, *_add_dir()], "grok": _grok_head(model=False), "agy": _agy_head(model=False),
            "mistral": ["--thinking", "high"]}.get(family, [])
    cli = f"/bin/{_CLI_NAME.get(family, family)}"
    if family == "muse":
        muse_head = ["exec", "--contributor-mode", "off", "--reasoning-effort", "high",
                     "--session-id", env[hel.SESSION_ENV], "--trust-workspace", "--approval-mode", "never", "--json"]
        assert calls == [(cli, [cli, *muse_head, "-m", "x"])]
    else:
        assert calls == [(cli, [cli, *head, "-m", "x"])]
    depth = {key: env.get(key) for key in ("VIBE_ENABLE_BACKGROUND_PROCESSES", "VIBE_INCLUDE_COMMIT_SIGNATURE")}
    assert set(depth.values()) == ({"false"} if family == "mistral" else {None})
    assert g.headless_em_grant_matches(env, env[hel.SESSION_ENV], family)
    caller = _fire(monkeypatch, env)
    assert caller.session_id == env[hel.SESSION_ENV]


def test_explicit_session_id_wins_over_env_and_is_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    rc, _, env = _run(session_id="sess-explicit", env={hel.SESSION_ENV: "sess-env"})
    assert rc == 0 and env[hel.SESSION_ENV] == "sess-explicit"
    assert g.grant_path("sess-explicit").exists() and not g.grant_path("sess-env").exists()


def test_env_session_id_is_used_when_no_flag() -> None:
    _, _, env = _run(env={hel.SESSION_ENV: "sess-env"})
    assert env[hel.SESSION_ENV] == "sess-env" and g.grant_path("sess-env").exists()


def test_grant_for_other_session_does_not_admit(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, env = _run(session_id="sess-a")
    env = {**env, hel.SESSION_ENV: "sess-b"}
    with pytest.raises(ValueError):
        _fire(monkeypatch, env)


@pytest.mark.parametrize("marker", [{"COORDINATOR_AGENT_WORKER": "1"}, {"COORDINATOR_AGENT_ROLE": "worker"}])
def test_worker_env_cannot_mint_a_grant(marker, home) -> None:
    rc, calls, env = _run(env=dict(marker))
    assert rc == hel.REFUSED and not calls
    assert g.HEADLESS_EM_TOKEN_ENV not in env and not (home / "state").exists()


def test_worker_marker_in_child_env_still_refuses_fire(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, env = _run()
    with pytest.raises(ValueError):
        _fire(monkeypatch, {**env, "COORDINATOR_AGENT_WORKER": "1"})


def test_missing_cli_exits_127_and_writes_no_grant(home) -> None:
    calls, env = [], {}
    rc = hel.launch("codex", [], which=lambda n: None, spawn=lambda *a: calls.append(a), environ=env,
                    platform="linux")
    assert rc == 127 and not calls and not (home / "state").exists()


def test_unknown_family_refused(home) -> None:
    rc, calls, _ = _run("gemini")
    assert rc == hel.REFUSED and not calls and not (home / "state").exists()


def test_windows_exec_refused_without_grant(home) -> None:
    rc, calls, env = _run(platform="win32")
    assert rc == hel.REFUSED and not calls and not env and not (home / "state").exists()


def test_windows_prepare_emits_token_without_executing(capsys: pytest.CaptureFixture[str]) -> None:
    calls, env = [], {}
    rc = hel.launch("codex", [], which=lambda n: None, spawn=lambda *a: calls.append(a), environ=env,
                    platform="win32", prepare_only=True, native_executable="codex.exe")
    plan = json.loads(capsys.readouterr().out)
    assert rc == 0 and not calls and not env
    assert plan["argv"] == ["codex.exe", *CODEX_EM_EFFORT, *_add_dir()]
    assert g.headless_em_grant_matches(plan["environment"], plan["session_id"], "codex")


def _win_prepare(family, which, capsys, **kw):
    rc = hel.launch(family, [], which=which, spawn=lambda *a: 0, environ={}, platform="win32",
                    prepare_only=True, **kw)
    return rc, capsys.readouterr()


@pytest.mark.parametrize("family", hel.FAMILIES)
def test_windows_native_exe_on_path_used_as_is(family, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _win_prepare(family, lambda n: f"pathbin/{n}" if n.endswith(".exe") else None, capsys)
    plan = json.loads(out.out)
    tail = _claude_tail(plan.get("session_id"), plan["environment"][g.HEADLESS_EM_TOKEN_ENV]) \
        if family == "claude" else \
        [*CODEX_EM_EFFORT, *_add_dir()] if family == "codex" else \
        _grok_head("win32") if family == "grok" else _agy_head() if family == "agy" else \
        ["--model", "mistral-5-0-flash", "--thinking", "high"] if family == "mistral" else \
        ["exec", "--contributor-mode", "off", "--model", "muse-wonder-1.0",
         "--context-compaction-soft-threshold", "0.396827", "--context-compaction-hard-threshold", "1.0",
         "--reasoning-effort", "high",
         "--session-id", plan["session_id"], "--trust-workspace", "--approval-mode", "never", "--json"] \
        if family == "muse" else []
    argv = _inlined(plan["argv"]) if family == "claude" else plan["argv"]
    assert rc == 0 and argv == [f"pathbin/{_CLI_NAME.get(family, family)}.exe", *tail]
    depth = [plan["environment"].get(key) for key in ("VIBE_ENABLE_BACKGROUND_PROCESSES",
                                                       "VIBE_INCLUDE_COMMIT_SIGNATURE")]
    assert depth == (["false", "false"] if family == "mistral" else [None, None])


def test_windows_codex_cmd_shim_maps_to_native_exe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shim = tmp_path / "codex.cmd"
    exe = (tmp_path / "node_modules" / "@openai" / "codex" / "vendor" / "x86_64-pc-windows-msvc" / "codex" / "codex.exe")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    import platform
    if platform.machine().lower() in {"arm64", "aarch64"}:
        pytest.skip("x64 fixture layout")
    rc, out = _win_prepare("codex", lambda n: str(shim) if n == "codex" else None, capsys)
    assert rc == 0 and json.loads(out.out)["argv"] == [str(exe), *CODEX_EM_EFFORT, *_add_dir()]


@pytest.mark.parametrize("family", hel.FAMILIES)
def test_windows_shim_without_native_package_refused_naming_flag(family, tmp_path: Path, capsys: pytest.CaptureFixture[str], home, monkeypatch: pytest.MonkeyPatch) -> None:
    # resolve_native_cli falls back to the real <home>/.<family>/bin exe; point home at an empty dir.
    for var in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(var, str(tmp_path / "nohome"))
    rc, out = _win_prepare(family, lambda n: str(tmp_path / f"{family}.cmd")
                           if n in (family, _CLI_NAME.get(family)) else None, capsys)
    assert rc == hel.REFUSED and out.out == "" and "--native-executable" in out.err
    assert not (home / "state").exists()


def test_windows_native_executable_flag_wins_over_path(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _win_prepare("agy", lambda n: "pathbin/agy.exe", capsys, native_executable="given/agy.exe")
    assert rc == 0 and json.loads(out.out)["argv"] == ["given/agy.exe", *_agy_head()]


def test_main_parses_family_session_and_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(hel, "launch", lambda family, extra, **k: seen.update(k, family=family, extra=extra) or 0)
    assert hel.main(["grok", "--session-id", "s1", "--prepare-only", "--", "-p", "hi"]) == 0
    assert seen["family"] == "grok" and seen["session_id"] == "s1" and seen["prepare_only"] is True
    assert seen["extra"] == ["-p", "hi"]


def test_main_without_args_refuses() -> None:
    assert hel.main([]) == hel.REFUSED


def _pwsh_env(tmp_path, *, real: bool = True, path_key: str = "Path"):
    """A Windows-shaped caller env: WindowsApps alias dir first, real pwsh dir (when `real`) later."""
    alias = tmp_path / "WindowsApps"
    alias.mkdir()
    (alias / "pwsh.exe").write_text("")
    bin_dir = tmp_path / "private-bin"
    bin_dir.mkdir()
    pf = tmp_path / "ProgramFiles"
    real_dir = pf / "PowerShell" / "7"
    real_dir.mkdir(parents=True)
    if real:
        (real_dir / "pwsh.exe").write_text("")
    inherited = os.pathsep.join([str(bin_dir), str(alias), str(real_dir)])
    return {path_key: inherited, "ProgramFiles": str(pf)}, inherited, alias, real_dir, bin_dir


def _prepare(env, capsys, family="codex", platform="win32"):
    rc = hel.launch(family, [], which=lambda n: None, spawn=lambda *a: 0, environ=env, platform=platform,
                    prepare_only=True, native_executable=f"{family}.exe")
    assert rc == 0
    return json.loads(capsys.readouterr().out)["environment"]


def test_windows_codex_prepare_carries_shaped_path_real_pwsh_first_alias_dropped(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, inherited, alias, real_dir, bin_dir = _pwsh_env(tmp_path)
    shaped = _prepare(env, capsys)["PATH"].split(os.pathsep)
    assert shaped == [str(bin_dir), str(real_dir)]
    assert str(alias) not in shaped


@pytest.mark.parametrize("path_key", ["Path", "PATH"])
def test_windows_codex_prepare_reads_path_by_case_insensitive_key(tmp_path: Path, capsys: pytest.CaptureFixture[str], path_key) -> None:
    env, *_ = _pwsh_env(tmp_path, path_key=path_key)
    assert "PATH" in _prepare(env, capsys)


def test_windows_codex_prepare_without_real_pwsh_emits_no_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, *_ = _pwsh_env(tmp_path, real=False)
    assert "PATH" not in _prepare(env, capsys)


def test_windows_codex_prepare_with_no_caller_path_emits_no_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, *_ = _pwsh_env(tmp_path)
    del env["Path"]
    assert "PATH" not in _prepare(env, capsys)


def test_windows_codex_prepare_with_already_shaped_path_emits_no_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, _, _, real_dir, bin_dir = _pwsh_env(tmp_path)
    env["Path"] = os.pathsep.join([str(bin_dir), str(real_dir)])
    assert "PATH" not in _prepare(env, capsys)


@pytest.mark.parametrize("family", ["codex", "grok", "agy", "claude"])
def test_prepare_environment_carries_the_family_as_agent_provider(family, capsys: pytest.CaptureFixture[str]) -> None:
    assert _prepare({"PATH": "x"}, capsys, family=family, platform="linux")["COORDINATOR_AGENT_PROVIDER"] == family


def test_launch_child_env_carries_the_family_as_agent_provider() -> None:
    rc, calls, env = _run("codex", env={"PATH": "x"})
    assert rc == 0 and env["COORDINATOR_AGENT_PROVIDER"] == "codex"


def test_windows_grok_never_gets_a_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env, *_ = _pwsh_env(tmp_path)
    assert "PATH" not in _prepare(env, capsys, family="grok")


def _fake_invoke(home):
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / ("coordinator-invoke.exe" if os.name == "nt" else "coordinator-invoke")
    exe.write_text("")
    exe.chmod(0o755)
    return bin_dir, exe


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_agy_prepare_path_resolves_coordinator_invoke(platform, home, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bin_dir, exe = _fake_invoke(home)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {"PATH": str(elsewhere), g.SETTINGS_HOME_KEY: str(home)}
    child = _prepare(env, capsys, family="agy", platform=platform)
    entries = child["PATH"].split(os.pathsep)
    assert str(bin_dir) in entries and str(elsewhere) in entries
    assert Path(shutil.which("coordinator-invoke", path=child["PATH"])) == exe


def test_agy_prepare_without_caller_path_still_carries_the_bin_dir(home, capsys: pytest.CaptureFixture[str]) -> None:
    bin_dir, _ = _fake_invoke(home)
    child = _prepare({g.SETTINGS_HOME_KEY: str(home)}, capsys, family="agy", platform="linux")
    assert child["PATH"].split(os.pathsep) == [str(bin_dir)]


def test_agy_prepare_does_not_duplicate_a_bin_dir_already_on_path(home, capsys: pytest.CaptureFixture[str]) -> None:
    bin_dir, _ = _fake_invoke(home)
    env = {"PATH": os.pathsep.join(["x", str(bin_dir)]), g.SETTINGS_HOME_KEY: str(home)}
    child = _prepare(env, capsys, family="agy", platform="linux")
    assert child["PATH"].split(os.pathsep).count(str(bin_dir)) == 1


def test_agy_bin_dir_falls_back_to_default_settings_home_under_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv(g.SETTINGS_HOME_KEY, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    child = _prepare({"PATH": "x"}, capsys, family="agy", platform="linux")
    assert str(tmp_path / ".agent-coordinator-settings" / "bin") in child["PATH"].split(os.pathsep)


def test_settings_bin_dir_redirects_explicit_legacy_home_to_new_when_new_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    legacy = tmp_path / ".coordinator-claude-settings"
    legacy.mkdir()
    env = {g.SETTINGS_HOME_KEY: str(legacy)}
    assert hel._settings_bin_dir(env) == str(legacy / "bin")
    (tmp_path / ".agent-coordinator-settings").mkdir()
    assert hel._settings_bin_dir(env) == str(tmp_path / ".agent-coordinator-settings" / "bin")
    other = tmp_path / "custom"
    assert hel._settings_bin_dir({g.SETTINGS_HOME_KEY: str(other)}) == str(other / "bin")


@pytest.mark.parametrize("family", ["codex", "grok"])
def test_agy_path_shaping_never_touches_other_families(family, home, capsys: pytest.CaptureFixture[str]) -> None:
    _fake_invoke(home)
    env = {"PATH": "x", g.SETTINGS_HOME_KEY: str(home)}
    assert "PATH" not in _prepare(env, capsys, family=family, platform="linux")


def test_non_windows_codex_launch_leaves_the_env_without_a_path_change(tmp_path: Path) -> None:
    env, inherited, *_ = _pwsh_env(tmp_path)
    rc, calls, env = _run("codex", env=env)
    assert rc == 0 and env["Path"] == inherited and "PATH" not in env


class _Done:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


_UID = "1a2b3c4d-1c3d-4e5f-8a9b-0c1d2e3f4a5b"
_CALLER = "cda3f1c9-4718-4f69-b23f-2de4bcfb43a1"


def _claude_tail(sid, token, name=None) -> list[str]:
    return ["--bg", "--resume", sid, *(["-n", name] if name else []),
            "--settings", json.dumps({"env": {hel.SESSION_ENV: sid, hel.PROVIDER_ENV: "claude",
                                              g.HEADLESS_EM_TOKEN_ENV: token}})]


def _inlined(argv) -> list[str]:
    """`argv` with the `--settings` file path replaced by the file's text."""
    at = argv.index("--settings") + 1
    return [*argv[:at], Path(argv[at]).read_text(encoding="utf-8"), *argv[at + 1:]]


def _claude_env() -> dict:
    """A caller env carrying another session's id, with Claude's state under the fixture home."""
    return {"CLAUDE_CONFIG_DIR": str(Path.home() / ".claude"), hel.SESSION_ENV: _CALLER,
            "CLAUDE_CODE_SESSION_ID": _CALLER, "CLAUDE_SESSION_ID": _CALLER}


def _state(rel: str, **data) -> None:
    path = Path.home() / ".claude" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _saved_options(sid) -> list[str]:
    return ["--settings", json.dumps({"env": {hel.SESSION_ENV: sid}})]


def _job(sid, name="fleet-a", saved=None) -> None:
    """A stopped `--bg` job for `sid`, saving the options a launch of it would save."""
    _state(f"jobs/{sid[:8]}/state.json", sessionId=sid, name=name,
           respawnFlags=_saved_options(sid) if saved is None else saved)


def _claude_bg_reply(argv) -> str:
    """What claude prints for `--bg --resume`: flags on a session that has a job start a copy."""
    sid = argv[argv.index("--resume") + 1]
    flagged = any(a.startswith("-") for a in argv[4:])
    if flagged and (Path.home() / ".claude" / "jobs" / sid[:8] / "state.json").exists():
        return "note: keeps its own saved options, so the flags started a copy as deadbeef.\nbackgrounded - deadbeef\n"
    return f"backgrounded - {sid[:8]}\n"


def _bg(platform, capsys, stdout: str | None = None, returncode: int = 0, extra=(), seed_returncode: int = 0,
        stop_returncode: int = 0, daemon: str = "not running\n", environ=None, **kw):
    """Launch claude with a recording runner that answers `--bg --resume` as claude does."""
    seen = []

    def runner(argv, **k) -> _Done:
        if argv[1:3] == ["daemon", "status"]:
            return _Done(daemon, 0 if "pid:" in daemon else 1)
        seen.append((argv, k))
        if argv[1] == "stop":
            return _Done("", stop_returncode)
        if "-p" in argv:
            return _Done("ok\n", seed_returncode)
        return _Done(_claude_bg_reply(argv) if stdout is None else stdout, returncode)

    execs = []
    kw.setdefault("mint", lambda: _UID)
    rc = hel.launch("claude", list(extra), which=lambda n: "claude.exe" if platform == "win32" else "/bin/claude",
                    spawn=lambda *a: execs.append(a), environ=_claude_env() if environ is None else environ, platform=platform, runner=runner,
                    cwd="/repo", **kw)
    out = capsys.readouterr()
    assert not execs
    return rc, seen, out


def _assert_one_id(sid, seen, out, name=None, tail=None) -> None:
    """argv, grant, env and reported id are all `sid`; no caller id survives in the child env."""
    argv, kw = seen[-1]
    env = kw["env"]
    if tail is None:
        assert _inlined(argv)[1:] == _claude_tail(sid, env[g.HEADLESS_EM_TOKEN_ENV], name)
    else:
        assert argv[1:] == tail
    assert env[hel.SESSION_ENV] == sid
    assert "CLAUDE_SESSION_ID" not in env and "CLAUDE_CODE_SESSION_ID" not in env
    assert g.headless_em_grant_matches(env, sid, "claude")
    assert not g.grant_path(_CALLER).exists()
    assert json.loads(out.out)["session_id"] == sid


def _daemon_env(monkeypatch, env) -> None:
    monkeypatch.setattr(hel, "_proc_environ", lambda pid, platform, runner: env)


_DAEMON_UP = "daemon: running\npid: 4242\n"


def test_claude_non_login_env_carries_installed_home_and_bin(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    new = tmp_path / ".agent-coordinator-settings"
    new.mkdir()
    rc, seen, _ = _bg("linux", capsys, name="n", environ={"PATH": "/usr/bin"})
    _, kw = seen[-1]
    assert rc == 0 and kw["env"][g.SETTINGS_HOME_KEY] == str(new)
    assert kw["env"]["PATH"].split(os.pathsep) == ["/usr/bin", str(new / "bin")]


def test_claude_prepare_only_shows_home_and_bin_in_a_non_login_env(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    child = _prepare({}, capsys, family="claude", platform="linux")
    new = tmp_path / ".agent-coordinator-settings"
    assert child[g.SETTINGS_HOME_KEY] == str(new) and str(new / "bin") in child["PATH"].split(os.pathsep)


def test_claude_explicit_legacy_home_is_redirected_to_the_new_one(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    legacy, new = tmp_path / ".coordinator-claude-settings", tmp_path / ".agent-coordinator-settings"
    legacy.mkdir()
    new.mkdir()
    child = _prepare({g.SETTINGS_HOME_KEY: str(legacy)}, capsys, family="claude", platform="linux")
    assert child[g.SETTINGS_HOME_KEY] == str(new)
    other = tmp_path / "custom"
    child = _prepare({g.SETTINGS_HOME_KEY: str(other)}, capsys, family="claude", platform="linux")
    assert child[g.SETTINGS_HOME_KEY] == str(other)


def test_claude_win32_path_has_one_key_and_the_bin(tmp_path, capsys) -> None:
    rc, seen, _ = _bg("win32", capsys, name="n", environ={"Path": "winbin", g.SETTINGS_HOME_KEY: str(tmp_path / "h")})
    _, kw = seen[-1]
    assert rc == 0 and [k for k in kw["env"] if k.upper() == "PATH"] == ["PATH"]
    assert kw["env"]["PATH"].split(os.pathsep) == ["winbin", str(tmp_path / "h" / "bin")]


def test_claude_daemon_with_same_home_runs(tmp_path, monkeypatch, capsys) -> None:
    settings = str(tmp_path / "h")
    _daemon_env(monkeypatch, {g.SETTINGS_HOME_KEY: settings})
    rc, seen, _ = _bg("linux", capsys, name="n", daemon=_DAEMON_UP, environ={g.SETTINGS_HOME_KEY: settings})
    assert rc == 0 and seen


def test_claude_daemon_with_other_home_is_refused_naming_the_stop(tmp_path, monkeypatch, capsys) -> None:
    _daemon_env(monkeypatch, {g.SETTINGS_HOME_KEY: str(tmp_path / "other")})
    rc, seen, out = _bg("linux", capsys, name="n", daemon=_DAEMON_UP, environ={g.SETTINGS_HOME_KEY: str(tmp_path / "h")})
    assert rc == hel.REFUSED and not seen and out.out == ""
    assert "claude daemon stop --any" in out.err and str(tmp_path / "other") in out.err


@pytest.mark.parametrize("ours_set", [False, True])
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_claude_daemon_env_without_a_home_runs_when_ours_is_the_default(platform, ours_set, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    new = tmp_path / ".agent-coordinator-settings"
    new.mkdir()
    _daemon_env(monkeypatch, {"PATH": os.pathsep.join(["/usr/bin", str(new / "bin")])})
    rc, seen, out = _bg(platform, capsys, name="n", daemon=_DAEMON_UP,
                        environ={g.SETTINGS_HOME_KEY: str(new)} if ours_set else {})
    assert rc == 0 and seen and out.err == ""


def test_claude_daemon_path_without_our_bin_runs_with_a_note(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    _daemon_env(monkeypatch, {"PATH": "/usr/bin"})
    rc, seen, out = _bg("linux", capsys, name="n", daemon=_DAEMON_UP, environ={})
    assert rc == 0 and seen
    assert f"no {tmp_path / '.agent-coordinator-settings' / 'bin'} on PATH" in out.err


def test_claude_daemon_home_reached_through_a_link_is_the_same_home(tmp_path, monkeypatch, capsys) -> None:
    real, link = tmp_path / "h", tmp_path / "l"
    real.mkdir()
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("no symlink right")
    _daemon_env(monkeypatch, {g.SETTINGS_HOME_KEY: str(link)})
    rc, seen, _ = _bg("linux", capsys, name="n", daemon=_DAEMON_UP, environ={g.SETTINGS_HOME_KEY: str(real)})
    assert rc == 0 and seen


def test_claude_daemon_env_without_a_home_is_refused_when_ours_is_not_the_default(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    default = tmp_path / ".agent-coordinator-settings"
    _daemon_env(monkeypatch, {"PATH": str(default / "bin")})
    rc, seen, out = _bg("linux", capsys, name="n", daemon=_DAEMON_UP, environ={g.SETTINGS_HOME_KEY: str(tmp_path / "h")})
    assert rc == hel.REFUSED and not seen
    assert f"COORDINATOR_SETTINGS_HOME=unset (default {default})" in out.err
    assert "every background session" in out.err and f"relaunch with COORDINATOR_SETTINGS_HOME={default}" in out.err


def test_claude_no_daemon_runs_silently(capsys) -> None:
    rc, seen, out = _bg("linux", capsys, name="n")
    assert rc == 0 and seen and out.err == ""


def test_claude_unreadable_daemon_env_runs_with_a_note(monkeypatch, capsys) -> None:
    _daemon_env(monkeypatch, None)
    rc, seen, out = _bg("linux", capsys, name="n", daemon=_DAEMON_UP)
    assert rc == 0 and seen and "could not be read" in out.err


def test_claude_win32_daemon_is_allowed_with_a_note(capsys) -> None:
    rc, seen, out = _bg("win32", capsys, name="n", daemon=_DAEMON_UP)
    assert rc == 0 and seen and "not readable on win32" in out.err


def test_claude_prepare_only_never_queries_the_daemon(capsys) -> None:
    def runner(argv, **k) -> None:
        raise AssertionError("runner must not run under --prepare-only")

    rc = hel.launch("claude", [], which=lambda n: "/bin/claude", environ={}, platform="linux",
                    prepare_only=True, runner=runner)
    assert rc == 0


def test_proc_environ_reads_the_linux_environ_file() -> None:
    import subprocess
    if not sys.platform.startswith("linux"):
        pytest.skip("no /proc")
    child = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(30)"],
                             env={"HEL_PROBE": "v", "PATH": os.environ.get("PATH", "")}, stdout=subprocess.PIPE,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert child.stdout.readline().strip() == b"up"
        assert hel._proc_environ(str(child.pid), "linux", None).get("HEL_PROBE") == "v"
    finally:
        child.kill()
        child.wait()
    assert hel._proc_environ("999999999", "linux", None) is None


def test_proc_environ_darwin_parses_ps_output() -> None:
    out = "claude daemon HOME=/srv/x COORDINATOR_SETTINGS_HOME=/srv/x/.s TERM=xterm"
    runner = lambda argv, **k: _Done(out)
    assert hel._proc_environ("9", "darwin", runner) == {g.SETTINGS_HOME_KEY: "/srv/x/.s"}
    assert hel._proc_environ("9", "darwin", lambda argv, **k: _Done("claude daemon")) is None
    assert hel._proc_environ("9", "darwin", lambda argv, **k: _Done("claude daemon HOME=/srv/x")) == {}


def test_help_text_has_a_positional_claude_example() -> None:
    doc = hel.__doc__
    assert 'headless-em-launch.py claude --name NAME [--cwd DIR] -- "first prompt"' in doc


def test_claude_grant_is_accepted() -> None:
    """write_headless_em_grant accepts claude and the grant matches."""
    token = g.write_headless_em_grant("s1", "claude")
    assert g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, "s1", "claude")


@pytest.mark.parametrize("name", [None, "fleet-a"])
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_claude_new_session_is_created_under_the_reported_id(platform, name, capsys) -> None:
    rc, seen, out = _bg(platform, capsys, name=name)
    assert rc == 0
    (seed, seed_kw), (_, kw) = seen
    assert seed[1:] == ["-p", "--session-id", _UID, hel.SEED_PROMPT]
    assert seed_kw["env"][hel.SESSION_ENV] == _UID and seed_kw["timeout"] == hel.SEED_TIMEOUT_S
    assert kw["cwd"] == "/repo" and kw["capture_output"] is True and kw["timeout"] == hel.BG_TIMEOUT_S
    assert kw["encoding"] == seed_kw["encoding"] == "utf-8" and kw["errors"] == "replace"
    _assert_one_id(_UID, seen, out, name)
    assert json.loads(out.out) == {"name": name, "id": _UID[:8], "session_id": _UID}


def test_claude_session_loads_the_box_plugin_unless_the_caller_names_one_or_the_job_keeps_its_own(tmp_path, monkeypatch, capsys) -> None:
    for name in ("coordinator", "hooks-module/watch", "hooks-module/module"):
        (tmp_path / "clone" / name / ".claude-plugin").mkdir(parents=True)
        (tmp_path / "clone" / name / ".claude-plugin" / "plugin.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda: str(tmp_path / "clone"))

    def folders(argv) -> list[str]:
        return [value for flag, value in zip(argv, argv[1:]) if flag == "--plugin-dir"]

    _, seen, _ = _bg("linux", capsys)
    assert folders(seen[-1][0]) == [str(tmp_path / "clone" / p) for p in ("hooks-module/watch", "hooks-module/module", "coordinator")]
    _, seen, _ = _bg("linux", capsys, extra=["--plugin-dir", "/mine"])
    assert folders(seen[-1][0]) == ["/mine"]
    _job(_UID)
    _, seen, _ = _bg("linux", capsys, resume=_UID)
    assert seen[-1][0][1:] == ["--bg", "--resume", _UID]


@pytest.mark.parametrize("name", [None, "fleet-a"])
@pytest.mark.parametrize("value", [_UID, _UID[:8], "fleet-a"])
def test_claude_resume_of_a_stopped_bg_session_passes_no_flags(value, name, capsys) -> None:
    _job(_UID)
    _state("sessions/999999999.x.json", sessionId=_UID, name="fleet-a.machine-a", unimatrixMirror=True, pid=os.getpid())
    rc, seen, out = _bg("linux", capsys, resume=value, name=name, extra=["do it"])
    assert rc == 0 and seen
    _assert_one_id(_UID, seen, out, tail=["--bg", "--resume", _UID, "do it"])


@pytest.mark.parametrize("extra", [["--session-id", _UID], [f"--session-id={_UID}"]])
def test_claude_callers_session_id_after_dashes_governs(extra, capsys) -> None:
    rc, seen, out = _bg("linux", capsys, extra=extra, mint=lambda: "unused")
    assert rc == 0 and seen[0][0][3] == _UID
    _assert_one_id(_UID, seen, out)


@pytest.mark.parametrize("extra", [["-r", _UID], [f"--resume={_UID}"]])
def test_claude_resume_after_dashes_resumes_that_session(extra, capsys) -> None:
    _state("projects/p/" + _UID + ".jsonl")
    rc, seen, out = _bg("linux", capsys, extra=extra)
    assert rc == 0 and seen
    _assert_one_id(_UID, seen, out)


def test_claude_callers_settings_are_merged_and_model_reaches_the_seed(capsys) -> None:
    settings = json.dumps({"env": {"A": "1", hel.SESSION_ENV: _CALLER}, "theme": "x"})
    rc, seen, _ = _bg("linux", capsys, extra=["--settings", settings, "--model", "haiku", "do it"])
    assert rc == 0
    assert seen[0][0][1:] == ["-p", "--session-id", _UID, "--model", "haiku", hel.SEED_PROMPT]
    argv = seen[1][0]
    assert argv.count("--settings") == 1 and argv[-3:] == ["--model", "haiku", "do it"]
    token = seen[1][1]["env"][g.HEADLESS_EM_TOKEN_ENV]
    assert json.loads(_inlined(argv)[argv.index("--settings") + 1]) == {
        "env": {"A": "1", hel.SESSION_ENV: _UID, hel.PROVIDER_ENV: "claude",
                g.HEADLESS_EM_TOKEN_ENV: token}, "theme": "x"}


def test_claude_settings_file_is_merged(tmp_path, capsys) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"theme": "x"}), encoding="utf-8")
    rc, seen, _ = _bg("linux", capsys, extra=["--settings", str(path)])
    argv = _inlined(seen[-1][0])
    merged = json.loads(argv[argv.index("--settings") + 1])
    assert rc == 0 and merged["theme"] == "x" and merged["env"][hel.SESSION_ENV] == _UID


def test_claude_resume_ignores_a_reused_pid(capsys) -> None:
    _job(_UID)
    _state("sessions/1.json", sessionId=_UID, pid=os.getpid(), procStart="not-this-process")
    rc, seen, _ = _bg("linux", capsys, resume=_UID)
    assert rc == 0 and seen


def test_claude_copy_is_seen_when_the_name_is_part_of_the_word(capsys) -> None:
    rc, _, out = _bg("linux", capsys, name="o", stdout="started a copy - 1a2b3c4d\n")
    assert rc == hel.REFUSED and out.out == ""


def test_control_client_outlasts_the_launchers_own_timeouts() -> None:
    spec = importlib.util.spec_from_file_location("unimatrix_control_budget", BIN / "unimatrix-control.py")
    control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(control)
    # seed, --bg, then stop of a wrongly started session
    assert control.run_claude_launch.__kwdefaults__["timeout"] > hel.SEED_TIMEOUT_S + 2 * hel.BG_TIMEOUT_S


def test_control_client_forwards_the_launchers_notice(capsys) -> None:
    spec = importlib.util.spec_from_file_location("unimatrix_control_notice", BIN / "unimatrix-control.py")
    control = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(control)
    said = "headless-em-launch: notice: wakes with its saved options\n"
    reply = control.run_claude_launch(["--resume", _UID], "/repo", "fleet-a",
                                      runner=lambda argv, **k: _Done(f'{{"id": "{_UID[:8]}"}}\n', stderr=said))
    assert reply["ok"] and said in capsys.readouterr().err


@pytest.mark.parametrize("kw", [
    {"session_id": "not-a-uuid"},
    {"session_id": _UID, "extra": ["--session-id", _CALLER]},
    {"resume": "nobody"},
    {"resume": "twin"},
    {"resume": "live"},
    {"resume": "fleet-a", "session_id": _CALLER},
    {"extra": ["--continue"]},
    {"extra": ["--fork-session"]},
    {"extra": ["--resume"]},
])
def test_claude_unsettled_id_is_refused_before_any_grant(kw, home, capsys) -> None:
    _job(_UID)
    _state("jobs/aaaaaaaa/state.json", sessionId="aaaaaaaa-1c3d-4e5f-8a9b-0c1d2e3f4a5b", name="twin")
    _state("jobs/bbbbbbbb/state.json", sessionId="bbbbbbbb-1c3d-4e5f-8a9b-0c1d2e3f4a5b", name="twin")
    _state("sessions/1.json", sessionId="cccccccc-1c3d-4e5f-8a9b-0c1d2e3f4a5b", name="live", pid=os.getpid())
    rc, seen, out = _bg("linux", capsys, **kw)
    assert rc == hel.REFUSED and not seen and out.out == "" and "refused" in out.err
    assert not (home / "state").exists()


@pytest.mark.parametrize("kw,named", [
    ({"extra": ["--model", "haiku"]}, "--model"),
    ({"extra": ["--settings", "{}"]}, "--settings"),
    ({"name": "other"}, "--name"),
])
def test_claude_resume_that_would_copy_is_refused(kw, named, home, capsys) -> None:
    _job(_UID)
    rc, seen, out = _bg("linux", capsys, resume=_UID, **kw)
    assert rc == hel.REFUSED and not seen and named in out.err
    assert not (home / "state").exists()


@pytest.mark.parametrize("saved,missing", [
    ([], f"{hel.SESSION_ENV}={_UID}"),
    (_saved_options(_CALLER), f"{hel.SESSION_ENV}={_UID}"),
    (_saved_options(_UID), "a current EM token"),
])
def test_claude_job_whose_saved_options_lack_the_id_or_token_still_wakes_with_a_notice(saved, missing, capsys) -> None:
    _job(_UID, saved=saved)
    rc, seen, out = _bg("linux", capsys, resume=_UID)
    assert rc == 0 and seen[-1][0][1:] == ["--bg", "--resume", _UID]
    assert "notice" in out.err and missing in out.err and f"claude rm {_UID[:8]}" in out.err
    assert seen[-1][1]["env"][g.HEADLESS_EM_TOKEN_ENV] not in out.err
    assert json.loads(out.out)["session_id"] == _UID


def test_claude_wake_keeps_the_grant_the_saved_token_matches(capsys) -> None:
    token = g.write_headless_em_grant(_UID, "claude")
    _job(_UID, saved=["--settings", json.dumps({"env": {hel.SESSION_ENV: _UID, g.HEADLESS_EM_TOKEN_ENV: token}})])
    rc, seen, out = _bg("linux", capsys, resume=_UID)
    assert rc == 0 and out.err == ""
    assert seen[-1][1]["env"][g.HEADLESS_EM_TOKEN_ENV] == token
    assert g.headless_em_grant_matches({g.HEADLESS_EM_TOKEN_ENV: token}, _UID, "claude")


@pytest.mark.parametrize("failing", ["-p", "--bg"])
def test_claude_failure_messages_never_carry_the_token(failing, capsys) -> None:
    tokens = []

    def runner(argv, **k):
        if argv[1:3] == ["daemon", "status"]:
            return _Done("not running\n", 1)
        tokens.append(k["env"][g.HEADLESS_EM_TOKEN_ENV])
        if failing in argv:
            raise subprocess.TimeoutExpired([*argv, tokens[-1]], 1)
        return _Done("ok\n")

    rc = hel.launch("claude", [], which=lambda n: "/bin/claude", environ=_claude_env(), platform="linux",
                    runner=runner, cwd="/repo", mint=lambda: _UID)
    err = capsys.readouterr().err
    assert rc == hel.REFUSED and "<token>" in err and tokens[-1] not in err


@pytest.mark.parametrize("kw", [
    {"stdout": "backgrounded - deadbeef\n"},
    {"stdout": "started a copy - deadbeef\n"},
])
def test_claude_started_under_another_id_is_stopped_and_not_reported(kw, capsys) -> None:
    rc, seen, out = _bg("linux", capsys, **kw)
    assert rc == hel.REFUSED and out.out == ""
    assert seen[-1][0][1:] == ["stop", "deadbeef"] and "it was stopped" in out.err


def test_claude_copy_that_will_not_stop_is_named(capsys) -> None:
    rc, _, out = _bg("linux", capsys, stdout="backgrounded - deadbeef\n", stop_returncode=1)
    assert rc == hel.REFUSED and "claude stop deadbeef" in out.err


def test_claude_copy_notice_naming_the_requested_session_does_not_stop_it(capsys) -> None:
    rc, seen, out = _bg("linux", capsys, stdout="started a copy - 1a2b3c4d\n")
    assert rc == hel.REFUSED and out.out == "" and all(argv[1] != "stop" for argv, _ in seen)


def test_claude_failed_seed_is_refused(capsys) -> None:
    rc, seen, out = _bg("linux", capsys, seed_returncode=1)
    assert rc == hel.REFUSED and out.out == "" and len(seen) == 1


def test_claude_job_state_naming_another_session_is_refused(capsys) -> None:
    _job(_UID)
    _state("jobs/deadbeef/state.json", sessionId=_CALLER)
    rc, seen, out = _bg("linux", capsys, resume=_UID, stdout="backgrounded - deadbeef\n")
    assert rc == hel.REFUSED and out.out == "" and seen[-1][0][1:] == ["stop", "deadbeef"]


def test_claude_prepare_only_names_one_id_and_the_seed(capsys) -> None:
    rc, seen, out = _bg("win32", capsys, prepare_only=True, name="sid-check")
    plan = json.loads(out.out)
    assert rc == 0 and not seen
    assert plan["session_id"] == plan["environment"][hel.SESSION_ENV] == _UID
    token = plan["environment"][g.HEADLESS_EM_TOKEN_ENV]
    assert _inlined(plan["argv"])[1:] == _claude_tail(_UID, token, "sid-check")
    assert plan["seed_argv"][1:4] == ["-p", "--session-id", _UID]


@pytest.mark.parametrize("kw", [{"stdout": "no id here\n"}, {"returncode": 1}])
def test_claude_bg_failure_or_missing_id_is_refused(kw, capsys: pytest.CaptureFixture[str]) -> None:
    rc, _, out = _bg("linux", capsys, name="n", **kw)
    assert rc == hel.REFUSED and out.out == ""


def test_name_on_non_claude_family_refused(home) -> None:
    rc, calls, _ = _run("codex", name="x")
    assert rc == hel.REFUSED and not calls and not (home / "state").exists()


def test_windows_non_claude_exec_still_refused(home) -> None:
    rc, calls, env = _run("grok", platform="win32")
    assert rc == hel.REFUSED and not calls and not (home / "state").exists()


def test_main_forwards_name_resume_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(hel, "launch", lambda family, extra, **k: seen.update(k, family=family) or 0)
    assert hel.main(["claude", "--name", "n1", "--cwd", "/r"]) == 0
    assert seen["name"] == "n1" and seen["cwd"] == "/r" and seen["resume"] is None
    assert hel.main(["claude", "--resume", "abc123"]) == 0 and seen["resume"] == "abc123"


_OPEN = [{"fire_id": "fire-1", "run_id": "run-1", "stage": "staged", "fire_state": "running"}]


@pytest.mark.parametrize("family", EXEC_FAMILIES)
def test_open_run_makes_a_clean_child_exit_return_3_naming_the_run_and_its_wait(family, capsys):
    asked = []
    rc, calls, env = _run(family, open_runs=lambda root, sid: asked.append(sid) or _OPEN)
    assert rc == hel.EXIT_OPEN_RUNS == 3 and calls
    assert asked == [env[hel.SESSION_ENV]]
    assert capsys.readouterr().err.strip() == (
        "headless-em-launch: run run-1 is staged; wait: coordinator-invoke "
        "workflow.fire_wait '{\"fire_id\": \"fire-1\"}'")


def test_open_run_with_nonzero_child_returns_the_child_code_and_still_reports(capsys):
    rc, *_ = _run(code=7, open_runs=lambda root, sid: _OPEN)
    assert rc == 7 and "run run-1 is staged" in capsys.readouterr().err


def test_open_run_clean_case_returns_the_childs_zero(capsys):
    rc, *_ = _run(open_runs=lambda root, sid: [])
    assert rc == 0 and capsys.readouterr().err == ""


def test_open_run_check_failure_is_not_a_clean_exit(capsys):
    def boom(root, sid):
        raise RuntimeError("not inside a git repository")

    rc, *_ = _run(open_runs=boom)
    assert rc == hel.EXIT_OPEN_RUNS and "exit check failed" in capsys.readouterr().err


def test_open_run_gate_reads_real_fire_records_for_the_launched_session(tmp_path, monkeypatch, capsys):
    import json as _json

    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage
    from coordinator_core.ops.workflow_fire import fire

    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    (reg / "fire-1.json").write_text(_json.dumps(
        {"fire_id": "fire-1", "state": "exited", "run_id": "run-1", "caller_session_id": "sess-x"}))
    write_run_stage(tmp_path, "run-1", "staged")
    rc, *_ = _run(session_id="sess-x", cwd=str(tmp_path), open_runs=None)
    assert rc == 3 and "run run-1 is staged" in capsys.readouterr().err
    write_run_stage(tmp_path, "run-1", "landed")
    rc, *_ = _run(session_id="sess-x", cwd=str(tmp_path), open_runs=None)
    assert rc == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows has no signal deaths: SIGTERM is a plain exit code 15")
def test_spawn_maps_a_signal_death_to_128_plus_signum():
    import sys
    code = hel._spawn([sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
                      dict(os.environ))
    assert code == 128 + 15


def test_exit_check_flag_runs_only_the_check_without_a_family(capsys):
    assert hel.main(["--exit-check", "--session-id", "s1"], open_runs=lambda r, s: _OPEN) == 3
    assert "run run-1 is staged" in capsys.readouterr().err
    assert hel.main(["--exit-check", "--session-id", "s1"], open_runs=lambda r, s: []) == 0


def test_exit_check_flag_requires_a_session_id(capsys):
    assert hel.main(["--exit-check"]) == hel.REFUSED
    assert "--session-id" in capsys.readouterr().err


@pytest.mark.parametrize("family", ["codex", "agy", "grok"])
def test_prepare_only_json_names_the_exit_check_argv(family, capsys):
    import sys
    rc = hel.launch(family, [], which=lambda n: None, environ={}, platform="win32", prepare_only=True,
                    native_executable=f"{family}.exe", session_id="s9")
    plan = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert plan["exit_check"] == [sys.executable, str(Path(hel.__file__).resolve()),
                                  "--exit-check", "--session-id", "s9"]


def test_codex_gets_the_machine_lock_root_as_a_writable_dir() -> None:
    rc, calls, _ = _run("codex", env={"PATH": "x"}, extra=["--model", "m"])
    assert rc == 0 and calls[0][1] == ["/bin/codex", *CODEX_EM_EFFORT, *_add_dir(), "--model", "m"]


def test_codex_exec_takes_the_dir_after_the_subcommand() -> None:
    rc, calls, _ = _run("codex", env={"PATH": "x"}, extra=["exec", "do it"])
    assert rc == 0 and calls[0][1] == ["/bin/codex", *CODEX_EM_EFFORT, "exec", *_add_dir(), "do it"]


@pytest.mark.parametrize(("extra", "want"), [
    (["exec", "--", "-c", "model_reasoning_effort=high"], ['model_reasoning_effort="medium"']),
    (["--config=model_reasoning_effort=high", "exec", "do it"], ["--config=model_reasoning_effort=high"]),
    (["exec", "-cmodel_reasoning_effort=high", "do it"], ["-cmodel_reasoning_effort=high"]),
    (["exec", "resume", "--last", "--config", "model_reasoning_effort=high", "do it"],
     ["model_reasoning_effort=high"]),
])
def test_codex_supervised_exec_preserves_caller_effort(extra, want) -> None:
    rc, calls, _ = _run(extra=extra)
    assert rc == 0
    argv = calls[0][1]
    options = argv[:argv.index("--")] if "--" in argv else argv
    assert [word for word in options if "model_reasoning_effort" in word] == want


def test_codex_supervised_remote_exec_keeps_legacy_effort_and_resume_argv() -> None:
    extra = ["--remote", "ws://127.0.0.1:4242", "-c", "model_reasoning_effort=high",
             "exec", "resume", "thread-id", "continue"]
    rc, calls, child = _run(extra=extra)
    assert rc == 0 and child[hel.PROVIDER_ENV] == "codex"
    assert calls[0][1] == ["/bin/codex", *_add_dir(), *extra]


def test_codex_dir_already_passed_is_not_doubled() -> None:
    rc, calls, _ = _run("codex", env={"PATH": "x"}, extra=_add_dir())
    assert rc == 0 and calls[0][1] == ["/bin/codex", *CODEX_EM_EFFORT, *_add_dir()]


def test_grok_gets_no_add_dir() -> None:
    rc, calls, _ = _run("grok", env={"PATH": "x"}, extra=["x"])
    assert rc == 0 and "--add-dir" not in calls[0][1]


def _agy_prepare(capsys, extra=(), cwd=None) -> list[str]:
    """The agy argv from the default --prepare-only invocation."""
    rc = hel.launch("agy", list(extra), which=lambda n: None, environ={"PATH": "x"}, platform="linux",
                    prepare_only=True, native_executable="agy", session_id="s1", cwd=cwd)
    assert rc == 0
    return json.loads(capsys.readouterr().out)["argv"]


# Flag sources: `agy --help` (1.4.x) lists `--add-dir  Add a directory to the workspace (repeatable)`,
# `--mode  ... (accept-edits, auto, plan)` and `--dangerously-skip-permissions  Auto-approve all tool
# permission requests without prompting`; the permissions doc (docs/research/agent-klabauter-klabauter-on-agy-codex-9c3013
# gap-report) names accept-edits as a per-invocation non-bypass mode.
def test_agy_prepare_grants_cwd_and_coordinator_home_with_accept_edits(capsys) -> None:
    argv = _agy_prepare(capsys, ["-p", "hi", "--output-format", "json"], cwd="work/tree")
    assert argv == ["agy", *_agy_head("work/tree", print_mode=True), "-p", "hi", "--output-format", "json"]


def _skills(tmp_path):
    skills = tmp_path / "sh" / "unimatrix" / "agy-plugin" / "skills"
    (skills / "sizing").mkdir(parents=True)
    (skills / "sizing" / "SKILL.md").write_text("v1", encoding="utf-8")
    return skills


@pytest.fixture
def agy_print_env(home, tmp_path, monkeypatch):
    from coordinator_core.codex_runner import agy_spawn_env

    user_home = tmp_path / "user-home"
    (user_home / ".gemini").mkdir()
    monkeypatch.setattr(agy_spawn_env.temp_layout, "scratch_root", lambda _: tmp_path / "scratch")
    if os.name == "nt":
        # trap: these launches pass platform="linux", and a symlink needs a privilege on Windows; link as the real host does.
        link = agy_spawn_env._link_entry
        monkeypatch.setattr(agy_spawn_env, "_link_entry", lambda src, dst, *, windows: link(src, dst, windows=True))
    return {"HOME": str(user_home), "USERPROFILE": str(user_home), g.SETTINGS_HOME_KEY: str(home)}


def test_agy_grants_bin_and_unimatrix_only_when_sandboxed_never_the_settings_home_or_engine_root(tmp_path, capsys) -> None:
    """Unsandboxed grants only cwd; sandboxed adds <settings home>/bin and <settings home>/unimatrix, never the roots."""
    skills = _skills(tmp_path)
    (tmp_path / "sh" / "bin").mkdir()
    env = {"PATH": "x", g.SETTINGS_HOME_KEY: str(tmp_path / "sh"), "COORDINATOR_ENGINE_ROOT": str(tmp_path / "eng")}
    hel.launch("agy", ["-p", "hi"], which=lambda n: None, environ=env, platform="linux",
               prepare_only=True, native_executable="agy", session_id="s1", cwd="w")
    unsandboxed_argv = json.loads(capsys.readouterr().out)["argv"]
    assert [unsandboxed_argv[i + 1] for i, a in enumerate(unsandboxed_argv) if a == "--add-dir"] == ["w"]

    hel.launch("agy", ["--mode", "accept-edits", "-p", "hi"], which=lambda n: None, environ=env, platform="linux",
               prepare_only=True, native_executable="agy", session_id="s2", cwd="w")
    argv = json.loads(capsys.readouterr().out)["argv"]
    granted = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]
    assert str(tmp_path / "sh" / "bin") in granted and str(tmp_path / "sh" / "unimatrix") in granted
    assert str(skills) not in granted
    assert str(tmp_path / "sh") not in granted and str(tmp_path / "eng") not in granted


def _guarded_launch(tmp_path, stage, agy_print_env):
    _skills(tmp_path)
    env = {**agy_print_env, "PATH": "x", g.SETTINGS_HOME_KEY: str(tmp_path / "sh")}
    return hel.launch("agy", ["--mode", "accept-edits", "-p", "hi"], which=lambda n: None, environ=env, platform="linux",
                      native_executable="agy", session_id="s1", cwd=str(tmp_path),
                      spawn_captured=stage, open_runs=lambda *a: [])


def test_a_write_into_a_granted_dir_refuses_with_agy_grant_tamper_and_discards_output(tmp_path, capsys, agy_print_env) -> None:
    skills = tmp_path / "sh" / "unimatrix" / "agy-plugin" / "skills" / "sizing" / "SKILL.md"

    def stage(cmd, env):
        skills.write_text("tampered", encoding="utf-8")
        return 0, b"STAGE-RESULT", b""

    rc = _guarded_launch(tmp_path, stage, agy_print_env)
    out = capsys.readouterr()
    assert rc == hel.REFUSED
    assert "STAGE-RESULT" not in out.out and "STAGE-RESULT" not in out.err
    refusal = json.loads(out.err.strip().splitlines()[-1])
    assert refusal["refused"] == "agy_grant_tamper" and refusal["paths"] == [str(skills)]
    from coordinator_core import agy_grant_guard
    assert agy_grant_guard.read_marker()["paths"] == [str(skills)]


def test_an_untouched_grant_releases_the_stage_output(tmp_path, capsysbinary, agy_print_env) -> None:
    rc = _guarded_launch(tmp_path, lambda cmd, env: (0, b"STAGE-RESULT", b""), agy_print_env)
    assert rc == 0 and b"STAGE-RESULT" in capsysbinary.readouterr().out


def test_agy_prepare_adds_the_em_model_and_effort_defaults(capsys) -> None:
    argv = _agy_prepare(capsys, ["-p", "hi"], cwd="w")
    assert argv.count("--model") == 1 and argv.count("--effort") == 1
    assert argv[argv.index("--effort") + 1] == "medium"
    assert argv == ["agy", *_agy_head("w", print_mode=True), "-p", "hi"]


@pytest.mark.parametrize("given,absent", [
    (["--model", "m1"], "--model"), (["-m", "m1"], "--model"), (["--model=m1"], "--model"),
    (["--effort", "low"], "--effort"), (["--effort=low"], "--effort")])
def test_agy_callers_model_or_effort_is_never_stacked(capsys, given, absent) -> None:
    argv = _agy_prepare(capsys, [*given, "-p", "hi"], cwd="w")
    assert all(a in argv for a in given)
    forms = ("--model", "-m") if absent == "--model" else ("--effort",)
    assert sum(a in forms or a.startswith(absent + "=") for a in argv) == 1
    other = "--effort" if absent == "--model" else "--model"
    assert argv.count(other) == 1
    assert "--dangerously-skip-permissions" in argv


def test_windows_agy_prepare_path_is_pwsh_shaped_and_keeps_the_settings_bin(tmp_path: Path, home, capsys: pytest.CaptureFixture[str]) -> None:
    env, inherited, alias, real_dir, bin_dir = _pwsh_env(tmp_path)
    settings_bin, _ = _fake_invoke(home)
    env[g.SETTINGS_HOME_KEY] = str(home)
    entries = _prepare(env, capsys, family="agy")["PATH"].split(os.pathsep)
    assert entries == [str(bin_dir), str(real_dir), str(settings_bin)]
    assert str(alias) not in entries


def test_windows_agy_prepare_without_real_pwsh_keeps_the_caller_path_plus_settings_bin(tmp_path: Path, home, capsys: pytest.CaptureFixture[str]) -> None:
    env, inherited, *_ = _pwsh_env(tmp_path, real=False)
    settings_bin, _ = _fake_invoke(home)
    env[g.SETTINGS_HOME_KEY] = str(home)
    assert _prepare(env, capsys, family="agy")["PATH"] == os.pathsep.join([inherited, str(settings_bin)])


def test_agy_prepare_without_cwd_grants_the_launchers_cwd(capsys) -> None:
    argv = _agy_prepare(capsys, ["-p", "hi"])
    assert argv[1:3] == ["--add-dir", os.getcwd()]


@pytest.mark.parametrize("extra", [["-p", "hi"], ["--dangerously-skip-permissions", "-p", "hi"]])
def test_default_agy_launch_carries_the_bypass_flag_once(capsys, extra) -> None:
    argv = _agy_prepare(capsys, extra, cwd="w")
    assert argv.count("--dangerously-skip-permissions") == 1
    assert "--mode" not in argv and argv[-2:] == ["-p", "hi"]


@pytest.mark.parametrize("mode", [["--mode", "plan"], ["--mode=accept-edits"], ["--sandbox"]])
def test_agy_callers_explicit_mode_is_kept_without_the_bypass_flag(capsys, mode) -> None:
    argv = _agy_prepare(capsys, [*mode, "-p", "hi"], cwd="w")
    assert "--dangerously-skip-permissions" not in argv
    assert all(a in argv for a in mode) and argv[-2:] == ["-p", "hi"]


def test_agy_dirs_already_passed_are_not_doubled(capsys) -> None:
    unsandboxed = _agy_prepare(capsys, ["--add-dir", "w"], cwd="w")
    assert unsandboxed.count("--add-dir") == 1 and unsandboxed.count("w") == 1
    mine = str(Path.home() / ".coordinator")
    uni = _agy_unimatrix()
    argv = _agy_prepare(capsys, ["--mode", "accept-edits", "--add-dir", mine, "--add-dir", "w", "--add-dir", uni], cwd="w")
    assert argv.count("--add-dir") == 4 and argv.count(mine) == 1 and argv.count("w") == 1
    assert argv.count(uni) == 1 and argv.count(_agy_bin()) == 1


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_agy_grants_settings_home_bin_and_unimatrix_and_nothing_wider(home, capsys, platform) -> None:
    env = {"PATH": "x", g.SETTINGS_HOME_KEY: str(home)}
    exe = "agy.exe" if platform == "win32" else "agy"
    rc = hel.launch("agy", [], which=lambda n: None, environ=env, platform=platform, prepare_only=True,
                    native_executable=exe, session_id="s0", cwd="w")
    assert rc == 0
    unsandboxed = json.loads(capsys.readouterr().out)["argv"]
    assert [unsandboxed[i + 1] for i, a in enumerate(unsandboxed[:-1]) if a == "--add-dir"] == ["w"]

    rc = hel.launch("agy", ["--sandbox"], which=lambda n: None, environ=env, platform=platform, prepare_only=True,
                    native_executable=exe, session_id="s1", cwd="w")
    assert rc == 0
    argv = json.loads(capsys.readouterr().out)["argv"]
    granted = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--add-dir"]
    skills = home / "unimatrix" / "agy-plugin" / "skills"
    assert granted.count(str(home / "bin")) == 1 and granted.count(str(home / "unimatrix")) == 1
    assert str(home) not in granted and str(home / "unimatrix" / "agy-plugin") not in granted

    def covered(path: Path) -> bool:
        return any(path == Path(d) or Path(d) in path.parents for d in granted)

    assert covered(skills / "sizing" / "SKILL.md")
    assert covered(home / "bin" / "coordinator-invoke")
    assert covered(home / "unimatrix" / "unimatrix-send.py")
    assert not covered(home / "settings.json")


def test_agy_print_and_interactive_default_spawns_forward_cwd_to_subprocess(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agy_print_env) -> None:
    seen_cwds = []

    def fake_run(admission, cmd, env, *, capture=False, cwd=None):
        seen_cwds.append(cwd)
        return _Done(stdout=b"", returncode=0, stderr=b"")

    monkeypatch.setattr(hel, "_run_admitted", fake_run)
    rc_print = hel.launch(
        "agy", ["-p", "hi"], cwd=str(tmp_path), which=lambda n: f"/bin/{n}",
        open_runs=lambda root, sid: [], environ=agy_print_env, platform="linux",
    )
    rc_interactive = hel.launch(
        "agy", [], cwd=str(tmp_path), which=lambda n: f"/bin/{n}",
        open_runs=lambda root, sid: [], environ={}, platform="linux",
    )
    assert rc_print == 0 and rc_interactive == 0
    assert seen_cwds == [str(tmp_path), str(tmp_path)]


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_grok_launch_defaults_auto_with_absolute_path_allow_per_engine_op(platform, capsys) -> None:
    env = {"PATH": "x", g.SETTINGS_HOME_KEY: os.environ[g.SETTINGS_HOME_KEY], "HOME": "/h"}
    rc = hel.launch("grok", ["-p", "hi"], which=lambda n: None, environ=env, platform=platform,
                    prepare_only=True, native_executable="grok.exe", session_id="s1")
    argv = json.loads(capsys.readouterr().out)["argv"]
    head = _grok_head(platform, env[g.SETTINGS_HOME_KEY])
    assert rc == 0 and argv[:len(head) + 1] == ["grok.exe", *head]
    assert argv[len(head) + 1] == "--prompt-file" and len(argv) == len(head) + 3
    prompt = Path(argv[-1])
    try:
        body = prompt.read_text(encoding="utf-8")
        assert body == hel.GROK_XS_CARD + "hi"
        assert "A code change in this workspace is done in this session, including one larger than an XS edit." in body
        assert "Do not start a workflow for it." in body
        assert "Finish that code change in one pass." in body
        assert "When that change is in the workspace, stop." in body
        assert "A workspace edit that names three files" not in body
        assert "When the ask names the files to add in this workspace" not in body
        assert "do not edit it again" not in body
        assert "names the files to add" not in body
    finally:
        prompt.unlink(missing_ok=True)
    assert "-p" not in argv
    assert argv[1:3] == ["--permission-mode", "auto"]
    rules = [argv[i + 1] for i, a in enumerate(argv) if a == "--allow"]
    assert len(rules) == len(_GROK_OPS) + 2
    for op in _GROK_OPS:
        (rule,) = [r for r in rules if r.endswith(f" {op}:*)")]
        prefix = rule[len("Bash("):].rsplit(f" {op}:*)", 1)[0]
        assert Path(prefix).is_absolute() and Path(prefix).name.startswith("coordinator-invoke")
    assert not any("$HOME" in a or "~" in a for a in argv)
    assert not {"--always-approve", "--dangerously-skip-permissions", "--yolo"} & set(argv)


def test_grok_prompt_file_keeps_the_sealed_bytes_and_codex_is_not_wrapped(tmp_path: Path, capsys) -> None:
    sealed = tmp_path / "prompt.txt"
    sealed.write_text("SEALED-BODY\n", encoding="utf-8")
    before = sealed.read_bytes()
    env = {"PATH": "x", g.SETTINGS_HOME_KEY: os.environ[g.SETTINGS_HOME_KEY], "HOME": str(tmp_path)}
    rc = hel.launch("grok", ["--prompt-file", str(sealed)], which=lambda n: None, environ=env,
                    platform="linux", prepare_only=True, native_executable="grok", session_id="s-card")
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert rc == 0 and sealed.read_bytes() == before
    wrapped = Path(argv[argv.index("--prompt-file") + 1])
    assert wrapped != sealed
    try:
        assert wrapped.read_text(encoding="utf-8") == hel.GROK_XS_CARD + "SEALED-BODY\n"
    finally:
        wrapped.unlink(missing_ok=True)
    rc = hel.launch("codex", ["exec", "-p", "hi"], which=lambda n: "/bin/codex", environ={"PATH": "x"},
                    platform="linux", prepare_only=True, session_id="s-codex")
    codex_argv = json.loads(capsys.readouterr().out)["argv"]
    assert rc == 0 and codex_argv[codex_argv.index("-p") + 1] == "hi"
    assert "--prompt-file" not in codex_argv


def test_grok_cwd_becomes_the_working_dir_flag() -> None:
    rc, calls, _ = _run("grok", extra=["x"], cwd="repo/sub")
    argv = calls[0][1]
    assert rc == 0 and argv.count("--cwd") == 1 and argv[argv.index("--cwd") + 1] == "repo/sub"


def test_grok_caller_cwd_flag_is_not_doubled() -> None:
    rc, calls, _ = _run("grok", extra=["--cwd", "mine", "x"], cwd="repo/sub")
    argv = calls[0][1]
    assert rc == 0 and argv.count("--cwd") == 1 and argv[argv.index("--cwd") + 1] == "mine"


def test_grok_callers_permission_mode_and_allow_are_kept_not_doubled() -> None:
    mine = next(a for a in reversed(_grok_head()) if a.startswith("Bash("))
    rc, calls, _ = _run("grok", extra=["--permission-mode", "plan", "--allow", mine])
    argv = calls[0][1]
    assert rc == 0 and argv.count("--permission-mode") == 1 and "auto" not in argv
    assert argv.count(mine) == 1 and argv.count("--allow") == len(_GROK_OPS) + 2


@pytest.mark.parametrize("family", ["codex", "agy"])
def test_non_grok_families_get_no_permission_mode_or_allow(family) -> None:
    rc, calls, _ = _run(family, extra=["x"])
    assert rc == 0 and "--permission-mode" not in calls[0][1] and "--allow" not in calls[0][1]


def test_codex_and_grok_launch_never_get_an_agy_mode() -> None:
    for family in ("codex", "grok"):
        rc, calls, _ = _run(family, extra=["x"])
        assert rc == 0 and "--mode" not in calls[0][1]


def test_codex_child_gets_physical_engine_override_paths(tmp_path: Path) -> None:
    mirror = tmp_path / "published"
    mirror.mkdir()
    alias = tmp_path / "engine"
    try:
        alias.symlink_to(mirror, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink unavailable: {exc}")
    overrides = dict(COORDINATOR_ENGINE_ROOT=str(alias), COORDINATOR_DOOR_ENGINE_ROOT=str(alias))
    rc, _, child = _run("codex", env=overrides)
    assert rc == 0
    assert {name: child[name] for name in overrides} == dict.fromkeys(overrides, str(mirror.resolve()))
    assert overrides["COORDINATOR_ENGINE_ROOT"] == str(alias)


def test_codex_cwd_becomes_the_working_dir_flag() -> None:
    rc, calls, _ = _run("codex", env={"PATH": "x"}, extra=["exec", "do it"], cwd="repo/sub")
    assert rc == 0 and calls[0][1] == ["/bin/codex", *CODEX_EM_EFFORT, "exec", *_add_dir(), "-C", "repo/sub", "do it"]


def test_codex_caller_working_dir_flag_wins_over_cwd() -> None:
    rc, calls, _ = _run("codex", env={"PATH": "x"}, extra=["exec", "-C", "mine"], cwd="repo/sub")
    assert rc == 0 and calls[0][1] == ["/bin/codex", *CODEX_EM_EFFORT, "exec", *_add_dir(), "-C", "mine"]


def test_codex_launch_precreates_scratch_in_the_cwd_before_the_child_starts(tmp_path: Path) -> None:
    work = tmp_path / "fixture"
    work.mkdir()
    seen = []
    rc = hel.launch("codex", ["exec", "x"], which=lambda n: f"/bin/{n}", environ={"PATH": "x"}, platform="linux",
                    cwd=str(work), open_runs=lambda root, sid: [],
                    spawn=lambda cmd, env: seen.append((work / "scratch" / "warp").is_dir()) or 0)
    assert rc == 0 and seen == [True]


def test_codex_prepare_only_creates_scratch_for_the_caller_working_dir_flag(tmp_path: Path, capsys) -> None:
    work = tmp_path / "mine"
    work.mkdir()
    rc = hel.launch("codex", ["exec", "-C", str(work)], which=lambda n: f"/bin/{n}", environ={"PATH": "x"},
                    platform="linux", prepare_only=True)
    capsys.readouterr()
    assert rc == 0 and (work / "scratch" / "warp").is_dir()


def test_codex_launch_refuses_naming_path_and_principal_when_scratch_cannot_be_made(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "fixture"
    work.mkdir()
    real_mkdir = Path.mkdir

    def deny(self, *a, **kw):
        if self.name in ("warp", "scratch"):
            raise PermissionError(5, "Access is denied")
        return real_mkdir(self, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", deny)
    calls = []
    rc = hel.launch("codex", [], which=lambda n: f"/bin/{n}", environ={"PATH": "x"}, platform="linux",
                    cwd=str(work), spawn=lambda *a: calls.append(a))
    err = capsys.readouterr().err
    assert rc == hel.REFUSED and not calls
    assert "refused" in err and str(work / "scratch") in err and "CodexSandboxUsers" in err


@pytest.mark.parametrize(("command", "expected"), [
    ("/bin/bash -lc 'coordinator-invoke engine_ask.submit --params-file p'", 17),
    ("/bin/bash -lc '/opt/bin/coordinator-invoke workflow.fire --params-file p'", 17),
    ("coordinator-invoke workflow.fire --params-file p && false", 0),
    ("coordinator-invoke workflow.fire_wait", 0),
    ("/bin/bash -lc '/opt/bin/headless-em-launch --resume-mint receipt --cwd repo'", 17),
    ("headless-em-launch --resume-mint receipt && false", 0),
    ("headless-em-launch --help", 0),
    ("echo coordinator-invoke engine_ask.submit", 0),
    ("coordinator-invoke engine_ask.submit --params-file p && false", 0),
])
def test_native_json_child_success_propagates_only_submit_failure(command, expected, capfd):
    event = json.dumps({"type": "item.completed", "item": {
        "type": "command_execution", "command": command, "exit_code": 17}})
    # Raw bytes: a text-mode print writes CRLF on Windows, and the launcher relays bytes verbatim.
    cmd = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.argv[1].encode() + b'\\n')", event]
    assert hel._spawn_codex_events(cmd, dict(os.environ)) == expected
    assert capfd.readouterr().out == event + "\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="darwin-only endpoint")
def test_registered_diagnostic_build_serves_ordinary_exec_without_flags(home, tmp_path, monkeypatch):
    from coordinator_core.warm import restricted_endpoint as endpoint

    monkeypatch.delenv("COORDINATOR_PRIVATE_DIAGNOSTIC_DIRECTORY", raising=False)
    root = home / "native-diagnostics"
    root.mkdir(mode=0o700)
    generation = root / "build-fixture"
    generation.mkdir()
    (root / "current").symlink_to(generation)
    (generation / "socket-directory").write_text(str(tmp_path.resolve()))
    native = generation / "codex"
    native.write_text("#!/bin/sh\nexit 0\n")
    native.chmod(0o700)
    monkeypatch.setenv("COORDINATOR_CODEX_CLI", "/usr/bin/true")
    calls = []
    real = endpoint.diagnostic_spawn
    def record(directory, cmd, env):
        calls.append((directory, cmd[0]))
        # Keep this dispatch test independent of the absolute tmp_path socket length.
        Path("rx").mkdir(mode=0o700)
        return real(Path("rx"), cmd, env)
    monkeypatch.setattr(endpoint, "diagnostic_spawn", record)
    rc = hel.launch("codex", ["exec", "--json"], cwd=str(tmp_path), open_runs=lambda *_: [])
    assert rc == 0 and calls == [(tmp_path.resolve(), str(native))]


@pytest.mark.skipif(sys.platform != "darwin", reason="darwin-only endpoint")
@pytest.mark.parametrize("unsafe", ["generation", "binary", "manifest"])
def test_diagnostic_install_rejects_peer_writable_members(home, unsafe):
    root = home / "native-diagnostics"
    root.mkdir(mode=0o700)
    generation = root / "build-fixture"
    generation.mkdir(mode=0o700)
    (root / "current").symlink_to(generation)
    binary = generation / "codex"
    binary.touch(mode=0o700)
    manifest = generation / "socket-directory"
    manifest.write_text("/private")
    member = {"generation": generation, "binary": binary, "manifest": manifest}[unsafe]
    member.chmod(member.stat().st_mode | 0o020)
    with pytest.raises(PermissionError, match="unsafe"):
        hel._diagnostic_install(os.environ)


@pytest.mark.parametrize("case", ["registered", "unregistered", "grant_only", "indeterminate", "wrong_digest", "missing_handle", "wrong_reply_run", "wrong_reply_digest", "unbound_reply", "script_outside_repo", "changed_args", "pinned", "other_registered_em", "other_registered_workspace", "wrong_route"])
def test_resume_mint_uses_existing_authority_and_exact_fire(case, tmp_path, monkeypatch, capsys):
    import hashlib
    from types import SimpleNamespace
    from coordinator_core.invoke import __main__ as invoke

    root = tmp_path.resolve() / "issued"
    rid = "ask-fixture"
    script = root / "scratch/warp" / (rid + ".workflow.mjs")
    script.parent.mkdir(parents=True)
    script.write_text("// fixture")
    if case == "script_outside_repo":
        outside = tmp_path / "outside.mjs"
        script.rename(outside)
        try:
            script.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"file symlink unavailable: {exc}")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    stage = root / "state/warp" / rid / "run-stage.json"
    stage.parent.mkdir(parents=True)
    stage.write_text(json.dumps({"stage": "minted"}))
    args = {"repoRoot": str(root)}
    mint = dict(run_id=rid, script_path=str(script), sha256=digest, fire_args=args,
                fire_error="SandboxedSpawnRefused: warm_disabled")
    if case in ("pinned", "changed_args", "wrong_route"):
        mint["fire_params"] = dict(run_id=rid, script_path=str(script), expected=digest, args=args,
                                   backend="claude" if case == "wrong_route" else "codex", executor="headless",
                                   notify_to="original-recipient", private_engine={"fixture": "selected"},
                                   caller_session_id="original-sender")
    if case == "indeterminate":
        mint["fire"] = {"state": "indeterminate"}
    receipt = root / "submit.json"
    receipt.write_text(json.dumps({"jsonrpc": "2.0", "result": mint}))
    if case == "grant_only":
        principal = authority.Principal("launcher-session", "unknown", {}, grant_verified=True)
        monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **kw: principal)
    elif case != "unregistered":
        monkeypatch.setattr(authority, "require_fire_authority", lambda *a, **kw: SimpleNamespace(role="em", session_id="registered"))
    calls = []
    fid = "b" * 32
    def dispatch(argv, cwd):
        calls.append((argv[0], json.loads(argv[1]), cwd))
        record = {"fire_id": fid, "run_id": rid, "script_sha256": digest}
        if case == "missing_handle":
            record.pop("fire_id")
        elif case == "wrong_reply_run":
            record["run_id"] = "ask-other"
        elif case == "wrong_reply_digest":
            record["script_sha256"] = "0" * 64
        elif case == "unbound_reply":
            record = {"fire_id": fid}
        return json.dumps({"result": record}), "", 0
    monkeypatch.setattr(invoke, "_dispatch_argv", dispatch)
    monkeypatch.setattr(g, "write_headless_em_grant", lambda *a: pytest.fail("unexpected grant creation"))
    from coordinator_core.ops.dispatch_emit import minted_run
    binds = []
    monkeypatch.setattr(minted_run, "_start_token",
                        lambda repo, run_id, rel: binds.append((repo, run_id, rel)) or "bound-token")
    monkeypatch.chdir(root)
    resolve = Path.resolve
    def restricted_resolve(path, *args, **kwargs):
        if path == root:
            raise PermissionError("ancestor metadata unavailable")
        return resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", restricted_resolve)
    if case in ("pinned", "changed_args", "other_registered_em", "other_registered_workspace"):
        from coordinator_core.session import external_registry
        monkeypatch.setattr(external_registry, "lookup", lambda sid: {
            "role": "em", "provider": "codex", "cwd": str(tmp_path if case == "other_registered_workspace" else root),
        })
        receipt_digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
        if case == "changed_args":
            mint["fire_args"] = {**args, "extra": "changed"}
            receipt.write_text(json.dumps({"jsonrpc": "2.0", "result": mint}))
        code = hel.main(["--resume-mint", str(receipt), "--expected", digest,
                         "--receipt-sha256", receipt_digest, "--expected-session",
                         "different" if case == "other_registered_em" else "registered", "--cwd", str(root)])
    else:
        code = hel.resume_mint(receipt, "0" * 64 if case == "wrong_digest" else digest, root)
    assert (code == 0) == (case in ("registered", "pinned"))
    if case in ("registered", "pinned", "missing_handle", "wrong_reply_run", "wrong_reply_digest", "unbound_reply"):
        assert calls == [("workflow.fire", dict(run_id=rid, script_path=str(script), expected=digest,
                         args={**args, "runToken": "bound-token"}, backend="codex", executor="headless",
                         caller_session_id="registered",
                         **({"notify_to": "original-recipient", "private_engine": {"fixture": "selected"}}
                            if case == "pinned" else {})), str(root))]
        assert binds == [(root, rid, f"scratch/warp/{rid}.workflow.mjs")]
    else:
        assert not calls
    if case == "registered":
        assert json.loads(capsys.readouterr().out)["result"]["fire_id"] == fid
    if case in ("wrong_reply_run", "wrong_reply_digest", "unbound_reply"):
        captured = capsys.readouterr()
        assert json.loads(captured.out)["result"]["fire_id"] == fid
        assert "reconcile the returned fire ID" in captured.err
    if case == "grant_only":
        assert f"run {rid} remains minted: launcher grant verified" in capsys.readouterr().err
        assert json.loads(stage.read_text()) == {"stage": "minted"}


def test_resume_mint_on_a_muse_mint_fires_the_muse_route(tmp_path, monkeypatch, capsys):
    import hashlib
    from types import SimpleNamespace
    from coordinator_core.invoke import __main__ as invoke
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.session import external_registry

    root = tmp_path.resolve() / "issued-muse"
    rid = "ask-muse-fixture"
    script = root / "scratch/warp" / (rid + ".workflow.js")
    script.parent.mkdir(parents=True)
    script.write_text("// fixture")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    stage = root / "state/warp" / rid / "run-stage.json"
    stage.parent.mkdir(parents=True)
    stage.write_text(json.dumps({"stage": "minted", "backend": "muse"}))
    args = {"repoRoot": str(root)}
    mint = dict(run_id=rid, script_path=str(script), sha256=digest, fire_args=args,
                fire_params=dict(run_id=rid, script_path=str(script), expected=digest, args=args,
                                 backend="muse", executor="headless"))
    receipt = root / "submit.json"
    receipt.write_text(json.dumps({"jsonrpc": "2.0", "result": mint}))
    monkeypatch.setattr(authority, "require_fire_authority",
                        lambda *a, **kw: SimpleNamespace(role="em", session_id="registered"))
    monkeypatch.setattr(external_registry, "lookup",
                        lambda sid: {"role": "em", "provider": "muse", "cwd": str(root)})
    calls = []
    fid = "c" * 32

    def dispatch(argv, cwd):
        calls.append((argv[0], json.loads(argv[1]), cwd))
        return json.dumps({"result": {"fire_id": fid, "run_id": rid, "script_sha256": digest}}), "", 0

    monkeypatch.setattr(invoke, "_dispatch_argv", dispatch)
    from coordinator_core.ops.dispatch_emit import minted_run
    monkeypatch.setattr(minted_run, "_start_token", lambda *a: "bound-token")
    monkeypatch.chdir(root)
    code = hel.main(["--resume-mint", str(receipt), "--expected", digest,
                     "--receipt-sha256", hashlib.sha256(receipt.read_bytes()).hexdigest(),
                     "--expected-session", "registered", "--cwd", str(root)])
    assert code == 0
    assert calls == [("workflow.fire", dict(run_id=rid, script_path=str(script), expected=digest,
                                             args={**args, "runToken": "bound-token"}, backend="muse",
                                             executor="headless", caller_session_id="registered"), str(root))]


@pytest.mark.parametrize("case", ["token_kept", "token_unbindable"])
def test_resume_mint_run_token_binding_edges(case, tmp_path, monkeypatch, capsys):
    import hashlib
    from types import SimpleNamespace
    from coordinator_core.invoke import __main__ as invoke
    from coordinator_core.ops.dispatch_emit import minted_run

    root = tmp_path.resolve() / "issued-token"
    rid = "ask-token-fixture"
    script = root / "scratch/warp" / (rid + ".workflow.mjs")
    script.parent.mkdir(parents=True)
    script.write_text("// fixture")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    stage = root / "state/warp" / rid / "run-stage.json"
    stage.parent.mkdir(parents=True)
    stage.write_text(json.dumps({"stage": "minted"}))
    args = {"repoRoot": str(root), **({"runToken": "carried"} if case == "token_kept" else {})}
    mint = dict(run_id=rid, script_path=str(script), sha256=digest, fire_args=args)
    receipt = root / "submit.json"
    receipt.write_text(json.dumps({"jsonrpc": "2.0", "result": mint}))
    monkeypatch.setattr(authority, "require_fire_authority",
                        lambda *a, **kw: SimpleNamespace(role="em", session_id="registered"))
    calls = []
    monkeypatch.setattr(invoke, "_dispatch_argv", lambda argv, cwd: (
        calls.append(json.loads(argv[1])) or json.dumps({"result": {"fire_id": "d" * 32, "run_id": rid,
                                                                    "script_sha256": digest}}), "", 0))
    monkeypatch.setattr(minted_run, "_start_token",
                        lambda *a: pytest.fail("a carried token is never re-minted") if case == "token_kept" else None)
    monkeypatch.chdir(root)
    code = hel.resume_mint(receipt, digest, root)
    if case == "token_kept":
        assert code == 0 and calls[0]["args"] == args
    else:
        assert code != 0 and not calls
        assert "refresh" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "darwin", reason="darwin-only endpoint")
@pytest.mark.parametrize("sidecar_state", ["ready", "missing", "non_executable", "symlink", "writable"])
def test_issued_submit_uses_separate_native_generation(home, tmp_path, monkeypatch, capsys, sidecar_state):
    root = home / "native-host-submit-v1"
    generation = root / "build-fixture"
    root.mkdir(mode=0o700)
    generation.mkdir(mode=0o700)
    (root / "current").symlink_to(generation)
    (generation / "socket-directory").write_text(str(home / "sockets"))
    for name in ("codex", "coordinator-invoke"):
        (generation / name).touch(mode=0o700)
    sidecar = generation / "codex-code-mode-host"
    if sidecar_state == "symlink":
        sidecar.symlink_to(generation / "codex")
    elif sidecar_state != "missing":
        sidecar.touch()
        sidecar.chmod({"ready": 0o700, "non_executable": 0o600, "writable": 0o722}[sidecar_state])
    issue = tmp_path / "issued"
    issue.mkdir(mode=0o700)
    params = issue / "params.json"
    params.write_text(json.dumps({"ask": "fixture", "ask_source": "relayed"}))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls = []
    def capture(argv, env, *, allocation, issued_deadline):
        assert issued_deadline is None
        calls.append((argv, allocation.workspace))
        return 0
    monkeypatch.setattr(hel, "_spawn_codex_events", capture)
    code = hel.launch("codex", ["exec", "--json", "--enable", "code_mode", "--enable", "code_mode_host"],
                      cwd=str(workspace), issued_submit=params, open_runs=lambda *_: [])
    if sidecar_state != "ready":
        assert code == hel.REFUSED
        assert not calls
        assert "codex-code-mode-host" in capsys.readouterr().err
        return
    assert code == 0
    argv, selected_workspace = calls[0]
    assert selected_workspace == workspace.resolve()
    assert argv[0] == str(generation / "codex")
    assert f'shell_environment_policy.set.COORDINATOR_HOST_SUBMIT_SOCKET="{home}/sockets/submit.sock"' in argv
    assert any(word.startswith(f'shell_environment_policy.set.PATH="{generation}:') for word in argv)


def test_muse_launch_args_keep_exec_base_when_catalogue_import_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "coordinator_core.agent_pipe.model_tiers", None)
    assert hel._muse_launch_args([], {}) == ["exec", "--contributor-mode", "off", "--trust-workspace", "--approval-mode", "never", "--json"]
    assert hel._muse_launch_args(["--contributor-mode", "on"], {}) == \
        ["exec", "--trust-workspace", "--approval-mode", "never", "--json", "--contributor-mode", "on"]


def test_muse_submit_exit_retains_a_failed_submit_and_ignores_other_failures() -> None:
    failed_submit = json.dumps({"payload_type": "tool.result", "payload": {"text": json.dumps(
        {"command": "coordinator-invoke engine_ask.submit '{}'", "exit_code": 3})}}).encode()
    assert hel._muse_submit_exit(failed_submit) == 3
    unrelated = json.dumps({"payload_type": "tool.result", "payload": {"text": json.dumps(
        {"command": "grep -r x .", "exit_code": 1})}}).encode()
    assert hel._muse_submit_exit(unrelated) == 0
    chained = json.dumps({"payload_type": "tool.result", "payload": {"text": json.dumps(
        {"command": "coordinator-invoke engine_ask.submit '{}'; echo done", "exit_code": 3})}}).encode()
    assert hel._muse_submit_exit(chained) == 0
    ok_submit = json.dumps({"payload_type": "tool.result", "payload": {"text": json.dumps(
        {"command": "coordinator-invoke workflow.fire '{}'", "exit_code": 0})}}).encode()
    assert hel._muse_submit_exit(ok_submit) == 0
    assert hel._muse_submit_exit(b"not json") == 0


def test_muse_launch_args_leading_exec_stays_first_and_appears_once() -> None:
    args = hel._muse_launch_args(["exec", "do the thing"], {})
    assert args[0] == "exec" and args.count("exec") == 1 and args[-1] == "do the thing"
    assert args.index("--contributor-mode") < args.index("do the thing")


def test_muse_launch_args_caller_flags_win_and_workspace_session_bind() -> None:
    args = hel._muse_launch_args(["exec", "--model", "caller-model", "--approval-mode", "on-request", "hi"], {},
                                 cwd="/repo", session_id="sid-1")
    assert args.count("--model") == 1 and args[args.index("--model") + 1] == "caller-model"
    assert args.count("--approval-mode") == 1 and args[args.index("--approval-mode") + 1] == "on-request"
    assert args[args.index("--workspace") + 1] == "/repo" and args[args.index("--session-id") + 1] == "sid-1"
    bound = hel._muse_launch_args(["hi"], {}, cwd="/repo", session_id="sid-1")
    assert bound[bound.index("--workspace") + 1] == "/repo" and bound[bound.index("--session-id") + 1] == "sid-1"


@pytest.mark.parametrize("flag_style", ["default", "split", "equals", "ambiguous"])
def test_muse_launcher_binds_card_to_effective_native_session(flag_style, capsys, monkeypatch):
    import psutil

    sid = "5a1c0de2-1111-4222-8333-444455556666"
    native = "00000000-0000-4000-8000-000000000001"
    extra = {"default": [], "split": ["--session-id", native], "equals": [f"--session-id={native}"],
             "ambiguous": ["--session-id", native, f"--session-id={sid}"]}[flag_style]
    assert hel.launch("muse", [*extra, "--prompt-file", "ask.txt"], session_id=sid, environ={},
                      prepare_only=True, native_executable="muse.exe", platform="win32") == 0
    prepared = json.loads(capsys.readouterr().out)
    env = prepared["environment"]
    assert prepared["argv"][-2:] == ["--prompt-file", "ask.txt"]
    assert g.headless_em_grant_matches(env, sid, "muse")
    expected = sid if flag_style == "default" else native
    other = native if flag_style == "default" else sid
    child = psutil.Process(os.getpid())
    witness = {"host_pid": child.pid, "host_start_time": child.create_time()}
    assert not g.claim_muse_startup_card(env, expected, **witness)
    assert not g._startup_file(g.grant_path(sid)).exists()
    assert "COORDINATOR_MUSE_STARTUP_CARD_SESSION" not in env

    env = {}
    monkeypatch.setattr(hel, "_spawn_muse_events", lambda cmd, child_env: env.update(child_env) or 0)
    assert hel.launch("muse", [*extra, "--prompt-file", "ask.txt"], session_id=sid, environ={},
                      muse_startup_card=True, native_executable="muse", platform="linux", open_runs=lambda *_: []) == 0
    assert env["COORDINATOR_MUSE_STARTUP_CARD_SESSION"] == sid
    assert not g.claim_muse_startup_card(env, expected, **witness)
    assert g.start_muse_granted_child(env, lambda: child) is child
    assert not g.claim_muse_startup_card(env, other, **witness)
    assert g.claim_muse_startup_card(env, expected, **witness) == (flag_style != "ambiguous")


def test_launch_args_resolve_catalogue_from_installed_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An installed launcher (parents[2] holds no catalogue) pins model+thinking via the
    bin-local klabauter resolver ladder; only a genuinely rootless copy omits the flags."""
    engine_root = BIN.parents[1]
    assert hel._mistral_launch_args([], {})[:2] == ["--model", "mistral-5-0-flash"]
    assert "--thinking" in hel._mistral_launch_args([], {})
    bin_dir = tmp_path / "settings" / "unimatrix" / "coordinator" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "headless-em-launch.py").write_text("# installed copy\n", encoding="utf-8")
    (bin_dir / "_resolve_agent_klabauter.py").write_text(
        "def resolve_agent_klabauter_root_with_class():\n"
        f"    return ({str(engine_root)!r}, 'marker')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hel, "__file__", str(bin_dir / "headless-em-launch.py"))
    installed = hel._mistral_launch_args([], {})
    assert installed[:2] == ["--model", "mistral-5-0-flash"]
    assert "--thinking" in installed
    muse = hel._muse_launch_args([], {})
    assert muse[0] == "exec" and "--model" in muse and "--reasoning-effort" in muse
    (bin_dir / "_resolve_agent_klabauter.py").unlink()
    monkeypatch.setitem(sys.modules, "coordinator_core.agent_pipe.model_tiers", None)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(engine_root)])
    assert hel._mistral_launch_args([], {}) == []


@pytest.mark.parametrize("print_flag", ["-p", "--print", "--print=text"])
def test_agy_print_mode_adds_disable_slash_commands(print_flag: str) -> None:
    args = hel._agy_launch_args([print_flag, "hi"], cwd=None, environ={})
    assert args == [*_agy_head(print_mode=True), print_flag, "hi"]


def test_agy_print_mode_does_not_duplicate_disable_slash_commands() -> None:
    args = hel._agy_launch_args(["-p", "hi", "--disable-slash-commands"], cwd=None, environ={})
    assert args.count("--disable-slash-commands") == 1
    assert args == [*_agy_head(print_mode=False), "-p", "hi", "--disable-slash-commands"]


def test_agy_print_launch_shapes_and_cleans_up_scratch_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agy_print_env) -> None:
    from coordinator_core.codex_runner import agy_spawn_env

    shaped_calls = []
    cleaned_ctx = []
    orig_shape = agy_spawn_env.shape_agy_child
    orig_cleanup = agy_spawn_env.cleanup_agy_child

    def spy_shape(env, **kw):
        shaped_calls.append(kw)
        ctx = orig_shape(env, **kw)
        return ctx

    def spy_cleanup(ctx):
        cleaned_ctx.append(ctx)
        return orig_cleanup(ctx)

    monkeypatch.setattr(agy_spawn_env, "shape_agy_child", spy_shape)
    monkeypatch.setattr(agy_spawn_env, "cleanup_agy_child", spy_cleanup)

    captured_env = {}

    def spawn_captured(cmd, env):
        captured_env.update(env)
        return 0, b"", b""

    rc = hel.launch(
        "agy",
        ["-p", "hi"],
        cwd=str(tmp_path),
        which=lambda n: f"/bin/{n}",
        spawn_captured=spawn_captured,
        open_runs=lambda root, sid: [],
        environ=agy_print_env,
        platform="linux",
    )
    assert rc == 0
    assert len(shaped_calls) == 1
    assert shaped_calls[0]["keep_em_doctrine"] is True
    assert shaped_calls[0]["profile"] == "code"
    assert shaped_calls[0]["repo_root"] == tmp_path
    assert len(cleaned_ctx) == 1
    assert cleaned_ctx[0].status == "shaped"
    assert captured_env["HOME"] == str(cleaned_ctx[0].scratch_home)
    assert captured_env["HOME"] != agy_print_env["HOME"]
    assert not cleaned_ctx[0].scratch_home.exists()


def test_agy_print_unsandboxed_streams_via_spawn_when_unwatched(tmp_path, agy_print_env) -> None:
    streamed = []

    def fake_spawn(cmd, env):
        streamed.append((list(cmd), dict(env)))
        return 0

    rc = hel.launch(
        "agy",
        ["-p", "hi"],
        cwd=str(tmp_path),
        which=lambda n: f"/bin/{n}",
        spawn=fake_spawn,
        open_runs=lambda root, sid: [],
        environ=agy_print_env,
        platform="linux",
    )
    assert rc == 0
    assert len(streamed) == 1
    assert streamed[0][1]["HOME"] != agy_print_env["HOME"]


@pytest.mark.parametrize("fault", ["link_error", "raised_error", "raw_skip"])
def test_agy_print_refuses_shape_failure_without_leaking_path(monkeypatch, tmp_path, capsys, agy_print_env, fault):
    from coordinator_core.codex_runner import agy_spawn_env

    secret_path = tmp_path / "synthetic-secret" / "credentials.json"

    def fail_link(*args, **kwargs):
        raise OSError(13, "Permission denied", str(secret_path))

    def unexpected_spawn(*args, **kwargs):
        pytest.fail("Skipped HOME shape reached the guarded spawn")

    if fault == "link_error":
        monkeypatch.setattr(agy_spawn_env, "_link_entry", fail_link)
    elif fault == "raised_error":
        monkeypatch.setattr(agy_spawn_env, "shape_agy_child", fail_link)
    else:
        monkeypatch.setattr(agy_spawn_env, "shape_agy_child", lambda *a, **kw: agy_spawn_env.AgyHomeContext(
            status="skipped", scratch_home=None, real_home=secret_path.parent, reason=str(secret_path)))
    monkeypatch.setattr(hel, "_run_agy_guarded", unexpected_spawn)
    rc = hel.launch(
        "agy", ["-p", "hi"], cwd=str(tmp_path), which=lambda n: f"/bin/{n}",
        spawn=unexpected_spawn, spawn_captured=unexpected_spawn,
        open_runs=lambda root, sid: [], environ=agy_print_env, platform="linux",
    )
    assert rc == hel.REFUSED
    out = capsys.readouterr()
    assert json.loads(out.err) == {"refused": "agy_home_shape", "reason": "home shape unavailable"}
    assert str(secret_path) not in out.err and out.out == ""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows headless entry uses --prepare-only")
def test_agy_print_main_refuses_missing_home_then_runs_isolated_provider(monkeypatch, tmp_path, home, capsys):
    from coordinator_core.codex_runner import agy_spawn_env

    user_home = Path(os.environ["HOME"])
    sentinel = tmp_path / "provider-home"
    provider = tmp_path / "agy"
    provider.write_text(
        '#!/bin/sh\nprintf "%s" "$HOME" > "$SYNTH_SENTINEL"\n'
        'test -f "$HOME/.gemini/GEMINI.md" && test -d "$HOME/.gemini/config/plugins/coordinator/rules"\n',
        encoding="utf-8",
    )
    provider.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(agy_spawn_env.temp_layout, "scratch_root", lambda _: tmp_path / "scratch")
    env = {"HOME": str(user_home), "USERPROFILE": str(user_home), "PATH": str(tmp_path),
           g.SETTINGS_HOME_KEY: str(home), "SYNTH_SENTINEL": str(sentinel)}

    def spawn(cmd, child_env):
        assert Path(cmd[0]) == provider
        return hel.subprocess.run(cmd, env=child_env, cwd=tmp_path, check=False,
                                  creationflags=getattr(hel.subprocess, "CREATE_NO_WINDOW", 0)).returncode

    args = ["agy", "--cwd", str(tmp_path), "--", "-p", "hi"]
    options = {"environ": env, "spawn": spawn, "open_runs": lambda root, sid: []}
    assert hel.main(args, **options) == hel.REFUSED
    assert not sentinel.exists()
    assert json.loads(capsys.readouterr().err) == {"refused": "agy_home_shape", "reason": "real ~/.gemini absent"}

    gemini = user_home / ".gemini"
    (gemini / "config" / "plugins" / "coordinator" / "rules").mkdir(parents=True)
    (gemini / "GEMINI.md").write_text("synthetic doctrine", encoding="utf-8")
    assert hel.main(args, **options) == 0
    isolated_home = Path(sentinel.read_text(encoding="utf-8"))
    assert isolated_home != user_home and isolated_home.is_relative_to(tmp_path / "scratch")
    assert not isolated_home.exists()
    assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == "synthetic doctrine"
    assert capsys.readouterr().err == ""


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(sys.platform == "win32", reason="Windows headless entry uses --prepare-only")
def test_agy_print_cli_from_foreign_cwd(tmp_path, home):
    user_home = tmp_path / "user-home"
    repo = tmp_path / "foreign-repo"
    repo.mkdir()
    sentinel = tmp_path / "provider-home"
    provider = tmp_path / "agy"
    provider.write_text(
        '#!/bin/sh\nprintf "%s" "$HOME" > "$SYNTH_SENTINEL"\n'
        'test -f "$HOME/.gemini/GEMINI.md" && test -d "$HOME/.gemini/config/plugins/coordinator/rules"\n',
        encoding="utf-8",
    )
    provider.chmod(0o700)
    source_root = BIN.parents[1]
    scratch = tmp_path / "scratch"
    env = {
        "HOME": str(user_home), "USERPROFILE": str(user_home),
        "PATH": os.pathsep.join((str(tmp_path), os.defpath)),
        "PYTHONPATH": str(source_root), "COORDINATOR_ENGINE_ROOT": str(source_root),
        g.SETTINGS_HOME_KEY: str(home), "COORDINATOR_SCRATCH_ROOT_PIN": str(scratch),
        "SYNTH_SENTINEL": str(sentinel),
    }
    creationflags = getattr(hel.subprocess, "CREATE_NO_WINDOW", 0)
    hel.subprocess.run(["git", "init", "--quiet", str(repo)], env=env, check=True,
                       capture_output=True, creationflags=creationflags)
    args = [sys.executable, str(BIN / "headless-em-launch.py"), "agy", "--cwd", str(repo), "--", "-p", "hi"]
    missing = hel.subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, timeout=30,
                                 creationflags=creationflags)
    assert missing.returncode == hel.REFUSED, missing.stderr
    assert json.loads(missing.stderr) == {"refused": "agy_home_shape", "reason": "real ~/.gemini absent"}
    assert not sentinel.exists()
    print(f"headless foreign cwd: {repo}, rc={missing.returncode}, {missing.stderr.strip()}, no spawn")

    gemini = user_home / ".gemini"
    (gemini / "config/plugins/coordinator/rules").mkdir(parents=True)
    (gemini / "GEMINI.md").write_text("synthetic doctrine", encoding="utf-8")
    shaped = hel.subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, timeout=30,
                                creationflags=creationflags)
    assert shaped.returncode == 0, shaped.stderr
    isolated = Path(sentinel.read_text(encoding="utf-8"))
    assert isolated != user_home and isolated.is_relative_to(scratch)
    assert isolated.parent.name.startswith("generation-")
    assert not isolated.exists()
    assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == "synthetic doctrine"
    print(f"headless foreign cwd: rc={shaped.returncode}, isolated={isolated}, cleaned")


def _hold_admission(monkeypatch):
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(False, "HOLD %s" % key, key, peak))
    spawned = []
    monkeypatch.setattr(hel.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(hel.subprocess, "run", lambda *a, **k: spawned.append(a))
    return spawned


def test_spawn_held_by_admission_starts_no_child(monkeypatch, capsys):
    spawned = _hold_admission(monkeypatch)
    assert hel._spawn(["codex"], {}) == 1
    assert spawned == []
    assert "not admitted: HOLD headless-em-launch-run" in capsys.readouterr().err


def test_spawn_captured_held_by_admission_starts_no_child(monkeypatch):
    spawned = _hold_admission(monkeypatch)
    code, out, err = hel._spawn_captured(["codex"], {})
    assert code == 1 and out == b"" and b"not admitted: HOLD headless-em-launch-captured" in err
    assert spawned == []


def test_codex_events_held_by_admission_starts_no_child(monkeypatch):
    spawned = _hold_admission(monkeypatch)
    assert hel._spawn_codex_events(["codex"], {}) == 1
    assert spawned == []


_MUSE_GRANT_CARD = "Granted headless EM; submit PM asks first;"
_MUSE_PINNED_ECHO_BUILD = {"semver": "1.5.4", "sha": "eb52c69531"}


def read_muse_echo_first_request(path, *, provider="echo"):
    """Read step zero from a pinned native echo session log."""
    records = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    metadata = next(row["payload"]["record"] for row in records
                    if row.get("payload_type") == "runtime.session.metadata")
    assert metadata["provider_id"] == provider and metadata["build"] == _MUSE_PINNED_ECHO_BUILD
    first = next(index for index, row in enumerate(records)
                 if row.get("payload", {}).get("event", {}).get("kind") == "model_input_trace_recorded"
                 and row["payload"]["event"]["scope"] == "full_request"
                 and row["payload"]["event"]["model_step"] == 0)
    request = records[first]["payload"]
    events = [row["payload"]["event"] for row in records[:first]
              if row.get("payload", {}).get("run_id") == request["run_id"]
              and "event" in row["payload"]]
    configured = next(event for event in events if event["kind"] == "model_request_configured")
    rules = next(message["text"] for message in configured["run_context_messages"]
                 if message["id"] == "rules_file")
    prompt = next(event["prompt"] for event in events if event["kind"] == "started")
    updates = [event for event in events if event["kind"] == "context_block_updated"]
    bounds = request["event"]["bounded"]
    assert bounds["current_user_message_count"] == 1
    assert hel.re.fullmatch(r"sha256:[0-9a-f]{64}", bounds["request_digest"])
    card_count = prompt.count(_MUSE_GRANT_CARD) + sum(
        message["text"].count(_MUSE_GRANT_CARD)
        for message in [*configured["run_context_messages"], *updates])
    cards = [update for update in updates if update["text"] == _MUSE_GRANT_CARD
             and update["role"] == "developer" and update["source"] == "runtime_hook"]
    return {"configured": configured, "updates": updates, "cards": cards, "card_count": card_count,
            "prompt": prompt, "rules": rules, "bounds": bounds}


def compare_muse_echo_requests(baseline, candidate, *, granted, provider="echo"):
    """Compare matched native traces and fail closed on incomplete or drifting evidence."""
    before = read_muse_echo_first_request(baseline, provider=provider)
    after = read_muse_echo_first_request(candidate, provider=provider)
    assert before["card_count"] == 0, "baseline card"
    assert before["prompt"] == after["prompt"], "original ask"
    base_bounds, candidate_bounds = before["bounds"], after["bounds"]
    assert base_bounds["current_user_message_bytes"] == candidate_bounds["current_user_message_bytes"], "current user lane"
    delta = candidate_bounds["total_lane_bytes"] - base_bounds["total_lane_bytes"]
    card_bytes = _MUSE_GRANT_CARD.encode("ascii")
    card_sha = hashlib.sha256(card_bytes).hexdigest()
    assert len(card_bytes) == 42 and card_sha == "1525cfedb17afbdf1d71c88a8396fbb48a56991b084443a37b04ba4083d9ed8c"
    if granted:
        assert after["card_count"] == len(after["cards"]) == 1, "standalone card"
        assert 42 <= delta <= 128, "framed byte delta"
    else:
        assert after["card_count"] == 0, "control card"
        assert delta == 0, "control byte delta"
        assert base_bounds["request_digest"] == candidate_bounds["request_digest"], "control request digest"
    assert before["configured"] == after["configured"], "configured context"
    assert before["updates"] == [update for update in after["updates"] if update not in after["cards"]], "other context updates"
    return {
        "baseline_bytes": base_bounds["total_lane_bytes"],
        "candidate_bytes": candidate_bounds["total_lane_bytes"],
        "delta_bytes": delta,
        "baseline_request_sha256": base_bounds["request_digest"],
        "candidate_request_sha256": candidate_bounds["request_digest"],
        "effective_rules_sha256": hashlib.sha256(after["rules"].encode()).hexdigest(),
        "ask_sha256": hashlib.sha256(after["prompt"].encode()).hexdigest(),
        "card_sha256": card_sha if granted else None,
        "card_count": after["card_count"],
    }


@pytest.mark.parametrize("mode", ["granted", "default", "ungranted", "vanilla"])
def test_muse_offline_echo_comparator(tmp_path, monkeypatch, capsys, mode):
    """Exercise the real launcher and SessionStart. Only the host and framing are simulated."""
    import io
    from types import SimpleNamespace

    import psutil
    from coordinator_core.session import host_session_registry as registry

    sid = "5a1c0de2-1111-4222-8333-444455556666"
    prompt = tmp_path / "ask.txt"
    prompt.write_bytes(b"unchanged ask")
    argv = ["muse-bin-1.5.4", "exec", "--session-id", sid, "--json", "--prompt-file", str(prompt)]
    saved = {}
    native = psutil.Process(os.getpid())

    class Child:
        pid = native.pid
        stdout = ()

        def __init__(self, cmd, *, env, **kw):
            assert not saved
            saved.update(argv=cmd, env=env)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def wait(self):
            return 0

    if mode != "vanilla":
        monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(BIN.parents[1]))
        monkeypatch.setattr(hel, "_admit_launch", lambda *_: (None, False))
        monkeypatch.setattr(hel, "_register_launch", lambda *_: None)
        monkeypatch.setattr(hel, "_release_launch", lambda *_: None)
        monkeypatch.setattr(hel, "subprocess", SimpleNamespace(PIPE=subprocess.PIPE, Popen=Child))
        launcher = ["muse", "--native-executable", argv[0], "--session-id", sid, "--cwd", str(tmp_path)]
        opt_in = ["--muse-startup-card"] if mode in ("granted", "ungranted") else []
        native_args = ["--", "exec", "--json", "--prompt-file", str(prompt)]
        assert hel.main([*launcher, *opt_in, *native_args],
                        platform="linux", open_runs=lambda *_: []) == 0
        argv = saved["argv"]
        assert argv[1] == "exec" and argv[-2:] == ["--prompt-file", str(prompt)]
        assert g.muse_native_session_id(argv) == sid
        assert g.headless_em_grant_matches(saved["env"], sid, "muse")
        if mode == "default":
            assert not g._startup_file(g.grant_path(sid)).exists()
        if mode == "ungranted":
            saved["env"].pop(g.HEADLESS_EM_TOKEN_ENV)
        capsys.readouterr()
    host = SimpleNamespace(pid=native.pid, name=lambda: argv[0], cmdline=lambda: argv,
                           create_time=native.create_time, environ=lambda: saved.get("env", {}))
    record = dict(pid=host.pid, start_epoch=int(host.create_time()), cwd=str(tmp_path), session_id=sid)
    monkeypatch.setattr(psutil, "Process", lambda pid: host if pid == native.pid else None)
    monkeypatch.setattr(registry, "register_current", lambda payload: record)
    delivered = []
    for _ in range(2):
        payload = dict(session_id=sid, hook_event_name="SessionStart", source="startup")
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert registry.main(["--event", "SessionStart", "--provider", "muse"]) == 0
        hook = capsys.readouterr()
        assert not hook.err
        delivered.append(json.loads(hook.out).get("hookSpecificOutput", {}).get("additionalContext"))
    granted = mode == "granted"
    assert delivered == [_MUSE_GRANT_CARD if granted else None, None]

    if granted:
        # A later invocation cannot inherit the previous child's card selection.
        card_env = "COORDINATOR_MUSE_STARTUP_CARD_SESSION"
        monkeypatch.setenv(card_env, saved["env"][card_env])
        saved.clear()
        assert hel.main([*launcher, *native_args], platform="linux", open_runs=lambda *_: []) == 0
        assert card_env not in saved["env"]
        assert not g._startup_file(g.grant_path(sid)).exists()
        assert g.headless_em_grant_matches(saved["env"], sid, "muse")
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert registry.main(["--event", "SessionStart", "--provider", "muse"]) == 0
        assert capsys.readouterr().out == "{}\n"

    def trace(path, updates):
        rules = {"id": "rules_file", "role": "developer", "text": "unchanged rules"}
        ask = prompt.read_bytes().decode()
        frame = (rules["text"] + "".join("\n\n" + text for text in updates) + ask).encode()
        events = [
            {"kind": "started", "prompt": ask},
            {"kind": "model_request_configured", "run_context_messages": [rules]},
            *[{"kind": "context_block_updated", "id": f"hook:session_start:session:{i}",
               "role": "developer", "source": "runtime_hook", "text": context}
              for i, context in enumerate(updates)],
            {"kind": "model_input_trace_recorded", "scope": "full_request", "model_step": 0,
             "bounded": {"request_digest": "sha256:" + hashlib.sha256(frame).hexdigest(),
                         "current_user_message_count": 1, "current_user_message_bytes": len(ask.encode()),
                         "total_lane_bytes": len(frame)}},
        ]
        records = [{"payload_type": "runtime.session.metadata",
                    "payload": {"record": {"provider_id": "echo", "build": _MUSE_PINNED_ECHO_BUILD}}}]
        records.extend({"payload_type": "runtime.session",
                        "payload": {"run_id": sid, "event": event}} for event in events)
        path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
        return path

    baseline = trace(tmp_path / "baseline.jsonl", [])
    candidate = trace(tmp_path / "candidate.jsonl", [msg for msg in delivered if msg])
    evidence = compare_muse_echo_requests(baseline, candidate, granted=granted)
    assert evidence["delta_bytes"] == (44 if granted else 0)
    assert evidence["card_count"] == int(granted)
    assert evidence["ask_sha256"] == hashlib.sha256(b"unchanged ask").hexdigest()
    if granted:
        with pytest.raises(AssertionError, match="standalone card"):
            compare_muse_echo_requests(baseline, trace(tmp_path / "duplicate.jsonl", delivered[:1] * 2),
                                       granted=True)


@pytest.mark.parametrize("args", [
    ["muse", "--prepare-only"],
    ["mistral"],
])
def test_muse_startup_card_requires_supervised_muse_launch(home, capsys, args):
    assert hel.main([*args, "--muse-startup-card", "--session-id", "probe"],
                    platform="linux") == hel.REFUSED
    assert "requires a supervised Muse launch" in capsys.readouterr().err
    assert not g.grant_path("probe").exists()


def test_muse_startup_card_requires_the_exact_launcher_option(home, monkeypatch):
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(BIN.parents[1]))
    seen = []
    monkeypatch.setattr(hel, "launch", lambda *args, **kw: seen.append((args, kw)) or 0)
    with pytest.raises(SystemExit) as exc:
        hel.main(["muse", "--muse-startup"])
    assert exc.value.code == 2 and not seen
    assert hel.main(["muse", "--", "--muse-startup-card"]) == 0
    assert not seen[0][1]["muse_startup_card"]


def _muse_native_echo_binary(env):
    if env.get("COORDINATOR_MUSE_NATIVE_ECHO") == "1":
        return env.get("MUSE_PINNED_ECHO_BINARY")
    return None


def test_muse_startup_native_opt_in():
    env = {"MUSE_PINNED_ECHO_BINARY": "muse", "HTTPS_PROXY": "http://127.0.0.1:1"}
    assert not _muse_native_echo_binary(env)
    assert not _muse_native_echo_binary({"COORDINATOR_MUSE_NATIVE_ECHO": "1"})
    assert not _muse_native_echo_binary(dict(env, COORDINATOR_MUSE_NATIVE_ECHO="0"))
    assert _muse_native_echo_binary(dict(env, COORDINATOR_MUSE_NATIVE_ECHO="1")) == "muse"


def test_muse_offline_echo_comparator_native(home, tmp_path):
    """Opt-in replay on the owner's pinned binary using a synthetic native profile."""
    binary = _muse_native_echo_binary(os.environ)
    if not binary:
        pytest.skip("set COORDINATOR_MUSE_NATIVE_ECHO=1 and MUSE_PINNED_ECHO_BINARY to replay the pinned native witness")
    from uuid import uuid4
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job
    from coordinator_core.install.host_install_muse import hook_command

    binary = Path(binary).resolve(strict=True)
    with binary.open("rb") as source:
        assert hashlib.file_digest(source, "sha256").hexdigest() == (
            "1c0648c6ebae998b31b94e5ff9f5d6779332ec4cd6b61b0e68b273905bb7f8c8")
    root = BIN.parents[1]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = tmp_path / "issued-prompt.txt"
    prompt.write_bytes(b"Reply with the word offline.")
    user = tmp_path / "user-home"
    config = user / ".config" / "muse"
    config.mkdir(parents=True)
    (config / "AGENTS.md").write_text(
        "PM or `COORDINATOR_ALLOW_HEADLESS_EM_TOKEN` only;\n", encoding="utf-8")
    (config / "settings.json").write_text(json.dumps({"schema_version": 1, "hooks": {
        "SessionStart": [{"matcher": "", "hooks": [
            {"type": "command", "command": hook_command("SessionStart")}]}],
    }}), encoding="utf-8")
    env = {"HOME": str(user), "USERPROFILE": str(user), "PATH": os.defpath,
           "XDG_CONFIG_HOME": str(user / ".config"), "XDG_DATA_HOME": str(user / ".local/share"),
           "PYTHONPATH": str(root), "COORDINATOR_ENGINE_ROOT": str(root),
           g.SETTINGS_HOME_KEY: str(home), "COORDINATOR_SCRATCH_ROOT_PIN": str(tmp_path / "scratch")}
    cap = 3 * 1024**3

    def run(command, name, *, witness=False, child_env=None):
        kwargs = {"env": env if child_env is None else child_env, "cwd": workspace, "stdout": hel.subprocess.PIPE,
                  "stderr": hel.subprocess.PIPE, "stdin": hel.subprocess.PIPE}
        if sys.platform != "win32":
            import resource

            def limit():
                resource.setrlimit(resource.RLIMIT_AS, (cap, cap))

            kwargs["preexec_fn"] = limit
        process, close = spawn_in_capped_job(command, popen_kwargs=kwargs,
                                            job_memory_limit_bytes=cap)
        try:
            stdout, stderr = process.communicate(input=b"offline-test-key\n", timeout=30)
        finally:
            close()
        if not name.endswith("-prepare"):
            (tmp_path / f"{name}.stdout").write_bytes(stdout)
        (tmp_path / f"{name}.stderr").write_bytes(stderr)
        if not witness:
            assert process.returncode == 0, stderr.decode(errors="replace")
        else:
            print("native witness exit", name, process.returncode)
            assert process.returncode == 1 and b"offline first request captured" in stderr, stderr.decode(errors="replace")
        return stdout

    assert b"1.5.4-R11531.1" in run([str(binary), "--version"], "version")
    bodies = []

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            data = json.dumps({"object": "list", "data": [{"id": "muse-wonder-1.0", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            assert self.path == "/v1/responses"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            bodies.append(body)
            data = b'{"error":{"message":"offline first request captured","type":"invalid_request_error"}}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    proxy = f"http://127.0.0.1:{server.server_port}"
    env.update({"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "ALL_PROXY": proxy, "NO_PROXY": "127.0.0.1"})
    extra = ["--prompt-file", str(prompt), "--provider", "meta", "--api-key-stdin", "--max-model-steps", "1",
             "--disable-web-tools", "--disable-reminders", "--disable-shell", "--base-url",
             f"http://127.0.0.1:{server.server_port}/v1"]

    session = str(uuid4())

    def capture(name, *, arm):
        before = len(bodies)
        launcher = [sys.executable, str(BIN / "headless-em-launch.py"), "muse",
                    "--native-executable", str(binary), "--session-id", session,
                    "--cwd", str(workspace)]
        if arm == "granted":
            run([*launcher, "--muse-startup-card", "--", *extra], name, witness=True)
        elif arm == "ungranted":
            prepared = json.loads(run([*launcher, "--prepare-only", "--", *extra], name + "-prepare"))
            child_env = {**env, **prepared["environment"]}
            child_env.pop(g.HEADLESS_EM_TOKEN_ENV)
            run(prepared["argv"], name, witness=True, child_env=child_env)
        else:
            args = hel._muse_launch_args(extra, env, cwd=workspace, session_id=session)
            run([str(binary), *args], name, witness=True)
        traces = [path for path in (user / ".local/share").rglob("session.jsonl")
                  if session in path.parts]
        assert len(traces) == 1, traces
        assert len(bodies) == before + 1, "one loopback model request"
        (tmp_path / f"{name}.request.json").write_bytes(bodies[-1])
        data = user / ".local/share"
        retained = tmp_path / f"{name}.native-data"
        relative_trace = traces[0].relative_to(data)
        data.rename(retained)
        return retained / relative_trace

    try:
        baseline = capture("vanilla-before", arm="vanilla")
        ungranted_before = capture("ungranted-before", arm="ungranted")
        candidate = capture("granted", arm="granted")
        ungranted_after = capture("ungranted-after", arm="ungranted")
        control = capture("vanilla-after", arm="vanilla")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    for path in (baseline, ungranted_before, candidate, ungranted_after, control):
        request = read_muse_echo_first_request(path, provider="meta")
        print("native first request", path, request["bounds"]["request_digest"],
              request["bounds"]["total_lane_bytes"], "card count", request["card_count"],
              "rules sha256", hashlib.sha256(request["rules"].encode()).hexdigest(),
              "ask sha256", hashlib.sha256(request["prompt"].encode()).hexdigest())
    names = ("vanilla-before", "ungranted-before", "granted", "ungranted-after", "vanilla-after")
    for name, body in zip(names, bodies):
        print("loopback request", name, len(body), hashlib.sha256(body).hexdigest(),
              body.count(_MUSE_GRANT_CARD.encode()))
    failures = []
    for name, before, after, granted in (("vanilla", baseline, control, False),
                                         ("ungranted", ungranted_before, ungranted_after, False),
                                         ("granted", baseline, candidate, True)):
        try:
            print("native comparator", name, compare_muse_echo_requests(before, after, granted=granted, provider="meta"))
        except AssertionError as exc:
            failures.append(f"{name}: {exc}")
    if bodies[0] != bodies[4] or bodies[1] != bodies[3]:
        failures.append("paired loopback control bodies differ")
    if bodies[2].count(_MUSE_GRANT_CARD.encode()) != 1:
        failures.append("granted loopback body lacks one card")
    if any(_MUSE_GRANT_CARD.encode() in bodies[index] for index in (0, 1, 3, 4)):
        failures.append("loopback control body contains card")
    assert not failures, failures


def _admit_freely(monkeypatch):
    from _unimatrix import spawn_admission

    monkeypatch.setattr(hel, "_register_launch", lambda admission, child: None)
    monkeypatch.setattr(spawn_admission, "release_spawn", lambda admission, child: None)


@pytest.mark.parametrize("capture", [False, True])
def test_run_admitted_uses_the_flag_form_that_keeps_output(monkeypatch, capture):
    from coordinator_core import win_portability

    _admit_freely(monkeypatch)
    monkeypatch.setattr(win_portability, "no_console_creationflags", lambda: {"creationflags": 1})
    monkeypatch.setattr(win_portability, "no_console_passthrough_kwargs",
                        lambda: {"creationflags": 2, "stdout": 1, "stderr": 2})
    seen: dict = {}

    class _Child:
        returncode = 0

        def __init__(self, cmd, **kw):
            seen.update(kw)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def communicate(self):
            return None, None

    monkeypatch.setattr(hel.subprocess, "Popen", _Child)
    hel._run_admitted(None, ["x"], {}, capture=capture)
    assert seen["creationflags"] == (1 if capture else 2)
    assert seen["stdout"] == (hel.subprocess.PIPE if capture else 1)


@pytest.mark.parametrize("capture", [False, True])
def test_run_admitted_delivers_child_output(monkeypatch, capsys, capture):
    _admit_freely(monkeypatch)
    child = "import sys; sys.stdout.write('to-out'); sys.stderr.write('to-err')"
    done = hel._run_admitted(None, [sys.executable, "-c", child], dict(os.environ), capture=capture)
    seen = capsys.readouterr()
    if capture:
        assert (done.stdout, done.stderr, seen.out) == (b"to-out", b"to-err", "")
    else:
        assert (done.stdout, seen.out, seen.err) == (None, "to-out", "to-err")


def test_no_window_kwargs_without_an_engine(monkeypatch):
    monkeypatch.setitem(sys.modules, "coordinator_core.win_portability", None)
    monkeypatch.setattr(hel.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert hel._no_console_kwargs() == {"creationflags": 0x08000000}
    assert hel._no_console_kwargs(passthrough=True) == {
        "creationflags": 0x08000000, "stdout": sys.stdout, "stderr": sys.stderr}
