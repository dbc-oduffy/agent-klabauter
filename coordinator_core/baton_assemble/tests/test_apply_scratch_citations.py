"""`baton_assemble.apply` names scratch files the handoff or spinoff it wrote cites,
as an advisory in `report["scratch_citations"]` that never moves the exit code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import baton_assemble as ba
from coordinator_core.baton_assemble import apply as ba_apply
from coordinator_core.test_baton_assemble import (
    _FAKE_OPERATOR_CONFIG,
    _REPO_AGENT_KLABAUTER_BIN,
    _init_repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_CITED = "scratch/evidence.txt"


@pytest.fixture(autouse=True)
def _stub_operator_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ba, "resolve_operator_config", lambda: dict(_FAKE_OPERATOR_CONFIG))
    monkeypatch.setattr(ba_apply, "_resolve_agent_klabauter_bin", lambda: _REPO_AGENT_KLABAUTER_BIN)


def _apply(monkeypatch, repo: Path, kind: str, *, cite: bool):
    """Run the real apply; `cite` adds a citation to what d1 wrote, before the commit step."""
    _init_repo(repo)
    (repo / "scratch").mkdir()
    (repo / _CITED).write_text("evidence\n", encoding="utf-8")
    real_execute = ba_apply._execute_directives

    def _execute_then_cite(*args, **kwargs):
        result = real_execute(*args, **kwargs)
        if cite:
            for written in (repo / "state" / "handoffs").rglob("*.md"):
                with written.open("a", encoding="utf-8") as handle:
                    handle.write(f"\nThe decision rests on `{_CITED}`.\n")
        return result

    monkeypatch.setattr(ba_apply, "_execute_directives", _execute_then_cite)
    return ba_apply.apply(
        kind, "cited-work", session_id="test-session", repo_root=repo, title="Cited work"
    )


@pytest.mark.parametrize("kind", ["handoff", "spinoff"])
def test_citation_is_reported_and_exit_code_is_unchanged(monkeypatch, tmp_path, capsys, kind):
    plain_code, plain = _apply(monkeypatch, tmp_path / "plain", kind, cite=False)
    capsys.readouterr()
    cited_code, cited = _apply(monkeypatch, tmp_path / "cited", kind, cite=True)

    assert plain_code == ba_apply.APPLY_EXIT_OK, plain
    assert cited_code == plain_code, cited
    assert plain["scratch_citations"] is None
    text = cited["scratch_citations"]
    assert _CITED in text
    assert "mkdir -p" in text and "cp " in text
    assert text in capsys.readouterr().err
    assert bool(cited.get("commit_withheld")) == bool(plain.get("commit_withheld"))
    assert bool(cited.get("commit_sha")) == bool(plain.get("commit_sha"))


def test_missing_artifact_gives_none(tmp_path):
    assert ba_apply._scratch_citation_advisory(tmp_path, "state/handoffs/absent.md") is None
    assert ba_apply._scratch_citation_advisory(tmp_path, "") is None
