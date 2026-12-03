"""
coordinator_core.ops.tests.test_cascade_terminal_successor_continued — a handoff apply that
sets a predecessor `continued` and mints a same-`deliverable_id` successor must not have
that successor stamped shipped by `deliverable.cascade_terminal`.

Run (from repo root):
    python3 -m pytest coordinator_core/ops/tests/test_cascade_terminal_successor_continued.py -q
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

import coordinator_core.ops.cascade_terminal_op as op_mod
from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
from coordinator_core.ops.deliverable_cascade import cascade_terminal_sync
from coordinator_core.ops.tests.test_deliverable_cascade_kinds import _git

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SESSION_ID = "11111111-1111-1111-1111-111111111111"
_DID = "dlv-20261128-handoff-9882ae"
_PRED = "2026-12-03_pred.md"
_SUCC = "2026-12-03-continuation.md"


_TEMPLATE: list[Path] = []


@pytest.fixture(scope="module", autouse=True)
def _repo_template(tmp_path_factory):
    tpl = tmp_path_factory.mktemp("cascade-succ-tpl") / "repo"
    tpl.mkdir()
    _git(tpl, "init")
    _git(tpl, "config", "commit.gpgsign", "false")
    (tpl / "README.md").write_text("init\n", encoding="utf-8")
    _git(tpl, "add", "README.md")
    _git(tpl, "commit", "-m", "init")
    _TEMPLATE.append(tpl)
    yield
    _TEMPLATE.clear()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_TEMPLATE[0], repo, dirs_exist_ok=True)


@pytest.fixture(autouse=True)
def _caller_session(monkeypatch):
    monkeypatch.setenv("CLAUDE_SESSION_ID", _SESSION_ID)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)


def _write(repo: Path, name: str, extra: str) -> Path:
    path = repo / "state" / "handoffs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = (
        f'title: "{name}"\n'
        "created: 2026-12-03\n"
        "branch: work/test/2026-01-01\n"
        "status: open\n"
        "kind: session-handoff\n"
        "category: infra\n"
        'summary: "Work remains."\n'
        f'deliverable_id: "{_DID}"\n' + extra
    )
    path.write_text(f"---\n{fm}---\n\n# Handoff\n\nBody.\n", encoding="utf-8")
    return path


def _seed(tmp_path: Path, *, sibling: bool = False) -> tuple[Path, Path, Path, str]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    pred = _write(
        repo,
        _PRED,
        'predecessor: "none"\ndeployment_state: continued\n'
        f'continued_into: "state/handoffs/{_SUCC}"\n',
    )
    succ = _write(
        repo,
        _SUCC,
        f'predecessor: "state/handoffs/{_PRED}"\ndeployment_state: ready_to_fire\npickup_ready: true\n',
    )
    if sibling:
        _write(repo, "2026-12-03-sibling.md", 'predecessor: "none"\ndeployment_state: ready_to_fire\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"seed\n\nSession-Id: {_SESSION_ID}")
    return repo, pred, succ, _git(repo, "rev-parse", "HEAD").stdout.strip()


def _fm(path: Path, key: str):
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    return read_fm_field_unquoted(split.fm_text, key)


def _run_op(repo: Path, params: dict) -> dict:
    return asyncio.run(op_mod._handler(params, repo_root=repo / ".git"))


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("source_path", [f"state/handoffs/{_PRED}", "state/handoffs/unrelated-source.md"])
def test_op_leaves_successor_of_a_continued_predecessor_ready_to_fire(tmp_path, source_path):
    repo, _pred, succ, base = _seed(tmp_path)
    before = succ.read_text(encoding="utf-8")

    result = _run_op(
        repo,
        {"deliverable_id": _DID, "source_kind": "handoff", "source_path": source_path, "ship_sha": base},
    )

    assert succ.read_text(encoding="utf-8") == before
    assert _fm(succ, "deployment_state") == "ready_to_fire"
    assert _fm(succ, "shipped_in") is None
    assert result["by_kind"]["handoff"]["advanced"] == []
    assert _head(repo) == base


def test_library_sync_without_a_source_path_spares_the_successor(tmp_path):
    repo, _pred, succ, base = _seed(tmp_path)

    result = cascade_terminal_sync(
        {"deliverable_id": _DID, "source_kind": "handoff", "source_path": "", "ship_sha": base},
        repo_root=repo / ".git",
    )

    assert result["advanced"] == []
    assert _fm(succ, "deployment_state") == "ready_to_fire"
    assert _fm(succ, "shipped_in") is None


def test_op_still_closes_a_non_successor_sibling(tmp_path):
    repo, _pred, succ, base = _seed(tmp_path, sibling=True)
    sibling = repo / "state" / "handoffs" / "2026-12-03-sibling.md"

    result = _run_op(
        repo,
        {"deliverable_id": _DID, "source_kind": "handoff", "source_path": f"state/handoffs/{_PRED}", "ship_sha": base},
    )

    assert _fm(sibling, "deployment_state") == "shipped"
    assert _fm(succ, "deployment_state") == "ready_to_fire"
    assert [Path(e["path"]).name for e in result["by_kind"]["handoff"]["advanced"]] == [sibling.name]


def test_op_spares_the_live_head_of_a_multi_link_continued_chain(tmp_path):
    repo, _pred, succ, _base = _seed(tmp_path)
    mid = repo / "state" / "handoffs" / "2026-12-03-middle.md"
    _write(
        repo,
        mid.name,
        f'predecessor: "state/handoffs/{_PRED}"\ndeployment_state: continued\n'
        f'continued_into: "state/handoffs/{_SUCC}"\n',
    )
    succ_text = succ.read_text(encoding="utf-8").replace(
        f"state/handoffs/{_PRED}", f"state/handoffs/{mid.name}"
    )
    succ.write_text(succ_text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", f"chain\n\nSession-Id: {_SESSION_ID}")
    base = _head(repo)

    _run_op(
        repo,
        {"deliverable_id": _DID, "source_kind": "handoff", "source_path": f"state/handoffs/{_PRED}", "ship_sha": base},
    )

    assert _fm(succ, "deployment_state") == "ready_to_fire"
    assert _fm(succ, "shipped_in") is None
    assert _fm(mid, "deployment_state") == "continued"
