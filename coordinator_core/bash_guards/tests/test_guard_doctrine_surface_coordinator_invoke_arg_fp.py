"""Doctrine file names inside a coordinator-invoke JSON argument are content, not a write
target; a redirect or tee into a governed file still denies."""
import pytest

from coordinator_core.bash_guards.guard_doctrine_surface_bash_write import (
    check,
    is_denied_bash_write,
)

SURFACES = ["CLAUDE.md", "AGENTS.md", "coordinator.local.md"]
PLAN = "docs/plans/2026-12/2026-12-01-x-e5c31d.md"
SETTINGS = '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-invoke"'
JSON = (
    '{"verb":"evidence-append","plan_path":"' + PLAN + '","id":"C1",'
    '"text":"cutover touched AGENTS.md CLAUDE.md; wrote docs/plans/x.evidence.yaml"}'
)
JSON_TEE = '{"verb":"evidence-append","plan_path":"' + PLAN + '","id":"C1","text":"AGENTS.md tee CLAUDE.md"}'


def _denied(cmd: str, tool: str = "Bash") -> bool:
    return check({"tool_name": tool, "tool_input": {"command": cmd}}, SURFACES) is not None


ALLOWED = [
    f"coordinator-invoke plan.tasks.mutate '{JSON}'",
    f"{SETTINGS} plan.tasks.mutate '{JSON}'",
    f"coordinator-invoke plan.tasks.mutate --params-json '{JSON}'",
    f"coordinator-invoke plan.tasks.mutate '{JSON}' > scratch/out.json",
    f"coordinator-invoke plan.tasks.mutate '{JSON}' | tee scratch/out.json",
    f"{SETTINGS} plan.tasks.mutate --params-file - <<'JSON'\n{JSON}\nJSON",
    f"R=$(coordinator-invoke plan.tasks.mutate '{JSON_TEE}'); echo $R",
    f"echo $({SETTINGS} plan.tasks.mutate '{JSON_TEE}')",
    f"R=`coordinator-invoke plan.tasks.mutate '{JSON_TEE}'`",
    f"R=$(coordinator-invoke.exe plan.tasks.mutate '{JSON_TEE}')",
]

DENIED = [
    "echo x >> AGENTS.md",
    f"R=$(coordinator-invoke plan.tasks.mutate '{JSON_TEE}' > AGENTS.md)",
    f"R=$(coordinator-invoke plan.tasks.mutate '{JSON_TEE}' | tee AGENTS.md)",
    f"echo $(coordinator-invoke plan.tasks.mutate '{JSON_TEE}') > AGENTS.md",
    f"R=$(tee AGENTS.md); coordinator-invoke plan.tasks.mutate '{JSON_TEE}'",
    "echo x | tee AGENTS.md",
    f"coordinator-invoke plan.tasks.mutate '{JSON}' > AGENTS.md",
    f"{SETTINGS} plan.tasks.mutate '{JSON}' > AGENTS.md",
    f"coordinator-invoke plan.tasks.mutate '{JSON}' | tee AGENTS.md",
    f"coordinator-invoke plan.tasks.mutate '{JSON}' && cp scratch/a.md AGENTS.md",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", ALLOWED)
def test_invoke_json_naming_doctrine_files_is_allowed(cmd, tool):
    assert not _denied(cmd, tool)


@pytest.mark.parametrize("cmd", ALLOWED)
def test_invoke_json_allowed_by_is_denied_bash_write(cmd):
    assert not is_denied_bash_write(cmd, [s.lower() for s in SURFACES])


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", DENIED)
def test_real_doctrine_write_still_denies(cmd, tool):
    assert _denied(cmd, tool)
