"""workflow.revise exit_criterion: updates bound sizing and plan frontmatter, and validates preconditions."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token

RUN = "ask-20261206T000000-ec1111"
REL = "state/sizings/2026-12-06-ec.yaml"
PLAN_REL = "docs/plans/2026-12-06-ec.md"


def _repo(tmp_path: Path, *, with_plan: bool = True, existing_ec: dict | None = None, bind_sizing: bool = True) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object",
        "intent": "build the op",
        "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    if with_plan:
        sizing["plan"] = PLAN_REL
        plan_text = (
            "---\n"
            "status: approved\n"
            f"sizing_object: {REL}\n"
            "prime_exit_criterion:\n"
            "  statement: old criterion\n"
            f"  derived_from: {REL}\n"
            "  falsifier:\n"
            "    how: pytest -q\n"
            "    expected_when_true: passes\n"
            "---\n"
            "# Plan body\n"
        )
        (tmp_path / PLAN_REL).write_text(plan_text, encoding="utf-8")
    if existing_ec is not None:
        sizing["exit_criterion"] = existing_ec
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    rl.start(tmp_path, RUN)
    if bind_sizing:
        rl.bind(tmp_path, RUN, REL, ask_text="build the op")
    return tmp_path


def test_revise_updates_bound_sizing_and_plan_prime_exit_criterion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing_ec = {
        "statement": "old criterion",
        "accepted": {"pm_quote": "go", "on": "2026-12-01", "mode": "pm"},
        "click_paths": [{"role": "user", "steps": ["open", "verify"]}],
    }
    root = _repo(tmp_path, with_plan=True, existing_ec=existing_ec)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)

    reply = rl._handler(
        {"run_id": RUN, "exit_criterion": "  updated criterion on tree  "},
        repo_root=root,
    )
    assert reply["ok"] is True
    assert reply["exit_criterion"] == "updated criterion on tree"
    assert "exit_criterion" in reply["applied"]

    sizing_doc = yaml.safe_load((root / REL).read_text(encoding="utf-8"))
    assert sizing_doc["exit_criterion"] == {
        "statement": "updated criterion on tree",
        "accepted": {"pm_quote": "go", "on": "2026-12-01", "mode": "pm"},
        "click_paths": [{"role": "user", "steps": ["open", "verify"]}],
    }

    plan_split = split_frontmatter((root / PLAN_REL).read_text(encoding="utf-8"))
    assert plan_split is not None
    plan_fm = yaml.safe_load(plan_split.fm_text)
    assert plan_fm["prime_exit_criterion"] == {
        "statement": "updated criterion on tree",
        "derived_from": REL,
        "falsifier": {"how": "pytest -q", "expected_when_true": "passes"},
    }
    assert plan_split.body_with_leading_newline == "\n# Plan body\n"


def test_revise_standalone_exit_criterion_creates_block_and_combines_with_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, with_plan=False, existing_ec=None)
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)

    reply = rl._handler(
        {"run_id": RUN, "exit_criterion": "created criterion", "verbatim": "also check edge case"},
        repo_root=root,
    )
    assert reply["ok"] is True
    assert reply["exit_criterion"] == "created criterion"
    assert "exit_criterion" in reply["applied"]
    assert reply["item"] is not None

    sizing_doc = yaml.safe_load((root / REL).read_text(encoding="utf-8"))
    assert sizing_doc["exit_criterion"]["statement"] == "created criterion"
    assert sizing_doc["exit_criterion"]["accepted"] is None


@pytest.mark.parametrize("bad", ["", "   ", "\n\t"])
def test_revise_refuses_blank_exit_criterion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    root = _repo(tmp_path, with_plan=True, existing_ec={"statement": "keep me", "accepted": None})
    monkeypatch.setattr(run_token, "is_live", lambda *_a, **_k: True)
    monkeypatch.setattr(rl, "_token_owner_witnessed", lambda *_a, **_k: True)

    reply = rl._handler({"run_id": RUN, "exit_criterion": bad}, repo_root=root)
    assert "error" in reply
    assert "non-blank" in reply["error"]
    assert yaml.safe_load((root / REL).read_text(encoding="utf-8"))["exit_criterion"]["statement"] == "keep me"


def test_revise_refuses_exit_criterion_on_unbound_or_held_run(tmp_path: Path) -> None:
    root = _repo(tmp_path, with_plan=False, bind_sizing=False)
    reply = rl._handler({"run_id": RUN, "exit_criterion": "new criterion"}, repo_root=root)
    assert "error" in reply
    assert "bound to a sizing" in reply["error"]

    held = rl._handler({"run_id": "ask-20261206T000000-held99", "exit_criterion": "new criterion"}, repo_root=root)
    assert "error" in held
    assert "emit it first" in held["error"]
