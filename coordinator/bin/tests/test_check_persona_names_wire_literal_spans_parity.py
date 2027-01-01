"""Pin: the mirror identity gate keeps wire-literal spans and still flags prose and comments.

The checker carries `WIRE_CONSTANT_SITES` verbatim (it cannot import coordinator_core), so
the parity test compares the carried tuple with the upstream one. The behaviour tests run
the checker's `main` over a tmp tree: a whole-value string, an `mcp__<name>__` prefix and
a carried site literal pass; the same name inside a prose string, a comment or a docstring
is still a finding.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

from coordinator_core.hooks import oss_operative_strings as oss
from coordinator_core.percolate import wire_literals

# trap: autouse conftest fixtures isolate the settings home, so the MCP topology is
# unresolvable inside a test body; resolve the real bare server names at import.
_REAL_SERVER_NAMES = wire_literals._server_needles.__wrapped__()[1]

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
_CHECKER_PATH = (
    _REPO_ROOT / "dist" / "mirror-native" / "agent-klabauter" / ".github" / "scripts"
    / "check-persona-names.py"
)

_DECK = "holo" + "deck"
_BELT = "coordinator_core/ops/dispatch_emit/ue_mandatory_belt.py"


@pytest.fixture(scope="module")
def checker():
    spec = importlib.util.spec_from_file_location("check_persona_names_spans", _CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run(checker, monkeypatch, capsys, tmp_path, files: dict[str, str]):
    for rel, body in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    monkeypatch.setattr(checker, "repo_root", lambda: tmp_path)
    code = checker.main()
    return code, capsys.readouterr().out


def test_carried_sites_equal_upstream(checker):
    assert checker.WIRE_CONSTANT_SITES == oss.WIRE_CONSTANT_SITES


def test_ue_belt_wire_literal_passes_at_its_production_site(checker, monkeypatch, capsys, tmp_path):
    body = (_REPO_ROOT / _BELT).read_text(encoding="utf-8")
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {_BELT: body})
    assert code == 0, out


@pytest.mark.parametrize("name", _REAL_SERVER_NAMES)
def test_every_kept_bare_server_name_passes_as_a_whole_value(checker, monkeypatch, capsys, tmp_path, name):
    body = f'SERVER = "{name}"\nPATH = ("{name}", "{name}")\n'
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"pkg/mod.py": body})
    assert code == 0, out


def test_server_name_inside_prose_still_fails(checker, monkeypatch, capsys, tmp_path):
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"pkg/mod.py": f'X = "the {_DECK}-control server"\n'})
    assert code == 1, out


def test_whole_value_string_and_mcp_prefix_pass(checker, monkeypatch, capsys, tmp_path):
    body = (
        f'SERVER = "{_DECK}"\n'
        f'TOOL = "mcp__{_DECK}__open_asset"\n'
        f'FMT = f"mcp__{_DECK}__{{name}}"\n'
        f'HYPH = "mcp__{_DECK}-control__inspect"\n'
    )
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"pkg/mod.py": body})
    assert code == 0, out


@pytest.mark.parametrize(
    "body",
    (
        f'X = "guard interpreter ({_DECK}-control pin)"\n',
        f"# {_DECK}-control is the server\n",
        f'X = 1  # {_DECK}-control\n',
        f'"""Module notes: {_DECK} door."""\nY = 1\n',
        f'X = "{_DECK}"  # {_DECK} again\n',
        f'X = "{_DECK} server"\n',
    ),
)
def test_prose_comment_and_docstring_still_fail(checker, monkeypatch, capsys, tmp_path, body):
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"pkg/mod.py": body})
    assert code == 1, out
    assert "Identity check FAILED" in out


def _carry_synthetic_site(checker, monkeypatch) -> str:
    literal = f"claude-unreal-{_DECK}"
    monkeypatch.setattr(checker, "WIRE_CONSTANT_SITES", ((_BELT, "SYNTHETIC_SITE", literal),))
    return literal


def test_site_literal_passes_only_inside_its_constant(checker, monkeypatch, capsys, tmp_path):
    literal = _carry_synthetic_site(checker, monkeypatch)
    ok = f'SYNTHETIC_SITE = frozenset({{"{literal}"}})\n'
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {_BELT: ok})
    assert code == 0, out

    bad = f"OTHER = '{literal}'\nSYNTHETIC_SITE = frozenset()\n"
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {_BELT: bad})
    assert code == 1, out

    bad_prose = f'SYNTHETIC_SITE = frozenset({{"{literal}"}})\n# {literal}\n'
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {_BELT: bad_prose})
    assert code == 1, out


def test_site_path_is_exact(checker, monkeypatch, capsys, tmp_path):
    literal = _carry_synthetic_site(checker, monkeypatch)
    body = f"SYNTHETIC_SITE = frozenset({{'{literal}'}})\n"
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"other/belt.py": body})
    assert code == 1, out


def test_non_python_file_gets_no_spans(checker, monkeypatch, capsys, tmp_path):
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"notes.txt": f'x = "{_DECK}"\n'})
    assert code == 1, out


def test_unparsable_python_fails_closed(checker, monkeypatch, capsys, tmp_path):
    code, out = _run(checker, monkeypatch, capsys, tmp_path, {"pkg/bad.py": f'X = "{_DECK}"\ndef (:\n'})
    assert code == 1, out
