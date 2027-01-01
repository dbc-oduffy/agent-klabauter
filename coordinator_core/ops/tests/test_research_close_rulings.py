"""research.close refuses a closing markdown output that relaxes or mis-cites a standing PM ruling, and flags (never refuses) deferral wording."""
from __future__ import annotations

from pathlib import Path

from coordinator_core.ops import research_close as rc
from coordinator_core.testing import git_setup
from coordinator_core.rulings import store
from coordinator_core.rulings.contract import Ruling

_RULING = Ruling(
    id="private-repo-no-relitigate",
    pm_turn="state/sizings/x.yaml R5",
    scope=("private",),
    text="This is a private repo; do not relitigate it.",
    recorded="2026-11-21",
)


def _scratch(tmp_path: Path, **files: str) -> tuple[Path, list[Path]]:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sources = []
    for name, body in files.items():
        path = scratch / name
        path.write_text(body, encoding="utf-8")
        sources.append(path)
    return scratch, sources


def _seeded(tmp_path: Path) -> None:
    assert store.append(tmp_path, _RULING).get("applied") == [_RULING.id]


def test_a_markdown_output_deferring_a_ruling_is_flagged_not_refused(tmp_path):
    _seeded(tmp_path)
    scratch, sources = _scratch(
        tmp_path, **{"synthesis.md": "Whether the private repo needs a licence is pending a PM ruling?\n"}
    )
    refused, flags = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert refused == []
    (flag,) = flags
    assert flag["file"] == "synthesis.md" and flag["line"] == 1
    assert flag["phrase"] and "private repo" in flag["text"]


def test_a_synthesis_quoting_an_open_questions_heading_is_not_refused(tmp_path):
    body = (
        "Findings follow.\n\n> Open questions for the PM\n> 1. which backend\n\n"
        "```\nOpen questions for the PM\n```\n\n"
        "The earlier document's Open Questions for the PM heading maps to DR-309.\n"
    )
    scratch, sources = _scratch(tmp_path, **{"synthesis.md": body})
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == ([], [])


def test_a_live_open_questions_ask_in_a_synthesis_is_flagged_not_refused(tmp_path):
    scratch, sources = _scratch(tmp_path, **{"synthesis.md": "Open questions for the PM: which backend wins.\n"})
    refused, flags = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert refused == []
    assert [f["file"] for f in flags] == ["synthesis.md"]


def test_a_nonexistent_lesson_citation_in_an_output_is_refused(tmp_path):
    scratch, sources = _scratch(tmp_path, **{"verdict.md": "See state/lessons/2026-99-99-missing.yaml for why.\n"})
    (refused,), flags = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert [d["kind"] for d in refused["defects"]] == ["missing_lesson"]
    assert flags == []


def test_clean_markdown_and_non_markdown_outputs_pass(tmp_path):
    _seeded(tmp_path)
    scratch, sources = _scratch(
        tmp_path,
        **{"synthesis.md": "The probe found three callers.\n", "claims.json": "Whether private is pending a PM ruling?"},
    )
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == ([], [])


def test_an_audit_row_reporting_unattributed_deviations_is_not_refused(tmp_path):
    row = (
        "| A-12 | Deviations 5 and 6 unattributed; candidates unconfirmed | present-with-pointer "
        "| Executive Summary para 2; Open Questions bullet 1; Conclusion low confidence |\n"
    )
    scratch, sources = _scratch(tmp_path, **{"coverage-audit.md": row})
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == ([], [])


def test_an_audit_file_with_a_real_open_question_hand_off_is_flagged(tmp_path):
    scratch, sources = _scratch(tmp_path, **{"coverage-audit.md": "An open question remains for the PM.\n"})
    refused, flags = rc._rulings_refusal(tmp_path, sources, scratch, None)
    assert refused == []
    assert [f["file"] for f in flags] == ["coverage-audit.md"]


def test_a_gate_that_raises_refuses_nothing(tmp_path, monkeypatch):
    from coordinator_core.ops.rulings import gate

    def boom(*a, **k):
        raise RuntimeError("register unreadable")

    monkeypatch.setattr(gate, "gate_text", boom)
    scratch, sources = _scratch(tmp_path, **{"out.md": "anything\n"})
    assert rc._rulings_refusal(tmp_path, sources, scratch, None) == ([], [])


def _git_repo(tmp_path: Path) -> Path:
    import subprocess

    nowin = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["add", "seed.txt"], ["commit", "-q", "-m", "seed"]):
        if args[0] == "add":
            (repo / "seed.txt").write_text("seed\n")
        git_setup.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=repo, capture_output=True, text=True, check=True, creationflags=nowin,
        )
    return repo


def _close(repo: Path, tmp_path: Path, synthesis: str) -> dict:
    import asyncio

    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    (scratch / "synthesis.md").write_text(synthesis, encoding="utf-8")
    params = {"scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic"}
    return asyncio.run(rc._handler(params, repo / ".git"))


def test_a_close_with_pm_deferral_wording_commits_and_carries_the_flag(tmp_path):
    repo = _git_repo(tmp_path)
    out = _close(repo, tmp_path, "Findings.\n\nPM to confirm whether we drop the gate.\n")
    assert out["exit_code"] == 0 and out["committed"] is True, out
    (flag,) = out["deferral_flags"]
    assert flag["file"] == "synthesis.md" and flag["line"] == 3
    assert "PM to confirm" in flag["phrase"] and "drop the gate" in flag["text"]
    import json

    import yaml

    trail = yaml.safe_load((repo / out["trail"]).read_text(encoding="utf-8"))
    assert trail["deferral_flags"] == [flag]
    assert json.dumps(flag["phrase"]) in (repo / out["trail"]).read_text(encoding="utf-8")


def test_a_close_without_deferral_wording_carries_no_flag_key(tmp_path):
    repo = _git_repo(tmp_path)
    out = _close(repo, tmp_path, "Findings: three callers.\n")
    assert out["exit_code"] == 0, out
    assert "deferral_flags" not in out
    assert "deferral_flags" not in (repo / out["trail"]).read_text(encoding="utf-8")


def test_a_false_citation_still_refuses_the_close_and_commits_nothing(tmp_path):
    repo = _git_repo(tmp_path)
    out = _close(
        repo, tmp_path,
        "PM to confirm whether we drop the gate.\nSee state/lessons/2026-99-99-missing.yaml for why.\n",
    )
    assert out["exit_code"] == 1 and out["committed"] is False, out
    assert out["rulings_refused"][0]["defects"]
    assert len(out["deferral_flags"]) == 1
    assert not (repo / "docs" / "research").exists()


def test_a_contradicted_ruling_still_refuses_the_close_and_commits_nothing(tmp_path):
    repo = _git_repo(tmp_path)
    _seeded(repo)
    out = _close(repo, tmp_path, f"contradicts: {_RULING.id}\n")
    assert out["exit_code"] == 1 and out["committed"] is False, out
    assert out["rulings_refused"][0]["file"] == "synthesis.md"
    assert not (repo / "docs" / "research").exists()


def test_a_close_commits_a_synthesis_attributing_negated_content_to_a_ruling(tmp_path):
    repo = _git_repo(tmp_path)
    _seeded(repo)
    out = _close(repo, tmp_path, f"{_RULING.id} says a private repo is never relitigated.\n")
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert "rulings_refused" not in out


def test_a_close_refuses_a_synthesis_attributing_and_then_rejecting_a_ruling(tmp_path):
    repo = _git_repo(tmp_path)
    _seeded(repo)
    out = _close(repo, tmp_path, f"{_RULING.id} says the repo is private, but we do not follow it.\n")
    assert out["exit_code"] == 1 and out["committed"] is False, out
    assert [r["file"] for r in out["rulings_refused"]] == ["synthesis.md"]


def test_a_close_gates_the_report_and_never_its_working_files(tmp_path, monkeypatch):
    import asyncio

    from coordinator_core.ops.rulings import gate

    repo = _git_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for name in ("synthesis.md", "A-inventory.md", "A-assessment.md"):
        (scratch / name).write_text(f"{name}: PM to confirm whether we drop the gate.\n", encoding="utf-8")
    real, gated = gate.gate_text, []

    def counted(text, *a, **k):
        gated.append(text.split(":")[0])
        return real(text, *a, **k)

    monkeypatch.setattr(gate, "gate_text", counted)
    params = {"scratch_dir": str(scratch), "tier": "corpus", "run_id": "r1", "topic_slug": "topic"}
    out = asyncio.run(rc._handler(params, repo / ".git"))
    assert out["exit_code"] == 0 and out["committed"] is True, out
    assert gated == ["synthesis.md"]
    assert [f["file"] for f in out["deferral_flags"]] == ["synthesis.md"]


def test_a_requested_output_is_gated_and_a_segment_report_is_too(tmp_path):
    scratch = tmp_path / "scratch"
    (scratch / "web").mkdir(parents=True)
    names = ("web/synthesis.md", "digest-cost.md", "plan.md", "notes.md")
    sources = [scratch / n for n in names]
    for p in sources:
        p.write_text("x\n", encoding="utf-8")
    kept = rc._acted_on(sources, scratch, ["plan.md"])
    assert [p.relative_to(scratch).as_posix() for p in kept] == ["web/synthesis.md", "digest-cost.md", "plan.md"]
