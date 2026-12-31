"""The handbrake answer and the permission and effort flags each coordinator launcher derives from it."""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_handbrake", BIN / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ld = _load("_launch_defaults")


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    """A Claude config dir of the test's own, on a box that is not an author box."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CODE_EFFORT_LEVEL", raising=False)
    monkeypatch.syspath_prepend(str(BIN))
    monkeypatch.setitem(sys.modules, "_launch_defaults", ld)
    monkeypatch.setattr(ld, "_author_box", lambda: False)
    return tmp_path


def _answer(config, line):
    (config / "coordinator-identity.yaml").write_text(f"version: 1\noperator_name: Ada\n{line}\n", encoding="utf-8")


@pytest.mark.parametrize("line, off", [
    ("launch_handbrake: 'yes'", True), ("launch_handbrake: yes", True), ("launch_handbrake: true", True),
    ("launch_handbrake: \"YES\"  # mine", True), ("launch_handbrake: 'no'", False), ("launch_handbrake: false", False),
    ("launch_handbrake: maybe", False), ("launch_handbrake:", False), ("# launch_handbrake: yes", False),
    ("engagement_posture: default", False),
])
@pytest.mark.parametrize("author", [False, True])
def test_a_recorded_answer_wins_and_only_its_absence_asks_the_machine_profile(config, monkeypatch, line, off, author):
    monkeypatch.setattr(ld, "_author_box", lambda: author)
    _answer(config, line)
    recorded = line.startswith("launch_handbrake")
    assert ld.handbrake_off() is (off if recorded else author)


def test_no_identity_file_is_bypass_on_an_author_box_only(monkeypatch):
    assert ld.handbrake_off() is False
    monkeypatch.setattr(ld, "_author_box", lambda: True)
    assert ld.handbrake_off() is True


def test_an_unreadable_file_or_profile_keeps_the_handbrake_on(config, monkeypatch):
    def broken():
        raise RuntimeError("no engine")

    monkeypatch.setattr(ld, "_author_box", broken)
    assert ld.handbrake_off() is False
    monkeypatch.setattr(ld, "_author_box", lambda: True)
    (config / "coordinator-identity.yaml").write_bytes(b"launch_handbrake: \xff\xfe\n")
    assert ld.handbrake_off() is False


@pytest.mark.parametrize("profile", ["author", "consumer"])
def test_the_machine_profile_comes_from_the_engine(monkeypatch, profile):
    fresh = _load("_launch_defaults")
    monkeypatch.setitem(sys.modules, "cc_invoke", types.SimpleNamespace(ensure_engine_on_path=lambda f: None))
    import coordinator_core.machine_profile as mp

    monkeypatch.setattr(mp, "machine_profile", lambda: profile)
    assert fresh.handbrake_off() is (profile == "author")


def test_the_file_is_the_one_the_installer_writes(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "home"))
    assert ld.identity_file() == tmp_path / "home" / ".claude" / "coordinator-identity.yaml"


def _claude(extra):
    return _load("claude-coordinator").coordinator_argv(extra)


def _interactive(name, binary):
    return lambda extra: _load(name).interactive_argv(binary, extra)[1:]


def _headless(name, binary):
    return lambda extra: _load(name).headless_argv(binary, "hi", extra)[1:]


LAUNCHES = {
    "claude": (_claude, ["--permission-mode", "auto"], ["--dangerously-skip-permissions"]),
    "codex": (_interactive("codex-coordinator", "codex"), ["--approve-for-me"], ["--dangerously-bypass-approvals-and-sandbox"]),
    "agy": (_interactive("agy-coordinator", "agy"), ["--mode", "auto"], ["--dangerously-skip-permissions"]),
    "agy -p": (_headless("agy-coordinator", "agy"), ["--mode", "auto"], ["--dangerously-skip-permissions"]),
    "grok": (_interactive("grok-coordinator", "grok"), ["--permission-mode", "auto"], ["--dangerously-skip-permissions"]),
    "muse": (lambda extra: _load("muse-coordinator").launch_argv("muse", extra)[1:], ["--approval-mode", "never"], ["--yolo"]),
    "vibe": (_interactive("vibe-coordinator", "vibe"), ["--auto-approve"], ["--auto-approve", "--trust"]),
    "vibe -p": (_headless("vibe-coordinator", "vibe"), ["--auto-approve"], ["--auto-approve", "--trust"]),
}


def _has(argv, flags):
    return any(argv[i:i + len(flags)] == flags for i in range(len(argv)))


@pytest.mark.parametrize("name", LAUNCHES)
def test_each_launcher_follows_the_answer(config, name):
    argv, auto, bypass = LAUNCHES[name]
    for line, want, other in (("launch_handbrake: 'no'", auto, bypass), ("launch_handbrake: 'yes'", bypass, auto),
                              ("engagement_posture: default", auto, bypass)):
        _answer(config, line)
        got = argv([])
        assert _has(got, want), (line, got)
        assert want[:len(other)] == other or not _has(got, other), (line, got)


@pytest.mark.parametrize("name", LAUNCHES)
def test_an_unanswered_author_box_stays_in_bypass(monkeypatch, name):
    monkeypatch.setattr(ld, "_author_box", lambda: True)
    argv, _, bypass = LAUNCHES[name]
    assert _has(argv([]), bypass)


@pytest.mark.parametrize("answer", ["yes", "no"])
@pytest.mark.parametrize("name, extra", [
    ("claude", ["--permission-mode", "plan"]), ("claude", ["--dangerously-skip-permissions"]),
    ("codex", ["--sandbox", "read-only"]), ("codex", ["--approve-for-me"]),
    ("agy", ["--mode", "plan"]), ("agy", ["--sandbox"]), ("grok", ["--permission-mode", "plan"]), ("grok", ["--always-approve"]),
    ("muse", ["--approval-mode", "on-request"]), ("muse", ["--yolo"]), ("vibe", ["--smart-approve"]),
])
def test_a_callers_own_permission_flag_wins_over_either_answer(config, answer, name, extra):
    _answer(config, f"launch_handbrake: '{answer}'")
    argv, auto, bypass = LAUNCHES[name]
    got = argv(extra)
    assert _has(got, extra) and got.count(extra[0]) == 1
    for flags in (auto, bypass):
        assert flags == extra or not _has(got, flags)


@pytest.mark.parametrize("name, spelling", [
    ("codex", "--yolo"), ("codex", "--dangerously-bypass-approvals-and-sandbox"), ("agy", "--dangerously-skip-permissions"),
    ("agy -p", "--dangerously-skip-permissions"),
])
def test_a_callers_bypass_is_honoured_once_with_the_handbrake_on(config, name, spelling):
    _answer(config, "launch_handbrake: 'no'")
    argv, auto, bypass = LAUNCHES[name]
    got = argv([spelling])
    assert got.count(bypass[0]) == 1 and not _has(got, auto) and (spelling == bypass[0] or spelling not in got)


def test_a_codex_resume_gets_no_permission_flag(config):
    for answer in ("yes", "no"):
        _answer(config, f"launch_handbrake: '{answer}'")
        assert _load("codex-coordinator").interactive_argv("codex", ["resume", "x"], resuming=True) == ["codex", "resume", "x"]


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_a_grok_headless_turn_follows_the_answer(config, answer):
    _answer(config, f"launch_handbrake: '{answer}'")
    got = _load("grok-coordinator").headless_argv("grok", "/w", "hi")
    assert ("--dangerously-skip-permissions" in got) is (answer == "yes")
    assert _has(got, ["--permission-mode", "auto"]) is (answer == "no")


@pytest.mark.parametrize("extra, added", [
    ([], True), (["fix the bug"], True), (["--model", "x"], True), (["--effort", "high"], False), (["--effort=high"], False),
    (["--resume", "x"], False), (["-c"], False), (["-p", "hi"], False),
])
def test_claude_starts_a_new_session_at_medium_effort_unless_one_is_chosen(extra, added):
    assert _has(_claude(extra), ["--effort", "medium"]) is added


def test_claude_effort_leaves_the_users_own_setting_and_prompt_text_alone(config, monkeypatch):
    assert _claude(["--", "--effort"])[-2:] == ["--", "--effort"] and _has(_claude(["--", "--effort"]), ["--effort", "medium"])
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "high")
    assert "--effort" not in _claude([])
    monkeypatch.delenv("CLAUDE_CODE_EFFORT_LEVEL")
    (config / "settings.json").write_text('{"effortLevel": "high"}', encoding="utf-8")
    assert "--effort" not in _claude([])


def _muse(monkeypatch, extra, settings=None):
    muse = _load("muse-coordinator")
    monkeypatch.setattr(muse, "_muse_settings", lambda: settings or {})
    return muse.launch_argv("muse", extra)


def test_muse_effort_is_medium_unless_the_caller_or_muses_settings_choose(monkeypatch):
    medium = ["--reasoning-effort", "medium"]
    assert _muse(monkeypatch, ["hello"]) == ["muse", "--contributor-mode", "off", "--approval-mode", "never", *medium, "hello"]
    assert not _has(_muse(monkeypatch, ["--reasoning-effort=low"]), medium)
    assert not _has(_muse(monkeypatch, [], {"reasoning_effort": "high"}), medium)
    assert not _has(_muse(monkeypatch, [], {"model_reasoning_efforts": {"m": "high"}}), medium)
    assert not _has(_muse(monkeypatch, ["resume", "--last"]), medium)


def test_muse_flags_sit_after_exec_and_stay_off_commands_that_start_no_session(monkeypatch):
    for extra in (["exec", "--json"], ["--contributor-mode", "on", "exec", "--json"]):
        assert _muse(monkeypatch, extra) == ["muse", "exec", "--contributor-mode", "off", "--approval-mode", "never", "--json"]
    for extra in (["login"], ["--version"], ["mcp", "list"]):
        assert _muse(monkeypatch, extra) == ["muse", "--contributor-mode", "off", *extra]
    assert _muse(monkeypatch, ["--", "--yolo"])[-2:] == ["--", "--yolo"]
    assert "--approval-mode" in _muse(monkeypatch, ["--", "--yolo"])


def test_a_launcher_copied_without_the_reader_keeps_the_handbrake_on(tmp_path, monkeypatch):
    copy = tmp_path / "bin" / "agy-coordinator.py"
    copy.parent.mkdir()
    copy.write_text((BIN / "agy-coordinator.py").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "_launch_defaults", None)
    spec = importlib.util.spec_from_file_location("agy_copied", copy)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._permission_flags([]) == ["--mode", "auto"]


def test_the_reader_is_published_beside_the_launchers():
    targets = BIN.parents[1] / "setup" / "publish-targets.portable"
    if not targets.is_file():
        pytest.skip("publish targets absent (published mirror): nothing to cross-check")
    row = next(l for l in targets.read_text(encoding="utf-8").splitlines() if l.startswith("agent-klabauter-coordinator-bin|"))
    assert "_launch_defaults.py" in row.split(",")
