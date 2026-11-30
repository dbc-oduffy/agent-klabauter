"""vibe-coordinator launches vibe with EM defaults and does not shadow a bare vibe."""

import importlib.util
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vibe-coordinator.py"
ALIAS = Path(__file__).resolve().parents[1] / "coordinator-vibe.py"
spec = importlib.util.spec_from_file_location("vibe_coordinator", BIN)
vc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vc)


def test_interactive_argv_sets_coordinator_defaults():
    from coordinator_core.agent_pipe.model_tiers import model_for_role

    argv = vc.interactive_argv("vibe", ["--trust"])
    assert argv[0] == "vibe"
    assert argv.count("--auto-approve") == 1
    assert argv[-1] == "--trust"
    assert argv[argv.index("--model") + 1] == model_for_role("mistral", "em")
    assert argv[argv.index("--thinking") + 1] == "medium"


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
    from coordinator_core.agent_pipe.model_tiers import model_for_role

    argv = vc.headless_argv("vibe", "hello", ["--max-turns", "3"])
    assert argv[argv.index("-p") + 1] == "hello"
    assert argv[argv.index("--output") + 1] == "json"
    assert argv[argv.index("--model") + 1] == model_for_role("mistral", "em")
    assert argv[argv.index("--thinking") + 1] == "medium"
    assert argv[-2:] == ["--max-turns", "3"]
    assert "-r" not in argv and "--resume" not in argv

    custom_fmt = vc.headless_argv("vibe", "hello", ["--output", "streaming"])
    assert custom_fmt.count("--output") == 1
    assert custom_fmt[custom_fmt.index("--output") + 1] == "streaming"


def test_strip_coordinator_is_not_forwarded():
    assert vc.strip_coordinator(["--coordinator", "--trust"]) == ["--trust"]
    assert "--coordinator" not in vc.interactive_argv("vibe", vc.strip_coordinator(["--coordinator"]))


def test_main_dispatches_interactive_and_headless(monkeypatch):
    seen = []
    monkeypatch.setattr(vc, "vibe_binary", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(vc, "exec_vibe", lambda argv: seen.append(argv) or 0)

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


def test_coordinator_vibe_alias_delegates():
    assert ALIAS.is_file()
    assert "vibe-coordinator.py" in ALIAS.read_text(encoding="utf-8")
