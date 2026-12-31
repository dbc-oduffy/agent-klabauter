"""unlanded_ask: a run whose linked sizing's work already landed settles complete and is never refired or reminded."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    REMIND,
    _now,
    _read,
    _refires,
    _run,
    _stamp,
    ended,
    gem,
    live,
    mail,
    repo,
)

pytestmark = pytest.mark.complete

ROUTED = "state/sizings/2026-11/2026-11-19-research-80c4ea.yaml"
RESEARCH = f"pipeline-research-{_stamp(_now() - 60, '7b0e69')}"
ASK_TEXT = "Research the thing.\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _real_git(root: Path) -> None:
    shutil.rmtree(root / ".git")
    _git(root, "init", "-q")
    _git(root, "commit", "-q", "--allow-empty", "-m", "base")


def _routed_sizing(root: Path) -> None:
    (root / ROUTED).parent.mkdir(parents=True, exist_ok=True)
    (root / ROUTED).write_text("status: routed\n", encoding="utf-8")
    scratch = root / "scratch" / "warp"
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / f"{RESEARCH}.workflow.mjs.emitted.json").write_text(json.dumps({"sizing": ROUTED}), encoding="utf-8")


def _research_close(root: Path, *, synthesis: bool = True) -> None:
    path = root / "docs" / "research" / ("2026-11-19-synthesis.md" if synthesis else "2026-11-19-notes.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("done\n", encoding="utf-8")
    _git(root, "add", "docs/research")
    _git(root, "commit", "-q", "-m", f"close: {RESEARCH}")


def _ask_dir(root: Path, run_id: str, text: str = ASK_TEXT) -> None:
    (root / "state" / "warp" / run_id / "ask.md").write_text(text, encoding="utf-8")


def _aliases(root: Path, now: float, *, routed_stage: str = "landed", alias_asks: bool = True) -> tuple:
    """Two null-sizing halted alias asks and the later routed ask whose ask.md is byte-identical to theirs."""
    first, second, routed = (f"ask-{_stamp(now - 9000 + i * 300, tail)}" for i, tail in enumerate(("8aba43", "790a30", "80c4ea")))
    for run in (first, second) if alias_asks else ():
        _run(root, run, now=now, stage="halted", sizing=None, marker={"status": "halted", "halted": "x"})
        _ask_dir(root, run)
    _run(root, routed, now=now, stage=routed_stage, sizing=ROUTED, marker=None if routed_stage == "landed" else {"status": "halted", "halted": "x"})
    _ask_dir(root, routed)
    return first, second, routed


def _settled(root: Path) -> dict:
    return json.loads((root / unlanded_ask.STATE_DIR / unlanded_ask._STATE_FILE).read_text(encoding="utf-8")).get("settled", {})


def test_both_alias_asks_whose_sizing_research_landed_report_complete_and_are_never_refired(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    _research_close(repo)
    first, second, _ = _aliases(repo, now)

    acts = unlanded_ask.tick(repo, now)
    unlanded_ask.new_landed_window()
    acts += unlanded_ask.tick(repo, now + 3600)

    assert sorted(a["run_id"] for a in acts if a["cause"] == "landed") == sorted([first, second])
    assert _refires(repo) == []
    assert _settled(repo)[first] == _settled(repo)[second] == "sizing-landed"
    assert not any("re-submit" in text for text in gem) and any("landed" in text and "no refire" in text for text in gem)


def test_an_alias_ask_whose_research_has_not_landed_is_still_told_to_resubmit(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    first, _, _ = _aliases(repo, now)

    acts = unlanded_ask.tick(repo, now)

    assert [(a["action"], a["run_id"]) for a in acts][:1] == [("message", first)] and _refires(repo) == []
    assert any("re-submit" in text for text in gem) and first not in _settled(repo)


def test_a_research_commit_without_a_synthesis_does_not_count_as_landed(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    _research_close(repo, synthesis=False)
    first, _, _ = _aliases(repo, now)

    unlanded_ask.tick(repo, now)

    assert first not in _settled(repo) and any("re-submit" in text for text in gem)


def test_a_sizing_shipped_trailer_settles_an_alias_ask(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"close: 1 path\n\nSizing-Shipped: {ROUTED} 3c806161788c82cbc4614e9ff149297dac46b754\n")
    first, _, _ = _aliases(repo, now)

    unlanded_ask.tick(repo, now)

    assert _settled(repo)[first] == "sizing-landed" and _refires(repo) == []


def test_a_routed_ask_whose_research_landed_is_settled_never_refired(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    _research_close(repo)
    _, _, routed = _aliases(repo, now, routed_stage="halted", alias_asks=False)

    acts = unlanded_ask.tick(repo, now)

    assert _settled(repo)[routed] == "sizing-landed"
    assert not any(a["action"] in ("refire", "gate-refire") for a in acts) and _refires(repo) == []


def test_a_routed_ask_whose_research_has_not_landed_is_still_refired(repo, gem, ended) -> None:
    now = _now()
    _real_git(repo)
    _routed_sizing(repo)
    _, _, routed = _aliases(repo, now, routed_stage="halted", alias_asks=False)

    acts = unlanded_ask.tick(repo, now)

    assert ("refire", routed) in [(a["action"], a["run_id"]) for a in acts] and _refires(repo) == [routed]


def test_a_due_no_sizing_reminder_stops_once_the_alias_sizing_has_landed(repo, gem, live) -> None:
    now = _now()
    live.add("sess-1")
    _real_git(repo)
    _routed_sizing(repo)
    first, _, _ = _aliases(repo, now)
    unlanded_ask.tick(repo, now)
    assert any("no readable sizing" in line for line in _read(repo, "sess-1"))
    _research_close(repo)

    unlanded_ask.tick(repo, now + REMIND + 120)

    lines = _read(repo, "sess-1")
    assert not any("Reminder" in line or "re-submit" in line for line in lines)
    assert any("landed" in line and "no refire" in line for line in lines)
    assert _settled(repo)[first] == "sizing-landed" and _refires(repo) == []
