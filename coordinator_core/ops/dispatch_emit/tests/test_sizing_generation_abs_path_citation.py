"""A sizing generated from an ask quoting an absolute path keeps the value byte-for-byte and passes the abs-path gate.

Path literals are built from parts so this file carries none.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops import sizing_intake
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import commit_gates
from coordinator_core.ops.sizing_verbatim_citation import dump_sizing, recite_marked_paths

pytestmark = [pytest.mark.spawns_process]

_PATH = "C" + ":" + "\\" + "Users" + "\\" + "jdoe_dev" + "\\" + "Desktop" + "\\" + "notes" + "\\" + "ask.txt"
_ASK = f"Fix the loader that reads {_PATH} and report back.\nSecond line mentions {_PATH} again."
_BRIEF = f"EM note: the file {_PATH} is the repro."


def _git(args: list[str], cwd: Path) -> None:
    git_setup.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(["init", "-q"], tmp_path)
    _git(["config", "user.email", "t@t.example"], tmp_path)
    _git(["config", "user.name", "t"], tmp_path)
    (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-q", "-m", "seed"], tmp_path)
    return tmp_path


def _gate(repo: Path, rel: str, text: str):
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    return commit_gates.abs_path_citation_gate(
        repo, [rel], lambda r: (repo / r).read_bytes() if (repo / r).is_file() else None
    )


def _mint(repo: Path) -> tuple[str, str]:
    reply = sizing_intake._handler(
        {"name": "abs-path-ask", "source": "relayed", "sender": "peer", "relayed_text": _ASK,
         "em_brief": _BRIEF, "session_id": "s-1"},
        repo_root=repo,
    )
    assert reply["exit_code"] == 0, reply
    rel = reply["sizing_path"]
    return rel, (repo / rel).read_text(encoding="utf-8")


def test_generated_sizing_keeps_the_ask_and_passes_the_gate(repo: Path) -> None:
    rel, text = _mint(repo)
    doc = yaml.safe_load(text)
    assert doc["intent"] == _ASK
    assert doc["em_analysis"]["relayed_text"] == _ASK
    assert doc["em_analysis"]["em_brief"] == _BRIEF
    outcome = _gate(repo, rel, text)
    assert outcome.passed, outcome.diagnostics


def test_the_pre_fix_rendering_refuses_and_the_fixed_one_passes(repo: Path) -> None:
    _, text = _mint(repo)
    doc = yaml.safe_load(text)
    rel = "state/sizings/2026-01-01-before.yaml"
    before = _gate(repo, rel, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    assert not before.passed
    after = _gate(repo, rel, dump_sizing(doc))
    assert after.passed, after.diagnostics
    assert yaml.safe_load(dump_sizing(doc)) == doc


def test_a_non_ask_field_copy_is_cited_without_changing_the_value() -> None:
    doc = {"em_analysis": {"em_rationale": f"see {_PATH} for the repro"}, "register": {"rows": [{"source_text": _PATH}]}}
    rendered = dump_sizing(doc)
    assert yaml.safe_load(rendered) == doc
    assert all("abs-path-ok: verbatim ask quote" in ln for ln in rendered.split("\n") if _PATH in ln)


def test_authored_prose_without_the_marker_still_refuses(repo: Path) -> None:
    rel = "state/sizings/2026-01-01-authored.yaml"
    outcome = _gate(repo, rel, yaml.safe_dump({"em_analysis": {"note": f"look at {_PATH}"}}))
    assert not outcome.passed


def test_a_rewrite_restores_the_marker_only_on_paths_the_old_text_cited() -> None:
    old = dump_sizing({"em_analysis": {"relayed_text": f"at {_PATH}"}})
    other = "C" + ":" + "\\" + "Users" + "\\" + "other_dev" + "\\" + "x.txt"
    new = yaml.safe_dump({"em_analysis": {"relayed_text": f"at {_PATH}", "note": f"also {other}"}}, sort_keys=False)
    rewritten = recite_marked_paths(old, new)
    lines = {ln.split(":")[0].strip(): ln for ln in rewritten.split("\n") if ":" in ln}
    assert "abs-path-ok" in lines["relayed_text"]
    assert "abs-path-ok" not in lines["note"]
