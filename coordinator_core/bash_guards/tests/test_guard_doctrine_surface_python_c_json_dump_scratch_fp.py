"""A `python -c` body is judged by the path it opens for writing, not by doctrine
filenames or write-marker words inside a json.dump data literal; a body that
opens a doctrine path for writing, and a shell redirect to one, still deny."""
import pytest

from coordinator_core.bash_guards import guard_doctrine_surface_bash_write as doctrine
from coordinator_core.bash_guards.guard_doctrine_surface_bash_write import check

SURFACES = ["CLAUDE.md", "coordinator.local.md", "global-doctrine/rules/core.md"]
SCRATCH = "C:/Users/someone/scratchpad/rev-810.json"


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch, tmp_path):
    monkeypatch.setattr(doctrine, "feature_enabled", lambda name: True)
    for name in SURFACES[:2]:
        (tmp_path / name).write_text("x")
    monkeypatch.chdir(tmp_path)


def _denied(cmd: str, tool: str = "Bash") -> bool:
    return check({"tool_name": tool, "tool_input": {"command": cmd}}, SURFACES) is not None


def _dump(note: str, open_expr: str) -> str:
    return f"python -c \"import json; json.dump({{'note':'{note}'}}, {open_expr})\""


ALLOWED = [
    _dump("edit CLAUDE.md and rules", "open('scratch/rev-810.json','w')"),
    _dump("edit CLAUDE.md and rules", f"open('{SCRATCH}','w')"),
    _dump("edit CLAUDE.md and rules", f"open(r'{SCRATCH}','w')"),
    _dump("edit CLAUDE.md and rules", f"open('{SCRATCH}', mode='w', encoding='utf-8')"),
    _dump("edit CLAUDE.md and rules", f"open(file='{SCRATCH}', mode='w')"),
    _dump("patch CLAUDE.md and rules", f"open('{SCRATCH}','w')"),
    _dump("ex CLAUDE.md then tee rules", f"open('{SCRATCH}','w')"),
    _dump("run sed -i on CLAUDE.md", f"open('{SCRATCH}','w')"),
    _dump("call .write( on CLAUDE.md", f"open('{SCRATCH}','w')"),
    _dump("call open(x) on CLAUDE.md", f"open('{SCRATCH}','w')"),
    f"python -c \"import json, pathlib; json.dump({{'note':'edit CLAUDE.md'}}, pathlib.Path('{SCRATCH}').open('w'))\"",
    f"python -c 'import json; json.dump({{\"note\": \"patch CLAUDE.md\"}}, open(\"{SCRATCH}\",\"w\"))'",
    f"python -c \"import pathlib; pathlib.Path('{SCRATCH}').write_text('edit CLAUDE.md')\"",
    f"python -c \"open('{SCRATCH}','w').write('edit CLAUDE.md and rules')\"",
    f"python -c \"import json; d = len('x')  # edit CLAUDE.md\njson.dump({{'n': 'x'}}, open('{SCRATCH}','w'))\"",
    f"python -c \"import json; json.dump({{'n': 'x'}}, open('{SCRATCH}','w')); print(open('{SCRATCH}').read())\"",
]

DENIED = [
    "echo x > CLAUDE.md",
    "echo x >> coordinator.local.md",
    "printf x | tee CLAUDE.md",
    "python -c \"open('CLAUDE.md','w').write('x')\"",
    "python -c \"open(r'CLAUDE.md','w').write('x')\"",
    "python -c \"open(file='CLAUDE.md', mode='a').write('x')\"",
    "python -c \"import json; json.dump({'n':'x'}, open('CLAUDE.md','w'))\"",
    "python -c 'import json; json.dump({\"n\":\"x\"}, open(\"CLAUDE.md\",\"w\"))'",
    "python -c \"import json; json.dump({'n':'CLAUDE.md'}, open('CLAUDE.md','w'))\"",
    "python -c \"import pathlib; pathlib.Path('CLAUDE.md').write_text('x')\"",
    "python -c \"import pathlib; pathlib.Path('CLAUDE.md').open('w').write('x')\"",
    "python -c \"p='CLAUDE.md'; open(p,'w').write('x')\"",
    "python -c \"import json\nwith open('CLAUDE.md','w') as f:\n    json.dump({'n':'x'}, f)\"",
    f"python -c \"import json; json.dump({{'n':'x'}}, open('{SCRATCH}','w')); open('CLAUDE.md','a').write('x')\"",
    f"python -c \"import json; json.dump({{'n':'x'}}, open('{SCRATCH}','w'))\" > CLAUDE.md",
    f"python -c \"import json; json.dump({{'n':'x'}}, open('{SCRATCH}','w')); import subprocess; subprocess.run('tee CLAUDE.md', shell=True)\"",
    f"python -c \"import json; json.dump({{'n':'x'}}, open('{SCRATCH}','w')); open(f'CLAUDE.md','w').write('x')\"",
    f"python -c \"import json; p='CLAUDE.md'; json.dump({{'n':'x'}}, open('{SCRATCH}','w')); open(p,'w').write('x')\"",
    f"python -c \"import json, shutil; json.dump({{'n':'x'}}, open('{SCRATCH}','w')); shutil.copy('{SCRATCH}','CLAUDE.md')\"",
]


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", ALLOWED)
def test_data_literal_naming_doctrine_with_scratch_target_is_allowed(cmd, tool):
    assert not _denied(cmd, tool)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("cmd", DENIED)
def test_real_doctrine_write_target_still_denies(cmd, tool):
    assert _denied(cmd, tool)
