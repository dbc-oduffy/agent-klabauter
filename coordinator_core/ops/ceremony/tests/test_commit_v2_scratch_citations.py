"""A decision record that cites a scratch file still commits, and the reply names each cited file with
the call that copies it into the repo."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_gates, commit_v2
from coordinator_core.session import scratch_citations
from coordinator_core.telemetry import spawn_counter

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_CLI = Path(__file__).resolve().parents[4] / "coordinator" / "bin" / "coordinator-safe-commit.py"

_RECORDS = ("state/handoffs/h.md", "docs/decisions/d.md", "state/pm-flags/f.json")


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _head(repo: Path) -> str:
    return _git(["rev-parse", "HEAD"], repo).strip()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t.example"], r)
    _git(["config", "user.name", "t"], r)
    _write(r / "seed.md", "seed\n")
    _git(["add", "--", "seed.md"], r)
    _git(["commit", "-q", "-m", "seed"], r)
    return r


@pytest.fixture
def cited(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """One existing file of each kind: scratch root, repo scratch, session scratchpad."""
    scratch = tmp_path / "scratch-root"
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    return [
        _write(scratch / "packet-root.md", "a\n"),
        _write(repo / "scratch" / "packet-repo.md", "b\n"),
        _write(tmp_path / "session" / "scratchpad" / "packet-pad.md", "c\n"),
    ]


def _record(repo: Path, rel: str, files: list[Path]) -> str:
    refs = [f.as_posix() for f in files]
    text = (
        json.dumps({"evidence": refs}) + "\n"
        if rel.endswith(".json")
        else "---\ntitle: record\n---\n" + "".join(f"- `{ref}`\n" for ref in refs)
    )
    _write(repo / rel, text)
    return rel


def _commit(repo: Path, paths: list, **extra) -> dict:
    return commit_v2._handler(
        {"paths": paths, "message": "record\n", **extra}, repo_root=repo / ".git"
    )


def _cited_warnings(warnings: list) -> list:
    return [w for w in warnings if "cites scratch files" in w]


def _assert_names_each(text: str, files: list[Path]) -> None:
    for f in files:
        assert any(f.name in line and " cp " in line for line in text.splitlines()), (f, text)


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("coordinator_safe_commit_scratch", str(_CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("rel", _RECORDS)
def test_safe_commit_lands_the_record_and_prints_each_copy_call(
    repo: Path, cited: list, rel: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The real CLI and the real handler; only the engine transport is in-process."""
    _record(repo, rel, cited)
    cli = _load_cli()
    fake = types.ModuleType("cc_invoke")
    fake.cc_invoke = lambda op, params, root: commit_v2._handler(params, repo_root=Path(root) / ".git")
    fake.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "cc_invoke", fake)
    monkeypatch.setattr(cli, "_bootstrap_engine", lambda: None)
    cli.require_engine_on_path = lambda *_a, **_k: None
    monkeypatch.setattr(cli, "_refuse_contested_pathspec", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_warn_undeclared_untracked_siblings", lambda *a, **k: None)
    monkeypatch.chdir(repo)
    before = _head(repo)

    try:
        cli.main(["record", "--", rel])
    except SystemExit as exc:
        assert not exc.code, capsys.readouterr().err

    out = capsys.readouterr()
    assert _head(repo) != before, out.err
    _assert_names_each(out.out + out.err, cited)


def test_one_warning_covers_every_record_and_gate_check_reports_it(repo: Path, cited: list) -> None:
    paths = [_record(repo, rel, cited) for rel in _RECORDS]
    before = _head(repo)

    check = _commit(repo, paths, gate_check=True)
    assert check["passed"] is True and _head(repo) == before
    [advised] = _cited_warnings(check["advisories"])

    result = _commit(repo, paths)
    assert result["committed"] is True, result
    [warned] = _cited_warnings(result["warnings"])
    assert warned == advised
    for rel in paths:
        assert f"{rel} cites" in warned


@pytest.mark.parametrize(
    "rel,cites",
    [("state/handoffs/h.md", False), ("docs/notes/n.md", True), ("archive/handoffs/h.md", True)],
)
def test_no_warning_without_a_cited_record(repo: Path, cited: list, rel: str, cites: bool) -> None:
    _record(repo, rel, cited if cites else [])
    result = _commit(repo, [rel])
    assert result["committed"] is True, result
    assert _cited_warnings(result["warnings"]) == []


def test_every_cited_file_is_named_past_the_reply_list_cap(repo: Path, cited: list) -> None:
    pad = cited[2].parent
    files = [_write(pad / f"many-{i:02d}.md", "x\n") for i in range(commit_v2.REPLY_LIST_CAP + 5)]
    rel = _record(repo, "state/handoffs/h.md", files)

    result = _commit(repo, [rel])

    assert result["committed"] is True, result
    [warned] = _cited_warnings(result["warnings"])
    _assert_names_each(warned, files)


def test_only_reparse_lines_reach_the_reparse_sink(
    repo: Path, cited: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list = []
    monkeypatch.setattr(commit_v2, "_record_reparse_advisories", lambda lines, root: rows.append(lines))
    rel = _record(repo, "state/handoffs/h.md", cited)
    result = _commit(repo, [rel])
    assert result["committed"] is True, result
    assert rows == []


def test_gate_skips_deleted_paths_passes_on_error_and_spawns_nothing(
    repo: Path, cited: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = _record(repo, "state/handoffs/h.md", cited)

    def landed(path: str):
        return (repo / path).read_bytes()

    deleted = commit_gates.scratch_citation_gate(repo, [rel], lambda _p: None)
    assert deleted.passed is True and deleted.diagnostics == []

    mark = spawn_counter.spawn_count()
    outcome = commit_gates.scratch_citation_gate(repo, [rel], landed)
    assert outcome.passed is True and len(outcome.diagnostics) == 1
    assert spawn_counter.spawn_count() == mark

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(scratch_citations, "advisory", boom)
    failed = commit_gates.scratch_citation_gate(repo, [rel], landed)
    assert failed.passed is True and failed.diagnostics == []
