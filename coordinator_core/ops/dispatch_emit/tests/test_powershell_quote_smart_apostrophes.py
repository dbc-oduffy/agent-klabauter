"""PowerShell quoting doubles every quote character PowerShell recognises (U+0027, U+2018..U+201B); the JS twins in the composed ask script agree with it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.engine_command import POWERSHELL_QUOTE_CHARS, powershell_quote
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _compose

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PHRASES = [
    "plain text",
    "for O\u2019Duffy\u2019s choice.",
    "the PM\u2019s choice.",
    "it's a straight one",
    "\u2018single\u2019 \u201alow\u201b and \u201breversed\u201a",
    "",
]


def _node(source: str) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    return subprocess.run(
        [node, "-e", source], capture_output=True, text=True, check=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.rstrip("\n")


@pytest.mark.parametrize("char", list(POWERSHELL_QUOTE_CHARS))
def test_each_quote_character_is_doubled_with_itself(char: str) -> None:
    assert powershell_quote(f"a{char}b") == f"'a{char}{char}b'"


def test_the_quote_set_is_the_five_powershell_delimiters() -> None:
    assert sorted(POWERSHELL_QUOTE_CHARS) == sorted("'\u2018\u2019\u201a\u201b")


def test_other_characters_are_untouched() -> None:
    value = 'a "double" `tick` $var \u201cleft\u201d \u00e9'
    assert powershell_quote(value) == "'" + value + "'"


def test_verifier_quote_powershell_branch_is_powershell_quote(monkeypatch) -> None:
    monkeypatch.setattr(ask_compose, "_VERIFIER_POWERSHELL", True)
    for phrase in _PHRASES:
        assert ask_compose._verifier_quote(phrase) == powershell_quote(phrase)


def test_verifier_quote_posix_branch_still_uses_shlex(monkeypatch) -> None:
    import shlex

    monkeypatch.setattr(ask_compose, "_VERIFIER_POWERSHELL", False)
    for phrase in _PHRASES:
        assert ask_compose._verifier_quote(phrase) == shlex.quote(phrase)


def test_verifier_arg_js_powershell_branch_matches_powershell_quote(monkeypatch) -> None:
    monkeypatch.setattr(ask_compose, "_VERIFIER_POWERSHELL", True)
    expression = ask_compose._verifier_arg_js("operand")
    for phrase in _PHRASES:
        out = _node(f"const operand = {json.dumps(phrase)}; process.stdout.write({expression});")
        assert out == powershell_quote(phrase)


def test_verifier_arg_js_posix_branch_is_unchanged(monkeypatch) -> None:
    import shlex

    monkeypatch.setattr(ask_compose, "_VERIFIER_POWERSHELL", False)
    expression = ask_compose._verifier_arg_js("operand")
    for phrase in ("it's", "for O\u2019Duffy\u2019s choice."):
        out = _node(f"const operand = {json.dumps(phrase)}; process.stdout.write({expression});")
        assert shlex.split(out) == [phrase]


def _declaration(name: str, following: str) -> str:
    """One `const <name> = ...;` declaration of the composed script, minified or not, after the idiom aliases it reads."""
    script = _compose()
    start = re.search(rf"const {name} ?=", script).start()
    end = re.compile(rf";\s*const {following} ?=").search(script, start).start() + 1
    declaration = script[start:end]
    aliases = [
        re.search(rf"const {alias} ?=[^;]+;", script).group(0) for alias in sorted(set(re.findall(r"\b_Z[A-Z]\b", declaration)))
    ]
    return "".join(aliases) + declaration


def test_composed_qps_matches_powershell_quote_under_node() -> None:
    line = _declaration("_qps", "_psWord")
    for phrase in _PHRASES:
        out = _node(f"{line}\nprocess.stdout.write(_qps({json.dumps(phrase)}));")
        assert out == powershell_quote(phrase)


def test_composed_posix_quote_is_unchanged_for_smart_apostrophes() -> None:
    line = _declaration("_q", "_qps")
    out = _node(f"{line}\nprocess.stdout.write(_q({json.dumps('for O' + chr(0x2019) + 'Duffy' + chr(0x2019) + 's')}));")
    assert out == "'for O\u2019Duffy\u2019s'"


def test_powershell_quote_reaches_pwsh_as_one_argument() -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh not installed")
    probe = "param([string[]]$a) ConvertTo-Json -Compress -InputObject @($a)"
    for phrase in _PHRASES[:5]:
        completed = subprocess.run(
            [pwsh, "-NoProfile", "-Command", "& { " + probe + " } " + powershell_quote(phrase)],
            capture_output=True, text=True, check=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert json.loads(completed.stdout) == [phrase]
