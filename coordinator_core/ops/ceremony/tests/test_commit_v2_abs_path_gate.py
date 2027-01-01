"""`ceremony.commit_v2` refuses a plan, brief or sizing that ADDS an absolute machine path, in-process.

Every refusal asserts HEAD is unmoved. Path literals are built from parts so this file carries none.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import commit_gates, commit_v2
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_DRIVE = "C" + ":" + "\\" + "Users" + "\\" + "jdoe_dev" + "\\" + "repo"
_POSIX = "/" + "Users" + "/" + "jdoe_dev" + "/" + "repo"
_UNC = "\\\\" + "fileserver01" + "\\" + "projects" + "\\" + "dir"


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _head(repo: Path) -> str:
    return _git(["rev-parse", "HEAD"], repo).strip()


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    _write(r, "docs/plans/p.md", "# plan\nclean line\n")
    _write(r, "state/sizings/s.yaml", "a: 1\n")
    _write(r, "state/warp/w/briefs/C1.md", "brief\n")
    _write(r, "src/code.md", "doc\n")
    _git(["add", "-A"], r)
    _git(["commit", "-q", "-m", "seed"], r)
    return r


def _commit(repo: Path, rel: str) -> dict:
    return commit_v2._handler({"paths": [rel], "message": "edit\n"}, repo_root=repo / ".git")


@pytest.mark.parametrize(
    "rel, literal",
    [
        ("docs/plans/p.md", _DRIVE),
        ("docs/plans/p.md", _POSIX),
        ("docs/plans/p.md", _UNC),
        ("state/sizings/s.yaml", _DRIVE),
        ("state/warp/w/briefs/C1.md", _POSIX),
    ],
)
def test_added_absolute_path_is_refused_with_a_one_line_fix(repo, rel, literal) -> None:
    _write(repo, rel, (repo / rel).read_text(encoding="utf-8") + f"see {literal}\n")
    before = _head(repo)

    result = _commit(repo, rel)

    assert result["committed"] is False, result
    assert "abs_path_citation_gate" in result["error"]
    assert f"{rel}:" in result["error"]
    assert "abs-path-ok" in result["error"]
    assert _head(repo) == before


def test_preexisting_path_not_reflagged_but_a_new_duplicate_is(repo) -> None:
    _write(repo, "docs/plans/p.md", f"old {_POSIX}\n")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "had it"], repo)

    _write(repo, "docs/plans/p.md", f"old {_POSIX}\nmore prose\n")
    assert _commit(repo, "docs/plans/p.md")["committed"] is True

    _write(repo, "docs/plans/p.md", f"old {_POSIX}\nmore prose\nnew {_POSIX}\n")
    before = _head(repo)
    result = _commit(repo, "docs/plans/p.md")
    assert result["committed"] is False
    assert _head(repo) == before


def test_marked_line_and_ungated_path_pass(repo) -> None:
    _write(repo, "docs/plans/p.md", f"quoted {_POSIX} abs-path-ok: documenting the refusal\n")
    assert _commit(repo, "docs/plans/p.md")["committed"] is True

    _write(repo, "src/code.md", f"see {_POSIX}\n")
    assert _commit(repo, "src/code.md")["committed"] is True


def test_gate_spawns_nothing_and_skips_unrelated_paths_without_reading(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = []

    def read_source(rel):
        reads.append(rel)
        return (repo / rel).read_bytes()

    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)

    out = commit_gates.abs_path_citation_gate(repo, ["src/a.py", "state/x.json"], read_source)
    assert out.passed and out.skipped and reads == []

    _write(repo, "docs/plans/p.md", f"x {_DRIVE}\n")
    out = commit_gates.abs_path_citation_gate(repo, ["docs/plans/p.md"], read_source)
    assert not out.passed
    assert out.diagnostics[0].startswith("docs/plans/p.md:1 ")


@pytest.mark.parametrize(
    "body",
    [
        "intent: 'quote {p} here\n  and more'\n",
        "intent: >-\n  quote {p}\n  more\n",
        "pm_verbatims:\n- 'say {p}'\n- other\n",
        "pm_verbatims:\n  - text: 'say {p}'\n",
        "em_analysis:\n  relayed_text: 'a\n    {p} b'\n",
        "requirement_register:\n  rows:\n  - id: R1\n    source_text: 'x {p}'\n    anchor: relayed\n",
    ],
)
def test_verbatim_quote_fields_in_a_sizing_may_carry_an_absolute_path(repo, body) -> None:
    _write(repo, "state/sizings/s.yaml", "a: 1\n" + body.format(p=_DRIVE))
    assert _commit(repo, "state/sizings/s.yaml")["committed"] is True


@pytest.mark.parametrize(
    "body",
    [
        "em_rationale: 'authored {p}'\n",
        "intent: 'quoted ok'\nem_rationale: 'authored {p}'\n",
        "pm_verbatims:\n- 'quoted'\nnotes: 'see {p}'\n",
        "requirement_register:\n  rows:\n  - id: R1\n    source_text: 'q'\n    anchor: {p}\n",
    ],
)
def test_same_path_in_an_authored_sizing_field_still_refuses(repo, body) -> None:
    _write(repo, "state/sizings/s.yaml", "a: 1\n" + body.format(p=_DRIVE))
    before = _head(repo)
    result = _commit(repo, "state/sizings/s.yaml")
    assert result["committed"] is False, result
    assert "abs_path_citation_gate" in result["error"]
    assert _head(repo) == before


def test_quote_field_exemption_does_not_apply_to_a_plan(repo) -> None:
    _write(repo, "docs/plans/p.md", f"intent: 'x {_DRIVE}'\n")
    assert _commit(repo, "docs/plans/p.md")["committed"] is False


_SID = "11111111-2222-4333-8444-555555555555"
_DOC = "docs/plans/q.md"


def _merging(tmp_path: Path, theirs_doc: str) -> Path:
    """A repo mid-merge whose MERGE_HEAD side adds `_DOC`; `shared.txt` conflicts."""
    r = tmp_path / "merging"
    r.mkdir()
    _git(["init", "-q", "-b", "base"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    _git(["config", "core.autocrlf", "false"], r)
    (r / "shared.txt").write_text("base\n", encoding="utf-8", newline="\n")
    _git(["add", "-A"], r)
    _git(["commit", "-q", "-m", "seed"], r)
    _git(["checkout", "-q", "-b", "other"], r)
    (r / "shared.txt").write_text("other\n", encoding="utf-8", newline="\n")
    _write(r, _DOC, theirs_doc)
    _git(["add", "-A"], r)
    _git(["commit", "-q", "-m", "other side"], r)
    _git(["checkout", "-q", "base"], r)
    (r / "shared.txt").write_text("mine\n", encoding="utf-8", newline="\n")
    _git(["commit", "-qam", "my side"], r)
    subprocess.run(["git", "merge", "other"], cwd=str(r), capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert (r / ".git" / "MERGE_HEAD").exists()
    (r / "shared.txt").write_text("resolved\n", encoding="utf-8", newline="\n")
    return r


def _finish(r: Path) -> dict:
    return commit_v2._handler(
        {"paths": ["shared.txt", _DOC], "message": "merge other\n", "session_id": _SID, "finish_merge": True},
        repo_root=r / ".git",
    )


def test_parent_identical_doc_with_an_absolute_path_passes_on_a_merge(tmp_path) -> None:
    r = _merging(tmp_path, f"imported {_POSIX}\n")
    oid = _git(["rev-parse", "MERGE_HEAD:" + _DOC], r).strip()

    result = _finish(r)

    assert result["committed"] is True, result
    assert _git(["rev-parse", "HEAD:" + _DOC], r).strip() == oid


def test_authored_doc_adding_an_absolute_path_is_still_refused_on_a_merge(tmp_path) -> None:
    r = _merging(tmp_path, "clean\n")
    _write(r, _DOC, f"clean\nresolution cites {_POSIX}\n")
    before = _head(r)

    result = _finish(r)

    assert result["committed"] is False, result
    assert "abs_path_citation_gate" in result["error"]
    assert _head(r) == before


def test_new_doc_with_an_absolute_path_is_refused_off_a_merge(repo) -> None:
    _write(repo, "docs/plans/q.md", f"imported {_POSIX}\n")
    assert _commit(repo, "docs/plans/q.md")["committed"] is False


def test_url_text_is_not_hot_but_forward_slash_drive_path_is() -> None:
    marked = commit_gates._ABS_PATH_DRIVE_FWD_RE
    assert not marked.search("see https://example.com/x and ftp://h/y")
    assert marked.search("path " + "C" + ":/" + "Users/x")
    assert not any(m in "see https://example.com/x" for m in commit_gates._ABS_PATH_CHEAP_MARKERS)
