"""AGENTS.md has CLAUDE.md's shell verdicts, and a pipeline that only reads the file is never denied."""

from __future__ import annotations

import pytest

from coordinator_core.bash_guards import guard_doctrine_surface_bash_write as g

NAMES = [("CLAUDE.md", "CLAUD*"), ("AGENTS.md", "AGENT*")]

READ_ROWS = [
    'echo "$(wc -l < {X})"; claude --version',
    'echo "$(grep -c foo {X})"; claude --version',
    "wc -l {X} > /tmp/o; claude --version",
    'echo "$(git log -1 -- {X})"; claude --version',
    'bash -c "cat {X}"; claude --version',
    "cp {X} /tmp/y; claude --version",
    'cat {X} > "/tmp/$(basename {X}).bak"',
    "echo `wc -l < {X}`",
    'echo "$(wc -l < {X})"; pytest -q ; echo "$(wc -l < {X})"; python3 -m pytest -q ; cat {X} | foo ; diff {X} Y; gh pr list',
    """# engine gate for C5\nfor d in ~/.claude/plugins b; do find "$d" -name g.py -not -path '*/node_modules/*' 2>/dev/null | while read p; do echo "$(grep -c {X} "$p") $p"; done; done""",
    """# check {X}, it's read\nfor d in ~/.claude/plugins b; do find "$d" -name g.py -not -path '*/node_modules/*' 2>/dev/null | while read p; do echo "$(grep -c {X} "$p") $p"; done; done""",
    """pwd\n# engine gate for C5\nfor d in ~/.claude/plugins b; do find "$d" -name g.py -not -path '*/node_modules/*' 2>/dev/null | while read p; do echo "$(grep -c {X} "$p") $p"; done; done""",
]

WRITE_ROWS = [
    "echo hi > {X}",
    "echo hi >> {X}",
    "sed -i s/a/b/ {X}",
    "cp a {X}",
    "mv a {X}",
    "truncate -s 0 {X}",
    "tee {X}",
    'echo "$(wc -l < {X})"; echo hi > {X}',
    'echo "$(tee {X})"; claude --version',
    'echo "$(wc -l < {X})"; echo hi > {G}',
    "N={X}; foo > $N",
    'echo "$(echo {X})" > /tmp/l; xargs tee < /tmp/l',
    'cat > "$(echo {X})"',
    "echo \"$(printf 'echo x > {X}')\" | sh",
    'for f in $(ls {X}); do echo x > "$f"; done',
    "cd sub; echo hi > {X}",
    "rm {X}",
    "unlink {X}",
    "ln -sf a {X}",
    "# note\ncp a {X}",
    "# it's\ncp a {X} # '",
    "# $(echo '\ncp a {X}\n' )",
    "# `echo '\ncp a {X}\n'`",
    "# <<EOF\ncp a {X}\nEOF",
    "pwd \\\n# note\ncp a {X}",
    "cat <<'# a'\nx\n# a\ncp a {X}",
]


def _ids(name: str):
    return g._governed_identifiers_lower([name])


@pytest.fixture
def cwd(tmp_path):
    for n in ("CLAUDE.md", "AGENTS.md"):
        (tmp_path / n).write_text("x")
    return str(tmp_path)


def _class_denied(cmd: str, cwd: str) -> bool:
    return bool(g._class_write_denied(cmd, {"agent_id": "a"}, cwd))


@pytest.mark.parametrize("name,glob", NAMES)
@pytest.mark.parametrize("row", READ_ROWS)
def test_read_row_allows(row, name, glob, cwd):
    cmd = row.format(X=name, G=glob)
    assert g.is_denied_bash_write(cmd, _ids(name)) is False
    assert g._class_write_denied(cmd, {"agent_id": "a"}, cwd) is None


@pytest.mark.parametrize("name,glob", NAMES)
@pytest.mark.parametrize("row", WRITE_ROWS)
def test_write_row_denies(row, name, glob, cwd):
    cmd = row.format(X=name, G=glob)
    assert g.is_denied_bash_write(cmd, _ids(name)) is True
    assert _class_denied(cmd, cwd)


PIPELINE_ROWS = [
    ('echo `wc -l < {X}`; claude --version', False),
    ('echo `git log {X}`; claude --version', True),
    ('wc -l {X} > /tmp/o; echo hi > /tmp/o', False),
    ('wc -l {X} > /tmp/o; claude --version > /tmp/o', True),
    ('wc -l {X} > /tmp/o; claude --version | tee /tmp/o', True),
    ('cd sub; wc -l {X} > o; claude x', True),
    ('f() {{ echo hi > {X}; }}; echo "$(wc -l < {X})"; f', True),
    ('alias w=tee; echo "$(wc -l < {X})"; w {X}', True),
    ('echo "$(wc -l < {X})"; claude $1', True),
    ('echo "$(wc -l < {X})"; claude "$(x)" > {X}', True),
    ('echo "$(wc -l < {X})" & claude --version', False),
    ('echo "$(wc -l < {X})"; claude --version 2>&1', False),
    ('echo "$(wc -l < {X})"; tee {X}', True),
    ('echo "$(wc -l < {X})"; foo | tee {X}', True),
    ('cat {X} > "/tmp/$(basename {X}).md"', True),
    ('cat > "$(echo {X}).bak"', False),
    ('x={X}; echo "$(wc -l < $x)"; foo > $x', True),
    ('echo "$(wc -l < {X})"; claude ~/x', True),
    ('echo "$(wc -l < {X})"; . ./f.sh', True),
    ('echo "$(wc -l < {X})"; PATH=/x claude --version', True),
]


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md"])
@pytest.mark.parametrize("row,denied", PIPELINE_ROWS)
def test_each_pipeline_is_judged_on_its_own(row, denied, name):
    assert g.is_denied_bash_write(row.format(X=name), _ids(name)) is denied


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md"])
def test_both_names_deny_with_the_same_message(name, cwd):
    out = g._class_write_denied(f"echo hi > {name}", {"agent_id": "a"}, cwd)
    assert "AGENTS.md" in str(out) and "CLAUDE.md" in str(out)


@pytest.mark.parametrize(
    "cmd",
    [
        "echo x > docs/wiki/dispatching-parallel-agents.md",
        "echo x > my_agents.md",
        "sed -i s/a/b/ docs/my_agents.md",
    ],
)
def test_suffix_named_file_is_not_agents_md(cmd, cwd):
    assert g._class_write_denied(cmd, {"agent_id": "a"}, cwd) is None


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md"])
def test_missing_file_is_admitted_as_onboarding(name, tmp_path):
    assert g._class_write_denied(f"cat tpl > {name}", {"agent_id": "a"}, str(tmp_path)) == ""
    (tmp_path / name).write_text("x")
    assert _class_denied(f"cat tpl > {name}", str(tmp_path))
