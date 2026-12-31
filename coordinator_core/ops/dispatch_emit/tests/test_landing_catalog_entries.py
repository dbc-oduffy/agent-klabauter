"""The landing side cuts a generated catalog to the run's own entries and reads lineage withholds."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.contract import catalog_entry_split as ces
from coordinator_core.testing import git_setup
from coordinator_core.contract.emit_op_catalog import render_contracts
from coordinator_core.ops.dispatch_emit import (
    halted_record_commit,
    hunk_provenance,
    land_credited_holds,
    land_run,
    own_delta_live,
    requirements_ledger,
    terminal_commit_review,
    unclaimed_dirt_stage,
)
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    DELIVERY_NOTE_DIR,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    StageManifest,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_shipped_claim_own_writes_resume import gate_map  # noqa: F401
from coordinator_core.win_portability import no_console_creationflags

_KEYS = ("op-catalog.json", "mcp-tools.json", "op-catalog.md")
RUN, PREV = "ask-20261201T120000-aaaaaa", "ask-20261201T110000-aaaaaa"


def _op(name: str, doc: str = "doc") -> dict:
    return {
        "name": name, "description": doc, "summary": doc, "op_class": "mutating", "timeout_s": 30.0,
        "module": "coordinator_core.ops." + name.replace(".", "_"),
        "params_schema": {"type": "object", "properties": {}},
    }


def _files(*ops: dict) -> dict:
    rendered = render_contracts(sorted(ops, key=lambda c: c["name"]))
    return {p: rendered[k].encode("utf-8") for p, k in zip(ces.GENERATED, _KEYS)}


HEAD = _files(_op("a.mine"), _op("b.peer"))
TREE = _files(_op("a.mine", "new a"), _op("b.peer", "new b"))
OWN = _files(_op("a.mine", "new a"), _op("b.peer"))


class _Evidence:
    def __init__(self, written):
        self._written = frozenset(written)

    def written(self):
        return self._written

    def declared(self):
        return frozenset()

    def claimants(self, path):
        return ()

    def may_name(self, owner, path):
        return True

    def own_view(self, path):
        return None


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A tree whose catalogs carry two changed ops; blobs are kept in a dict, HEAD is `HEAD`."""
    state = {"head": dict(HEAD), "tree": dict(TREE), "written": ["coordinator_core/ops/a_mine.py"], "blobs": {}}

    def write_object(_common, _kind, data):
        sha = f"sha{len(state['blobs'])}"
        state["blobs"][sha] = data
        return sha

    monkeypatch.setattr(ces, "load_images", lambda root, head=None, tree=None: (state["head"], state["tree"]))
    monkeypatch.setattr(ces, "_evidence_for", lambda root, run_id: _Evidence(state["written"]))
    monkeypatch.setattr("coordinator_core.git.git_objects.write_object", write_object)
    monkeypatch.setattr(
        "coordinator_core.git.git_state.head_blobs",
        lambda root, paths: {p: ("100644", "head") for p in paths if p in state["head"]},
    )
    state["root"] = tmp_path
    return state


@pytest.mark.parametrize("path", ces.GENERATED)
def test_each_splitter_returns_only_the_runs_entries(repo, path):
    cut = hunk_provenance.catalog_split(repo["root"], RUN, path)
    assert repo["blobs"][cut["blob"]] == OWN[path]
    assert "b.peer" in cut["reason"]

    settled: dict = {}
    assert hunk_provenance._unproduced_hunks(repo["root"], RUN, [path], None, [], settled) == []
    assert repo["blobs"][settled[path]["blob"]] == OWN[path]

    split: dict = {}
    hunk_provenance._peer_split_paths(repo["root"], RUN, [path], None, [], split, {})
    assert repo["blobs"][split[path]["blob"]] == OWN[path]


def test_a_tree_holding_only_own_entries_is_left_to_the_worktree(repo):
    repo["tree"] = dict(OWN)
    assert hunk_provenance.catalog_split(repo["root"], RUN, ces.CATALOG) is None


@pytest.mark.parametrize("path", ces.GENERATED)
def test_a_run_owning_no_entry_settles_to_head(repo, path):
    repo["written"] = []
    cut = hunk_provenance.catalog_split(repo["root"], RUN, path)
    assert cut["blob"] == cut["head"] == "head"


def test_an_unsplittable_catalog_settles_to_head_and_is_named(repo):
    repo["head"] = {p: b"{}\n" for p in ces.GENERATED}
    cut = hunk_provenance.catalog_split(repo["root"], RUN, ces.CATALOG)
    assert cut["blob"] == "head" and ces.CATALOG in cut["reason"]
    settled: dict = {}
    assert hunk_provenance._unproduced_hunks(repo["root"], RUN, [ces.CATALOG], None, [], settled) == []
    assert settled[ces.CATALOG]["blob"] == "head"


def test_derived_own_delta_of_a_catalog_is_the_entry_cut(repo, monkeypatch):
    run = type("R", (), {})()
    run.root, run.run_id, run.rdir = repo["root"], RUN, None
    run.head = type("H", (), {
        "entry": lambda self, p: ("100644", "head"), "head_bytes": lambda self, p: HEAD[p],
    })()
    monkeypatch.setattr(
        ces, "own_image", lambda root, run_id, path, head, tree: {"bytes": OWN[path], "excluded": []},
    )
    assert own_delta_live._derive_one(run, ces.MCP).image == OWN[ces.MCP]


def test_measured_drift_does_not_refuse_a_recomputed_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(land_run, "_head_entries", lambda root, paths: {})
    record = {"blobs": {ces.CATALOG: "m1", "a.py": "m2"}, "removed": []}
    settled = {ces.CATALOG: "recomputed", "a.py": "other"}
    assert land_run._measured_mismatch(tmp_path, record, [ces.CATALOG, "a.py"], [], settled) == ["a.py"]


def _lineage(root):
    for run_id, record in ((PREV, {}), (RUN, {"resumed_from": PREV})):
        d = root / "state" / "warp" / run_id
        d.mkdir(parents=True)
        (d / "run.json").write_text(json.dumps(record), encoding="utf-8")
    (root / "state" / "warp" / PREV / "withhold.jsonl").write_text(
        json.dumps({"path": "a/x.py", "reason": "em ruled out"}) + "\n", encoding="utf-8",
    )


@pytest.mark.parametrize("module", [land_run, terminal_commit_review])
def test_commit_routes_read_an_inherited_withhold_with_no_sizing(tmp_path, module):
    _lineage(tmp_path)
    assert set(module._withhold_reasons(tmp_path, None, f"state/warp/{RUN}")) == {"a/x.py"}
    assert module._withhold_reasons(tmp_path, None, "state/warp/ask-20261201T130000-bbbbbb") == {}
    assert module._withhold_reasons(tmp_path, None, None) == {}


def _git(args, cwd):
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("recorded,cut", [(True, True), (False, True), (True, False)])
def test_land_run_commits_only_own_entries_of_a_catalog_printed_whole(tmp_path, monkeypatch, recorded, cut):
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"],
                 ["config", "core.autocrlf", "false"]):
        _git(args, root)
    for path, data in HEAD.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "e2e-self")
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(ces, "_evidence_for", lambda r, run_id: _Evidence(["coordinator_core/ops/a_mine.py"]))
    requirements_ledger.start(root, RUN)
    for path, data in TREE.items():
        if recorded:
            journaled_write(root, RUN, path, data.decode("utf-8"))
        else:
            (root / path).write_bytes(data)
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=ces.GENERATED),))
    (root / "run.mjs").write_text("// emitted\n" + render_marker(request) + "\n", encoding="utf-8")

    if not cut:
        def uncuttable(*_a, **_k):
            raise ValueError("no op entry")

        monkeypatch.setattr(ces, "own_image", uncuttable)
    before = _git(["rev-parse", "HEAD:coordinator_core/contract"], root)

    out = land_run._handler(
        {"script_path": "run.mjs", "incomplete_chunks": [], "inline_review": reviewed(), "run_id": RUN},
        repo_root=root / ".git",
    )

    if not recorded:
        assert out["refused"] == "no-record-of-a-run-write" and out["committed"] is False, out
        return
    if not cut:
        assert out["committed"] is not True and _git(["rev-parse", "HEAD:coordinator_core/contract"], root) == before, out
        return
    assert out["committed"] is True, out
    for path in ces.GENERATED:
        assert _git(["show", f"HEAD:{path}"], root).encode("utf-8") == OWN[path]
        assert (root / path).read_bytes() == TREE[path]
    assert "b.peer" in out["catalog_excluded"][ces.CATALOG]


def test_land_credited_leaves_an_inherited_withhold_out(tmp_path, monkeypatch):
    _lineage(tmp_path)
    assert set(land_credited_holds._em_withheld(tmp_path, RUN)) == {"a/x.py"}


@pytest.mark.parametrize("cuttable", [True, False])
def test_halt_record_supplies_a_catalog_by_entry_or_refuses_it(repo, monkeypatch, cuttable):
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate

    if not cuttable:
        repo["head"] = {p: b"{}\n" for p in ces.GENERATED}
    monkeypatch.setattr("coordinator_core.git.git_dir.resolve_git_common_dir", lambda root: root)
    monkeypatch.setattr(
        halted_record_commit, "_candidate_for",
        lambda root, run_id, path, *, declared: own_hunk_candidate.candidate(
            root, run_id, path, repo["head"][path], repo["tree"][path], declared=declared,
        ),
    )
    by_line: list = []
    monkeypatch.setattr(halted_record_commit, "_measured_own_split", lambda *a: by_line.append(a))

    supplied: dict = {}
    refused, reply = halted_record_commit._peer_hunks_excluded(repo["root"], RUN, [ces.CATALOG], supplied)

    assert by_line == []
    if cuttable:
        assert refused == [] and repo["blobs"][supplied[ces.CATALOG]] == OWN[ces.CATALOG]
    else:
        assert refused == [ces.CATALOG] and supplied == {}
        assert ces.CATALOG in reply["own_split_read_failed"]


def test_halt_record_refuses_a_catalog_it_cannot_read(repo, monkeypatch):
    monkeypatch.setattr(halted_record_commit, "_candidate_for", lambda *a, **k: {})

    supplied: dict = {}
    refused, _reply = halted_record_commit._peer_hunks_excluded(repo["root"], RUN, [ces.CATALOG], supplied)

    assert refused == [ces.CATALOG] and supplied == {}


def test_touched_split_never_cuts_a_catalog_by_line(tmp_path, monkeypatch):
    asked: list = []
    monkeypatch.setattr(
        unclaimed_dirt_stage, "_foreign_split", lambda root, run_id, path, hp: asked.append(path) or {"blob": "b"},
    )

    out = unclaimed_dirt_stage.touched_own_split(tmp_path, RUN, [*ces.GENERATED, "a.py"])

    assert asked == ["a.py"] and set(out) == {"a.py"}


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_land_run_lands_past_an_inherited_withhold_the_delivery_note_names(
    product_repo, gate_map, monkeypatch,  # noqa: F811
):
    root, run_id, earlier = product_repo, prod.RUN, "plan-20261021T090000-bbbbbb"
    held, landed, note = "pkg/model.py", "pkg/receipt.py", f"{DELIVERY_NOTE_DIR}/{prod.RUN}.md"
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    for p in (held, landed):
        prod._author(root, p, f"# {p}\n")
    prod._author(root, note, f"## What shipped\n\n- `{held}`\n- `{landed}`\n")
    marker = f"{RUN_DIR_ROOT}/{run_id}/commit-request.txt"
    request = CommitRequest(
        chunks=tuple(
            ChunkCommit(id=cid, title=cid, paths=(p,)) for cid, p in (("X1", held), ("X2", landed), ("docs", note))
        ),
        plan_path=prod.PLAN,
    )
    prod._write(root, marker, render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{run_id}", rows=(), review_declared_paths=(), marker_path=marker,
    )
    prod._write(root, f"{RECORD_DIR_ROOT}/{run_id}/manifest.json", json.dumps(manifest.to_json()))
    prod._write(root, f"{RECORD_DIR_ROOT}/{run_id}/run.json", json.dumps({"resumed_from": earlier}))
    prod._write(root, f"{RECORD_DIR_ROOT}/{earlier}/run.json", json.dumps({}))
    prod._write(
        root, f"{RECORD_DIR_ROOT}/{earlier}/withhold.jsonl",
        json.dumps({"path": held, "reason": "em ruled out"}) + "\n",
    )
    prod._write(root, prod.SCRIPT, f"{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{run_id}/manifest.json\n")

    out = prod._land(root)

    assert held in gate_map["map"], (out, gate_map)
    assert out["committed"] is True and not out.get("refused"), out
    committed = prod._tree(root, out["sha"])
    assert landed in committed and held not in committed, committed
    assert held in prod._dirty(root)
    assert any(held in a for a in out["shipped_claims"]["unbacked"]), out["shipped_claims"]
    assert {e["reason"] for e in out["provenance"]} == {"shipped-claim-unbacked"}, out["provenance"]
