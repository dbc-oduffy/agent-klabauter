"""model-for-role CLI: resolves a role, agent type or tier through the numbered tier table."""

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.agent_pipe.model_tiers import resolve

BIN = Path(__file__).resolve().parents[1] / "model-for-role.py"
FAMILIES = ("claude", "codex", "grok", "agy", "mistral", "muse", "deepseek")


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(BIN), *args], capture_output=True, text=True, cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _load_cli():
    import importlib.util

    spec = importlib.util.spec_from_file_location("model_for_role_cli", BIN)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def test_codex_executor_agent_type_prints_sol_and_claude_prints_sonnet():
    assert _run("codex", "coordinator:executor").stdout.strip() == "gpt-6.2-sol"
    assert _run("claude", "coordinator:executor").stdout.strip() == "sonnet"


def test_codex_never_routes_to_astra_at_any_tier():
    for tier in ("1", "2", "3", "4", "5"):
        r = _run("codex", tier)
        assert r.returncode == 0, r.stderr
        assert "astra" not in r.stdout


@pytest.mark.parametrize("family", FAMILIES)
def test_role_alias_matches_its_agent_type_in_every_family(family):
    for role, agent_type in (("executor", "coordinator:executor"), ("reviewer", "coordinator:code-reviewer")):
        by_role, by_type = _run(family, role), _run(family, agent_type)
        assert by_role.returncode == by_type.returncode == 0, (by_role.stderr, by_type.stderr)
        assert by_role.stdout == by_type.stdout


@pytest.mark.parametrize("family", FAMILIES)
def test_tier_argument_resolves_down_to_the_family_cell(family):
    for tier in range(1, 6):
        r = _run(family, str(tier))
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == resolve(family, tier)[1]


def test_grok_tier_five_resolves_down_to_the_tier_three_cell():
    assert _run("grok", "5").stdout.strip() == resolve("grok", 3)[1]


def test_em_and_planner_use_the_launch_tier_and_scout_the_lowest():
    for family in FAMILIES:
        assert _run(family, "em").stdout.strip() == resolve(family, 3)[1]
        assert _run(family, "planner").stdout.strip() == resolve(family, 3)[1]
        assert _run(family, "scout").stdout.strip() == resolve(family, 1)[1]


def test_unknown_tier_and_undefined_agent_type_fall_back_to_tier_two():
    expected = resolve("codex", 2)[1]
    assert _run("codex", "9").stdout.strip() == expected
    assert _run("codex", "coordinator:no-such-agent-xyz").stdout.strip() == expected


def test_unpopulated_family_is_blocked_naming_the_family(monkeypatch, capsys):
    from coordinator_core.agent_pipe import model_tiers

    cli = _load_cli()
    blocked = model_tiers.ModelSlotBlocked("agy", "tier-table", 2)

    def refuse(*_args, **_kwargs):
        raise blocked

    monkeypatch.setattr(model_tiers, "resolve", refuse)
    assert cli.main(["agy", "2"]) == 3
    out = capsys.readouterr()
    assert out.out == ""
    assert "BLOCKED" in out.err and "agy" in out.err


def test_unknown_role_and_family_and_bad_arity_are_usage_errors():
    assert _run("codex", "janitor").returncode == 2
    assert _run("nofamily", "executor").returncode == 2
    assert _run("nofamily", "3").returncode == 2
    assert _run("codex").returncode == 2


def test_root_comes_from_the_file_not_the_cwd(tmp_path):
    r = _run("codex", "executor", cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == resolve("codex", 2)[1]


def test_windows_shims_sit_beside_the_entrypoint():
    for ext in (".cmd", ".ps1"):
        shim = BIN.with_suffix(ext)
        assert shim.is_file()
        assert "model-for-role.py" in shim.read_text(encoding="utf-8")
