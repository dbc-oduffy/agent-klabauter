"""Behaviour of the scratch-citation finder and its copy-call advisory."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date

import pytest

from coordinator_core import run_scratch
from coordinator_core.session import scratch_citations as sc
from coordinator_core.session.output_tree_layout import write_rel


def _home(topic):
    return write_rel("state/run-evidence", topic, today=date.today())


@pytest.fixture
def roots(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    scratch = tmp_path / "scr"
    repo.mkdir()
    scratch.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    return repo, scratch


def _raws(text, repo):
    return [c.raw for c in sc.find_citations(text, repo)]


def _write(path, body="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_each_rule_is_found(roots):
    repo, scratch = roots
    under_root = _write(scratch / "a" / "one.md")
    _write(scratch / "two.md")
    _write(repo / "scratch" / "three.md")
    pad = "/var/x/scratchpad/four.md"
    text = (
        f"see {under_root.as_posix()} and paths.scratch_root/two.md, "
        f"<paths.scratch_root>/two2.md then scratch/three.md and {pad}."
    )
    found = sc.find_citations(text, repo)
    assert [c.raw for c in found] == [
        under_root.as_posix(),
        "paths.scratch_root/two.md",
        "<paths.scratch_root>/two2.md",
        "scratch/three.md",
        pad,
    ]
    assert [c.exists for c in found] == [True, True, False, True, False]
    assert found[1].path == scratch / "two.md"
    assert found[3].path == repo / "scratch" / "three.md"


def test_one_citation_per_resolved_path(roots):
    repo, _ = roots
    text = f"scratch/a.md ./scratch/a.md {repo.as_posix()}/scratch/a.md:12"
    assert _raws(text, repo) == ["scratch/a.md"]


@pytest.mark.parametrize(
    "text, raw",
    [
        ("scratch\\w\\a.md", "scratch\\w\\a.md"),
        (".\\scratch\\a.md", ".\\scratch\\a.md"),
        ("C:\\u\\scratchpad\\a.md", "C:\\u\\scratchpad\\a.md"),
        ("c:/u/scratchpad/a.md", "c:/u/scratchpad/a.md"),
        ('{"p": "C:\\\\u\\\\scratchpad\\\\a.md"}', "C:\\\\u\\\\scratchpad\\\\a.md"),
        ('"see \\"/u/scratchpad/a b.md\\" now"', "/u/scratchpad/a b.md"),
        ("`/u/scratchpad/my file.md`", "/u/scratchpad/my file.md"),
        ("'scratch/my file.md'", "scratch/my file.md"),
        ("[x](scratch/a.md)", "scratch/a.md"),
        ("[x](<scratch/a b.md>)", "scratch/a b.md"),
        ("**scratch/a.md**", "scratch/a.md"),
        ("(scratch/a.md).", "scratch/a.md"),
        ("scratch/a.md:10-20,", "scratch/a.md"),
        ("first\\nscratch/a.md\\nlast", "scratch/a.md"),
        ("`cat scratch/a.md`", "scratch/a.md"),
        ("`scratch/a.md is the file`", "scratch/a.md"),
    ],
)
def test_token_forms(roots, text, raw):
    assert _raws(text, roots[0]) == [raw]


def test_drive_scratch_root_matches_case_insensitively(tmp_path, monkeypatch):
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, "D:\\Scr")
    assert _raws("d:/scr/run/a.md", tmp_path) == ["d:/scr/run/a.md"]
    assert _raws("D:\\Scr", tmp_path) == []


@pytest.mark.parametrize(
    "text",
    [
        "state/scratch/x.md",
        "myscratch/x.md",
        "scratch/",
        "paths.scratch_root/",
        "/u/scratchpad/",
        "/u/myscratchpad/a.md",
        "scratch/<run>/a.md",
        "scratch/*.md",
        "scratch/{id}.md",
        "scratch/$RUN/a.md",
        "scratch/../docs/a.md",
        "https://host/scratchpad/a.md",
        "docs/a.md and /etc/hosts",
    ],
)
def test_skips(roots, text):
    assert _raws(text, roots[0]) == []


def test_home_relative_scratch_path_is_found(roots, monkeypatch):
    repo, scratch = roots
    monkeypatch.setenv("HOME", str(scratch.parent))
    monkeypatch.setenv("USERPROFILE", str(scratch.parent))
    _write(scratch / "a.md")
    [found] = sc.find_citations("see ~/scr/a.md", repo)
    assert (found.raw, found.exists) == ("~/scr/a.md", True)


def test_bare_scratch_roots_are_skipped(roots):
    repo, scratch = roots
    assert _raws(f"{scratch.as_posix()}/ {repo.as_posix()}/scratch/", repo) == []


def test_unset_key_drops_only_the_root_rules(tmp_path, monkeypatch):
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
    monkeypatch.setattr(run_scratch, "configured", lambda key: None)
    text = "/opt/scr/a.md paths.scratch_root/b.md scratch/c.md"
    assert _raws(text, tmp_path) == ["scratch/c.md"]


def test_advisory_is_none_without_a_citation_or_on_error(roots, monkeypatch):
    repo, _ = roots
    assert sc.advisory("state/handoffs/h.md", "nothing here", repo) is None

    def boom(*_):
        raise RuntimeError

    monkeypatch.setattr(sc, "find_citations", boom)
    assert sc.advisory("state/handoffs/h.md", "scratch/a.md", repo) is None


def test_missing_file_keeps_its_line_and_call(roots):
    repo, _ = roots
    out = sc.advisory("state/handoffs/h one.md", "scratch/gone.md", repo)
    line = out.splitlines()[1]
    assert "not on this machine; run it where the file is" in line
    assert f'mkdir -p "{_home("h-one")}" && cp ' in line
    assert f'"{_home("h-one")}/gone.md"' in line


def test_same_name_sources_get_distinct_destinations(roots):
    repo, _ = roots
    _write(repo / "scratch" / "a" / "n.md")
    _write(repo / "scratch" / "b" / "n.md")
    out = sc.advisory("docs/decisions/d.md", "scratch/a/n.md scratch/b/n.md", repo)
    assert f'"{_home("d")}/n.md"' in out
    assert f'"{_home("d")}/n-2.md"' in out
    assert 'cp "scratch/a/n.md" ' in out
    assert repo.as_posix() not in out


def test_existing_destination(roots):
    repo, _ = roots
    _write(repo / "scratch" / "n.md", "new")
    dest = _write(repo / "state" / "run-evidence" / "d" / "n.md", "old")
    out = sc.advisory("docs/decisions/d.md", "scratch/n.md", repo)
    assert '"state/run-evidence/d/n-2.md"' in out

    dest.write_text("new", encoding="utf-8")
    out = sc.advisory("docs/decisions/d.md", "scratch/n.md", repo)
    assert "the copy is already there at state/run-evidence/d/n.md" in out
    assert "cp " not in out.splitlines()[1]


def test_json_record_names_the_file(roots):
    repo, _ = roots
    _write(repo / "scratch" / "n.md")
    text = json.dumps({"q": 'read "scratch/n.md" first\nthen answer'})
    assert _raws(text, repo) == ["scratch/n.md"]


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX shell")
def test_printed_call_makes_the_copy(roots):
    repo, scratch = roots
    _write(scratch / "my packet.md", "evidence")
    _write(scratch / "dir" / "inner.md", "inner")
    text = "`paths.scratch_root/my packet.md` paths.scratch_root/dir"
    out = sc.advisory("state/handoffs/h.md", text, repo)
    for line in out.splitlines()[1:-1]:
        call = line[line.index("mkdir -p") :]
        subprocess.run(
            ["sh", "-c", call],
            cwd=repo,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    home = repo / _home("h")
    assert (home / "my packet.md").read_text(encoding="utf-8") == "evidence"
    assert (home / "dir" / "inner.md").read_text(encoding="utf-8") == "inner"


@pytest.mark.parametrize(
    "rel, expected",
    [
        ("state/handoffs/2026-12/h.md", True),
        ("state\\pm-flags\\f.json", True),
        ("./docs/decisions/d.md", True),
        ("state/apm-rulings/r.md", True),
        ("archive/handoffs/h.md", False),
        ("docs/plans/p.md", False),
    ],
)
def test_is_decision_record(rel, expected):
    assert sc.is_decision_record(rel) is expected
