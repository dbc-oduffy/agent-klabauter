"""Falsifier: `dispatch.land_run` at default params lands only the run's own row of a shared registry file
(a peer's row naming an untracked module stays dirty), and refuses with `registry-incomplete` a landing
whose assembled tree has a registry row naming a module that tree lacks."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RUN_DIR_ROOT, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_unclaimed_peer_dirt_own_hunks import (  # noqa: F401
    DLV,
    PLAN,
    REPORT,
    RUN,
    SELF,
    SIZING,
    _author,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

CLASSIFICATION = "coordinator_core/authz/classification.py"
SCOPES = "coordinator_core/op_scopes.py"
REGISTRY_MAP = "coordinator_core/ops/_registry_map.py"
EAGER = "coordinator_core/ops/__init__.py"
LEDGER = "coordinator_core/authz/registration_quad.py"
VERDICT = {"items": [{"id": "R1", "status": "met", "wired": True, "evidence": "the registry rows are landed"}]}
BASE_MODULE = "coordinator_core/ops/base_mod.py"
OWN_MODULE = "coordinator_core/ops/own_mod.py"
PEER_MODULE = "coordinator_core/ops/peer_mod.py"

MAP_HEAD = 'OP_MODULE_MAP = {\n    "base.op": "coordinator_core.ops.base_mod",\n}\n'
OWN_ROW = '    "own.op": "coordinator_core.ops.own_mod",\n'
PEER_ROW = '    "peer.op": "coordinator_core.ops.peer_mod",\n'
ABSENT_ROW = '    "ghost.op": "coordinator_core.ops.never_written",\n'


def _with_rows(*rows: str) -> str:
    return MAP_HEAD.replace("}\n", "".join(rows) + "}\n")


def _seed_registry(root) -> None:
    """The five registration surfaces and one tracked module, committed: a valid registry at HEAD."""
    _write(root, CLASSIFICATION, "OP_CLASSIFICATION = {}\n")
    _write(root, SCOPES, "_OP_KEY_SCOPE = {}\n")
    _write(root, REGISTRY_MAP, MAP_HEAD)
    _write(root, EAGER, "_EAGER_OP_MODULES = []\n")
    _write(root, LEDGER, "_KNOWN_UNCLASSIFIED_OPS_DEBT = frozenset()\n_KNOWN_INCOMPLETE_REGISTRATIONS = {}\n")
    _write(root, BASE_MODULE, "VALUE = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "registry seed")


def _declare(root, paths: list, baseline: dict) -> str:
    request = CommitRequest(
        chunks=(ChunkCommit(id="X1", title="t", paths=tuple(paths), report=REPORT),), deliverable_id=DLV, plan_path=PLAN
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", render_marker(request) + "\n")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt", write_baseline=baseline,
    )
    _write(root, f"{RUN_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    _write(root, f"{RUN}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/{RUN}/manifest.json\n")
    rl.start(root, RUN, all_of_pm_ask=False)
    rl.bind(root, RUN, SIZING)
    return run_token.mint(root, RUN, f"{RUN}.mjs", session_id=SELF)


def _land(root, token: str, paths: list) -> dict:
    review = {
        **reviewed(),
        "prep": {"run_base_sha": None, "product_files": paths, "foreign_claims": [], "slice_files": paths},
        "delivery": {"verdict": "PASS"},
        "integration": {"unresolved": [], "confinement_violations": []},
    }
    return land_run._handler(
        {
            "script_path": f"{RUN}.mjs", "incomplete_chunks": ["X1"], "inline_review": review, "session_id": SELF,
            "run_id": RUN, "run_token": token, "ledger_verdict": VERDICT,
        },
        repo_root=root / ".git",
    )


def test_a_run_declaring_the_registry_map_lands_its_own_row_and_not_a_peers_row_naming_an_untracked_module(repo) -> None:  # noqa: F811
    _seed_registry(repo)
    _write(repo, PEER_MODULE, "PEER = 1\n")
    _write(repo, REGISTRY_MAP, _with_rows(PEER_ROW))
    paths = [REGISTRY_MAP, OWN_MODULE]
    baseline = wb.capture(repo, [OWN_MODULE])
    _write(repo, REPORT, "PARTIAL: X1\nNot done: nothing edited, files written by the run\n")
    _author(repo, REGISTRY_MAP, _with_rows(PEER_ROW, OWN_ROW))
    _author(repo, OWN_MODULE, "OWN = 1\n")
    token = _declare(repo, paths, baseline)

    out = _land(repo, token, paths)

    assert out.get("committed") is True, out
    assert _git(repo, "show", f"HEAD:{REGISTRY_MAP}") == _with_rows(OWN_ROW)
    assert (repo / REGISTRY_MAP).read_text(encoding="utf-8") == _with_rows(PEER_ROW, OWN_ROW)
    assert REGISTRY_MAP in _git(repo, "status", "--porcelain")
    assert _git(repo, "ls-files", PEER_MODULE).strip() == ""


def test_a_landing_whose_registry_row_names_a_module_the_tree_lacks_is_refused_registry_incomplete(repo) -> None:  # noqa: F811
    _seed_registry(repo)
    paths = [REGISTRY_MAP]
    baseline = wb.capture(repo, paths)
    _write(repo, REPORT, "PARTIAL: X1\nNot done: nothing edited, files written by the run\n")
    _author(repo, REGISTRY_MAP, _with_rows(ABSENT_ROW))
    token = _declare(repo, paths, baseline)
    head = _git(repo, "rev-parse", "HEAD").strip()

    out = _land(repo, token, paths)

    assert out.get("committed") is not True, out
    assert "registry-incomplete" in json.dumps(out), out
    assert "never_written" in json.dumps(out), out
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert _git(repo, "show", f"HEAD:{REGISTRY_MAP}") == MAP_HEAD
