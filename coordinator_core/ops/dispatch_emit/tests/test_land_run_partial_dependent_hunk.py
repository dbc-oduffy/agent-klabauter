"""Falsifier: a partial land whose committed hunk calls a symbol that only a withheld hunk of the same file
defines, where a peer holds that hunk, is refused (`partial-land-dependent-hunk`, naming the peer and the symbol,
next: land the holder first) and commits no product, on the warm route too; a committed hunk independent of the
withheld one still lands. The dependency check is static (no subprocess, under 50ms for the 3-file land). Driven
through the default `land_run._handler` over a halted peer run that holds the other hunk."""

from __future__ import annotations

import json
import os
import re
import time

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, land_run, own_edit_journal, run_token
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import write_baseline as wb
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, StageManifest
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_two_runs_one_file_both_land_e2e import (  # noqa: F401
    DLV,
    PLAN,
    RUNS,
    SELF,
    SIZING,
    VERDICT,
    _author,
    _git,
    _isolated_system_temp,
    _rec,
    _repo_hosts_coordinator_state,
    _scratch,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SHARED = "pkg/shared.py"
FILLER = "".join(f"FILL_{i} = {i}\n" for i in range(12))
HEAD_TEXT = f"class T:\n    def __init__(self, a, b):\n        self.a = a\n        self.b = b\n\n{FILLER}LAST = 1\n"
CTOR_OLD = "    def __init__(self, a, b):\n"
CTOR_NEW = '    def __init__(self, a, b, c=""):\n'
TAIL_OLD = "LAST = 1\n"
USE_DEPENDENT = '\n\ndef use():\n    return T(1, 2, "x")\n'
USE_INDEPENDENT = "\n\ndef use():\n    return T(1, 2)\n"
OWN_TEST = "pkg/test_use.py"
PEER_TEST = "pkg/test_ctor.py"
OWN_TEST_TEXT = "import shared\n\n\ndef test_use_builds_a_t():\n    assert shared.use().a == 1\n"
PEER_TEST_TEXT = 'import shared\n\n\ndef test_ctor_takes_c():\n    assert shared.T(1, 2, "x").b == 2\n'
OWN_EXTRA = "pkg/extra.py"
OWN_EXTRA_TEXT = "EXTRA = 1\n"
OWN, PEER = "A", "B"
GATE_BUDGET_S = 0.05


def _build(root, use_text: str) -> str:
    """HEAD holds `HEAD_TEXT`. The own run (A) staged first and appended `use()`; the peer run (B) staged after and
    widened the constructor. The tree ends HEAD plus both; B is halted withholding SHARED with its own delta
    recorded through the production writer. Returns the tip."""
    _write(root, SHARED, HEAD_TEXT)
    _git(root, "add", SHARED)
    _git(root, "commit", "-q", "-m", "shared")
    tip = _git(root, "rev-parse", "HEAD").strip()
    own_only = HEAD_TEXT.replace(TAIL_OLD, TAIL_OLD + use_text)
    both = own_only.replace(CTOR_OLD, CTOR_NEW)
    baselines = {OWN: {}}
    _write(root, SHARED, own_only)
    baselines[PEER] = wb.capture(root, [SHARED])
    tests = {OWN: (OWN_TEST, OWN_TEST_TEXT), PEER: (PEER_TEST, PEER_TEST_TEXT)}
    edits = {OWN: (TAIL_OLD, TAIL_OLD + use_text), PEER: (CTOR_OLD, CTOR_NEW)}
    for run in (OWN, PEER):
        _write(root, RUNS[run]["report"], "DONE: X1\n")
        _author(root, *tests[run])
    _author(root, OWN_EXTRA, OWN_EXTRA_TEXT)
    _author(root, SHARED, both)
    later = time.time_ns() + 5_000_000_000
    os.utime(root / SHARED, ns=(later, later))
    own = {OWN: (SIZING, PLAN, DLV), PEER: ("state/sizings/20260101-b.yaml", "docs/plans/pb.md", "dlv-beta-bbbbbb")}
    _write(root, own[PEER][0], (root / SIZING).read_text(encoding="utf-8"))
    _write(
        root, own[PEER][1],
        (root / PLAN).read_text(encoding="utf-8").replace(DLV, own[PEER][2]).replace(SIZING, own[PEER][0]),
    )
    for run in (OWN, PEER):
        spec, rec, scratch = RUNS[run], _rec(run), _scratch(run)
        sizing, plan, dlv = own[run]
        chunk_paths = (SHARED, tests[run][0]) + ((OWN_EXTRA,) if run == OWN else ())
        request = CommitRequest(
            chunks=(ChunkCommit(id="X1", title="t", paths=chunk_paths, report=spec["report"]),),
            deliverable_id=dlv, plan_path=plan,
        )
        _write(root, f"{scratch}/commit-request.txt", render_marker(request) + "\n")
        manifest = StageManifest(
            run_dir=scratch, rows=(), review_declared_paths=(), marker_path=f"{scratch}/commit-request.txt",
            write_baseline=baselines[run],
        )
        _write(root, f"{scratch}/manifest.json", json.dumps(manifest.to_json()))
        _write(root, f"{spec['id']}.mjs", f"// emitted\n{ASK_MANIFEST_MARKER}{scratch}/manifest.json\n")
        own_edit_journal.append(root / rec, SHARED, "edit", *edits[run])
        _write(root, f"{rec}/run.json", json.dumps({"run_id": spec["id"], "sizing_rel": sizing}))
        rl.start(root, spec["id"], all_of_pm_ask=False)
        rl.bind(root, spec["id"], sizing)
        paths: list = []
        halted_record_commit._record_withheld_own_delta(root, rec, {SHARED: "halt-record-only"}, paths, spec["id"])
        assert paths == [f"{rec}/{WITHHELD_OWN_DELTA_FILE}"], paths
        _write(root, f"{rec}/halted.json", json.dumps({
            "status": "halted", "halted": "commit", "sizing_rel": sizing, "plan": plan,
            "run_artifacts": {"withheld": {SHARED: "halt-record-only"}},
        }))
    return tip


def _land_own(root) -> dict:
    spec = RUNS[OWN]
    token = run_token.mint(root, spec["id"], f"{spec['id']}.mjs", session_id=SELF)
    files = [SHARED, OWN_TEST, OWN_EXTRA]
    review = {
        **reviewed(),
        "prep": {"run_base_sha": None, "product_files": files, "foreign_claims": [], "slice_files": files},
        "delivery": {"verdict": "PASS"},
        "integration": {"unresolved": [], "confinement_violations": []},
    }
    return land_run._handler(
        {
            "script_path": f"{spec['id']}.mjs", "incomplete_chunks": [], "inline_review": review,
            "session_id": SELF, "run_id": spec["id"], "run_token": token, "ledger_verdict": VERDICT,
        },
        repo_root=root / ".git",
    )


def _assert_no_product_landed(root, tip: str) -> None:
    """A refusal moves no product: the ref may advance only by the run's own record commit, never over SHARED or the test."""
    moved = _git(root, "diff", "--name-only", tip, "HEAD").split()
    assert SHARED not in moved and OWN_TEST not in moved, moved
    assert _git(root, "show", f"HEAD:{SHARED}") == HEAD_TEXT


def _timed_gate(monkeypatch) -> list:
    """Wrap the gate entry `land_run` calls; each call appends its process-time cost in seconds."""
    from coordinator_core.ops.dispatch_emit import partial_land_gate

    spent: list = []
    real = partial_land_gate.verify

    def timed(*args, **kwargs):
        start = time.process_time()
        try:
            return real(*args, **kwargs)
        finally:
            spent.append(time.process_time() - start)

    monkeypatch.setattr(partial_land_gate, "verify", timed)
    return spent


def test_a_partial_land_whose_hunk_needs_a_peers_withheld_constructor_is_refused_naming_peer_and_symbol(  # noqa: F811
    repo, monkeypatch,
) -> None:
    spent = _timed_gate(monkeypatch)
    tip = _build(repo, USE_DEPENDENT)

    out = _land_own(repo)

    if out.get("committed") is True:
        landed = _git(repo, "show", f"{out['sha']}:{SHARED}")
        assert "def use()" in landed and CTOR_NEW not in landed, ("the land is not the partial the falsifier needs", landed)
    assert out.get("committed") is not True, out
    assert out.get("refused") == "partial-land-dependent-hunk", out
    text = json.dumps(out)
    assert RUNS[PEER]["id"] in text and "land the holder first" in text, out
    assert re.search(r"\bT\b", out.get("message", "")), out
    _assert_no_product_landed(repo, tip)
    assert spent and max(spent) < GATE_BUDGET_S, spent


def test_a_partial_land_whose_hunk_is_independent_of_the_withheld_one_commits(repo) -> None:  # noqa: F811
    tip = _build(repo, USE_INDEPENDENT)

    out = _land_own(repo)

    assert out.get("committed") is True and not out.get("refused"), out
    landed = _git(repo, "show", f"{out['sha']}:{SHARED}")
    assert "def use()" in landed and CTOR_OLD in landed and CTOR_NEW not in landed, landed
    assert _git(repo, "rev-parse", "HEAD").strip() != tip


def test_a_dependent_partial_land_on_the_warm_route_is_refused_dependent_never_unverified(repo, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: True)
    spent = _timed_gate(monkeypatch)
    tip = _build(repo, USE_DEPENDENT)

    out = _land_own(repo)

    assert out.get("committed") is not True, out
    assert out.get("refused") == "partial-land-dependent-hunk", out
    assert out.get("refused") != "partial-land-unverified", out
    _assert_no_product_landed(repo, tip)
    assert spent and max(spent) < GATE_BUDGET_S, spent


def test_the_gate_spawns_no_process_and_exports_no_tree(repo, monkeypatch) -> None:  # noqa: F811
    import subprocess
    import tarfile

    from coordinator_core.ops.dispatch_emit import partial_land_gate

    tip = _build(repo, USE_DEPENDENT)
    spawned: list = []

    def refuse(*args, **kwargs):
        spawned.append(args[0] if args else kwargs)
        raise AssertionError("the gate spawned a process")

    real_run, real_popen = subprocess.run, subprocess.Popen
    real_verify = partial_land_gate.verify

    def guarded(*args, **kwargs):
        monkeypatch.setattr(subprocess, "run", refuse)
        monkeypatch.setattr(subprocess, "Popen", refuse)
        monkeypatch.setattr(tarfile, "open", refuse)
        try:
            return real_verify(*args, **kwargs)
        finally:
            monkeypatch.setattr(subprocess, "run", real_run)
            monkeypatch.setattr(subprocess, "Popen", real_popen)

    monkeypatch.setattr(partial_land_gate, "verify", guarded)

    out = _land_own(repo)

    assert not spawned, spawned
    assert out.get("refused") == "partial-land-dependent-hunk", out
    _assert_no_product_landed(repo, tip)


def test_a_local_named_like_a_withheld_module_name_masks_only_its_own_function() -> None:
    from coordinator_core.ops.dispatch_emit import partial_land_gate as gate

    full = "def helper():\n    return 1\n\ndef f(helper):\n    return helper\n\ndef g():\n    return helper\n"
    landed = "def f(helper):\n    return helper\n\ndef g():\n    return helper\n"
    assert gate.dependent_symbols(landed, full) == ["helper"]
    assert gate.dependent_symbols(landed.replace("def g():\n    return helper\n", ""), full) == []
