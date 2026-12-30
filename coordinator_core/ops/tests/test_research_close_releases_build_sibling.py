"""research.close frees the build run held ``after`` the research run once the research block drops."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.research_build_split import RESEARCH_EVIDENCE_ROW_ID
from coordinator_core.ops.research_close import _handler

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SIZING = "state/sizings/x.yaml"
_TEXT = "size: S\nresearch:\n  class: corpus\nnote: keep\n"
_PARENT = "ask-p1"
_RESEARCH = "rr"
_BUILD = "rb"
_BUILD_SIZING = "state/sizings/build-slice.yaml"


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
    (r / "seed.txt").write_text("seed\n")
    p = r / _SIZING
    p.parent.mkdir(parents=True)
    p.write_bytes(_TEXT.encode("utf-8"))
    _git(r, "add", "seed.txt", _SIZING)
    _git(r, "commit", "-q", "-m", "seed")
    return r


def _split(repo: Path, research_status: str = contract.STATUS_RUNNING) -> None:
    parent = contract.ParentRecord(
        parent_id=_PARENT,
        runs=(
            contract.SiblingRun(_RESEARCH, "research", (), _SIZING, research_status),
            contract.SiblingRun(_BUILD, "build", (_RESEARCH,), _BUILD_SIZING, contract.STATUS_AFTER),
        ),
    )
    for rel, text in (
        (contract.parent_record_rel(_PARENT), json.dumps(parent.to_json())),
        (contract.status_rel(_RESEARCH), json.dumps({"status": research_status, "parent_id": _PARENT})),
        (contract.status_rel(_BUILD), json.dumps({"status": contract.STATUS_AFTER, "parent_id": _PARENT})),
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")


def _close(repo: Path, tmp_path: Path, run_id: str = _RESEARCH, **extra) -> dict:
    scratch = tmp_path / f"scratch-{run_id}"
    scratch.mkdir(exist_ok=True)
    (scratch / "final.md").write_text(f"body {run_id}\n")
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": run_id,
        "topic_slug": f"topic-{run_id}", "outputs": ["final.md"], "sizing": _SIZING,
    }
    params.update(extra)
    return asyncio.run(_handler(params, repo / ".git"))


def _trail_rel(slug: str) -> str:
    return f"docs/research/{slug}/{datetime.date.today().isoformat()}-{slug}/trail.yaml"


def test_close_with_sizing_releases_the_build_run(repo, tmp_path):
    _split(repo)
    out = _close(repo, tmp_path)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert out["released_runs"] == [_BUILD]
    status = json.loads((repo / contract.status_rel(_RESEARCH)).read_text())
    assert status["status"] == contract.STATUS_HALTED and status[contract.CLOSED_BY_KEY] == _trail_rel(f"topic-{_RESEARCH}")


_ASK = "ask-split-research"


def _split_ask(repo: Path, with_status: bool) -> None:
    """Parent record names the split ask id (not the pipeline-research run id), slicing ``_SIZING``."""
    parent = contract.ParentRecord(
        parent_id=_PARENT,
        runs=(
            contract.SiblingRun(_ASK, "research", (), _SIZING, contract.STATUS_READY),
            contract.SiblingRun(_BUILD, "build", (_ASK,), _BUILD_SIZING, contract.STATUS_AFTER),
        ),
    )
    texts = [
        (contract.parent_record_rel(_PARENT), parent.to_json()),
        (contract.status_rel(_BUILD), {"status": contract.STATUS_AFTER, "parent_id": _PARENT}),
    ]
    if with_status:
        texts.append((contract.status_rel(_ASK), {"status": contract.STATUS_RUNNING, "parent_id": _PARENT}))
    for rel, data in texts:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) + "\n", encoding="utf-8")


@pytest.mark.parametrize("run_id", ["pipeline-research-1", _ASK])
@pytest.mark.parametrize("with_status", [False, True])
def test_close_releases_the_split_ask_and_build(repo, tmp_path, with_status, run_id):
    _split_ask(repo, with_status)
    out = _close(repo, tmp_path, run_id=run_id)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert out["released_runs"] == [_BUILD]
    status = json.loads((repo / contract.status_rel(_ASK)).read_text())
    assert status["status"] == contract.STATUS_HALTED and status[contract.CLOSED_BY_KEY] == _trail_rel(f"topic-{run_id}")


def test_pipeline_run_with_no_matching_split_releases_nothing(repo, tmp_path):
    _split_ask(repo, True)
    other = repo / "state/sizings/other.yaml"
    other.write_bytes(_TEXT.encode("utf-8"))
    out = _close(repo, tmp_path, run_id="pipeline-research-2", sizing="state/sizings/other.yaml")
    assert out["exit_code"] == 0, out
    assert "released_runs" not in out
    status = json.loads((repo / contract.status_rel(_ASK)).read_text())
    assert status["status"] == contract.STATUS_RUNNING


def test_unsplit_research_run_releases_nothing(repo, tmp_path):
    out = _close(repo, tmp_path)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is True, out
    assert "released_runs" not in out


def test_refused_close_releases_nothing(repo, tmp_path):
    _split(repo)
    out = _close(repo, tmp_path, outputs=["missing.md"])
    assert out["exit_code"] == 1, out
    assert "released_runs" not in out
    status = json.loads((repo / contract.status_rel(_RESEARCH)).read_text())
    assert status["status"] == contract.STATUS_RUNNING


def test_partial_group_close_releases_nothing(repo, tmp_path):
    _split(repo)
    out = _close(repo, tmp_path, group_runs=[_RESEARCH, "other"])
    assert out["research_block_dropped"] is False and out["research_block"].startswith("kept"), out
    assert "released_runs" not in out
    status = json.loads((repo / contract.status_rel(_RESEARCH)).read_text())
    assert status["status"] == contract.STATUS_RUNNING


def test_close_without_sizing_releases_nothing(repo, tmp_path):
    _split(repo)
    out = _close(repo, tmp_path, sizing=None)
    assert out["exit_code"] == 0 and out["research_block_dropped"] is False, out
    assert "released_runs" not in out


def _reserved_split(repo, *, legacy=False, extra_row=False):
    _split_ask(repo, True)
    product = {"id": "R1", "source_text": "Implement and verify normal admission", "status": "open"}
    evidence = {"id": RESEARCH_EVIDENCE_ROW_ID, "source_text": "Answer the research question", "status": "open"}
    rows = [product] if legacy else [evidence]
    if extra_row:
        rows.append({**product, "id": "R2"})
    for sizing, run_id, register in ((_SIZING, _ASK, rows), (_BUILD_SIZING, _BUILD, [product])):
        doc = {
            "intent": "How does admission select the route?",
            "em_analysis": {"ask_parent": contract.ask_parent_marker(_PARENT, run_id)},
            "requirement_register": {"rows": register},
        }
        if run_id == _ASK:
            doc["research"] = {"value_class": "corpus", "questions": [doc["intent"]]}
        (repo / sizing).write_text(yaml.safe_dump(doc), encoding="utf-8")


def _answer_scratch(tmp_path, producer):
    scratch = tmp_path / f"scratch-{producer}"
    scratch.mkdir(exist_ok=True)
    (scratch / "synthesis.md").write_text(
        "## How does admission select the route?\n\n"
        "The split records the original child as the build predecessor.\n\n"
        "Evidence: outputs/final.md\n",
        encoding="utf-8",
    )


def _recover(repo, sha, trail, run_id=_ASK):
    return asyncio.run(_handler({
        "run_id": run_id, "sizing": _SIZING, "evidence": {"sha": sha, "trail": trail},
    }, repo / ".git"))


def _committed_trail(repo, *, producer, listed=True, ambiguous=False, answer=None,
                     output_contract=True, required="outputs/notes.md"):
    from coordinator_core.ops import _research_trail

    trail = _trail_rel("researched")
    output = str(Path(trail).with_name("synthesis.md").as_posix())
    notes = str(Path(trail).with_name("outputs").joinpath("notes.md").as_posix())
    (repo / trail).parent.mkdir(parents=True)
    text = "---\ntitle: Evidence\n---\n" + (answer if answer is not None else (
        "## How does admission select the route?\n\n"
        "The sibling record determines admission.\n\nEvidence: outputs/notes.md\n"
    ))
    (repo / output).write_text(text, encoding="utf-8")
    (repo / notes).parent.mkdir()
    (repo / notes).write_text("Observed: the child appears in the build's after list.\n", encoding="utf-8")
    trail_text = _research_trail.render(_research_trail.record(
        run_id=producer, sizing=_SIZING, value_class="corpus", tier="corpus",
        destination="repo", paths=[output, notes] if listed else [],
    ))
    if output_contract:
        trail_text += f"required_outputs: {json.dumps([required])}\n"
    (repo / trail).write_text(trail_text, encoding="utf-8")
    if ambiguous:
        path = repo / contract.status_rel(producer)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"status": "running", "parent_id": "foreign-family"}))
    _git(repo, "add", trail, output, notes, _SIZING)
    _git(repo, "commit", "-qm", f"research(evidence): close {producer}")
    return _git(repo, "rev-parse", "HEAD"), trail


def test_fresh_close_credits_reserved_child_and_keeps_build_obligation(repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_gate import _handler as ask_gate
    from coordinator_core.ops.dispatch_emit.run_close import release_view

    monkeypatch.chdir(repo)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    parent_sizing = "state/sizings/2026-11-30-split-gate.yaml"
    parent = {
        "schema": "sizing-object", "name": "split fixture", "intent": "Research and implement",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch",
        "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "Implement and verify normal admission", "accepted": None},
        "pm_verbatims": [{"turn": 0, "text": "Research the route, implement it, and test admission."}],
        "acceptance_rows": [{"statement": "Verify build admission", "writes": ["docs/a.md"],
                             "check": "python -m pytest tests/test_admission.py"}],
        "research": {"value_class": "corpus", "appetite": "small", "sources": ["web"],
                     "questions": ["How does admission select the route?"]},
        "requirement_register": {
            "sources": [{"doc": parent_sizing, "ref": "relayed"}],
            "rows": [{"id": "R1", "source_text": "Implement it", "anchor": "relayed",
                      "surface": "cli", "status": "open", "claimed_by": []}],
        },
    }
    (repo / "docs").mkdir()
    (repo / "docs" / "index.md").write_text("index\n", encoding="utf-8")
    _git(repo, "add", "docs/index.md")
    _git(repo, "commit", "-qm", "docs dir the declared write lands in")
    (repo / parent_sizing).write_text(yaml.safe_dump(parent), encoding="utf-8")
    parent_before = (repo / parent_sizing).read_bytes()
    reply = ask_gate({"sizing_path": parent_sizing, "writes": ["docs/a.md"]}, repo)
    assert reply["halt"]["kind"] == "research", reply
    split = reply["halt"]["split"]
    research, build = split["research"], split["build"]
    family_path = repo / contract.parent_record_rel(split["parent_id"])
    family_before = family_path.read_bytes()
    family = contract.ParentRecord.from_json(json.loads(family_before))
    build_path = repo / build["sizing"]
    build_before = build_path.read_bytes()
    status_path = repo / contract.status_rel(research["run_id"])
    status_before = status_path.read_bytes() if status_path.exists() else None
    credit_path = status_path.with_name("research-credit.json")
    assert build["after"] == [research["run_id"]]

    def recover(sha, trail):
        return asyncio.run(_handler({
            "run_id": research["run_id"], "sizing": research["sizing"],
            "evidence": {"sha": sha, "trail": trail},
        }, repo / ".git"))

    def assert_original_contracts():
        assert (repo / parent_sizing).read_bytes() == parent_before
        assert family_path.read_bytes() == family_before
        assert build_path.read_bytes() == build_before

    def assert_held(refusal, reason):
        assert refusal["exit_code"] == 1 and refusal["evidence_reason"] == reason, refusal
        assert "released_runs" not in refusal
        assert not credit_path.exists()
        assert (status_path.read_bytes() if status_path.exists() else None) == status_before
        statuses, view = release_view(repo, family)
        assert statuses[build["run_id"]] == contract.STATUS_AFTER and view["released"] == []
        assert_original_contracts()

    producer = "pipeline-research-1"
    missing = _close(repo, tmp_path, producer, sizing=research["sizing"],
                     outputs=["synthesis.md", "final.md"], require_outputs=["absent.md"])
    assert_held(missing, "missing_output")
    wrong_sha, wrong_trail = _committed_trail(repo, producer="pipeline-research-other")
    assert_held(recover(wrong_sha, wrong_trail), "wrong_family")

    scratch = tmp_path / f"scratch-{producer}"
    (scratch / "digest-admission.md").write_text(
        "## How does admission select the route?\n\n"
        "The split records the original child as the build predecessor.\n\n"
        "Evidence: outputs/digest-admission.md\n", encoding="utf-8",
    )
    out = _close(repo, tmp_path, producer, sizing=research["sizing"], tier="scouts",
                 value_class="corpus", outputs=None)
    assert out["exit_code"] == 0, out
    assert any(p.endswith("/outputs/digest-admission.md") for p in out["paths"])
    assert out["research_credit"]["run_id"] == research["run_id"]
    assert out["research_credit"]["producer"] == producer
    assert out["released_runs"] == [build["run_id"]]
    assert_original_contracts()
    persisted = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (credit_path, status_path)}
    replay = recover(out["sha"], out["trail"])
    assert replay["exit_code"] == 0 and replay["research_credit"] == out["research_credit"], replay
    assert replay["released_runs"] == [build["run_id"]]
    for path, (content, mtime) in persisted.items():
        assert path.read_bytes() == content
        assert path.stat().st_mtime_ns == mtime
    assert json.loads(credit_path.read_bytes()) == out["research_credit"]
    assert json.loads(status_path.read_bytes())[contract.CLOSED_BY_KEY] == out["trail"]
    assert_original_contracts()
    assert yaml.safe_load(build_before)["requirement_register"] == parent["requirement_register"]
    assert not (repo / contract.status_rel(producer)).exists()
    admission = ask_gate({"sizing_path": build["sizing"], "run_id": build["run_id"]}, repo)
    assert admission["arm"] == "s" and admission["halt"] is None, admission
    admitted = yaml.safe_load((repo / build["sizing"]).read_bytes())
    for key in ("pm_verbatims", "exit_criterion", "requirement_register", "acceptance_rows"):
        assert admitted[key] == parent[key]
    assert (repo / parent_sizing).read_bytes() == parent_before


def _scouts_close(repo, tmp_path, digests):
    _reserved_split(repo)
    path = repo / _SIZING
    sizing = yaml.safe_load(path.read_bytes())
    sizing["research"]["questions"] = ["G1: single-view ray-cast vs triangulation, grazing", "G2: lid-edge drift in mm"]
    path.write_text(yaml.safe_dump(sizing), encoding="utf-8")
    _git(repo, "add", _SIZING)
    _git(repo, "commit", "-qm", "questions")
    scratch = tmp_path / "scratch-pipeline-research-1"
    scratch.mkdir()
    for name, text in digests.items():
        (scratch / name).write_text(text, encoding="utf-8")
    return _close(repo, tmp_path, "pipeline-research-1", sizing=_SIZING, tier="scouts",
                  value_class="corpus", outputs=None)


def test_scouts_digests_answer_the_split_headings_whatever_they_title_themselves(repo, tmp_path):
    out = _scouts_close(repo, tmp_path, {
        "digest-g1-single-view-ray-cast-vs-triangulation-grazing.md":
            "# Scout one\n\nSingle-view lifting errs at grazing angles.\n\n## Sources\n\n- a paper\n",
        "digest-g2-lid-edge-drift-in-mm.md": "Lid edge moves about 1 mm.\n",
    })
    assert out["exit_code"] == 0, out
    run_dir = (repo / out["trail"]).parent
    text = (run_dir / "synthesis.md").read_text(encoding="utf-8")
    assert "## G1: single-view ray-cast vs triangulation, grazing\n" in text
    assert "### Scout one" in text and "#### Sources" in text
    assert "Evidence: outputs/digest-g2-lid-edge-drift-in-mm.md" in text
    assert (run_dir / "outputs" / "digest-g2-lid-edge-drift-in-mm.md").is_file()


def test_scouts_digest_missing_a_question_still_refuses(repo, tmp_path):
    out = _scouts_close(repo, tmp_path, {
        "digest-g1-single-view-ray-cast-vs-triangulation-grazing.md": "Only one answer.\n",
    })
    assert out["exit_code"] == 1 and out["evidence_reason"] == "missing_answer", out


@pytest.mark.parametrize("producer", [_ASK, "pipeline-research-1"])
def test_legacy_evidence_replays_from_commit_without_scratch(repo, producer):
    _reserved_split(repo, legacy=True)
    before = [(repo / rel).read_bytes() for rel in (_SIZING, _BUILD_SIZING)]
    sha, trail = _committed_trail(repo, producer=producer)
    first = _recover(repo, sha, trail)
    second = _recover(repo, sha, trail)
    assert first["exit_code"] == second["exit_code"] == 0, (first, second)
    assert first["released_runs"] == second["released_runs"] == [_BUILD]
    assert first["research_credit"] == second["research_credit"]
    assert first["research_credit"]["run_id"] == _ASK
    assert [(repo / rel).read_bytes() for rel in (_SIZING, _BUILD_SIZING)] == before
    assert _git(repo, "rev-parse", "HEAD") == sha


@pytest.mark.parametrize("reason", ["wrong_family", "stale_revision", "ambiguous_producer", "missing_output"])
def test_bad_evidence_keeps_build_held(repo, reason):
    _reserved_split(repo, legacy=True)
    sha, trail = _committed_trail(
        repo, producer="pipeline-research-1", listed=reason != "missing_output",
        ambiguous=reason == "ambiguous_producer",
    )
    if reason == "stale_revision":
        path = repo / _SIZING
        path.write_text(path.read_text().replace("select the route", "select the owner"), encoding="utf-8")
    out = _recover(repo, sha, trail, _BUILD if reason == "wrong_family" else _ASK)
    assert out["exit_code"] == 1 and out["evidence_reason"] == reason, out
    assert "released_runs" not in out
    status = json.loads((repo / contract.status_rel(_ASK)).read_text())
    assert contract.CLOSED_BY_KEY not in status


def test_other_open_row_still_blocks_split_release(repo):
    _reserved_split(repo, extra_row=True)
    sha, trail = _committed_trail(repo, producer=_ASK)
    out = _recover(repo, sha, trail)
    assert out["halted"] == "criterion_not_met", out
    assert [row["id"] for row in out["open_rows"]] == ["R2"]
    assert "released_runs" not in out
    assert out["committed"] is True and out["sha"] == sha
    assert "R2" in out["fact"]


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


def _assert_names_commit_and_row(shown, sha):
    assert shown["refused"] == "criterion_not_met" and shown["committed"] is True, shown
    assert shown["sha"] == sha and len(sha) == 40
    assert "R2" in shown["fact"]
    assert "not written" not in json.dumps(shown) and "refusal-fact-missing" not in json.dumps(shown)


def test_split_child_fresh_close_with_another_row_open_names_the_commit_and_the_row(repo, tmp_path):
    _reserved_split(repo, extra_row=True)
    _answer_scratch(tmp_path, _ASK)
    out = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert out["halted"] == "criterion_not_met" and out["committed"] is True, out
    assert out["sha"] == _git(repo, "rev-parse", "HEAD")
    assert [row["id"] for row in out["open_rows"]] == ["R2"] and "R2" in out["fact"]


def test_split_child_fresh_close_through_the_cli_names_the_commit_and_the_row(repo, tmp_path):
    _reserved_split(repo, extra_row=True)
    _answer_scratch(tmp_path, _ASK)
    scratch = tmp_path / f"scratch-{_ASK}"
    (scratch / "final.md").write_text("body\n")
    shown = _cli(repo, {
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": _ASK, "topic_slug": f"topic-{_ASK}",
        "outputs": ["synthesis.md", "final.md"], "sizing": _SIZING,
    }, tmp_path)
    _assert_names_commit_and_row(shown, _git(repo, "rev-parse", "HEAD"))


def test_split_child_replay_through_the_cli_names_the_commit_and_the_row(repo, tmp_path):
    _reserved_split(repo, extra_row=True)
    sha, trail = _committed_trail(repo, producer=_ASK)
    shown = _cli(repo, {"run_id": _ASK, "sizing": _SIZING, "evidence": {"sha": sha, "trail": trail}}, tmp_path)
    _assert_names_commit_and_row(shown, sha)


def test_reserved_run_cannot_close_with_an_unrelated_sizing(repo, tmp_path):
    _reserved_split(repo)
    other = "state/sizings/other.yaml"
    (repo / other).write_bytes(_TEXT.encode("utf-8"))
    status = repo / contract.status_rel(_ASK)
    before = status.read_bytes()
    head = _git(repo, "rev-parse", "HEAD")

    out = _close(repo, tmp_path, _ASK, sizing=other)
    assert out["evidence_reason"] == "wrong_family" and not out["committed"], out
    assert "released_runs" not in out
    assert _git(repo, "rev-parse", "HEAD") == head
    assert status.read_bytes() == before
    assert not status.with_name("research-credit.json").exists()


@pytest.mark.parametrize(("body", "reason"), [
    ("## How does admission select the route?\n", "missing_output"),
    ("## Answer\n\nUnrelated prose.\nEvidence: outputs/notes.md\n", "missing_answer"),
    ("## How does admission select the route?\n\nIt uses the sibling record.\n", "missing_citation"),
    ("## How does admission select the route?\n\nIt uses the sibling record.\n"
     "Evidence: outputs/unlisted.md\n", "missing_citation"),
])
def test_incomplete_research_answers_keep_build_held(repo, body, reason):
    _reserved_split(repo, legacy=True)
    sha, trail = _committed_trail(repo, producer=_ASK, answer=body)
    out = _recover(repo, sha, trail)
    assert out["evidence_reason"] == reason, out
    assert contract.CLOSED_BY_KEY not in json.loads((repo / contract.status_rel(_ASK)).read_text())


def test_replay_requires_every_sizing_question_to_have_an_answer(repo):
    _reserved_split(repo)
    path = repo / _SIZING
    sizing = yaml.safe_load(path.read_bytes())
    sizing["research"]["questions"].append("What conditions prevent admission?")
    path.write_text(yaml.safe_dump(sizing), encoding="utf-8")
    sha, trail = _committed_trail(repo, producer=_ASK)
    out = _recover(repo, sha, trail)
    assert out["evidence_reason"] == "missing_answer", out
    assert contract.CLOSED_BY_KEY not in json.loads((repo / contract.status_rel(_ASK)).read_text())


def test_unpinned_trail_cannot_omit_the_required_output_contract(repo):
    _reserved_split(repo, legacy=True)
    sha, trail = _committed_trail(repo, producer=_ASK, output_contract=False)
    out = _recover(repo, sha, trail)
    assert out["evidence_reason"] == "missing_output_contract", out
    assert contract.CLOSED_BY_KEY not in json.loads((repo / contract.status_rel(_ASK)).read_text())


@pytest.mark.parametrize(("answer", "reason"), [
    *[("## How does admission select the route?\n\n" + empty + "\n\nEvidence: outputs/final.md\n", "missing_output")
      for empty in ("1.", "<br>", "[](<https://example.org/a(b)>)", "![ ](diagram.png)", "&#32;", "<span hidden>private</span>")],
    ("## Unrelated\n\nA report about something else.\nEvidence: outputs/final.md\n", "missing_answer"),
    ("```markdown\n## How does admission select the route?\n\n"
     "Example only.\nEvidence: outputs/final.md\n```\n", "missing_answer"),
    ("## How does admission select the route?\n\n"
     "# Unrelated\n\nA report about something else.\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\nThe sibling record selects it.\n"
     "~~~markdown\nEvidence: outputs/final.md\n~~~\n", "missing_citation"),
    ("<!--\n## How does admission select the route?\n\n"
     "The sibling record selects it.\nEvidence: outputs/final.md\n-->\n", "missing_answer"),
    ("<!--\n## How does admission select the route?\n-->\n\n"
     "The sibling record selects it.\nEvidence: outputs/final.md\n", "missing_answer"),
    ("<div hidden>\n## How does admission select the route?\n</div>\n\n"
     "The sibling record selects it.\nEvidence: outputs/final.md\n", "missing_answer"),
    ("## How does admission select the route?\n\n"
     "<div hidden>\n\nThe sibling record selects it.\n\n</div>\n\n"
     "Evidence: outputs/final.md\n", "missing_output"),
    pytest.param(
        "## How does admission select the route?\n\n"
        "<!-- editor note --><div hidden>\n\nThe sibling record selects it.\n\n</div>\n\n"
        "Evidence: outputs/final.md\n", "missing_output", id="comment-before-hidden-answer",
    ),
    ("## How does admission select the route?\n\nThe sibling record selects it.\n\n"
     "<div hidden>\nEvidence: outputs/final.md\n</div>\n", "missing_citation"),
    ("## How does admission select the route?\n\n"
     "<!-- The sibling record selects it. -->\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "<!-- The sibling record selects it. -->\n* * *\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "[route]: outputs/final.md\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "[](outputs/final.md)\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "[route]:\n  <outputs/final.md>\n  \"Route notes\"\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "[route]:\n    outputs/final.md\n    \"Route notes\"\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "[\nroute\n]: outputs/final.md\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "- [route]: outputs/final.md\n\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\n"
     "<!--\n--> <!--\nThe sibling record selects it.\n-->\nEvidence: outputs/final.md\n", "missing_output"),
    ("## How does admission select the route?\n\nThe sibling record selects it.\n"
     "<!--\nEvidence: outputs/final.md\n-->\n", "missing_citation"),
    ("## How does admission select the route?\n\nThe sibling record selects it.\n"
     "Evidence: docs/research/foreign/2026-11-30-foreign/outputs/final.md\n", "missing_citation"),
])
def test_fresh_close_and_recovery_reject_the_same_invalid_answer(repo, tmp_path, answer, reason):
    _reserved_split(repo)
    _answer_scratch(tmp_path, _ASK)
    synthesis = tmp_path / f"scratch-{_ASK}" / "synthesis.md"
    synthesis.write_text(answer, encoding="utf-8")

    head = _git(repo, "rev-parse", "HEAD")
    fresh = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert not fresh["committed"] and fresh.get("evidence_reason") == reason, fresh
    assert _git(repo, "rev-parse", "HEAD") == head
    sha, trail = _committed_trail(repo, producer=_ASK, answer=answer.replace(
        "Evidence: outputs/final.md", "Evidence: outputs/notes.md",
    ))
    replay = _recover(repo, sha, trail)
    assert replay["evidence_reason"] == reason, replay
    status_path = repo / contract.status_rel(_ASK)
    assert not status_path.with_name("research-credit.json").exists()
    assert contract.CLOSED_BY_KEY not in json.loads(status_path.read_text())
    build_status = json.loads((repo / contract.status_rel(_BUILD)).read_text())
    assert build_status["status"] == contract.STATUS_AFTER


@pytest.mark.parametrize("answer", ["1. The route is local.", "`<br>`", "[回答](https://example.org/a(b))", "42"])
def test_visible_markdown_answer_content(answer):
    from coordinator_core.ops.research_close import _verify_answer

    _verify_answer(f"## Result\n\n{answer}\n\nEvidence: outputs/final.md\n", ("Result",), {"outputs/final.md"})


@pytest.mark.parametrize("cited,archive,ok", [
    ("outputs/root-tint-evidence.md", {"outputs/root-tint-evidence.md"}, True),
    ("root-tint-evidence.md", {"outputs/root-tint-evidence.md"}, True),
    ("outputs/missing.md", {"outputs/root-tint-evidence.md"}, False),
])
def test_citation_resolves_through_child_for(cited, archive, ok):
    from coordinator_core.ops.research_close import ResearchEvidenceRefused, _verify_answer

    body = f"## Result\n\nThe answer.\n\nEvidence: {cited}\n"
    if ok:
        _verify_answer(body, ("Result",), archive)
    else:
        with pytest.raises(ResearchEvidenceRefused):
            _verify_answer(body, ("Result",), archive)


@pytest.mark.parametrize("answer", ["The <em>measured</em> value was 3.", "<div>The study found a response.</div>",
                                    "<!-- editor\nnote --> A public sentence follows."])
def test_html_adjacent_answer_closes_and_recovers(repo, tmp_path, answer):
    _reserved_split(repo)
    _answer_scratch(tmp_path, _ASK)
    synthesis = tmp_path / f"scratch-{_ASK}" / "synthesis.md"
    synthesis.write_text("## How does admission select the route?\n\n"
                         f"{answer}\n\nEvidence: outputs/final.md\n", encoding="utf-8")
    fresh = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert fresh["exit_code"] == 0 and fresh["released_runs"] == [_BUILD], fresh
    assert _recover(repo, fresh["sha"], fresh["trail"])["research_credit"] == fresh["research_credit"]


def test_fresh_close_and_recovery_accept_visible_answer_with_inline_comments(repo, tmp_path):
    _reserved_split(repo)
    _answer_scratch(tmp_path, _ASK)
    synthesis = tmp_path / f"scratch-{_ASK}" / "synthesis.md"
    synthesis.write_text(
        "## How does admission select the route?\n\n"
        "<!-- No answer here -->\n---\nEvidence: outputs/final.md\n", encoding="utf-8",
    )
    rejected = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert rejected["evidence_reason"] == "missing_output" and not rejected["committed"], rejected
    synthesis.write_text(
        "## How does admission select the route?\n\n"
        "The [sibling record][route] <!-- editor note --> selects it.\n\n"
        "[route]: outputs/final.md\n\n"
        "```html\n<!--\n```\n\n"
        "    <!--\n\n"
        "Evidence: outputs/final.md <!-- supporting file -->\n",
        encoding="utf-8",
    )

    fresh = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert fresh["exit_code"] == 0 and fresh["released_runs"] == [_BUILD], fresh
    repeat = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert repeat["research_credit"] == fresh["research_credit"], repeat
    extra = synthesis.with_name("extra.md")
    extra.write_text("Additional notes\n", encoding="utf-8")
    extended = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md", extra.name])
    assert extended["evidence_reason"] == "conflicting_credit" and not extended["committed"], extended
    assert not (repo / fresh["run_dir"] / "outputs" / extra.name).exists()
    assert _git(repo, "rev-parse", "HEAD") == fresh["sha"]
    replay = _recover(repo, fresh["sha"], fresh["trail"])
    assert replay["exit_code"] == 0 and replay["research_credit"] == fresh["research_credit"], replay
    synthesis.write_text(
        "## How does admission select the route?\n\n"
        "The sibling record determines it.\nEvidence: outputs/final.md\n", encoding="utf-8",
    )
    changed = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"])
    assert changed["evidence_reason"] == "conflicting_credit" and not changed["committed"], changed
    assert _git(repo, "rev-parse", "HEAD") == fresh["sha"]


def test_replay_cannot_skip_required_archived_outputs(repo, tmp_path):
    _reserved_split(repo)
    _answer_scratch(tmp_path, _ASK)
    refused = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"],
                     require_outputs=["required.md"])
    assert refused["exit_code"] == 1 and not refused["committed"], refused
    assert refused["evidence_reason"] == "missing_output", refused
    (tmp_path / f"scratch-{_ASK}" / "required.md").write_text("Required notes\n", encoding="utf-8")
    refused = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md"],
                     require_outputs=["required.md"])
    assert not refused["committed"] and refused["evidence_reason"] == "missing_output", refused
    sha, trail = _committed_trail(repo, producer="pipeline-research-1", required="outputs/required.md")
    replay = _recover(repo, sha, trail)
    assert replay["evidence_reason"] == "missing_output", replay
    assert contract.CLOSED_BY_KEY not in json.loads((repo / contract.status_rel(_ASK)).read_text())
    accepted = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "final.md", "required.md"],
                      require_outputs=["required.md"])
    assert accepted["exit_code"] == 0, accepted
    assert _recover(repo, accepted["sha"], accepted["trail"])["research_credit"] == accepted["research_credit"]


def test_concurrent_retry_recovers_credit_after_release_interruption(repo, monkeypatch):
    from coordinator_core.session import claimed_write

    _reserved_split(repo, legacy=True)
    sha, trail = _committed_trail(repo, producer=_ASK)
    releasing, interrupt = Event(), Event()
    write = claimed_write.replace_text
    status_path = repo / contract.status_rel(_ASK)
    credit_path = status_path.with_name("research-credit.json")

    def fail_release(path, text, *args, **kwargs):
        if path == status_path:
            releasing.set()
            assert interrupt.wait(3)
            raise OSError("interrupted status write")
        return write(path, text, *args, **kwargs)

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as mp:
        mp.setattr(claimed_write, "replace_text", fail_release)
        first = pool.submit(_recover, repo, sha, trail)
        try:
            assert releasing.wait(3), first.result()
            saved_credit = credit_path.stat().st_mtime_ns
            assert json.loads(credit_path.read_text())["run_id"] == _ASK
            concurrent = _recover(repo, sha, trail)
            assert concurrent["evidence_reason"] == "credit_busy", concurrent
        finally:
            interrupt.set()
        assert first.result()["evidence_reason"] == "release_interrupted"
    assert contract.CLOSED_BY_KEY not in json.loads(status_path.read_text())
    recovered = _recover(repo, sha, trail)
    assert recovered["exit_code"] == 0 and recovered["released_runs"] == [_BUILD], recovered
    assert json.loads(status_path.read_text())[contract.CLOSED_BY_KEY] == trail
    assert credit_path.stat().st_mtime_ns == saved_credit


def _nested_scratch(tmp_path, cited, nested_name="fit-inputs.md"):
    scratch = tmp_path / f"scratch-{_ASK}"
    (scratch / "outputs").mkdir(parents=True, exist_ok=True)
    (scratch / "outputs" / nested_name).write_text("Fit inputs\n", encoding="utf-8")
    (scratch / "synthesis.md").write_text(
        "## How does admission select the route?\n\nThe route is local.\n\n"
        f"Evidence: {cited}\n", encoding="utf-8",
    )
    return scratch


def _close_default(repo, scratch):
    return asyncio.run(_handler({
        "scratch_dir": str(scratch), "tier": "corpus", "run_id": _ASK,
        "topic_slug": f"topic-{_ASK}", "sizing": _SIZING,
    }, repo / ".git"))


def test_default_close_archives_and_resolves_citation_to_scratch_outputs_file(repo, tmp_path):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, "outputs/fit-inputs.md")
    closed = _close_default(repo, scratch)
    assert closed["exit_code"] == 0 and closed["released_runs"] == [_BUILD], closed
    assert (repo / closed["run_dir"] / "outputs" / "fit-inputs.md").is_file()


def test_default_close_still_refuses_citation_absent_from_root_and_outputs(repo, tmp_path):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, "outputs/absent.md")
    refused = _close_default(repo, scratch)
    assert refused["exit_code"] == 1 and not refused["committed"], refused
    assert refused["evidence_reason"] == "missing_citation", refused


@pytest.mark.parametrize("cited", [
    "outputs/fit-inputs.md, outputs/more.md",
    "fit-inputs.md,more.md",
])
def test_default_close_accepts_several_paths_on_one_evidence_line(repo, tmp_path, cited):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, cited)
    (scratch / "outputs" / "more.md").write_text("More\n", encoding="utf-8")
    closed = _close_default(repo, scratch)
    assert closed["exit_code"] == 0 and closed["committed"] and closed["released_runs"] == [_BUILD], closed


def test_recovery_accepts_several_paths_on_one_evidence_line(repo):
    _reserved_split(repo)
    sha, trail = _committed_trail(repo, producer=_ASK, answer=(
        "## How does admission select the route?\n\nThe sibling record decides.\n\n"
        "Evidence: outputs/notes.md, notes.md\n"
    ))
    replay = _recover(repo, sha, trail)
    assert replay["exit_code"] == 0 and replay["released_runs"] == [_BUILD], replay


@pytest.mark.parametrize("cited", [
    "outputs/fit-inputs.md, outputs/absent.md",
    "outputs/fit-inputs.md,",
])
def test_one_bad_path_on_an_evidence_line_refuses_naming_section_and_line(repo, tmp_path, cited):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, cited)
    head = _git(repo, "rev-parse", "HEAD")
    refused = _close_default(repo, scratch)
    assert refused["exit_code"] == 1 and not refused["committed"], refused
    assert refused["evidence_reason"] == "missing_citation", refused
    assert "`## How does admission select the route?`" in refused["error"], refused
    assert f"`Evidence: {cited}`" in refused["error"], refused
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_section_with_no_evidence_line_is_refused_naming_the_section(repo, tmp_path):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, "outputs/fit-inputs.md")
    (scratch / "synthesis.md").write_text(
        "## How does admission select the route?\n\nThe route is local.\n", encoding="utf-8",
    )
    refused = _close_default(repo, scratch)
    assert refused["evidence_reason"] == "missing_citation", refused
    assert "`## How does admission select the route?` has no `Evidence:` line" in refused["error"], refused


def test_recovery_citation_refusal_names_section_and_line(repo):
    _reserved_split(repo)
    sha, trail = _committed_trail(repo, producer=_ASK, answer=(
        "## How does admission select the route?\n\nThe sibling record decides.\n\n"
        "Evidence: outputs/unlisted.md\n"
    ))
    replay = _recover(repo, sha, trail)
    assert replay["evidence_reason"] == "missing_citation", replay
    assert "`## How does admission select the route?`" in replay["error"], replay
    assert "`Evidence: outputs/unlisted.md`" in replay["error"], replay


def test_a_cited_name_containing_the_separator_still_resolves():
    from coordinator_core.ops.research_close import _verify_answer

    _verify_answer("## Result\n\nThe answer.\n\nEvidence: outputs/a, b.md\n", ("Result",), {"outputs/a, b.md"})


def test_explicit_outputs_path_escaping_scratch_is_still_refused(repo, tmp_path):
    _reserved_split(repo)
    scratch = _nested_scratch(tmp_path, "outputs/fit-inputs.md")
    (tmp_path / "outside.md").write_text("x\n", encoding="utf-8")
    refused = _close(repo, tmp_path, _ASK, outputs=["synthesis.md", "../outside.md"])
    assert refused["exit_code"] == 1 and not refused["committed"], refused


_QUESTION = "How does admission select the route?"


def _gate_split(repo, monkeypatch) -> dict:
    """A real ask_gate research/build split; returns the gate's `split` (research, build, parent_id)."""
    from coordinator_core.ops.dispatch_emit.ask_gate import _handler as ask_gate

    monkeypatch.chdir(repo)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    parent_sizing = "state/sizings/2026-11-30-split-gate.yaml"
    parent = {
        "schema": "sizing-object", "name": "split fixture", "intent": "Research and implement",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch",
        "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": "dlv-fixture-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "Implement and verify normal admission", "accepted": None},
        "research": {"value_class": "corpus", "appetite": "small", "sources": ["web"], "questions": [_QUESTION]},
    }
    (repo / "docs").mkdir()
    (repo / "docs" / "index.md").write_text("index\n", encoding="utf-8")
    _git(repo, "add", "docs/index.md")
    _git(repo, "commit", "-qm", "docs dir")
    (repo / parent_sizing).write_text(yaml.safe_dump(parent), encoding="utf-8")
    reply = ask_gate({"sizing_path": parent_sizing, "writes": ["docs/a.md"]}, repo)
    assert reply["halt"]["kind"] == "research", reply
    return reply["halt"]["split"]


def _drop_block(repo, split) -> None:
    from coordinator_core.ops._research_sizing import drop_research_block

    assert drop_research_block(repo, split["research"]["sizing"]) is not None


def _close_split(repo, tmp_path, split, answer="The route is local.", **extra):
    run_id = split["research"]["run_id"]
    scratch = tmp_path / f"scratch-{run_id}"
    scratch.mkdir(exist_ok=True)
    (scratch / "final.md").write_text("body\n", encoding="utf-8")
    (scratch / "synthesis.md").write_text(
        f"## {_QUESTION}\n\n{answer}\n\nEvidence: outputs/final.md\n", encoding="utf-8",
    )
    params = {
        "scratch_dir": str(scratch), "tier": "corpus", "value_class": "corpus", "run_id": run_id,
        "topic_slug": "dropped", "outputs": ["synthesis.md", "final.md"], "sizing": split["research"]["sizing"],
    }
    params.update(extra)
    return asyncio.run(_handler(params, repo / ".git"))


def test_dropped_block_closes_releases_and_replays(repo, tmp_path, monkeypatch):
    split = _gate_split(repo, monkeypatch)
    _drop_block(repo, split)
    out = _close_split(repo, tmp_path, split)
    assert out["exit_code"] == 0, out
    assert out["released_runs"] == [split["build"]["run_id"]]
    assert out["research_credit"]["run_id"] == split["research"]["run_id"]
    replay = asyncio.run(_handler({
        "run_id": split["research"]["run_id"], "sizing": split["research"]["sizing"],
        "evidence": {"sha": out["sha"], "trail": out["trail"]},
    }, repo / ".git"))
    assert replay["exit_code"] == 0 and replay["research_credit"] == out["research_credit"], replay
    assert replay["released_runs"] == [split["build"]["run_id"]]


def test_dropped_block_missing_answer_keeps_build_held(repo, tmp_path, monkeypatch):
    split = _gate_split(repo, monkeypatch)
    _drop_block(repo, split)
    scratch = tmp_path / "scratch-noanswer"
    scratch.mkdir()
    (scratch / "final.md").write_text("body\n", encoding="utf-8")
    (scratch / "synthesis.md").write_text("## Some other heading\n\nText.\n\nEvidence: outputs/final.md\n",
                                          encoding="utf-8")
    out = asyncio.run(_handler({
        "scratch_dir": str(scratch), "tier": "corpus", "value_class": "corpus",
        "run_id": split["research"]["run_id"], "topic_slug": "dropped",
        "outputs": ["synthesis.md", "final.md"], "sizing": split["research"]["sizing"],
    }, repo / ".git"))
    assert out["exit_code"] == 1 and out["evidence_reason"] == "missing_answer", out
    assert "released_runs" not in out


def test_dropped_block_with_rewritten_criterion_refuses_stale_revision(repo, tmp_path, monkeypatch):
    split = _gate_split(repo, monkeypatch)
    _drop_block(repo, split)
    path = repo / split["research"]["sizing"]
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["exit_criterion"]["statement"] = "something else"
    doc["requirement_register"]["rows"][0]["source_text"] = "something else"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    out = _close_split(repo, tmp_path, split)
    assert out["exit_code"] == 1 and out["evidence_reason"] == "stale_revision", out
    assert "released_runs" not in out


@pytest.mark.parametrize("block", ["not a mapping", {"value_class": "spike", "questions": [_QUESTION]}])
def test_malformed_or_reclassed_block_still_refuses_stale_revision(repo, tmp_path, monkeypatch, block):
    split = _gate_split(repo, monkeypatch)
    path = repo / split["research"]["sizing"]
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["research"] = block
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    out = _close_split(repo, tmp_path, split)
    assert out["exit_code"] == 1 and out["evidence_reason"] == "stale_revision", out
    assert "released_runs" not in out


def test_research_from_criterion_inverts_the_split_criterion():
    from coordinator_core.ops.dispatch_emit.research_build_split import (
        _research_evidence_criterion, research_from_criterion,
    )

    for block, expect in (
        ({"value_class": "corpus", "questions": ["a?", "b, c"]}, ["a?", "b, c"]),
        ({"value_class": "spike"}, ["Research answer"]),
    ):
        got = research_from_criterion(_research_evidence_criterion(block))
        assert got is not None and got["questions"] == expect
        assert (got["value_class"] == "spike") == (block["value_class"] == "spike")
    assert research_from_criterion("done") is None
    assert research_from_criterion(None) is None
