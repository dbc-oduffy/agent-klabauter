"""guard_abs_path_literal_on_write: records each added absolute-path literal and never answers.

Literals are assembled at run time so this file holds none.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.write_guards import _abs_path_literal as literals
from coordinator_core.write_guards import guard_abs_path_literal_on_write as guard

_DRIVE = "Q:" + "/projects/thing/file.txt"
_DRIVE_BACK = "Q:" + "\\projects\\thing\\file.txt"
_HOME = "/" + "home" + "/carol/thing"
_MOUNT = "/" + "Volumes" + "/Disk9/thing"
_UNC = "\\\\" + "nas9\\pool\\thing"
_DATA = "Q:" + "/scratch/thing"
_MARK = "  abs-path-ok: quoted as evidence"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return tmp_path


def _log(root: Path) -> list:
    path = root / ".coordinator-local" / "hook-friction.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _run(repo: Path, tool: str, tool_input: dict, cwd: Path | None = None) -> list:
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or repo)}
    assert guard.check(payload) is None
    return _log(repo)


def _write(repo: Path, content: str, name: str = "a.md") -> list:
    return _run(repo, "Write", {"file_path": str(repo / name), "content": content})


@pytest.mark.parametrize("literal", [_DRIVE, _DRIVE_BACK, _HOME, _MOUNT, _UNC, _DATA])
def test_each_rule_records_one_line(repo, literal):
    lines = _write(repo, f"see {literal}\n")
    assert len(lines) == 1
    assert lines[0]["guard_id"] == "guard-abs-path-literal-on-write"
    assert lines[0]["event"] == "PreToolUse" and lines[0]["cwd"] == str(repo)


@pytest.mark.parametrize(
    "content",
    ["see docs/plans/x.md\n", "see /dev/null\n", "see " + "/" + "home" + "/alice/x\n", f"see {_DRIVE}{_MARK}\n"],
    ids=["repo-relative", "system-path", "placeholder", "marked"],
)
def test_an_exempt_line_records_nothing(repo, content):
    assert _write(repo, content) == []


def test_a_data_root_is_recorded_even_when_marked(repo):
    assert len(_write(repo, f"see {_DATA}{_MARK}\n")) == 1


@pytest.mark.parametrize("name", ["machine-local/x.json", "registry.json"])
def test_a_json_registry_ignores_the_marker(repo, name):
    assert len(_write(repo, f'"a": "{_DRIVE}{_MARK}"\n', name)) == 1


@pytest.mark.parametrize("name", ["archive/a.md", "a.png", "A.MD"])
def test_archive_and_other_suffixes_are_out_of_scope(repo, name):
    assert _write(repo, f"see {_DRIVE}\n", name) == []


def test_a_scope_md_path_field_is_exempt_but_other_lines_are_not(repo):
    name = "scratch/warp/r1/scope.md"
    assert _write(repo, f"**Path:** {_DRIVE}\n", name) == []
    assert len(_write(repo, f"Root {_DRIVE}\n", name)) == 1


def test_a_legacy_literal_is_not_flagged_again(repo):
    target = repo / "a.md"
    target.write_text(f"old {_DRIVE}\ntail\n", encoding="utf-8")
    edit = {"file_path": str(target), "old_string": "tail", "new_string": "more"}
    assert _run(repo, "Edit", edit) == []
    assert _write(repo, f"old {_DRIVE}\n") == []
    assert len(_run(repo, "Edit", {**edit, "new_string": f"again {_DRIVE}"})) == 1


def test_an_edit_whose_old_string_is_absent_records_nothing(repo):
    target = repo / "a.md"
    target.write_text("tail\n", encoding="utf-8")
    edit = {"file_path": str(target), "old_string": "nope", "new_string": _DRIVE}
    assert _run(repo, "Edit", edit) == []


def test_multiedit_and_notebook_edit_are_reconstructed(repo):
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    multi = {"file_path": str(repo / "a.py"), "edits": [{"old_string": "x = 1", "new_string": f"x = '{_DRIVE}'"}]}
    assert len(_run(repo, "MultiEdit", multi)) == 1
    notebook = {"notebook_path": str(repo / "n.ipynb"), "new_source": f"p = '{_DRIVE}'"}
    assert len(_run(repo, "NotebookEdit", notebook)) == 2


def test_a_relative_path_is_read_from_the_payload_cwd(repo):
    (repo / "a.md").write_text("tail\n", encoding="utf-8")
    edit = {"file_path": "a.md", "old_string": "tail", "new_string": _DRIVE}
    assert len(_run(repo, "Edit", edit)) == 1


def test_the_line_lands_at_the_repo_root_of_the_payload_cwd(repo):
    sub = repo / "sub"
    sub.mkdir()
    assert len(_run(repo, "Write", {"file_path": str(sub / "a.md"), "content": _DRIVE}, cwd=sub)) == 1


_S = "/"
_B = "\\"
_SHARED_RULES = ("posix-home", "drive-letter", "unc")
_PARITY_LINES = [
    "cd " + _S + "Users" + _S + "jdoe" + _S + "repo",
    "cd " + _S + "home" + _S + "jdoe" + _S + "repo",
    "x = " + "D" + ":" + _S + "work" + _S + "proj",
    "x = " + "D" + ":" + _B + "work" + _B + "proj",
    "off " + "E" + ":" + _B + " now",
    "share " + _B + _B + "fileshare01" + _B + "projects",
    _S + "mnt" + _S + "c" + _S + "Users" + _S + "jdoe" + _S + "x",
    _S + "c" + _S + "Users" + _S + "jdoe" + _S + "x",
    _S + "Users" + _S + "<username>" + _S + "x",
    _S + "home" + _S + "$USER" + _S + "x",
    _S + "Users" + _S + "alice" + _S + "x",
    "C" + ":" + _B + "Windows" + _B + "System32",
    "C" + ":" + _B + "Users" + _B + "<username>" + _B + "x",
    "C" + ":" + _B + "Users" + _B + "jdoe" + _B + "x",
    "D" + ":" + _B + "..." + _B + "topic.md",
    "https" + ":" + _S + _S + "example.com" + _S + "a",
    "text ending as e" + ":" + " then a real line",
    _B + _B + "host" + _B + "share",
    _S + "dev" + _S + "null",
    "#!" + _S + "usr" + _S + "bin" + _S + "env python3",
    "see " + "D" + ":" + _S + "renders" + _S + "out, and " + _S + "Users" + _S + "jdoe" + _S + "z.",
]


@pytest.mark.parametrize("line", _PARITY_LINES)
def test_shared_rules_agree_with_the_engine_citation_detector(line):
    from coordinator_core.ops.session.guard_concrete_path_citations import detect_in_text
    from coordinator_core.write_guards._abs_path_literal import detect_abs_path_literals

    want = sorted((f.rule, f.matched) for f in detect_in_text(line) if f.rule in _SHARED_RULES)
    got = sorted((f.rule, f.literal) for f in detect_abs_path_literals(line) if f.rule in _SHARED_RULES)
    assert got == want


def test_the_write_op_records_one_line_without_denying_and_none_for_a_relative_path(repo):
    from coordinator_core.hooks import preuse_write_dispatch

    for content in (f"see {_DRIVE}\n", "see docs/plans/x.md\n"):
        result = preuse_write_dispatch._handler(
            {"tool_name": "Write", "tool_input": {"file_path": str(repo / "a.md"), "content": content},
             "cwd": str(repo), "session_id": "s1"}
        )
        assert '"deny"' not in json.dumps(result)
        assert [line["guard_id"] for line in _log(repo)] == ["guard-abs-path-literal-on-write"]


def test_the_friction_line_is_written_when_a_later_advisory_also_fires(repo, monkeypatch):
    from coordinator_core.hooks import preuse_write_dispatch
    from coordinator_core.write_guards import nudge_peer_notice_unread

    fired = []

    def later(payload):
        fired.append(True)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "later"}}

    monkeypatch.setattr(nudge_peer_notice_unread, "check", later)
    result = preuse_write_dispatch._handler(
        {"tool_name": "Write", "tool_input": {"file_path": str(repo / "a.md"), "content": _DRIVE},
         "cwd": str(repo), "session_id": "s1"}
    )
    assert fired
    assert "later" in json.dumps(result)
    assert [line["guard_id"] for line in _log(repo)] == ["guard-abs-path-literal-on-write"]


def test_lines_both_texts_hold_are_not_scanned(monkeypatch):
    scanned = []
    real = literals.detect_abs_path_literals

    def spy(text, limit=None):
        scanned.append(text)
        return real(text, limit)

    monkeypatch.setattr(literals, "detect_abs_path_literals", spy)
    old, added = f'a = "{_DRIVE}"\n', f'b = "{_DATA}"\n'
    new = literals.new_literals(old * 3, old * 2 + added + old)
    assert [(f.line_no, f.literal) for f in new] == [(3, _DATA)]
    assert not any(_DRIVE in text for text in scanned)


def test_a_change_past_the_literal_limit_raises_and_one_at_it_does_not():
    text = "\n".join(f'p{i} = "{_DRIVE}{i}"' for i in range(5))
    assert len(literals.new_literals("", text, 5)) == 5
    with pytest.raises(literals.TooManyLiterals):
        literals.new_literals("", text, 4)


@pytest.mark.parametrize("content", [
    f'"{_DRIVE}",' * 5000,
    "\n".join(f'p{i} = "{_DRIVE}{i}"' for i in range(guard._MAX_FOUND + 1)),
], ids=["one-long-line", "too-many-literals"])
def test_generated_text_records_nothing(repo, content):
    assert _run(repo, "Write", {"file_path": str(repo / "gen.json"), "content": content}) == []
