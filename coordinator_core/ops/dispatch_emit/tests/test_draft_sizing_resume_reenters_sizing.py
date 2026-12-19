"""A resumed `ask-` run on a draft sizing re-enters sizing; nothing else stops being refused."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_resume_build, op, sizing_fire
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused
from coordinator_core.ops.sizing_intake_contract import intake_record

ASK_RUN = "ask-20261218T205845-0260aa"
WARP_RUN = "warp-2026-12-18-draft-thing-20261218T205845-0260aa"
REL = "state/sizings/2026-12-18-draft-thing.yaml"
SETTLED_REL = "state/sizings/2026-12-18-settled-thing.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(op, "_resolve_plan_blitz_args", lambda *_a, **_k: {"mode": "stub"})
    draft = intake_record(name="draft-thing", turn={"text": "do the thing"}, today="2026-12-18")
    (tmp_path / REL).write_text(yaml.safe_dump(draft, sort_keys=False), encoding="utf-8")
    settled = {**draft, "status": "routed"}
    (tmp_path / SETTLED_REL).write_text(yaml.safe_dump(settled, sort_keys=False), encoding="utf-8")
    return tmp_path


def test_draft_sizing_ask_resume_reaches_the_size_stage_without_the_gate(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _gate_must_not_run(*_a, **_k):
        raise AssertionError("the fire gate ran for a draft sizing")

    monkeypatch.setattr(op, "_gate_sizing_at_emit", _gate_must_not_run)
    ask_sizing, resume = halt_resume_build._read_resume_inputs(repo, ASK_RUN, REL)
    assert resume is None
    assert ask_sizing == {"writes": [], "batons": [], "plan_blitz_args": {"mode": "stub"}}


def test_draft_sizing_status_is_still_not_fireable(repo: Path) -> None:
    assert "draft" not in sizing_fire._FIREABLE_STATUS


def test_non_ask_run_on_a_draft_sizing_is_still_refused(repo: Path) -> None:
    assert sizing_fire.ask_resume_needs_sizing(repo, REL, WARP_RUN) is False
    with pytest.raises(SizingFireRefused) as err:
        halt_resume_build._read_resume_inputs(repo, WARP_RUN, REL)
    assert "draft" in str(err.value)


def test_ask_run_on_a_settled_sizing_takes_the_gate(repo: Path) -> None:
    assert sizing_fire.ask_resume_needs_sizing(repo, SETTLED_REL, ASK_RUN) is False


def test_an_unreadable_sizing_is_not_a_size_stage_resume(repo: Path) -> None:
    assert sizing_fire.ask_resume_needs_sizing(repo, "state/sizings/absent.yaml", ASK_RUN) is False


def test_a_malformed_ask_id_is_not_a_size_stage_resume(repo: Path) -> None:
    assert sizing_fire.ask_resume_needs_sizing(repo, REL, "ask-junk") is False
