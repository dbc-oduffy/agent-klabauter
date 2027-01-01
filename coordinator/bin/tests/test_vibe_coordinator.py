"""vibe-coordinator launches vibe with EM defaults and does not shadow a bare vibe."""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1] / "vibe-coordinator.py"
ALIAS = Path(__file__).resolve().parents[1] / "coordinator-vibe.py"
spec = importlib.util.spec_from_file_location("vibe_coordinator", BIN)
vc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vc)


@pytest.fixture(autouse=True)
def _handbrake(monkeypatch):
    """The cases here fix the handbrake answer; `test_launch_defaults.py` covers both answers."""
    monkeypatch.setattr(vc, "_handbrake_off", lambda: False)


@pytest.fixture(autouse=True)
def vibe_home(tmp_path, monkeypatch):
    home = tmp_path / "vibe-home"
    home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.delenv("VIBE_COORDINATOR_MODEL", raising=False)
    return home


@pytest.fixture(autouse=True)
def admitted(monkeypatch):
    """Admit every launch without reading or reserving the real box memory."""
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import spawn_admission

    monkeypatch.setattr(spawn_admission, "admit_before_spawn",
                        lambda key, peak: spawn_admission.Admission(True, "ADMIT %s" % key, key, peak))
    monkeypatch.setattr(spawn_admission, "register_spawn", lambda admission, child: None)
    monkeypatch.setattr(spawn_admission, "release_spawn", lambda admission, child: None)
    return spawn_admission


def test_a_held_admission_prints_the_reason_and_launches_nothing(monkeypatch, admitted, capsys):
    monkeypatch.setattr(admitted, "admit_before_spawn",
                        lambda key, peak: admitted.Admission(False, "HOLD %s: test" % key, key, peak))
    ran = []
    monkeypatch.setattr(vc.os, "execvp", lambda f, argv: ran.append(argv))
    monkeypatch.setattr(vc.subprocess, "run", lambda argv, **kw: ran.append(argv))
    assert vc.exec_vibe(["vibe"]) == 1
    assert ran == [] and "not admitted: HOLD vibe-coordinator-session" in capsys.readouterr().err


_REAL_MINT_SESSION = vc._mint_session


@pytest.fixture(autouse=True)
def identity_env(monkeypatch):
    """Isolate the identity env and keep every launch test off the real session registry."""
    monkeypatch.delenv("COORDINATOR_AGENT_SESSION", raising=False)
    monkeypatch.delenv("COORDINATOR_AGENT_VENDOR", raising=False)
    minted = []
    monkeypatch.setattr(vc, "_mint_session", lambda sid: minted.append(sid))
    yield minted
    os.environ.pop("COORDINATOR_AGENT_SESSION", None)
    os.environ.pop("COORDINATOR_AGENT_VENDOR", None)


def _write_catalog(home, models, stamp=1):
    (home / "model_catalog_cache.json").write_text(
        json.dumps({"k": {"stored_at_timestamp": stamp, "payload": {"models": models}}}),
        encoding="utf-8",
    )


def _em_alias():
    """This launcher resolves its own zai-glm model, not the table's."""
    from coordinator_core.agent_pipe.model_tiers import resolve_mistral_model

    engine_id = resolve_mistral_model()
    return vc.ENGINE_ID_TO_VIBE_ALIAS.get(engine_id, engine_id)


def test_engine_tier_models_map_to_the_host_map_vibe_tiers():
    from coordinator_core.agent_pipe.model_tiers import resolve

    host_map = json.loads((BIN.parent / "unimatrix-host-map.json").read_text(encoding="utf-8"))
    tiers = next(v for k, v in _walk(host_map) if k == "vibe" and "tiers" in v)["tiers"]
    for number, tier in ((1, "haiku"), (2, "sonnet"), (3, "opus")):
        engine_id = resolve("mistral", number)[1]
        assert vc.ENGINE_ID_TO_VIBE_ALIAS.get(engine_id, engine_id) == tiers[tier]
    assert resolve("mistral", 4) == resolve("mistral", 5) == (3, resolve("mistral", 3)[1])


def _walk(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)


def test_unlisted_engine_id_passes_through():
    assert vc.ENGINE_ID_TO_VIBE_ALIAS.get("deepseek-v4-1-flash-1017", "deepseek-v4-1-flash-1017") == "deepseek-v4-1-flash-1017"


def test_catalog_serves_listed_alias_and_id(vibe_home):
    _write_catalog(vibe_home, [{"id": "zai-glm-5-3", "aliases": ["zai-glm-5"], "requires": None}])
    assert vc._catalog_serves("zai-glm-5-3") is True
    assert vc._catalog_serves("zai-glm-5") is True
    assert vc.interactive_argv("vibe", [])[1:].count("--model") == 1


def test_catalog_absent_alias_uses_env_override_else_no_model(vibe_home, monkeypatch, capsys):
    _write_catalog(vibe_home, [{"id": "other", "aliases": [], "requires": {}}])
    assert vc._catalog_serves("mistral-large-4-0") is False
    assert "--model" not in vc.interactive_argv("vibe", [])
    assert "not served" in capsys.readouterr().err
    monkeypatch.setenv("VIBE_COORDINATOR_MODEL", "other")
    argv = vc.interactive_argv("vibe", [])
    assert argv[argv.index("--model") + 1] == "other"


@pytest.mark.parametrize("requires", [{"kind": "plan"}, {"kind": "subscription", "plan": "pro"}])
def test_catalog_restricted_alias_is_not_served(vibe_home, requires):
    _write_catalog(vibe_home, [{"id": "mistral-large-4-0", "aliases": [], "requires": requires}])
    assert vc._catalog_serves("mistral-large-4-0") is False


@pytest.mark.parametrize("requires", [None, {}, {"kind": None}])
def test_catalog_unrestricted_requires_is_served(vibe_home, requires):
    _write_catalog(vibe_home, [{"id": "mistral-large-4-0", "aliases": [], "requires": requires}])
    assert vc._catalog_serves("mistral-large-4-0") is True


def test_catalog_reads_only_the_newest_entry(vibe_home):
    (vibe_home / "model_catalog_cache.json").write_text(json.dumps({
        "old": {"stored_at_timestamp": 1, "payload": {"models": [{"id": "x", "aliases": []}]}},
        "new": {"stored_at_timestamp": 2, "payload": {"models": [{"id": "mistral-large-4-0", "aliases": []}]}},
    }), encoding="utf-8")
    assert vc._catalog_serves("mistral-large-4-0") is True


@pytest.mark.parametrize("content", ["{not json", "[]", "{}", '{"k": {"stored_at_timestamp": 1}}',
                                     '{"k": {"stored_at_timestamp": 1, "payload": {"models": []}}}'])
def test_catalog_unreadable_or_modelless_counts_as_served(vibe_home, content):
    (vibe_home / "model_catalog_cache.json").write_text(content, encoding="utf-8")
    assert vc._catalog_serves("mistral-large-4-0") is True


def test_catalog_missing_file_counts_as_served(vibe_home):
    assert vc._catalog_serves("mistral-large-4-0") is True


def test_interactive_argv_sets_coordinator_defaults():
    argv = vc.interactive_argv("vibe", ["--trust"])
    assert argv[0] == "vibe"
    assert argv.count("--auto-approve") == 1
    assert argv[-1] == "--trust"
    assert argv[argv.index("--model") + 1] == _em_alias() == "zai-glm-5-3"
    assert argv[argv.index("--thinking") + 1] == "high"


def test_interactive_argv_respects_caller_overrides():
    argv = vc.interactive_argv("vibe", ["--model", "mistral-small-2603", "--thinking=high", "--smart-approve"])
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "mistral-small-2603"
    assert "--thinking" not in argv
    assert "--thinking=high" in argv
    assert "--smart-approve" in argv and "--auto-approve" not in argv

    short_model = vc.interactive_argv("vibe", ["-m", "mistral-large-4"])
    assert short_model.count("-m") == 1
    assert short_model[short_model.index("-m") + 1] == "mistral-large-4"
    assert "--model" not in short_model


@pytest.mark.parametrize("extra", [["--continue"], ["-c"], ["--resume"], ["--resume", "x"], ["--resume=x"]])
def test_a_resumed_session_gets_no_new_session_flags(extra):
    argv = vc.interactive_argv("vibe", extra)
    assert "--model" not in argv and "--thinking" not in argv


@pytest.mark.parametrize("extra", [[], ["--trust"], ["--auto-approve"]])
def test_headless_argv_auto_approves_exactly_once(extra):
    argv = vc.headless_argv("vibe", "hi", extra)
    assert argv.count("--auto-approve") == 1


def test_headless_explicit_policy_replaces_the_bypass_flag():
    for extra in (["--approval-policy", "smart-approve"], ["--smart-approve"]):
        argv = vc.headless_argv("vibe", "hi", extra)
        assert all(a in argv for a in extra)
        assert "--auto-approve" not in argv
    # `--yolo` is vibe's own alias for the same posture; the shim normalizes it to
    # `--auto-approve` rather than passing both.
    yolo = vc.headless_argv("vibe", "hi", ["--yolo"])
    assert "--yolo" not in yolo
    assert yolo.count("--auto-approve") == 1


def test_headless_argv_is_one_turn_with_json_output():
    argv = vc.headless_argv("vibe", "hello", ["--max-turns", "3"])
    assert argv[argv.index("-p") + 1] == "hello"
    assert argv[argv.index("--output") + 1] == "json"
    assert argv[argv.index("--model") + 1] == _em_alias()
    assert argv[argv.index("--thinking") + 1] == "high"
    assert argv[-2:] == ["--max-turns", "3"]
    assert "-r" not in argv and "--resume" not in argv

    custom_fmt = vc.headless_argv("vibe", "hello", ["--output", "streaming"])
    assert custom_fmt.count("--output") == 1
    assert custom_fmt[custom_fmt.index("--output") + 1] == "streaming"


def test_strip_coordinator_is_not_forwarded():
    assert vc.strip_coordinator(["--coordinator", "--trust"]) == ["--trust"]
    assert "--coordinator" not in vc.interactive_argv("vibe", vc.strip_coordinator(["--coordinator"]))


class _Stream:
    def __init__(self, tty=False, fileno=3):
        self._tty, self._fileno = tty, fileno

    def isatty(self):
        return self._tty

    def fileno(self):
        if self._fileno is None:
            raise OSError("no handle")
        return self._fileno


def test_windows_vibe_hands_only_redirected_streams_to_the_child(monkeypatch):
    calls = []
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(tty=True))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", _Stream(fileno=None))
    monkeypatch.setattr(vc.os, "name", "nt")
    monkeypatch.setattr(vc.subprocess, "run",
                        lambda argv, **kw: calls.append(kw) or type("R", (), {"returncode": 5})())
    assert vc.exec_vibe(["vibe"]) == 5
    assert calls == [{"stdout": out, "creationflags": 0}]


class _Replaced(Exception):
    """What a faked `os.execvp` raises: the real one never returns on success."""


def _fake_exec(monkeypatch) -> list:
    execed = []

    def execvp(_file, argv):
        execed.append(argv)
        raise _Replaced

    monkeypatch.setattr(vc.os, "name", "posix")
    monkeypatch.setattr(vc.os, "execvp", execvp)
    return execed


def test_the_thinking_level_is_exported_for_the_status_companion_and_absent_when_unset(monkeypatch):
    assert vc.thinking_level(["vibe", "--thinking", "high"]) == "high"
    assert vc.thinking_level(["vibe", "--thinking=low", "--thinking", "max"]) == "max"
    assert vc.thinking_level(["vibe", "--thinking"]) is None and vc.thinking_level(["vibe"]) is None
    monkeypatch.delenv(vc.VIBE_EFFORT_ENV, raising=False)
    _fake_exec(monkeypatch)
    with pytest.raises(_Replaced):
        vc.exec_vibe(["vibe"])
    assert vc.VIBE_EFFORT_ENV not in os.environ
    with pytest.raises(_Replaced):
        vc.exec_vibe(["vibe", "--thinking", "high"])
    assert os.environ[vc.VIBE_EFFORT_ENV] == "high"
    os.environ.pop(vc.VIBE_EFFORT_ENV)


def test_posix_vibe_execs_without_streams(monkeypatch):
    execed = _fake_exec(monkeypatch)
    with pytest.raises(_Replaced):
        vc.exec_vibe(["vibe", "x"])
    assert execed == [["vibe", "x"]]


def test_main_dispatches_interactive_and_headless(monkeypatch):
    seen = []
    monkeypatch.setattr(vc, "vibe_binary", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(vc, "exec_vibe", lambda argv, **kw: seen.append(argv) or 0)

    assert vc.main(["--coordinator", "--trust"]) == 0
    assert seen[-1][0] == "/usr/local/bin/vibe"
    assert "--coordinator" not in seen[-1]
    assert "-p" not in seen[-1]

    assert vc.main(["-p", "hi", "--trust"]) == 0
    assert seen[-1][seen[-1].index("-p") + 1] == "hi"
    assert "--trust" in seen[-1]

    assert vc.main(["--prompt=hi-eq"]) == 0
    assert seen[-1][seen[-1].index("-p") + 1] == "hi-eq"

    with pytest.raises(SystemExit):
        vc.main(["-p"])


def test_plan_flags_fall_back_to_empty_when_the_catalogue_is_absent(tmp_path, monkeypatch):
    # A copy of the shim relocated where coordinator_core is absent keeps the CLI
    # defaults instead of inventing an id.
    shim_copy = tmp_path / "vibe-coordinator.py"
    shim_copy.write_text(BIN.read_text(encoding="utf-8"))
    spec2 = importlib.util.spec_from_file_location("vibe_coordinator_relocated", shim_copy)
    relocated = importlib.util.module_from_spec(spec2)
    # Drop the repo root from sys.path: in-repo the catalogue import succeeds via it.
    repo_root = str(BIN.resolve().parents[2])
    monkeypatch.setattr(sys, "path", [p for p in sys.path if Path(p).resolve() != Path(repo_root).resolve()])
    for name in [m for m in sys.modules if m.startswith("coordinator_core")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "cc_invoke", None)
    spec2.loader.exec_module(relocated)
    assert relocated._plan_flags([]) == []


class _Exec(Exception):
    pass


def _main(argv):
    try:
        vc.main(argv)
    except _Exec:
        pass


def _follower_spy(monkeypatch, *, tty=True):
    events = []
    monkeypatch.setattr(vc, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(vc, "_on_terminal", lambda: tty)
    monkeypatch.setattr(vc, "run_under_bar", lambda argv: None)
    monkeypatch.setattr(vc.subprocess, "Popen", lambda argv, **kw: events.append(("popen", argv, kw)))

    def execvp(f, argv):
        events.append(("exec", argv))
        raise _Exec

    monkeypatch.setattr(vc.os, "execvp", execvp)
    monkeypatch.setattr(vc.os, "name", "posix")
    monkeypatch.setattr(vc, "vibe_binary", lambda: "/usr/local/bin/vibe")
    return events


def test_interactive_launch_starts_exactly_one_follower_before_the_exec(monkeypatch):
    events = _follower_spy(monkeypatch)
    _main(["--trust"])
    kinds = [e[0] for e in events]
    assert kinds == ["popen", "exec"]
    argv = events[0][1]
    assert Path(argv[1]).name == "vibe-status-companion.py"
    assert argv[2:] == ["--owner-pid", str(vc.os.getpid()), "--follow-tty"]
    assert events[0][2]["process_group"] == 0 and events[0][2]["stdin"] is vc.subprocess.DEVNULL


def test_follower_command_carries_no_engine_path(monkeypatch):
    events = _follower_spy(monkeypatch)
    _main([])
    argv = events[0][1]
    assert not any("claude-klabauter" in a or "agent-klabauter" in a or "--engine-root" in a for a in argv)
    assert events[1][1][0] == "/usr/local/bin/vibe"


def _proxy_spy(monkeypatch, result, platform="posix"):
    """Record the shared bar call on the selected platform."""
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import conpty_bar, pty_bar

    events = _follower_spy(monkeypatch)
    monkeypatch.setattr(vc.os, "name", platform)
    monkeypatch.setattr(vc, "run_under_bar", _REAL_RUN_UNDER_BAR)
    host = conpty_bar if platform == "nt" else pty_bar
    monkeypatch.setattr(host, "run_with_bar",
                        lambda command, line_for, **kw: events.append(("bar", command, line_for)) or result)
    return events


_REAL_RUN_UNDER_BAR = vc.run_under_bar


def test_interactive_posix_launch_runs_vibe_under_the_bar_with_no_follower_and_no_exec(monkeypatch):
    events = _proxy_spy(monkeypatch, 7)
    assert vc.main(["--trust"]) == 7
    assert [e[0] for e in events] == ["bar"]
    assert events[0][1][0] == "/usr/local/bin/vibe" and "--trust" in events[0][1]


def test_a_none_bar_result_keeps_the_follower_and_exec_path(monkeypatch):
    events = _proxy_spy(monkeypatch, None)
    _main([])
    assert [e[0] for e in events] == ["bar", "popen", "exec"]


def test_a_relay_setup_error_does_not_start_vibe_again(monkeypatch):
    from _unimatrix import pty_bar

    events = _proxy_spy(monkeypatch, 0)

    def fail(*args, **kwargs):
        raise OSError("relay setup")

    monkeypatch.setattr(pty_bar, "run_with_bar", fail)
    with pytest.raises(OSError, match="relay setup"):
        _main([])
    assert events == []


def test_the_bar_line_is_the_companion_status_line_for_the_mistral_session_under_the_shim(monkeypatch):
    from _unimatrix import status_bar_line

    events = _proxy_spy(monkeypatch, 0)
    seen = []
    monkeypatch.setattr(status_bar_line, "line_for_pid",
                        lambda vendor, pid, render=None: seen.append((vendor, pid, render)) or "L")
    vc.main([])
    line_for = events[-1][2]
    assert line_for(4242) == "L"
    vendor, pid, render = seen[0]
    assert (vendor, pid) == ("mistral", 4242)
    assert render.__name__ == "status_line" and render.__module__ == "vibe_status_companion"


@pytest.mark.parametrize("argv", [["-p", "hi"], ["--prompt=hi"], ["--prompt-file", "prompt.txt"],
                                  ["--prompt-file=prompt.txt"]])
def test_headless_never_runs_under_the_bar(monkeypatch, argv):
    events = _proxy_spy(monkeypatch, 0)
    _main(argv)
    assert [e[0] for e in events] == ["exec"]


@pytest.mark.parametrize(("result", "tty"), [(None, True), (None, False), (0, True), (7, True),
                                               (OSError("relay setup"), True)])
def test_windows_relay_lifecycle(monkeypatch, result, tty):
    from _unimatrix import conpty_bar, pty_bar

    events = _proxy_spy(monkeypatch, result, "nt")
    monkeypatch.setattr(vc, "_on_terminal", lambda: tty)

    def relay(command, line_for):
        events.append(("bar", command, line_for))
        if isinstance(result, OSError):
            raise result
        return result

    def direct(argv, **kwargs):
        events.append(("run", argv, vc.os.environ.get(pty_bar.OWNED_ENV)))
        return type("R", (), {"returncode": 4})()

    monkeypatch.delenv(pty_bar.OWNED_ENV, raising=False)
    monkeypatch.setattr(conpty_bar, "run_with_bar", relay)
    monkeypatch.setattr(vc.subprocess, "run", direct)
    if isinstance(result, OSError):
        with pytest.raises(OSError, match="relay setup"):
            vc.main([])
    else:
        assert vc.main([]) == (4 if result is None else result)
    expected = ["bar"]
    if result is None:
        expected += ["popen", "run"] if tty else ["run"]
        assert events[-1][2] == ("1" if tty else None)
    assert [event[0] for event in events] == expected
    assert pty_bar.OWNED_ENV not in vc.os.environ


def test_windows_batch_shim_uses_the_companion_without_conpty(monkeypatch):
    events = _proxy_spy(monkeypatch, 0, "nt")
    monkeypatch.setattr(vc, "vibe_binary", lambda: "vibe.cmd")
    monkeypatch.setattr(vc.subprocess, "run",
                        lambda argv, **kw: events.append(("run", argv)) or SimpleNamespace(returncode=0))
    assert vc.main([]) == 0
    assert [event[0] for event in events] == ["popen", "run"]


def test_registration_and_active_lock_resolve_when_vibe_is_a_grandchild_of_the_shim(tmp_path, monkeypatch):
    import subprocess as sp
    import time

    pytest.importorskip("psutil")
    monkeypatch.syspath_prepend(str(BIN.parent))
    from _unimatrix import status_bar_line as sbl

    spec2 = importlib.util.spec_from_file_location("vibe_status_companion_gc", BIN.parent / "vibe-status-companion.py")
    vsc = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(vsc)

    child = sp.Popen([sys.executable, "-c",
                      "import subprocess,sys,time;g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);"
                      "print(g.pid,flush=True);time.sleep(30)"], stdout=sp.PIPE, text=True)
    try:
        grandchild = int(child.stdout.readline())
        home = tmp_path / "vibe-home"
        active = home / "logs" / "session" / "active"
        active.mkdir(parents=True)
        (active / "sid-1.lock.json").write_text(json.dumps({"session_id": "sid-1", "process_id": grandchild}))
        shim_pid = os.getpid()
        assert vsc.owned_session(home, shim_pid, {shim_pid, child.pid, grandchild}) == "sid-1"
        assert vsc.owned_session(home, shim_pid) == "sid-1"

        class Registry:
            rows = {"sid-1": {"session_id": "sid-1", "provider": "mistral", "pid": grandchild, "name": "addr", "observed_at": 1.0}}
            snapshot = classmethod(lambda cls: dict(cls.rows))
            lookup = classmethod(lambda cls, sid: cls.rows.get(sid))

        monkeypatch.setattr(sbl, "_registry", lambda: Registry)
        sbl._lines.clear()
        sbl._matched.clear()
        assert sbl.line_for_pid("mistral", shim_pid, render=lambda sid: f"shown-{sid}") == f"shown-sid-1{sbl._box_suffix({})}"
        sbl._lines.clear()
        sbl._matched.clear()
        assert sbl.line_for_pid("mistral", 2**30, render=lambda sid: "x") == "vibe · starting"
    finally:
        for pid in (grandchild, child.pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        child.wait()


@pytest.mark.parametrize("argv", [["-p", "hi"], ["--prompt=hi"]])
def test_headless_starts_no_follower(monkeypatch, argv):
    events = _follower_spy(monkeypatch)
    _main(argv)
    assert [e[0] for e in events] == ["exec"]


def test_no_terminal_starts_no_follower(monkeypatch):
    events = _follower_spy(monkeypatch, tty=False)
    _main([])
    assert [e[0] for e in events] == ["exec"]


def test_a_failing_follower_never_blocks_the_launch(monkeypatch):
    events = _follower_spy(monkeypatch)

    def boom(argv, **kw):
        raise OSError("no spawn")

    monkeypatch.setattr(vc.subprocess, "Popen", boom)
    _main([])
    assert [e[0] for e in events] == ["exec"]


def test_windows_follower_shares_the_console_and_vibe_is_still_a_child(monkeypatch):
    events = _follower_spy(monkeypatch)
    monkeypatch.setattr(vc.os, "name", "nt")
    monkeypatch.setattr(vc.subprocess, "run", lambda argv, **kw: events.append(("run", argv)) or type("R", (), {"returncode": 0})())
    _main([])
    assert [e[0] for e in events] == ["popen", "run"]
    kw = events[0][2]
    assert "process_group" not in kw and kw["creationflags"] == getattr(vc.subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert not kw["creationflags"] & 0x08000000


class _FakeCcInvoke:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def cc_invoke(self, op, params, repo_root):
        self.calls.append((op, params, repo_root))
        if self.fail:
            raise RuntimeError("engine down")
        return {"exit_code": 0}


def _fake_engine(monkeypatch, fail=False):
    fake = _FakeCcInvoke(fail=fail)
    monkeypatch.setattr(vc, "_engine_cc_invoke", lambda: fake)
    monkeypatch.setattr(vc, "_mint_session", _REAL_MINT_SESSION)
    return fake


def test_fresh_interactive_launch_stamps_both_vars_and_mints_with_initialize(monkeypatch):
    import uuid

    fake = _fake_engine(monkeypatch)
    events = _follower_spy(monkeypatch)
    _main([])
    sid = os.environ["COORDINATOR_AGENT_SESSION"]
    assert str(uuid.UUID(sid)) == sid
    assert os.environ["COORDINATOR_AGENT_VENDOR"] == "vibe"
    assert fake.calls == [("session_baton.mint", {"session_id": sid, "initialize": True, "cwd": os.getcwd()}, os.getcwd())]
    assert [e[0] for e in events] == ["popen", "exec"]


def test_a_preset_session_is_kept_and_minted_under_its_canonical_id(monkeypatch):
    from coordinator_core.session.core import canonical_session_env_value

    fake = _fake_engine(monkeypatch)
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", "opaque-vibe-id")
    monkeypatch.setenv("COORDINATOR_AGENT_VENDOR", "other")
    _follower_spy(monkeypatch)
    _main([])
    assert os.environ["COORDINATOR_AGENT_SESSION"] == "opaque-vibe-id"
    assert os.environ["COORDINATOR_AGENT_VENDOR"] == "other"
    canonical = canonical_session_env_value("COORDINATOR_AGENT_SESSION", "opaque-vibe-id")
    assert canonical != "opaque-vibe-id"
    assert fake.calls[0][1]["session_id"] == canonical


def test_a_preset_uuid_session_is_minted_unchanged(monkeypatch):
    fake = _fake_engine(monkeypatch)
    sid = "8f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f"
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", sid)
    _follower_spy(monkeypatch)
    _main([])
    assert fake.calls[0][1]["session_id"] == sid


def test_a_mint_failure_still_execs_vibe(monkeypatch, capsys):
    fake = _fake_engine(monkeypatch, fail=True)
    events = _follower_spy(monkeypatch)
    _main([])
    assert len(fake.calls) == 1
    assert [e[0] for e in events] == ["popen", "exec"]
    assert "session mint skipped" in capsys.readouterr().err
    assert os.environ["COORDINATOR_AGENT_SESSION"]


def test_an_unreachable_engine_still_execs_vibe_with_the_vars_stamped(monkeypatch, capsys):
    def no_engine():
        raise RuntimeError("no engine")

    monkeypatch.setattr(vc, "_engine_cc_invoke", no_engine)
    monkeypatch.setattr(vc, "_mint_session", _REAL_MINT_SESSION)
    events = _follower_spy(monkeypatch)
    _main([])
    assert [e[0] for e in events] == ["popen", "exec"]
    assert os.environ["COORDINATOR_AGENT_VENDOR"] == "vibe" and os.environ["COORDINATOR_AGENT_SESSION"]
    assert "session mint skipped" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["-p", "hi"], ["--prompt=hi"]])
def test_headless_stamps_and_mints_nothing(monkeypatch, identity_env, argv):
    _follower_spy(monkeypatch)
    _main(argv)
    assert "COORDINATOR_AGENT_SESSION" not in os.environ and "COORDINATOR_AGENT_VENDOR" not in os.environ
    assert identity_env == []


def test_the_stamp_precedes_the_bar_proxy_arm(monkeypatch):
    seen = []
    events = _proxy_spy(monkeypatch, 0)
    monkeypatch.setattr(vc, "_stamp_identity", lambda: seen.append(("stamp", len(events))))
    vc.main([])
    assert seen == [("stamp", 0)] and [e[0] for e in events] == ["bar"]


def test_the_stamp_precedes_the_windows_run_arm(monkeypatch):
    events = _follower_spy(monkeypatch)
    monkeypatch.setattr(vc.os, "name", "nt")
    monkeypatch.setattr(vc.subprocess, "run", lambda argv, **kw: events.append(("run", argv)) or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(vc, "_stamp_identity", lambda: events.append(("stamp",)))
    _main([])
    assert [e[0] for e in events] == ["stamp", "popen", "run"]


def test_interactive_stamp_reaches_the_execvp_arm_environment(monkeypatch):
    seen = {}
    events = _follower_spy(monkeypatch)
    monkeypatch.setattr(vc.os, "execvp",
                        lambda f, argv: seen.update(vc.os.environ) or events.append(("exec", argv)) or (_ for _ in ()).throw(_Exec()))
    _main([])
    assert seen["COORDINATOR_AGENT_VENDOR"] == "vibe" and seen["COORDINATOR_AGENT_SESSION"]


def test_coordinator_vibe_alias_delegates():
    assert ALIAS.is_file()
    assert "vibe-coordinator.py" in ALIAS.read_text(encoding="utf-8")


def test_adapter_launch_held_admission_raises_and_spawns_nothing(admitted, monkeypatch, tmp_path):
    import subprocess

    from _unimatrix.adapters import vibe as adapter

    monkeypatch.setattr(admitted, "admit_before_spawn",
                        lambda key, peak: admitted.Admission(False, "HOLD memory", key, peak))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned despite a held admission"))
    with pytest.raises(OSError, match="not admitted: HOLD memory"):
        adapter._launch(["vibe"], tmp_path / "w.log")


def test_adapter_launch_admitted_registers_the_child(admitted, monkeypatch, tmp_path):
    import subprocess

    from _unimatrix.adapters import vibe as adapter

    registered = []

    class Child:
        pid = 77

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(admitted, "register_spawn", lambda admission, child: registered.append(child.pid))
    assert adapter._launch(["vibe"], tmp_path / "w.log") == 77 and registered == [77]
