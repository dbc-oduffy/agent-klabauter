"""An ask that expands into a warp run is one lineage: review.prep and the host reverify leg attribute paths
printed under either id to the run under review, and an unrelated run's paths stay foreign."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.testing import git_setup
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.tests.conftest import stub_own_write_claims
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SESSION = "sess-lineage"
ASK = "ask-20261211T090000-aaaaaa"
WARP = "warp-2026-12-11-lineage-aaaaaa-20261211T100000-111111"
STRANGER = "ask-20261211T080000-bbbbbb"
PLAN = "docs/plans/p.md"
ASK_PATHS = ("pkg/store.py", "pkg/staged_fakes.py", "pkg/tests/test_reseal.py")
WARP_PATHS = ("pkg/accounting.py", "pkg/ledger.py", "pkg/tests/test_accounting.py")
STRANGER_PATH = "pkg/other.py"
LINES = 60
EDIT = "x_30 = 'EDITED'"


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], input=data, capture_output=True, check=True, **no_console_creationflags()
    ).stdout.decode().strip()


def _body(edit: bool = False) -> str:
    rows = [f"x_{i} = {i}" for i in range(1, LINES + 1)]
    if edit:
        rows[29] = EDIT
    return "\n".join(rows) + "\n"


def _declare(repo: Path, run_id: str, paths: list, doc: dict | None = None) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"review_declared_paths": paths, "rows": [{"writes": paths}]}), encoding="utf-8"
    )
    (rdir / "run.json").write_text(json.dumps(doc or {}), encoding="utf-8")
    return rdir


def _print(repo: Path, rdir: Path, paths) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", data=_body(edit=True).encode("utf-8"))
    (rdir / "write_prints.json").write_text(json.dumps({p: blob for p in paths}), encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    every = (*ASK_PATHS, *WARP_PATHS, STRANGER_PATH)
    for rel in every:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(_body().encode("utf-8"))
    (tmp_path / PLAN).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / PLAN).write_text("---\nplan_id: pln-test-1\n---\n\n# p\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    later = time.time() + 5
    for rel in every:
        (tmp_path / rel).write_bytes(_body(edit=True).encode("utf-8"))
        os.utime(tmp_path / rel, (later, later))
    ask_rec = _declare(tmp_path, ASK, list(ASK_PATHS))
    _print(tmp_path, ask_rec, ASK_PATHS)
    warp_rec = _declare(tmp_path, WARP, [*ASK_PATHS, *WARP_PATHS], {"resumed_from": ASK})
    _print(tmp_path, warp_rec, WARP_PATHS)
    stranger_rec = _declare(tmp_path, STRANGER, [STRANGER_PATH])
    _print(tmp_path, stranger_rec, [STRANGER_PATH])
    stub_own_write_claims(monkeypatch, SESSION)
    monkeypatch.setattr(wrd, "live_run_write_claims", lambda *a, **kw: {})
    records = [
        {"run_id": ASK, "session_id": SESSION, "minted_at": 0.0},
        {"run_id": STRANGER, "session_id": SESSION, "minted_at": 0.5},
        {"run_id": WARP, "session_id": SESSION, "minted_at": 1.0},
    ]
    monkeypatch.setattr(run_token, "held_records", lambda root: records)
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: True)
    monkeypatch.setattr(wrd, "_live_peer_run", lambda *a, **kw: True)
    return tmp_path


def _prep(repo: Path, run_id: str) -> dict:
    return rp._handler(
        {"run_id": run_id, "base": _git(repo, "rev-parse", "HEAD"), "worktree": True, "plan_path": PLAN,
         "session_id": SESSION},
        repo,
    )


def _attribution_problems(reply: dict, expected: list) -> list:
    """Every way a path's attribution fails: absent from the frozen set, dropped, or refused without a named owner."""
    problems = [f"missing: {p}" for p in expected if p not in (reply.get("reviewed_sha256") or {})]
    for entry in reply.get("shared_hunks") or []:
        if entry["outcome"] in ("dropped", "refused") and entry["path"] in expected:
            problems.append(f"{entry['outcome']}: {entry['path']} owner={entry['owner']!r}")
        if entry["outcome"] == "refused" and not entry["owner"]:
            problems.append(f"empty-owner refusal: {entry['path']}")
    return problems


def test_prep_for_the_warp_run_keeps_the_paths_printed_under_the_ask(repo: Path) -> None:
    reply = _prep(repo, WARP)

    assert reply["error"] is None, reply
    assert _attribution_problems(reply, [*ASK_PATHS, *WARP_PATHS]) == []


def test_prep_for_the_ask_run_keeps_its_own_paths_and_the_warp_runs_are_its_lineage(repo: Path) -> None:
    reply = _prep(repo, ASK)

    assert reply["error"] is None, reply
    assert _attribution_problems(reply, list(ASK_PATHS)) == []


def test_an_unrelated_run_is_not_in_the_lineage_and_its_path_never_joins_the_warp_review(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit.run_lineage import run_lineage_ids

    assert run_lineage_ids(repo, WARP) == {ASK, WARP}
    assert run_lineage_ids(repo, ASK) == {ASK, WARP}
    assert STRANGER not in run_lineage_ids(repo, WARP)
    reply = _prep(repo, WARP)
    assert STRANGER_PATH not in (reply.get("reviewed_sha256") or {})


def _reverify(repo: Path, monkeypatch: pytest.MonkeyPatch, run_key: str, run_id: str) -> dict:
    (repo / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    ops = repo / "ops"
    for rid in (ASK, WARP):
        (record_dir(repo, rid) / "manifest.json").write_text("{}", encoding="utf-8")
    inventory = {"inventories": [{"edited": ["module.py"], "owned": ["test_x.py"]}]}
    monkeypatch.setattr(headless, "_invoke_source", lambda *_a: inventory)
    monkeypatch.setattr(headless, "_check_run_base", lambda *_a: None)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a: ("a" * 40, None))
    monkeypatch.setattr(headless, "_run_pinned_test_leg", lambda *_a, **_k: (0, {
        "tests_run": 1, "status_after": "pass", "own_tree": {"at": "a" * 40}}))
    return headless._reverify_test_leg(
        {"run_key": run_key, "slice_prefixes": ["prep"], "base": "b" * 40, "verify_scope_targets": {}},
        str(repo), ops, 30, run_id=run_id,
    )


@pytest.mark.parametrize("run_key,run_id", [(ASK, WARP), (WARP, ASK)])
def test_reverify_accepts_an_inventory_keyed_by_either_lineage_id(repo, monkeypatch, run_key, run_id) -> None:
    result = _reverify(repo, monkeypatch, run_key, run_id)

    assert result["tests_run"] == 1, result
    assert "reverify_error" not in result or "different run" not in str(result["reverify_error"])


@pytest.mark.parametrize("run_id", [ASK, WARP])
def test_reverify_still_refuses_an_unrelated_inventory_key(repo, monkeypatch, run_id) -> None:
    result = _reverify(repo, monkeypatch, STRANGER, run_id)

    assert result["tests_run"] == 0
    assert "review inventory belongs to a different run" in result["reverify_error"]
