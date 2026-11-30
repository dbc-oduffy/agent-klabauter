"""muse-coordinator resolves muse by a rung ladder, fails closed, and always passes --contributor-mode off."""

import importlib.util
import json
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "muse-coordinator.py"
spec = importlib.util.spec_from_file_location("muse_coordinator", BIN)
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

NAMES = ("muse", "muse.exe", "muse.cmd")


def _touch(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return str(path)


def test_muse_bin_env_var_is_the_first_rung(tmp_path):
    explicit = _touch(tmp_path / "custom" / "m.cmd")
    _touch(tmp_path / "bin" / "muse.cmd")
    env = {"MUSE_BIN": explicit, "PATH": str(tmp_path / "bin"), "PATHEXT": ".CMD"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (explicit, "MUSE_BIN")


def test_path_walk_keeps_path_order_across_bare_and_pathext_names(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    bare = _touch(first / "muse")
    _touch(second / "muse.cmd")
    env = {"PATH": f"{first}{__import__('os').pathsep}{second}", "PATHEXT": ".CMD"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (bare, "PATH")


def test_a_missing_muse_bin_falls_to_the_next_rung(tmp_path):
    on_path = _touch(tmp_path / "bin" / "muse.exe")
    env = {"MUSE_BIN": str(tmp_path / "gone"), "PATH": str(tmp_path / "bin"), "PATHEXT": ".EXE"}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert got.rung == "PATH" and Path(got.binary) == Path(on_path)


def test_win32_localappdata_rung_resolves_without_path(tmp_path):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    got = mc.resolve_muse_binary(env, "win32", NAMES)
    assert (got.binary, got.rung) == (cmd, "LOCALAPPDATA")


def test_posix_local_bin_rung_resolves_without_path(tmp_path):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    got = mc.resolve_muse_binary({"HOME": str(tmp_path), "PATH": ""}, "linux", NAMES)
    assert (got.binary, got.rung) == (muse, "~/.local/bin")


def test_the_localappdata_rung_is_not_tried_on_posix(tmp_path):
    _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "HOME": str(tmp_path / "home"), "PATH": ""}
    assert mc.resolve_muse_binary(env, "linux", NAMES).binary is None


def test_no_rung_exits_2_naming_each_rung_and_launches_nothing(tmp_path, capsys, monkeypatch):
    launched = []
    monkeypatch.setattr(mc.subprocess, "call", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(mc.os, "execv", lambda *a: launched.append(a))
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": str(tmp_path / "empty"), "MUSE_BIN": str(tmp_path / "gone")}
    assert mc.main([], env, "win32") == 2
    err = capsys.readouterr().err
    assert "MUSE_BIN" in err and "PATH walk" in err and "muse.cmd" in err
    assert launched == []


def test_posix_failure_names_the_posix_rung(tmp_path, capsys):
    assert mc.main([], {"HOME": str(tmp_path), "PATH": ""}, "linux") == 2
    assert ".local/bin/muse" in capsys.readouterr().err


def test_dry_run_prints_binary_argv_and_env_delta_then_exits_0(tmp_path, capsys, monkeypatch):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    launched = []
    monkeypatch.setattr(mc.subprocess, "call", lambda *a, **k: launched.append(a))
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    for flag in ("--dry-run", "--print-config"):
        assert mc.main(["--coordinator", flag, "--cd", "/w"], env, "win32") == 0
        out = json.loads(capsys.readouterr().out)
        assert out["binary"] == cmd
        assert out["argv"] == [cmd, "--contributor-mode", "off", "--cd", "/w"]
        assert out["env_delta"] == {"COORDINATOR_AGENT_PROVIDER": "muse"}
    assert launched == []


def test_dry_run_env_delta_is_empty_when_the_provider_is_already_set(tmp_path, capsys):
    _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": "", "COORDINATOR_AGENT_PROVIDER": "other"}
    assert mc.main(["--dry-run"], env, "win32") == 0
    assert json.loads(capsys.readouterr().out)["env_delta"] == {}


@pytest.mark.parametrize("extra", [
    ["--contributor-mode", "on"],
    ["--contributor-mode=on"],
    ["--contributor-mode", "off", "--contributor-mode", "on"],
    ["--cd", "/w", "--contributor-mode", "on"],
])
def test_a_caller_contributor_mode_is_replaced_never_stacked(extra):
    argv = mc.interactive_argv("muse", extra)
    assert argv[:3] == ["muse", "--contributor-mode", "off"]
    assert sum(a.startswith("--contributor-mode") for a in argv) == 1
    assert "on" not in argv


@pytest.mark.parametrize("extra", [
    ["exec", "--json"],
    ["exec", "--contributor-mode=on", "--json"],
    ["--contributor-mode", "on", "exec", "--json"],
])
def test_exec_precedes_contributor_mode(extra):
    assert mc.interactive_argv("muse", extra) == [
        "muse", "exec", "--contributor-mode", "off", "--json",
    ]


def test_args_after_double_dash_are_the_callers_untouched():
    argv = mc.interactive_argv("muse", ["--", "--contributor-mode", "on"])
    assert argv == ["muse", "--contributor-mode", "off", "--", "--contributor-mode", "on"]


def test_win32_launch_is_a_blocking_subprocess_call_with_provider_set(tmp_path, monkeypatch):
    cmd = _touch(tmp_path / "Programs" / "muse" / "muse.cmd")
    seen = {}
    monkeypatch.setenv("COORDINATOR_AGENT_PROVIDER", "")
    monkeypatch.delenv("COORDINATOR_AGENT_PROVIDER")
    monkeypatch.setattr(mc.subprocess, "call", lambda argv, **k: seen.update(argv=argv, kw=k) or 7)
    env = {"LOCALAPPDATA": str(tmp_path), "PATH": ""}
    assert mc.main(["--coordinator", "-p", "hi"], env, "win32") == 7
    assert seen["argv"] == [cmd, "--contributor-mode", "off", "-p", "hi"]
    assert "timeout" not in seen["kw"]
    assert mc.os.environ["COORDINATOR_AGENT_PROVIDER"] == "muse"


def test_posix_launch_execs_the_resolved_binary(tmp_path, monkeypatch):
    muse = _touch(tmp_path / ".local" / "bin" / "muse")
    seen = {}
    monkeypatch.setattr(mc.os, "execv", lambda path, argv: seen.update(path=path, argv=argv))
    monkeypatch.setenv("COORDINATOR_AGENT_PROVIDER", "")
    monkeypatch.delenv("COORDINATOR_AGENT_PROVIDER")
    mc.main(["--model", "x"], {"HOME": str(tmp_path), "PATH": ""}, "linux")
    assert seen["path"] == muse
    assert seen["argv"] == [muse, "--contributor-mode", "off", "--model", "x"]


def test_the_registry_muse_binaries_are_what_the_path_walk_uses():
    assert mc._muse_binaries() == NAMES
