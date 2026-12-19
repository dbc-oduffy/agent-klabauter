"""Pins for the Codex launcher (daemon + --remote argv) and the SessionStart peer registration."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


launch = _load("unimatrix-codex-launch.py", "unimatrix_codex_launch")
hook = _load("unimatrix-codex-hook-sessionstart.py", "unimatrix_codex_hook")


@pytest.fixture(autouse=True)
def _codex_threads_are_launched_roots(monkeypatch):
    """The fixture payloads carry no launch source; session_role needs a `cli` one before a thread enrolls."""
    real = hook._not_em
    monkeypatch.setattr(hook, "_not_em", lambda payload, launched=False: real({"source": "cli", **payload}, launched))
contract = _load("unimatrix-peer-contract.py", "unimatrix_peer_contract_t")


def test_standard_launch_overrides_ambient_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('model = "gpt-6-luna"\n')
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    args, expected = launch.select_model(["--profile", "fast"])
    assert args == ["--profile", "fast", "--model", "gpt-6.2-sol"]
    assert expected == "gpt-6.2-sol"


def test_explicit_astra_model_passes_through_unchanged():
    assert launch.select_model(["--model", "gpt-6.2-astra"]) == (["--model", "gpt-6.2-astra"], None)
    assert launch.select_model(["-c", 'model="gpt-6.2-astra"'])[1] is None


@pytest.mark.parametrize("catalog", [None, "invalid json", '{"models": [{"slug": "gpt-6-luna"}]}'])
def test_cold_or_stale_catalog_does_not_claim_sol_unavailable(tmp_path, monkeypatch, catalog):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    if catalog is not None:
        (tmp_path / "models_cache.json").write_text(catalog)
    assert launch.select_model([]) == (["--model", "gpt-6.2-sol"], "gpt-6.2-sol")


def test_model_selection_precedes_prompt_separator(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "models_cache.json").write_text('{"models": [{"slug": "gpt-6.2-sol"}]}')
    assert launch.select_model(["--", "--model", "example"])[0] == [
        "--model", "gpt-6.2-sol", "--", "--model", "example"]


@pytest.mark.parametrize("args", [["-m", "worker"], ["--model=worker"], ["-c", 'model="worker"']])
def test_deliberate_model_overrides_remain_explicit(args):
    assert launch.select_model(args) == (args, None)


@pytest.mark.parametrize("args", [["-mworker"], ["-m=worker"], ["-m", "worker"]])
def test_attached_short_model_is_the_callers_model(args):
    assert launch.select_model(args) == (args, None)


@pytest.mark.parametrize("args, expected", [
    (["exec", "hi"], lambda m: ["--model", m, "exec", "hi"]),
    (["-c", "a=b", "exec"], lambda m: ["-c", "a=b", "--model", m, "exec"]),
    (["--dangerously-bypass-approvals-and-sandbox", "-c", "a=b", "--cd", "/w", "exec", "x"],
     lambda m: ["--dangerously-bypass-approvals-and-sandbox", "-c", "a=b", "--cd", "/w", "--model", m, "exec", "x"]),
    (["--cd", "/w"], lambda m: ["--cd", "/w", "--model", m]),
    (["--cd", "/w", "--", "exec"], lambda m: ["--cd", "/w", "--model", m, "--", "exec"]),
    (["-c"], lambda m: ["-c", "--model", m]),
])
def test_default_model_lands_before_the_first_positional_and_never_splits_an_option(tmp_path, monkeypatch, args, expected):
    from coordinator_core.agent_pipe.model_tiers import resolve

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    em = resolve("codex", 3)[1]
    assert launch.select_model(args) == (expected(em), em)


@pytest.mark.parametrize("args", [["resume", "--last"], ["-c", "a=b", "resume", "--last"], ["resume", "abc"],
                                  ["--cd", "/w", "resume"]])
def test_resume_carries_no_model_insertion_and_no_expectation(args):
    assert launch.select_model(args) == (args, None)


@pytest.mark.parametrize("args", [["fork", "--last"], ["a prompt"], ["--", "resume"], ["exec", "resume"], []])
def test_only_a_resume_subcommand_skips_the_model(tmp_path, monkeypatch, args):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    out, expected = launch.select_model(args)
    assert expected == "gpt-6.2-sol" and out.count("--model") == 1


def test_resume_main_attaches_privately_with_no_model_arg_and_clears_the_expectation(monkeypatch, capsys):
    from coordinator_core.codex_status import session_server

    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "stale")
    monkeypatch.setattr(launch.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(launch.os, "name", "posix")
    monkeypatch.setattr(launch, "interactive_terminal", lambda: True)
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: pytest.fail("shared daemon is never used"))
    starts, execed = [], []
    monkeypatch.setattr(session_server, "start",
                        lambda codex, pid, env, ready, concurrency=None: starts.append(env) or PRIVATE_SOCK)
    monkeypatch.setattr(launch.os, "execv", lambda p, argv: execed.append(argv))
    launch.main(["resume", "--last"])
    assert execed == [["/bin/codex", "--remote", f"unix://{PRIVATE_SOCK}", *EM_EFFORT, "resume", "--last"]]
    assert "COORDINATOR_CODEX_EXPECTED_MODEL" not in os.environ
    assert "COORDINATOR_CODEX_EXPECTED_MODEL" not in starts[0]
    assert "requested" not in capsys.readouterr().err


class _Stream:
    def __init__(self, tty=False, fileno=3, closed=False):
        self._tty, self._fileno, self._closed = tty, fileno, closed

    def write(self, text):
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        if self._closed:
            raise ValueError("closed")
        return self._tty

    def fileno(self):
        if self._fileno is None:
            raise OSError("no handle")
        return self._fileno


def test_only_redirected_streams_with_a_handle_are_passed(monkeypatch):
    redirected, tty, handleless, closed = _Stream(), _Stream(tty=True), _Stream(fileno=None), _Stream(closed=True)
    monkeypatch.setattr(sys, "stdin", redirected)
    monkeypatch.setattr(sys, "stdout", tty)
    monkeypatch.setattr(sys, "stderr", handleless)
    assert launch.redirected_streams() == {"stdin": redirected}
    monkeypatch.setattr(sys, "stdin", closed)
    monkeypatch.setattr(sys, "stdout", None)
    assert launch.redirected_streams() == {}


def test_windows_launch_hands_redirected_streams_to_the_child(monkeypatch):
    calls = []
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(tty=True))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", _Stream(tty=True))
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex-bin")
    from coordinator_core.codex_runner import codex_spawn_env

    # trap: with os.name "nt", pathlib cannot build a WindowsPath on a POSIX box
    monkeypatch.setattr(codex_spawn_env, "place_installed_pwsh", lambda env, *a, **kw: env)
    monkeypatch.setattr(launch.os, "name", "nt")
    monkeypatch.setattr(launch.subprocess, "call", lambda argv, **kw: calls.append(kw) or 0)
    assert launch.main(["-m", "x"]) == 0
    (kw,) = calls
    assert kw["stdout"] is out and "stdin" not in kw and "stderr" not in kw


@pytest.mark.parametrize("observed", ["gpt-6.2-astra", "gpt-6-luna", None])
def test_startup_verification_uses_native_metadata(tmp_path, monkeypatch, observed):
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": "session"}}) + "\n" +
                          json.dumps({"type": "turn_context", "payload": {"turn_id": "current", "model": observed}}) + "\n")
    payload = {"session_id": "session", "turn_id": "current", "transcript_path": str(transcript)}
    if observed == "gpt-6.2-astra":
        assert "observed gpt-6.2-astra" in hook.verify_startup_model(payload)
    elif observed:
        with pytest.raises(RuntimeError, match="startup model"):
            hook.verify_startup_model(payload)
    else:
        assert "deferred" in hook.verify_startup_model(payload)


def test_startup_verification_refuses_other_session_transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "other-session", "model": "gpt-6.2-astra"}}) + "\n")
    assert "deferred" in hook.verify_startup_model({
        "session_id": "session", "turn_id": "current", "transcript_path": str(transcript)})


@pytest.mark.parametrize("previous,current", [("gpt-6-luna", "gpt-6.2-astra"),
                                               ("gpt-6.2-astra", "gpt-6-luna")])
def test_current_turn_after_long_initial_rows(tmp_path, monkeypatch, previous, current):
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    transcript = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": "session", "padding": "x" * 160000}},
        {"type": "turn_context", "payload": {"turn_id": "old", "model": previous}},
        {"type": "response_item", "payload": {"padding": "x" * 1200000}},
        {"type": "turn_context", "payload": {"turn_id": "current", "model": current}},
    ]
    transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    payload = {"session_id": "session", "turn_id": "current", "transcript_path": str(transcript)}
    if current == "gpt-6.2-astra":
        assert "observed gpt-6.2-astra" in hook.verify_startup_model(payload)
    else:
        with pytest.raises(hook.StartupModelError, match="startup model gpt-6-luna"):
            hook.verify_startup_model(payload)


def test_resume_defers_historical_model_until_current_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    transcript = tmp_path / "rollout.jsonl"
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {
        "id": "session", "model": "gpt-6-luna"}}) + "\n" + json.dumps({
            "type": "turn_context", "payload": {"turn_id": "old", "model": "gpt-6.2-astra"}}) + "\n")
    payload = {"session_id": "session", "turn_id": "new", "transcript_path": str(transcript)}
    assert "deferred" in hook.verify_startup_model(payload)
    with transcript.open("a") as stream:
        stream.write(json.dumps({"type": "turn_context", "payload": {
            "turn_id": "new", "model": "gpt-6.2-astra"}}) + "\n")
    assert "observed" in hook.verify_startup_model(payload)
    payload.pop("turn_id")
    assert "deferred" in hook.verify_startup_model(payload)


@pytest.mark.parametrize("inherited_expectation", [True, False])
def test_existing_server_native_payload_model_wins_over_history(monkeypatch, inherited_expectation):
    if inherited_expectation:
        monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    else:
        monkeypatch.delenv("COORDINATOR_CODEX_EXPECTED_MODEL", raising=False)
    status = hook.verify_startup_model({
        "session_id": "existing", "turn_id": "new", "model": "gpt-6.2-astra"})
    assert "observed gpt-6.2-astra" in status
    assert ("launch expectation unavailable" in status) is not inherited_expectation


PRIVATE_SOCK = "/tmp/codex-sess-x/s"  # abs-path-ok: synthetic socket path fixture, never opened


class _FakePeer:
    """Stand-in for unimatrix-peer-codex: pathlib cannot build a Path once os.name is faked to "nt" on POSIX."""

    @staticmethod
    def codex_home():
        from pathlib import PurePosixPath
        return PurePosixPath("/h/.codex")


@pytest.mark.parametrize("branch", ["private", "start-fails", "windows"])
def test_main_selects_sol_on_every_standard_branch(tmp_path, monkeypatch, capsys, branch):
    from coordinator_core.codex_status import session_server

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "")
    monkeypatch.setenv(session_server.SOCK_ENV, "/stale/sock")
    monkeypatch.setenv(session_server.HOST_PID_ENV, "1")
    (tmp_path / "models_cache.json").write_text('{"models": [{"slug": "gpt-6.2-sol"}]}')
    (tmp_path / "config.toml").write_text('model = "gpt-6-luna"\n[profiles.fast]\nmodel = "gpt-6-luna"\n')
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex.exe")
    monkeypatch.setattr(launch, "Path", type(tmp_path))
    import coordinator_core.codex_runner.codex_spawn_env
    seen = []
    starts = []
    monkeypatch.setattr(launch.os, "execv", lambda p, argv: seen.append(argv))
    def call(argv, **kw):
        assert not kw.get("creationflags", 0) & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        seen.append(argv)
        return 0
    monkeypatch.setattr(launch.subprocess, "call", call)
    monkeypatch.setattr(launch.os, "name", "nt" if branch == "windows" else "posix")
    monkeypatch.setattr(launch, "interactive_terminal", lambda: True)
    def start(codex, host_pid, env, ready, concurrency=None):
        starts.append((codex, host_pid, env, ready))
        if branch == "start-fails":
            raise RuntimeError("no socket")
        return PRIVATE_SOCK
    monkeypatch.setattr(session_server, "start", start)
    def daemon(*args):
        pytest.fail("standard session must not depend on shared server environment")
    monkeypatch.setattr(launch, "ensure_daemon", daemon)
    ws_calls = []
    monkeypatch.setattr(launch, "ensure_ws_daemon", lambda codex, pf, **k: ws_calls.append(k) or (4242, True))
    monkeypatch.setattr(launch, "load_sibling", lambda name: _FakePeer())
    launch.main(["--profile", "fast"])
    model = ["--profile", "fast", "--model", "gpt-6.2-sol"]
    assert os.environ["COORDINATOR_CODEX_EXPECTED_MODEL"] == "gpt-6.2-sol"
    assert session_server.SOCK_ENV not in os.environ and session_server.HOST_PID_ENV not in os.environ
    if branch == "private":
        assert seen == [["codex.exe", "--remote", f"unix://{PRIVATE_SOCK}", *EM_EFFORT, *model]]
        (codex, host_pid, env, ready), = starts
        assert (codex, host_pid, ready) == ("codex.exe", os.getpid(), launch.READY_SECONDS)
        assert env["COORDINATOR_CODEX_EXPECTED_MODEL"] == "gpt-6.2-sol"
        assert session_server.SOCK_ENV not in env
    elif branch == "windows":
        assert seen == [["codex.exe", "--remote", "ws://127.0.0.1:4242", *EM_EFFORT, *model]]
        assert [k["concurrency"] for k in ws_calls] == [f"{CAP}=8"] and starts == []
    else:
        assert seen == [["codex.exe", "-c", f"{CAP}=8", *EM_EFFORT, *model]]
        assert (len(starts) == 1) == (branch == "start-fails")
    if branch == "start-fails":
        assert "starting codex embedded" in capsys.readouterr().err


def _private_posix(monkeypatch, *, tty=True, start_result=PRIVATE_SOCK):
    from coordinator_core.agent_pipe import model_tiers  # noqa: F401  trap: its import builds a Path, which fails under a faked os.name
    from coordinator_core.codex_status import session_server

    monkeypatch.setattr(launch.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(launch.os, "name", "posix")
    monkeypatch.setattr(launch, "interactive_terminal", lambda: tty)
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: pytest.fail("shared daemon is never used"))
    starts, execed = [], []
    monkeypatch.setattr(session_server, "start", lambda *a, **k: starts.append((a, k)) or start_result)
    monkeypatch.setattr(launch.os, "execv", lambda p, argv: execed.append(argv))
    return starts, execed


@pytest.mark.parametrize("args", [[], ["resume", "--last"], ["fork", "--last"], ["a prompt"],
                                  ["--", "exec"], ["-c", "a=b", "-c", "agents.x=1"],
                                  ["--enable", "foo", "--search"]])
def test_interactive_launch_attaches_to_the_private_server(monkeypatch, args):
    starts, execed = _private_posix(monkeypatch)
    launch.main(args)
    assert len(starts) == 1
    assert execed[0][:3] == ["/bin/codex", "--remote", f"unix://{PRIVATE_SOCK}"]


@pytest.mark.parametrize(("args", "want"), [
    ([], ['model_reasoning_effort="medium"']),
    (["resume", "--last"], ['model_reasoning_effort="medium"']),
    (["--", "--config=model_reasoning_effort=high"], ['model_reasoning_effort="medium"']),
    (["-c", "model_reasoning_effort=high"], ["model_reasoning_effort=high"]),
    (["resume", "--config", "model_reasoning_effort=high"], ["model_reasoning_effort=high"]),
    (["--config=model_reasoning_effort=high"], ["--config=model_reasoning_effort=high"]),
    (["-cmodel_reasoning_effort=high"], ["-cmodel_reasoning_effort=high"]),
    (["-c=model_reasoning_effort=high"], ["-c=model_reasoning_effort=high"]),
])
def test_windows_reused_server_tui_receives_per_launch_effort(monkeypatch, args, want):
    calls = _nt_attach(monkeypatch, tty=True, ensure=lambda *a, **kw: (4242, False))
    launch.main(args)
    (argv,) = calls
    options = argv[:argv.index("--")] if "--" in argv else argv
    assert argv[:3] == ["codex", "--remote", "ws://127.0.0.1:4242"]
    assert [word for word in options if "model_reasoning_effort" in word] == want


@pytest.mark.parametrize("args", [["exec", "hi"], ["--cd", "/w", "review"], ["login"], ["help"],
                                  ["-c", "a=b", "mcp", "list"], ["resume", "--help"], ["--version"]])
def test_non_interactive_subcommands_run_embedded_silently(monkeypatch, capsys, args):
    starts, execed = _private_posix(monkeypatch)
    launch.main(args)
    assert starts == [] and "--remote" not in execed[0] and capsys.readouterr().err.count("embedded") == 0


@pytest.mark.parametrize("option", [["--no-daemon"], ["--add-dir", "/x"], ["--add-dir=/x"], ["--oss"],
                                    ["--local-provider", "ollama"], ["--worktree"],
                                    ["-c", 'sandbox_workspace_write.writable_roots=["/x"]'],
                                    ["--config=sandbox_workspace_write.writable_roots=[]"]])
def test_options_codex_refuses_with_remote_run_embedded_with_a_notice(monkeypatch, capsys, option):
    starts, execed = _private_posix(monkeypatch)
    launch.main(option)
    assert starts == [] and execed[0][0] == "/bin/codex" and "--remote" not in execed[0]
    assert "starting codex embedded" in capsys.readouterr().err
    assert os.environ[launch.EXPECTED_MODEL_ENV] == "gpt-6.2-sol"


def test_a_refused_option_after_the_prompt_separator_is_prompt_text(monkeypatch):
    starts, execed = _private_posix(monkeypatch)
    launch.main(["--", "--oss"])
    assert len(starts) == 1 and execed[0][1] == "--remote"


@pytest.mark.parametrize("failure", [RuntimeError("boom"), OSError("denied")])
def test_failed_private_start_runs_embedded_with_the_expectation(monkeypatch, capsys, failure):
    from coordinator_core.codex_status import session_server

    starts, execed = _private_posix(monkeypatch)
    monkeypatch.setattr(session_server, "start", lambda *a, **k: (_ for _ in ()).throw(failure))
    launch.main([])
    assert execed == [["/bin/codex", "-c", f"{CAP}=8", *EM_EFFORT, "--model", "gpt-6.2-sol"]]
    assert "boom" in capsys.readouterr().err or isinstance(failure, OSError)
    assert os.environ[launch.EXPECTED_MODEL_ENV] == "gpt-6.2-sol"


def test_non_terminal_streams_run_embedded_silently(monkeypatch, capsys):
    starts, execed = _private_posix(monkeypatch, tty=False)
    launch.main([])
    assert starts == [] and execed == [["/bin/codex", "-c", f"{CAP}=8", *EM_EFFORT, "--model", "gpt-6.2-sol"]]
    assert "starting codex embedded" not in capsys.readouterr().err


def test_explicit_remote_never_starts_a_private_server_and_drops_inherited_session_env(monkeypatch):
    from coordinator_core.codex_status import session_server

    starts, execed = _private_posix(monkeypatch)
    monkeypatch.setenv(session_server.SOCK_ENV, "/stale")
    monkeypatch.setenv(session_server.HOST_PID_ENV, "1")
    launch.main(["--remote", "unix:///mine.sock"])
    assert starts == [] and execed[0][:5] == ["/bin/codex", *EM_EFFORT, "--remote", "unix:///mine.sock"]
    assert session_server.SOCK_ENV not in os.environ and session_server.HOST_PID_ENV not in os.environ


@pytest.mark.parametrize("args, expected", [
    ([], None), (["resume", "--last"], "resume"), (["-m", "exec", "fork"], "fork"),
    (["-c", "a=b", "exec"], "exec"), (["--model=x", "hello"], "hello"), (["--", "exec"], None),
    (["--cd", "/w", "--", "exec"], None), (["-i"], None),
])
def test_first_positional_skips_option_values_and_stops_at_the_separator(args, expected):
    assert launch.first_positional(args) == expected


def test_native_unavailable_default_model_failure_is_propagated(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "")
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex")
    import coordinator_core.codex_runner.codex_spawn_env
    monkeypatch.setattr(launch.os, "name", "nt")
    calls = []
    monkeypatch.setattr(launch.subprocess, "call", lambda argv, **kw: calls.append(argv) or 1)
    assert launch.main([]) == 1
    assert calls == [["codex", "-c", f"{CAP}=8", *EM_EFFORT, "--model", "gpt-6.2-sol"]]
    assert "codex login" in capsys.readouterr().err


@pytest.mark.parametrize("remote", [["--remote", "unix:///existing.sock"],
                                   ["--remote=unix:///existing.sock"]])
@pytest.mark.parametrize("model", [[], ["-m", "worker"]])
def test_explicit_remote_attachment_preserves_endpoint_and_model(monkeypatch, remote, model):
    monkeypatch.setattr(launch.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(launch.os, "name", "posix")
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a: pytest.fail("explicit endpoint is caller-owned"))
    seen = []
    monkeypatch.setattr(launch.os, "execv", lambda p, argv: seen.append(argv))
    assert launch.main([*remote, *model]) == 0
    selected = model or ["--model", "gpt-6.2-sol"]
    assert seen == [["/bin/codex", *EM_EFFORT, *remote, *selected]]
    assert os.environ.get(launch.EXPECTED_MODEL_ENV) == (None if model else "gpt-6.2-sol")


def test_hook_main_reports_startup_mismatch(monkeypatch, capsys):
    import io
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO('{"model": "gpt-6-luna"}'))
    monkeypatch.setattr(hook.sys, "argv", ["hook"])
    assert hook.main() == 1
    assert "setup failed: startup model gpt-6-luna" in capsys.readouterr().out


def test_hook_run_reports_verified_startup_and_leaves_workers_alone(monkeypatch):
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "gpt-6.2-astra")
    assert "observed gpt-6.2-astra" in hook.run({"model": "gpt-6.2-astra"})["systemMessage"]
    assert hook.verify_startup_model({"agent_id": "worker", "model": "gpt-6-luna"}) is None

SOCK = "/home/u/.codex/app-server-control/app-server-control.sock"  # abs-path-ok: synthetic socket path fixture, never opened


def test_standard_launch_model_is_the_codex_em_role_model_not_a_literal():
    from coordinator_core.agent_pipe.model_tiers import resolve

    em = resolve("codex", 3)[1]
    assert not hasattr(launch, "STANDARD_MODEL")
    assert launch.select_model(["--", "x"]) == (["--model", em, "--", "x"], em)
    assert launch.select_model(["-m", "mine"]) == (["-m", "mine"], None)


def test_tui_argv_attaches_remote_unix_socket_and_passes_args():
    assert launch.tui_argv("/bin/codex", SOCK, ["-m", "x"]) == [
        "/bin/codex", "--remote", f"unix://{SOCK}", "-m", "x"]


CAP = "agents.max_concurrent_threads_per_session"
EM_EFFORT = ["-c", 'model_reasoning_effort="medium"']


def test_default_socket_uses_daemon_start():
    assert launch.daemon_argv("codex", SOCK, SOCK) == (
        ["codex", "app-server", "daemon", "start", "-c", f"{CAP}=8"], False)


def test_overridden_socket_listens_detached_on_that_socket():
    argv, detach = launch.daemon_argv("codex", "/tmp/x.sock", SOCK)
    assert argv == ["codex", "app-server", "-c", f"{CAP}=8", "--listen", "unix:///tmp/x.sock"] and detach


def test_daemon_argv_carries_the_callers_cap():
    assert launch.daemon_argv("codex", SOCK, SOCK, f"{CAP}=3")[0][-2:] == ["-c", f"{CAP}=3"]
    assert launch.daemon_argv("codex", "/tmp/x.sock", SOCK, f"{CAP}=3")[0][2:4] == ["-c", f"{CAP}=3"]


@pytest.mark.parametrize("args, rest, value", [
    ([], [], None),
    (["-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"], [*EM_EFFORT, "-m", "x"], f"{CAP}=8"),
    (["--config", f"{CAP}=3"], [], f"{CAP}=3"),
    ([f"--config={CAP}=4", "resume"], ["resume"], f"{CAP}=4"),
    ([f"-c{CAP}=5"], [], f"{CAP}=5"),
    (["-c", "a=b", "-c", f"{CAP}=8", "p"], ["-c", "a=b", "p"], f"{CAP}=8"),
    (["-c", f"{CAP}=8", "--", "-c", f"{CAP}=9"], ["--", "-c", f"{CAP}=9"], f"{CAP}=8"),
    (["--", "-c", f"{CAP}=9"], ["--", "-c", f"{CAP}=9"], None),
])
def test_split_concurrency_removes_only_the_cap_option(args, rest, value):
    assert launch.split_concurrency(args) == (rest, value)


def test_tui_attach_carries_no_cap_and_the_private_server_gets_it(monkeypatch):
    starts, execed = _private_posix(monkeypatch)
    launch.main(["-c", f"{CAP}=3", "resume", "--last"])
    assert execed[0] == ["/bin/codex", "--remote", f"unix://{PRIVATE_SOCK}", *EM_EFFORT, "resume", "--last"]
    assert starts[0][1] == {"concurrency": f"{CAP}=3"}
    starts.clear(), execed.clear()
    launch.main(["resume", "--last"])
    assert starts[0][1] == {"concurrency": f"{CAP}=8"}


def test_embedded_launch_keeps_the_cap_on_the_client(monkeypatch):
    starts, execed = _private_posix(monkeypatch, tty=False)
    launch.main(["-c", f"{CAP}=8", *EM_EFFORT, "resume", "--last"])
    assert starts == [] and execed == [["/bin/codex", "-c", f"{CAP}=8", *EM_EFFORT, "resume", "--last"]]


def test_shared_daemon_launch_moves_the_cap_to_the_daemon(monkeypatch, capsys):
    execed, ensured = [], []
    _posix_launch(monkeypatch)
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: ensured.append(k) or False)
    monkeypatch.setattr(launch.os, "execv", lambda p, c: execed.append(c))
    launch.main(["-c", f"{CAP}=2", "-m", "x"])
    assert ensured == [{"concurrency": f"{CAP}=2"}]
    assert execed[0] == ["/bin/codex", "--remote", "unix:///h/.codex/app.sock", *EM_EFFORT, "-m", "x"]
    assert "requested " + f"{CAP}=2" + " not applied" in capsys.readouterr().err


def test_live_daemon_notice_is_silent_without_a_requested_cap_or_when_started(monkeypatch, capsys):
    _posix_launch(monkeypatch)
    monkeypatch.setattr(launch.os, "execv", lambda p, c: None)
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: False)
    launch.main(["-m", "x"])
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: True)
    launch.main(["-c", f"{CAP}=2", "-m", "x"])
    assert "not applied" not in capsys.readouterr().err


def test_live_daemon_is_not_restarted():
    calls = []
    started = launch.ensure_daemon("codex", SOCK, SOCK, run=lambda *a, **k: calls.append(a),
                                   popen=lambda *a, **k: calls.append(a), live=lambda s: True)
    assert started is False and calls == []


def test_dead_daemon_is_started_then_awaited():
    ran = []
    states = iter([False, False, True])

    class Done:
        returncode, stdout, stderr = 0, "", ""

    started = launch.ensure_daemon(
        "codex", SOCK, SOCK, run=lambda argv, **k: ran.append(argv) or Done(),
        live=lambda s: next(states), sleep=lambda s: None)
    assert started is True and ran == [["codex", "app-server", "daemon", "start", "-c", f"{CAP}=8"]]


def test_daemon_start_failure_raises():
    class Bad:
        returncode, stdout, stderr = 1, "", "boom"

    with pytest.raises(RuntimeError, match="boom"):
        launch.ensure_daemon("codex", SOCK, SOCK, run=lambda *a, **k: Bad(), live=lambda s: False,
                             sleep=lambda s: None)


def test_help_states_launcher_is_optional(capsys):
    assert launch.main(["--help"]) == 0
    assert "NOT required" in capsys.readouterr().out


def _posix_launch(monkeypatch):
    """Fake the POSIX branch on any host. trap: with os.name faked to posix on Windows, pathlib refuses to
    build a Path, so the peer module's socket/home lookups are stubbed with plain strings."""
    from pathlib import PurePosixPath
    from types import SimpleNamespace

    monkeypatch.setattr(launch.shutil, "which", lambda n: "/bin/codex")
    monkeypatch.setattr(launch, "load_sibling", lambda name: SimpleNamespace(
        socket_path=lambda: "/h/.codex/app.sock", codex_home=lambda: PurePosixPath("/h/.codex"),
        CONTROL_SOCKET="app.sock"))
    monkeypatch.setattr(launch.os, "name", "posix")


def test_daemon_failure_falls_back_to_plain_codex(monkeypatch, capsys):
    execed = []
    _posix_launch(monkeypatch)
    monkeypatch.setattr(launch, "ensure_daemon",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(launch.os, "execv", lambda p, c: execed.append(c))
    launch.main(["-m", "x"])
    assert execed == [["/bin/codex", "-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"]]
    assert "without --remote" in capsys.readouterr().err


def test_live_daemon_still_attaches_remote(monkeypatch):
    execed = []
    _posix_launch(monkeypatch)
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: False)
    monkeypatch.setattr(launch.os, "execv", lambda p, c: execed.append(c))
    launch.main(["-m", "x"])
    assert execed[0][1] == "--remote" and execed[0][-2:] == ["-m", "x"]


def test_daemon_never_ready_raises():
    with pytest.raises(RuntimeError, match="not accepting"):
        launch.ensure_daemon("codex", "/tmp/x.sock", SOCK, popen=lambda *a, **k: None,
                             live=lambda s: False, sleep=lambda s: None, ready_seconds=0)


def _checkout(tmp_path, name, sub=None):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    cwd = root / sub if sub else root
    cwd.mkdir(parents=True, exist_ok=True)
    return str(cwd)


T1, T2, T3 = (f"00000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))


def _bind(tmp_path, thread, name):
    """Write the engine's binding for thread; returns the registry dir the hook reads."""
    reg = tmp_path / "bindings"
    reg.mkdir(exist_ok=True)
    (reg / f"{thread}.json").write_text(json.dumps({
        "schema_version": 1, "provider": "codex", "session_id": thread, "address_version": 1,
        "name": name, "box": socket.gethostname()}), encoding="utf-8")
    return reg


def _names(pf):
    return {p["target"]: p["name"] for p in contract.load_peers(pf)}


def test_hook_registers_thread_under_its_engine_name(tmp_path):
    pf = tmp_path / "unimatrix" / "peers.json"
    reg = _bind(tmp_path, T1, "proj-codex-box-50")
    work = tmp_path / "My Proj"
    work.mkdir()
    out = hook.run({"session_id": T1, "cwd": str(work)}, peers_file=pf, registry_dir=reg)
    rows = contract.load_peers(pf)
    assert len(rows) == 1 and rows[0]["vendor"] == "codex" and rows[0]["target"] == T1
    assert rows[0]["name"] == "proj-codex-box-50"
    assert rows[0]["name"] in out["systemMessage"] and T1 in out["systemMessage"]


def test_same_thread_start_again_keeps_its_name(tmp_path):
    pf = tmp_path / "peers.json"
    reg = _bind(tmp_path, T1, "w-codex-box-1")
    cwd = _checkout(tmp_path, "w")
    hook.run({"session_id": T1, "cwd": cwd}, peers_file=pf, registry_dir=reg)
    first = _names(pf)
    hook.run({"session_id": T1, "cwd": cwd}, peers_file=pf, registry_dir=reg)
    assert _names(pf) == first == {T1: "w-codex-box-1"}


def test_two_threads_in_one_repo_get_distinct_engine_names(tmp_path):
    pf = tmp_path / "peers.json"
    cwd = _checkout(tmp_path, "w")
    for i, t in enumerate((T1, T2, T3), start=1):
        reg = _bind(tmp_path, t, f"w-codex-box-{i}")
        hook.run({"session_id": t, "cwd": cwd}, peers_file=pf, registry_dir=reg)
    assert _names(pf) == {T1: "w-codex-box-1", T2: "w-codex-box-2", T3: "w-codex-box-3"}


def test_thread_without_binding_registers_no_codex_repo_name(tmp_path):
    pf = tmp_path / "peers.json"
    reg = tmp_path / "bindings"
    reg.mkdir()
    out = hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "w")}, peers_file=pf, registry_dir=reg)
    assert "unbound" in out["systemMessage"] and not pf.exists()


def test_legacy_unsuffixed_row_for_the_thread_is_replaced(tmp_path):
    pf = tmp_path / "peers.json"
    pf.write_text(json.dumps({"peers": [{"name": "codex-agent-klabauter", "vendor": "codex", "target": T1}]}))
    reg = _bind(tmp_path, T1, "claude-unreal-holo-codex-box-7")
    hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "claude-unreal-holodeck")},
             peers_file=pf, registry_dir=reg)
    assert _names(pf) == {T1: "claude-unreal-holo-codex-box-7"}


def test_same_binding_is_idempotent_and_other_rows_survive(tmp_path):
    pf = tmp_path / "peers.json"
    pf.write_text(json.dumps({"peers": [{"name": "a", "vendor": "agy", "target": "c1"}]}))
    reg = _bind(tmp_path, T1, "w-codex-box-2")
    hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "w")}, peers_file=pf, registry_dir=reg)
    address = contract.read_codex_address(reg, T1, socket.gethostname())
    assert hook.register_peer(pf, address["name"], "codex", T1, address=address, role="em") == "present"
    assert [p["name"] for p in contract.load_peers(pf)] == ["a", "w-codex-box-2"]


def test_inherited_launcher_peer_name_never_names_the_session(tmp_path, monkeypatch):
    # machine-b shape: Codex launched from a agent-klabauter shell, working in example-game-workbench-repo
    monkeypatch.setenv("UNIMATRIX_PEER_NAME", "codex-agent-klabauter")
    monkeypatch.chdir(_checkout(tmp_path, "agent-klabauter"))
    pf = tmp_path / "peers.json"
    reg = _bind(tmp_path, T1, "claude-unreal-holo-codex-box-3")
    out = hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "claude-unreal-holodeck")},
                   peers_file=pf, registry_dir=reg)
    assert _names(pf) == {T1: "claude-unreal-holo-codex-box-3"}
    assert "agent-klabauter" not in out["systemMessage"]


def test_name_is_the_checkout_not_a_subdirectory_of_it(tmp_path):
    cwd = _checkout(tmp_path, "claude-unreal-holodeck", sub="Plugins/Example-Game-Repo")
    assert hook.peer_base({"cwd": cwd}) == "claude-unreal-holodeck"


def test_resume_from_another_checkout_keeps_the_engine_name(tmp_path):
    pf = tmp_path / "peers.json"
    reg = _bind(tmp_path, T1, "agent-klabauter-codex-box-4")
    hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "agent-klabauter")}, peers_file=pf, registry_dir=reg)
    hook.run({"session_id": T1, "cwd": _checkout(tmp_path, "claude-unreal-holodeck")},
             peers_file=pf, registry_dir=reg)
    assert _names(pf) == {T1: "agent-klabauter-codex-box-4"}


def test_a_resumed_thread_keeps_its_name_by_thread_id_not_launch_order_or_cwd(tmp_path):
    pf = tmp_path / "peers.json"
    cwd = _checkout(tmp_path, "w")
    for i, t in enumerate((T1, T2), start=1):
        hook.run({"session_id": t, "cwd": cwd}, peers_file=pf, registry_dir=_bind(tmp_path, t, f"w-codex-box-{i}"))
    hook.run({"session_id": T1, "cwd": cwd, "source": "resume"}, peers_file=pf, registry_dir=tmp_path / "bindings")
    assert _names(pf) == {T1: "w-codex-box-1", T2: "w-codex-box-2"}


def test_unparseable_peers_file_is_left_untouched(tmp_path):
    pf = tmp_path / "peers.json"
    pf.write_text("{not json")
    with pytest.raises(ValueError):
        hook.register_peer(pf, "cx", "codex", "t1", role="em")
    assert pf.read_text() == "{not json"


def test_payload_without_thread_id_registers_nothing(tmp_path):
    pf = tmp_path / "peers.json"
    assert hook.run({"cwd": "/w"}, peers_file=pf) is None
    assert not pf.exists()


def _nt_main(monkeypatch, tmp_path, *, real):
    alias = tmp_path / "WindowsApps"
    alias.mkdir()
    (alias / "pwsh.exe").write_text("")
    pf = tmp_path / "ProgramFiles"
    real_dir = pf / "PowerShell" / "7"
    real_dir.mkdir(parents=True)
    if real:
        (real_dir / "pwsh.exe").write_text("")
    inherited = os.pathsep.join([str(alias), str(real_dir)])
    monkeypatch.setenv("PATH", inherited)
    monkeypatch.setenv("ProgramFiles", str(pf))
    # Import before faking os.name: pathlib refuses to build module-level Paths once os.name is "nt" on a POSIX host.
    sys.path.insert(0, str(launch.HERE.parents[1]))
    import coordinator_core.codex_runner.codex_spawn_env  # noqa: F401
    monkeypatch.setattr(launch.os, "name", "nt")
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex.exe")
    seen = {}
    monkeypatch.setattr(launch.subprocess, "call", lambda argv, **kw: seen.update(argv=argv, **kw) or 0)
    assert launch.main(["-m", "x"]) == 0
    return seen, inherited, alias, real_dir


def test_windows_main_spawns_codex_with_real_pwsh_first_and_alias_dropped(monkeypatch, tmp_path):
    seen, inherited, alias, real_dir = _nt_main(monkeypatch, tmp_path, real=True)
    assert seen["argv"] == ["codex.exe", "-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"]
    path = next(v for k, v in seen["env"].items() if k.upper() == "PATH").split(os.pathsep)
    assert path == [str(real_dir)] and str(alias) not in path


def test_windows_main_without_real_pwsh_passes_the_env_unchanged(monkeypatch, tmp_path):
    seen, inherited, *_ = _nt_main(monkeypatch, tmp_path, real=False)
    assert next(v for k, v in seen["env"].items() if k.upper() == "PATH") == inherited


def test_windows_direct_launch_applies_the_default_cap_and_keeps_an_explicit_one_once(monkeypatch):
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex")
    from coordinator_core.codex_runner import codex_spawn_env
    monkeypatch.setattr(codex_spawn_env, "place_installed_pwsh", lambda env, *a, **kw: env)
    monkeypatch.setattr(launch.os, "name", "nt")
    monkeypatch.setattr(launch, "ensure_daemon", lambda *a, **k: pytest.fail("no app-server on Windows"))
    calls = []
    monkeypatch.setattr(launch.subprocess, "call", lambda argv, **kw: calls.append(argv) or 0)
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "")
    launch.main(["-m", "x"])
    launch.main(["-c", f"{CAP}=3", *EM_EFFORT, "-m", "x"])
    assert calls == [["codex", "-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"], ["codex", "-c", f"{CAP}=3", *EM_EFFORT, "-m", "x"]]


def test_ws_daemon_argv_listens_on_loopback_with_the_cap():
    assert launch.ws_daemon_argv("codex", 5555, f"{CAP}=3") == [
        "codex", "app-server", "-c", f"{CAP}=3", "--listen", "ws://127.0.0.1:5555"]


def test_ws_daemon_is_started_once_then_reused_by_the_next_launch(tmp_path):
    pf = tmp_path / "app-server-control" / "ws-port"
    popens, up = [], set()

    def popen(argv, **kw):
        popens.append(argv)
        up.add(int(argv[-1].rsplit(":", 1)[1]))

    first = launch.ensure_ws_daemon("codex", pf, popen=popen, live=lambda p: p in up,
                                    sleep=lambda s: None, alloc=lambda: 5555)
    second = launch.ensure_ws_daemon("codex", pf, popen=popen, live=lambda p: p in up,
                                     sleep=lambda s: None, alloc=lambda: 6666)
    assert first == (5555, True) and second == (5555, False)
    assert popens == [["codex", "app-server", "-c", f"{CAP}=8", "--listen", "ws://127.0.0.1:5555"]]


def test_ws_daemon_keeps_a_hidden_console_for_the_processes_it_starts(tmp_path, monkeypatch):
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200), ("CREATE_NO_WINDOW", 0x08000000)):
        monkeypatch.setattr(launch.subprocess, name, value, raising=False)
    flags = []
    launch.ensure_ws_daemon("codex", tmp_path / "ws-port", popen=lambda argv, **kw: flags.append(kw["creationflags"]),
                            live=lambda p: bool(flags), sleep=lambda s: None, alloc=lambda: 5555)
    assert flags == [0x08000200]


def test_dead_recorded_port_gets_a_fresh_daemon_and_an_unready_one_raises(tmp_path):
    pf = tmp_path / "ws-port"
    pf.write_text("5555")
    up = set()
    popen = lambda argv, **kw: up.add(7777)  # noqa: E731
    assert launch.ensure_ws_daemon("codex", pf, popen=popen, live=lambda p: p in up,
                                   sleep=lambda s: None, alloc=lambda: 7777) == (7777, True)
    assert pf.read_text() == "7777"
    with pytest.raises(RuntimeError, match="not accepting"):
        launch.ensure_ws_daemon("codex", tmp_path / "other", popen=lambda *a, **k: None, live=lambda p: False,
                                sleep=lambda s: None, ready_seconds=0, alloc=lambda: 1)


def test_ws_daemon_env_drops_the_expected_model_and_the_lock_is_released(tmp_path):
    pf = tmp_path / "ws-port"
    envs = []
    launch.ensure_ws_daemon("codex", pf, popen=lambda argv, **kw: envs.append(kw["env"]), live=lambda p: bool(envs),
                            sleep=lambda s: None, alloc=lambda: 5555,
                            env={"KEEP": "1", launch.EXPECTED_MODEL_ENV: "gpt-x"})
    assert envs == [{"KEEP": "1"}] and not (tmp_path / "ws-port.lock").exists()


def test_ws_daemon_start_waits_on_a_held_lock_and_reuses_the_winner(tmp_path):
    pf = tmp_path / "ws-port"
    (tmp_path / "ws-port.lock").write_text("")
    pf.write_text("5555")
    popens = []
    assert launch.ensure_ws_daemon("codex", pf, popen=lambda *a, **k: popens.append(a), live=lambda p: p == 5555,
                                   sleep=lambda s: None, alloc=lambda: 6666) == (5555, False)
    assert popens == [] and (tmp_path / "ws-port.lock").exists()


def test_ws_daemon_start_refuses_when_a_live_lock_never_yields_a_daemon(tmp_path):
    (tmp_path / "ws-port.lock").write_text("")
    with pytest.raises(RuntimeError, match="holds"):
        launch.ensure_ws_daemon("codex", tmp_path / "ws-port", popen=lambda *a, **k: pytest.fail("no start"),
                                live=lambda p: False, sleep=lambda s: None, ready_seconds=0)


def test_ws_daemon_start_takes_over_a_stale_lock(tmp_path):
    lock = tmp_path / "ws-port.lock"
    lock.write_text("")
    os.utime(lock, (1, 1))
    up = set()
    assert launch.ensure_ws_daemon("codex", tmp_path / "ws-port", popen=lambda *a, **k: up.add(7777),
                                   live=lambda p: p in up, sleep=lambda s: None, alloc=lambda: 7777) == (7777, True)
    assert not lock.exists()


def test_port_file_differs_per_launch_cwd_and_is_stable_for_one(tmp_path):
    a, b = tmp_path / "repo-a", tmp_path / "repo-b"
    a.mkdir()
    b.mkdir()
    home = tmp_path / "home"
    assert launch.ws_port_file(home, a) != launch.ws_port_file(home, b)
    assert launch.ws_port_file(home, a) == launch.ws_port_file(home, str(a))
    assert launch.ws_port_file(home, a).parent == home / "app-server-control"


def test_ws_daemon_is_started_in_the_launch_cwd_one_server_per_cwd(tmp_path):
    a, b = tmp_path / "repo-a", tmp_path / "repo-b"
    a.mkdir()
    b.mkdir()
    home = tmp_path / "home"
    popens, up, ports = [], set(), iter([5555, 6666, 7777])

    def popen(argv, **kw):
        popens.append(kw["cwd"])
        up.add(int(argv[-1].rsplit(":", 1)[1]))

    def ensure(cwd):
        return launch.ensure_ws_daemon("codex", launch.ws_port_file(home, cwd), popen=popen, live=lambda p: p in up,
                                       sleep=lambda s: None, alloc=lambda: next(ports), cwd=cwd)

    assert ensure(a) == (5555, True)
    assert ensure(b) == (6666, True)
    assert ensure(a) == (5555, False)
    assert popens == [a, b]


def test_windows_main_keys_the_daemon_on_the_launch_cwd(monkeypatch, tmp_path):
    seen = []
    calls = _nt_attach(monkeypatch, tty=True,
                       ensure=lambda c, pf, **k: seen.append((pf, k["cwd"])) or (4242, True))
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    for d in (here, there):
        monkeypatch.chdir(d)
        launch.main(["-m", "x"])
    assert [os.path.realpath(cwd) for _, cwd in seen] == [os.path.realpath(here), os.path.realpath(there)]
    assert seen[0][0] != seen[1][0] and len(calls) == 2


def test_windows_cd_after_a_live_server_for_another_directory_launches_in_the_new_directory(monkeypatch, tmp_path):
    a, b, home = tmp_path / "repo-a", tmp_path / "repo-b", tmp_path / "home"
    a.mkdir()
    b.mkdir()
    popens, up, ports = [], set(), iter([5555, 6666])

    def popen(argv, **kw):
        popens.append(kw["cwd"])
        up.add(int(argv[-1].rsplit(":", 1)[1]))

    real_ensure, host_os = launch.ensure_ws_daemon, os.name

    def ensure(c, pf, **k):
        # trap: pathlib cannot build a Path while os.name is faked to "nt" on POSIX
        monkeypatch.setattr(launch.os, "name", host_os)
        try:
            return real_ensure(c, pf, popen=popen, live=lambda p: p in up, sleep=lambda s: None,
                               alloc=lambda: next(ports), **k)
        finally:
            monkeypatch.setattr(launch.os, "name", "nt")

    calls = _nt_attach(monkeypatch, tty=True, ensure=ensure)

    class _Peer:
        @staticmethod
        def codex_home():
            return home

    monkeypatch.setattr(launch, "load_sibling", lambda name: _Peer())
    monkeypatch.chdir(a)
    launch.main(["-m", "x"])
    assert calls == [["codex", "--remote", "ws://127.0.0.1:5555", *EM_EFFORT, "-m", "x"]]
    monkeypatch.chdir(b)
    launch.main(["-m", "x"])
    assert [os.path.realpath(p) for p in popens] == [os.path.realpath(a), os.path.realpath(b)]
    assert calls[1] == ["codex", "--remote", "ws://127.0.0.1:6666", *EM_EFFORT, "-m", "x"]
    assert not any("5555" in part for part in calls[1])
    monkeypatch.chdir(a)
    launch.main(["-m", "x"])
    assert calls[2] == calls[0] and len(popens) == 2


def _nt_attach(monkeypatch, *, tty, ensure):
    calls = []
    monkeypatch.setattr(launch.shutil, "which", lambda n: "codex")
    from coordinator_core.codex_runner import codex_spawn_env
    monkeypatch.setattr(codex_spawn_env, "place_installed_pwsh", lambda env, *a, **kw: env)
    monkeypatch.setattr(launch.os, "name", "nt")
    monkeypatch.setattr(launch, "load_sibling", lambda name: _FakePeer())
    monkeypatch.setattr(launch, "interactive_terminal", lambda: tty)
    monkeypatch.setattr(launch, "ensure_ws_daemon", ensure)
    monkeypatch.setattr(launch.subprocess, "call", lambda argv, **kw: calls.append(argv) or 0)
    monkeypatch.setenv("COORDINATOR_CODEX_EXPECTED_MODEL", "")
    return calls


def test_windows_attaches_to_the_shared_daemon_with_the_cap_on_the_daemon_not_the_client(monkeypatch, capsys):
    seen = []
    calls = _nt_attach(monkeypatch, tty=True, ensure=lambda c, pf, **k: seen.append(k["concurrency"]) or (4242, True))
    launch.main(["-m", "x"])
    launch.main(["-c", f"{CAP}=3", *EM_EFFORT, "-m", "x"])
    assert calls == [["codex", "--remote", "ws://127.0.0.1:4242", *EM_EFFORT, "-m", "x"]] * 2
    assert seen == [f"{CAP}=8", f"{CAP}=3"] and "without --remote" not in capsys.readouterr().err


def test_windows_default_model_launch_attaches_to_the_shared_daemon(monkeypatch, capsys):
    calls = _nt_attach(monkeypatch, tty=True, ensure=lambda c, pf, **k: (4242, True))
    em = launch.select_model([])[1]
    launch.main([])
    assert calls == [["codex", "--remote", "ws://127.0.0.1:4242", *EM_EFFORT, "--model", em]]
    assert "without --remote" not in capsys.readouterr().err


def test_windows_without_a_terminal_or_after_a_daemon_failure_runs_embedded_with_the_cap(monkeypatch, capsys):
    calls = _nt_attach(monkeypatch, tty=False, ensure=lambda *a, **k: pytest.fail("no daemon without a terminal"))
    launch.main(["-m", "x"])
    assert calls == [["codex", "-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"]]
    assert "without --remote" not in capsys.readouterr().err

    def boom(*a, **k):
        raise RuntimeError("boom")

    calls = _nt_attach(monkeypatch, tty=True, ensure=boom)
    launch.main(["-m", "x"])
    assert calls == [["codex", "-c", f"{CAP}=8", *EM_EFFORT, "-m", "x"]]
    assert "boom; starting codex without --remote" in capsys.readouterr().err


def test_windows_explicit_remote_is_passed_through_without_a_daemon(monkeypatch):
    calls = _nt_attach(monkeypatch, tty=True, ensure=lambda *a, **k: pytest.fail("endpoint is caller-owned"))
    launch.main(["--remote", "ws://h:1", "-m", "x"])
    assert calls == [["codex", *EM_EFFORT, "--remote", "ws://h:1", "-m", "x"]]


def test_starting_a_daemon_reaps_dead_port_records_and_keeps_live_ones(tmp_path):
    d = tmp_path / "app-server-control"
    d.mkdir()
    (d / "ws-port").write_text("1111")
    (d / "ws-port-dead").write_text("2222")
    (d / "ws-port-garbage").write_text("x")
    (d / "ws-port-live").write_text("3333")
    (d / "ws-port-other.lock").write_text("")
    up = {3333}

    def popen(argv, **kw):
        up.add(7777)

    launch.ensure_ws_daemon("codex", d / "ws-port-mine", popen=popen, live=lambda p: p in up,
                            sleep=lambda s: None, alloc=lambda: 7777)
    assert sorted(f.name for f in d.iterdir()) == ["ws-port-live", "ws-port-mine", "ws-port-other.lock"]
