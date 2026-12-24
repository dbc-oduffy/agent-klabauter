"""research.close halts criterion_not_met while the sizing's register still owes rows."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import refusal_brief
from coordinator_core.testing import git_setup
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_REL = "state/sizings/x.yaml"
_HEAD = "size: S\nresearch:\n  class: corpus\nnote: keep\n"
_OPEN = "requirement_register:\n  rows:\n  - id: T18\n    surface: s\n    status: open\n"
_SETTLED = "requirement_register:\n  rows:\n  - id: T18\n    surface: s\n    status: met\n    wired: true\n"


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, check=True, creationflags=_NOWIN,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    (r / ".git" / "info" / "exclude").write_text(".coordinator-local/\n")
    (r / "seed.txt").write_text("seed\n")
    _git(r, "add", "seed.txt")
    _git(r, "commit", "-q", "-m", "seed")
    return r


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    s = tmp_path / "scratch"
    s.mkdir()
    (s / "synthesis.md").write_text("synthesis body\n")
    return s


def _sizing(repo: Path, register: str) -> Path:
    p = repo / _REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_HEAD + register, encoding="utf-8")
    return p


def _close(repo: Path, scratch: Path) -> dict:
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL,
    }
    return asyncio.run(_handler(params, repo / ".git"))


def _routes_to_research(sizing_text: str) -> bool:
    """The submit router's research-route choice for a sizing's text."""
    import yaml

    from coordinator_core.hooks.submit_engine_ask import _has_research_block

    return _has_research_block(yaml.safe_load(sizing_text))


def test_open_register_rows_halt_the_close_drop_the_block_and_commit_the_outputs(repo, scratch):
    p = _sizing(repo, _OPEN)
    assert _routes_to_research(p.read_text())
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and out["halted"] == "criterion_not_met", out
    assert out["committed"] is True and out["deliverable"] is False
    assert out["research_block_dropped"] is True
    assert [r["id"] for r in out["open_rows"]] == ["T18"]
    shown = refusal_brief.brief(out)
    assert "T18" in shown["fact"] and "met_by" in shown["next"] and "build" in shown["next"]
    assert shown["committed"] is True and shown["sha"] == out["sha"]
    assert out["next_action"]["op"] == "engine-ask refire" and _REL in out["next_action"]["fire"]
    assert "research:" not in p.read_text() and "note: keep" in p.read_text()
    committed = _git(repo, "show", f"HEAD:{_REL}")
    assert "research:" not in committed and "T18" in committed
    assert not _routes_to_research(committed) and not _routes_to_research(p.read_text())
    assert _git(repo, "status", "--porcelain", "--", _REL) == ""
    assert out["paths"] and _git(repo, "ls-files", out["trail"]) == out["trail"]
    assert _REL in _git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert f'sizing: "{_REL}"' in (repo / out["trail"]).read_text()
    assert _git(repo, "show", f"HEAD:{out['paths'][0]}") == "synthesis body"


def test_an_inconclusive_spike_with_open_rows_keeps_the_block(repo, scratch):
    p = _sizing(repo, _OPEN)
    params = {
        "scratch_dir": str(scratch), "tier": "spike", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL, "inconclusive": "evidence is split",
    }
    out = asyncio.run(_handler(params, repo / ".git"))
    assert out.get("research_block_dropped") is False, out
    assert "research:" in p.read_text() and _routes_to_research(_git(repo, "show", f"HEAD:{_REL}"))


def test_a_refused_commit_with_open_rows_leaves_the_sizing_byte_identical(repo, scratch, monkeypatch):
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops import research_close

    p = _sizing(repo, _OPEN)
    before = p.read_bytes()

    def refuse(*_a, **_k):
        raise CommitRefused("no")

    monkeypatch.setattr(research_close, "commit_paths", refuse)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    assert p.read_bytes() == before


def test_settled_register_still_closes_green_and_drops_the_block(repo, scratch):
    p = _sizing(repo, _SETTLED)
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert "halted" not in out and "open_rows" not in out
    assert "research:" not in p.read_text()


_ASKED = (
    "schema: sizing-object\nintent: find out\nestimate:\n  tshirt: S\n  provisional: true\nroute: research\n"
    "detents: []\nfork: null\nxl_exit: null\nstatus: sized\n"
    "premise:\n  provenance: not-applicable\n  evidence: fixture\n"
    "research:\n  value_class: corpus\n  appetite: small\n  sources: [web]\n  questions:\n  - why?\n"
)
_ROW = "  - id: {0}\n    source_text: s\n    anchor: a\n    surface: internal\n    status: open\n    claimed_by: []\n"


def _asked_sizing(repo: Path, *rows: str, mapped: str = "", extra: str = "") -> Path:
    p = repo / _REL
    p.parent.mkdir(parents=True, exist_ok=True)
    mapping = f"  question_requirements:\n  - question: 1\n    requirements: [{mapped}]\n" if mapped else ""
    register = "requirement_register:\n  sources:\n  - doc: d\n    ref: r\n  rows:\n" + "".join(map(_ROW.format, rows))
    p.write_text(_ASKED + mapping + extra + register, encoding="utf-8")
    return p


def _committed_rows(repo: Path) -> dict:
    import yaml

    doc = yaml.safe_load(_git(repo, "show", f"HEAD:{_REL}"))
    return {r["id"]: r for r in doc["requirement_register"]["rows"]}


@pytest.mark.parametrize(("rows", "mapped"), [(("R1",), ""), (("R1", "R2"), "R1, R2")])
def test_rows_the_research_answers_are_met_by_the_close_and_no_build_is_offered(repo, scratch, rows, mapped):
    p = _asked_sizing(repo, *rows, mapped=mapped, extra="writes:\n- docs/research/x.md\n")
    out = _close(repo, scratch)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert not {"halted", "next_action", "open_rows"} & set(out)
    for row in _committed_rows(repo).values():
        assert row["status"] == "met" and row["wired"] is True and row["met_by"] == ["r1"]
        ran = row["wired_evidence"]["command"].split()
        assert ran[0] == "git"
        _git(repo, *ran[1:])
    assert "research:" not in p.read_text(encoding="utf-8")
    before = _git(repo, "rev-list", "--count", "HEAD")
    again = _close(repo, scratch)
    assert again["exit_code"] == 0 and again["sha"] == out["sha"] and "next_action" not in again, again
    assert _git(repo, "rev-list", "--count", "HEAD") == before


@pytest.mark.parametrize(("rows", "mapped", "extra", "still_open"), [
    (("R1", "R2"), "R1", "", ["R2"]),
    (("R1", "R2"), "", "", ["R1", "R2"]),
    (("R1",), "", "writes:\n- src/a.py\n", ["R1"]),
    (("R1",), "", "acceptance_rows:\n- statement: s\n  writes: [src/a.py]\n  check: c\n", ["R1"]),
    (("R1",), "", "  then_build: true\n", ["R1"]),
])
def test_a_row_that_still_owes_a_build_keeps_the_halt_and_the_fire(repo, scratch, rows, mapped, extra, still_open):
    _asked_sizing(repo, *rows, mapped=mapped, extra=extra)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and out["halted"] == "criterion_not_met", out
    assert [r["id"] for r in out["open_rows"]] == still_open
    assert _REL in out["next_action"]["fire"]
    assert [i for i, r in _committed_rows(repo).items() if r["status"] == "open"] == still_open


@pytest.mark.parametrize(("rows", "mapped", "extra", "exit_code", "still_open"), [
    (("R1", "R2"), "R1", "", 0, []),
    (("R1", "R2"), "", "", 0, []),
    (("R1", "R2"), "R1", "writes:\n- src/a.py\n", 1, ["R1", "R2"]),
    (("R1", "R3", "R2"), "R1", "", 1, ["R3"]),
])
def test_an_unmapped_em_context_row_never_owes_a_build(repo, scratch, rows, mapped, extra, exit_code, still_open):
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER

    p = _asked_sizing(repo, *rows, mapped=mapped, extra=extra)
    text = p.read_text(encoding="utf-8").replace(
        "- id: R2\n    source_text: s\n", f'- id: R2\n    source_text: "{EM_CONTEXT_MARKER}\\ngloss"\n'
    )
    p.write_text(text, encoding="utf-8")
    out = _close(repo, scratch)
    assert out["exit_code"] == exit_code, out
    assert ("next_action" in out) is bool(still_open)
    assert [i for i, r in _committed_rows(repo).items() if r["status"] == "open"] == still_open


def test_a_design_conformance_row_under_the_em_marker_stays_open(repo, scratch):
    from coordinator_core.ops.dispatch_emit.design_conformance import ANCHOR_PREFIX
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER

    p = _asked_sizing(repo, "R1", "R2", mapped="R1")
    text = p.read_text(encoding="utf-8").replace(
        "- id: R2\n    source_text: s\n    anchor: a\n",
        f'- id: R2\n    source_text: "{EM_CONTEXT_MARKER}\\ngloss"\n    anchor: "{ANCHOR_PREFIX}x"\n',
    )
    p.write_text(text, encoding="utf-8")
    out = _close(repo, scratch)
    assert out["halted"] == "criterion_not_met", out
    assert [r["id"] for r in out["open_rows"]] == ["R2"]


def test_a_spike_verdict_close_settles_no_row(repo, scratch):
    _asked_sizing(repo, "R1")
    (scratch / "verdict.md").write_text(
        "---\ntitle: T\ncreated: 2026-12-04\nauthor: a\nmechanism: m\nverdict: viable\ngated_route: null\n---\n",
        encoding="utf-8",
    )
    params = {"scratch_dir": str(scratch), "tier": "spike", "run_id": "r1", "topic_slug": "topic", "sizing": _REL}
    out = asyncio.run(_handler(params, repo / ".git"))
    assert out["halted"] == "criterion_not_met", out
    assert _committed_rows(repo)["R1"]["status"] == "open"


def test_a_refused_commit_leaves_the_answered_rows_byte_identical(repo, scratch, monkeypatch):
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops import research_close

    p = _asked_sizing(repo, "R1")
    before = p.read_bytes()

    def refuse(*_a, **_k):
        raise CommitRefused("no")

    monkeypatch.setattr(research_close, "commit_paths", refuse)
    out = _close(repo, scratch)
    assert out["exit_code"] == 1 and "commit refused" in out["error"], out
    assert p.read_bytes() == before


def _cli(repo: Path, params: dict, cwd: Path) -> dict:
    """The close through ``python -m coordinator_core.invoke`` from outside the repo; the stdout JSON."""
    engine_root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(engine_root)}
    r = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "research.close", json.dumps(params),
         "--repo", str(repo), "--allow-unstamped-dispatch"],
        cwd=cwd, env=env, capture_output=True, text=True, creationflags=_NOWIN, timeout=300,
    )
    return json.loads(r.stdout)


def test_the_cli_names_the_landed_commit_and_the_open_row_not_a_missing_record(repo, scratch, tmp_path):
    _sizing(repo, _OPEN)
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic",
        "outputs": ["synthesis.md"], "sizing": _REL,
    }
    shown = _cli(repo, params, tmp_path)
    assert shown["refused"] == "criterion_not_met" and shown["committed"] is True, shown
    assert shown["sha"] == _git(repo, "rev-parse", "HEAD") and len(shown["sha"]) == 40
    assert "T18" in shown["fact"]
    assert "not written" not in json.dumps(shown) and "refusal-fact-missing" not in json.dumps(shown)


def test_a_reclose_after_the_halt_stays_halted_and_adds_no_commit(repo, scratch):
    _sizing(repo, _OPEN)
    first = _close(repo, scratch)
    before = int(_git(repo, "rev-list", "--count", "HEAD"))
    again = _close(repo, scratch)
    assert again["halted"] == "criterion_not_met" and again["exit_code"] == 1, again
    assert again["sha"] == first["sha"] and int(_git(repo, "rev-list", "--count", "HEAD")) == before
    assert again["next_action"] == first["next_action"] and again["open_rows"] == first["open_rows"]
