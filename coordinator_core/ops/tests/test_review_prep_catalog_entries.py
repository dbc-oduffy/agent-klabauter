"""review.prep freezes only the run's own op-catalog entries and drops its lineage's withheld paths."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.contract.emit_op_catalog import render_contracts
from coordinator_core.testing import git_setup
from coordinator_core.contract.landing_render import GENERATED
from coordinator_core.ops import review_prep as rp
from coordinator_core.ops import warp_run_deliverable
from coordinator_core.ops.dispatch_emit import clean_overlay_verify, land_run, run_token, run_withhold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.session import claim_index, liveness
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261222T100000-aaaaaa"
PRED = "ask-20261222T090000-pppppp"
PEER = "ask-20261222T100001-bbbbbb"
SESSION = "sess-own"
CATALOG, MCP, DOC = GENERATED
OTHER = "pkg/other.py"
OWN_MODULE = "coordinator_core/ops/a_mine.py"
PEER_MODULE = "coordinator_core/ops/b_peer.py"
_KEYS = ("op-catalog.json", "mcp-tools.json", "op-catalog.md")


class _Found(dict):
    recorded_kind = None


def _git(repo: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), *args], input=data, capture_output=True, check=True, **no_console_creationflags()
    ).stdout.decode().strip()


def _op(name: str, doc: str) -> dict:
    return {
        "name": name, "description": doc, "summary": doc, "op_class": "mutating", "timeout_s": 30.0,
        "module": "coordinator_core.ops." + name.replace(".", "_"),
        "params_schema": {"type": "object", "properties": {"name": {"type": "string"}}},
    }


def _files(mine: str, peer: str) -> dict:
    rendered = render_contracts([_op("a.mine", mine), _op("b.peer", peer)])
    return {path: rendered[key].encode("utf-8") for path, key in zip(GENERATED, _KEYS)}


def _write(repo: Path, rel: str, data: bytes) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_bytes(data)


def _record(repo: Path, run_id: str, *, written=(), declared=(), doc: dict | None = None) -> Path:
    rdir = record_dir(repo, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(
        json.dumps({"review_declared_paths": list(declared), "rows": [{"writes": list(declared)}]}), encoding="utf-8"
    )
    (rdir / "run.json").write_text(json.dumps(doc or {}), encoding="utf-8")
    prints = {p: _git(repo, "hash-object", "-w", "--stdin", data=(repo / p).read_bytes()) for p in written}
    if prints:
        (rdir / "write_prints.json").write_text(json.dumps(prints), encoding="utf-8")
    return rdir


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel, data in {
        **_files("old mine", "old peer"),
        OWN_MODULE: b"A = 1\n",
        PEER_MODULE: b"B = 1\n",
        OTHER: b"x = 1\n",
        "docs/plans/p.md": b"---\nplan_id: pln-test-1\n---\n\n# p\n",
    }.items():
        _write(tmp_path, rel, data)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    _write(tmp_path, OWN_MODULE, b"A = 2\n")
    _write(tmp_path, OTHER, b"x = 2\n")
    monkeypatch.setattr(claim_index, "lookup", lambda paths, **kw: _Found({p: [] for p in paths}))
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: False)
    monkeypatch.setattr(liveness, "session_abandoned", lambda sid, cwd=None: False)
    monkeypatch.setattr(warp_run_deliverable, "live_run_write_claims", lambda *a, **kw: {})
    monkeypatch.setattr(run_token, "is_live", lambda root, rid: rid == PEER)
    return tmp_path


def _regenerate(repo: Path, mine: str, peer: str) -> None:
    for rel, data in _files(mine, peer).items():
        _write(repo, rel, data)


def _own_run(repo: Path, *, declared, written=(OWN_MODULE, OTHER), doc: dict | None = None) -> None:
    _record(repo, RUN, written=written, declared=declared, doc=doc)


def _peer_run(repo: Path) -> None:
    _write(repo, PEER_MODULE, b"B = 2\n")
    _record(repo, PEER, written=[PEER_MODULE], declared=[PEER_MODULE])


def _prep(repo: Path) -> dict:
    reply = rp._handler(
        {
            "run_id": RUN, "base": _git(repo, "rev-parse", "HEAD"), "worktree": True,
            "plan_path": "docs/plans/p.md", "session_id": SESSION,
        },
        repo,
    )
    assert not reply.get("error"), reply
    return reply


def _sliced(reply: dict) -> set:
    return {path for part in reply["slices"] for path in part["files"]}


def _frozen(repo: Path, reply: dict) -> str:
    return (repo / reply["whole_diff_path"]).read_text(encoding="utf-8")


def _withhold(repo: Path, run_id: str, path: str) -> None:
    run_withhold.record(record_dir(repo, run_id), [{"path": path, "reason": "not ours"}], "2026-12-22T00:00:00Z")


def test_an_inherited_withhold_leaves_the_path_out_and_a_release_brings_it_back(repo: Path) -> None:
    _record(repo, PRED)
    _withhold(repo, PRED, OTHER)
    _own_run(repo, declared=[OWN_MODULE, OTHER], doc={"resumed_from": PRED})

    reply = _prep(repo)
    assert _sliced(reply) == {OWN_MODULE}, reply
    assert OTHER not in _frozen(repo, reply)

    run_withhold.release(
        record_dir(repo, RUN), [{"path": OTHER, "reason": "ours after all"}], "2026-12-22T01:00:00Z",
        record_dirs=run_withhold.lineage_dirs(repo, RUN),
    )
    assert OTHER in _sliced(_prep(repo))


@pytest.mark.parametrize("peer_recorded", [True, False])
def test_the_frozen_diff_holds_only_the_runs_catalog_entries(repo: Path, peer_recorded: bool) -> None:
    _regenerate(repo, "new mine", "new peer")
    if peer_recorded:
        _peer_run(repo)
    _own_run(repo, declared=[OWN_MODULE, OTHER, *GENERATED])

    reply = _prep(repo)

    assert set(GENERATED) <= _sliced(reply), reply
    frozen = _frozen(repo, reply)
    assert "new mine" in frozen and "new peer" not in frozen
    assert {h["path"] for h in reply["shared_hunks"] if h["outcome"] == "narrowed"} == set(GENERATED)


def test_a_catalog_with_no_own_entry_is_dropped_beside_other_paths(repo: Path) -> None:
    _regenerate(repo, "old mine", "new peer")
    _peer_run(repo)
    _own_run(repo, declared=[OWN_MODULE, OTHER, CATALOG])

    reply = _prep(repo)

    assert _sliced(reply) == {OWN_MODULE, OTHER}, reply
    assert "new peer" not in _frozen(repo, reply)


@pytest.mark.parametrize("halted_peer", [False, True])
def test_a_catalog_with_no_own_entry_as_the_only_path_is_an_empty_diff(
    repo: Path, monkeypatch: pytest.MonkeyPatch, halted_peer: bool
) -> None:
    _regenerate(repo, "old mine", "new peer")
    _peer_run(repo)
    _own_run(repo, declared=[CATALOG], written=())
    if halted_peer:
        monkeypatch.setattr(land_run, "foreign_halted_withheld", lambda *a, **kw: {CATALOG: PEER})
        monkeypatch.setattr(clean_overlay_verify, "_foreign_withheld_only", lambda *a, **kw: {CATALOG})

    reply = _prep(repo)

    assert not reply["slices"], reply
    assert reply["verdict"] == rp.EMPTY_DIFF_VERDICT, reply


def test_a_catalog_that_cannot_be_split_leaves_review_with_its_reason(repo: Path) -> None:
    _write(repo, CATALOG, b"{not json\n")
    _own_run(repo, declared=[OWN_MODULE, CATALOG])

    reply = _prep(repo)

    assert _sliced(reply) == {OWN_MODULE}, reply
    [hunk] = [h for h in reply["shared_hunks"] if h["path"] == CATALOG]
    assert hunk["outcome"] == "unsplittable" and CATALOG in hunk["reason"], reply


def test_an_ordinary_file_is_reviewed_whole(repo: Path) -> None:
    _own_run(repo, declared=[OWN_MODULE, OTHER])

    reply = _prep(repo)

    assert _sliced(reply) == {OWN_MODULE, OTHER}, reply
    assert reply["shared_hunks"] == [], reply
