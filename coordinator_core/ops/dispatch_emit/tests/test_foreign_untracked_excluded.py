"""Untracked files another run claims are left out of test selection, the clean overlay and the co_tenant scan."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import (
    clean_overlay_verify as cov,
    co_tenant_owner,
    halted_withheld_index,
    live_run_index,
    own_edit_journal,
    run_token,
    test_reach,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ME = "ask-20261121T100000-aaaaaa"
LIVE = "ask-20261121T101000-bbbbbb"
PARKED = "ask-20261121T102000-cccccc"
MY_SOURCE = "coordinator_core/ops/dispatch_emit/x.py"
LIVE_TEST = "coordinator_core/ops/dispatch_emit/tests/test_y.py"
PARKED_MOD = "coordinator_core/appcontainer_host/qualify.py"
PARKED_INIT = "coordinator_core/appcontainer_host/__init__.py"
TRACKED_TEST = "coordinator_core/ops/dispatch_emit/tests/test_z.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(test_reach, "_tracked", lambda _root: frozenset({MY_SOURCE, TRACKED_TEST}))
    return root


def _live(repo: Path, run_id: str, claims) -> None:
    run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=f"sess-{run_id}")
    live_run_index.stage(repo, run_id, list(claims), time.time())
    for path in claims:
        own_edit_journal.append(record_dir(repo, run_id), path, "write", "", "x = 1\n", run_id=run_id)


def _parked(repo: Path, run_id: str, claims) -> None:
    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    for path in claims:
        own_edit_journal.append(rd, path, "write", "", "x = 1\n", run_id=run_id)
    halted_withheld_index.add_run(repo, run_id, list(claims), sizing_rel="state/sizings/2026-11/p-cccccc.yaml")


def _write(repo: Path, rel: str, text: str = "x = 1\n") -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


def test_untracked_test_a_live_sibling_claims_is_foreign_untracked(repo) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    found = co_tenant_owner.foreign_untracked(repo, ME, [MY_SOURCE, LIVE_TEST, TRACKED_TEST], own=[MY_SOURCE])
    assert found == {LIVE_TEST: {"owner": LIVE, "state": "live", "cause": "foreign_untracked"}}
    assert co_tenant_owner.receipt_fields(found)["foreign_untracked"] == [LIVE_TEST]


def test_untracked_package_a_parked_run_claims_is_foreign_untracked_parked(repo) -> None:
    _parked(repo, PARKED, [PARKED_MOD, PARKED_INIT])
    found = co_tenant_owner.foreign_untracked(repo, ME, [PARKED_MOD, PARKED_INIT])
    assert {p: v["state"] for p, v in found.items()} == {PARKED_MOD: "parked", PARKED_INIT: "parked"}
    fields = co_tenant_owner.receipt_fields(found)
    assert fields["foreign_untracked_parked"] == sorted([PARKED_MOD, PARKED_INIT])
    assert fields["foreign_untracked"] == []


def test_a_path_this_run_touched_is_never_foreign(repo) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    own_edit_journal.append(record_dir(repo, ME), LIVE_TEST, "write", "", "x = 1\n", run_id=ME)
    assert co_tenant_owner.foreign_untracked(repo, ME, [LIVE_TEST]) == {}
    other = "ask-20261121T103000-dddddd"
    assert co_tenant_owner.foreign_untracked(repo, other, [LIVE_TEST], own=[LIVE_TEST]) == {}


def test_a_tracked_path_a_peer_edited_is_not_foreign_untracked(repo) -> None:
    _live(repo, LIVE, [TRACKED_TEST])
    assert co_tenant_owner.foreign_untracked(repo, ME, [TRACKED_TEST]) == {}


def test_resolve_never_raises_co_tenant_dependency_for_a_parked_only_module(repo) -> None:
    _parked(repo, PARKED, [PARKED_MOD])
    exc = SimpleNamespace(importer=MY_SOURCE, peer=PARKED_MOD, symbol="coordinator_core.appcontainer_host", module="coordinator_core.appcontainer_host", missing="module")
    resolved = co_tenant_owner.resolve(repo, ME, exc)
    assert resolved["cause"] == "foreign_untracked_parked"
    assert resolved["cause"] != co_tenant_owner.CAUSE_TYPED
    assert resolved["peer_runs"] == [PARKED]


def test_resolve_still_waits_on_a_live_owner_of_a_module_the_run_imports(repo) -> None:
    _live(repo, LIVE, [PARKED_MOD])
    exc = SimpleNamespace(importer=MY_SOURCE, peer=PARKED_MOD, symbol="m", module="coordinator_core.appcontainer_host", missing="module")
    resolved = co_tenant_owner.resolve(repo, ME, exc)
    assert resolved.get("cause") != "foreign_untracked_parked"
    assert resolved["parked"] == co_tenant_owner.PARKED and resolved["owner"] == LIVE


def test_overlay_import_scan_ignores_a_parked_untracked_module(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import worktree_snapshot

    _parked(repo, PARKED, [PARKED_MOD, PARKED_INIT])
    test_file = "coordinator_core/ops/dispatch_emit/tests/test_walk.py"
    _write(repo, test_file, "from coordinator_core.appcontainer_host import qualify\n")
    _write(repo, PARKED_MOD)
    _write(repo, PARKED_INIT, "")
    monkeypatch.setattr(worktree_snapshot, "changed_python_paths", lambda _root: {test_file, PARKED_MOD, PARKED_INIT})
    monkeypatch.setattr(cov, "_head_sources", lambda _root, rels: {r: None for r in rels})
    cov._check_overlay_imports(repo, [test_file], run_id=ME)


def test_overlay_import_scan_still_raises_for_a_live_siblings_untracked_module(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import worktree_snapshot

    _live(repo, LIVE, [PARKED_MOD, PARKED_INIT])
    test_file = "coordinator_core/ops/dispatch_emit/tests/test_walk.py"
    _write(repo, test_file, "from coordinator_core.appcontainer_host import qualify\n")
    _write(repo, PARKED_MOD)
    _write(repo, PARKED_INIT, "")
    monkeypatch.setattr(worktree_snapshot, "changed_python_paths", lambda _root: {test_file, PARKED_MOD, PARKED_INIT})
    monkeypatch.setattr(cov, "_head_sources", lambda _root, rels: {r: None for r in rels})
    with pytest.raises(cov.CoTenantDependency):
        cov._check_overlay_imports(repo, [test_file], run_id=ME)


def test_argv_named_untracked_drops_a_siblings_test_and_keeps_the_runs_own(repo) -> None:
    mine = "coordinator_core/ops/dispatch_emit/tests/test_mine.py"
    _live(repo, LIVE, [LIVE_TEST])
    _write(repo, LIVE_TEST)
    _write(repo, mine)
    foreign: dict = {}
    named = cov.argv_named_untracked(repo, ["-q", f"{LIVE_TEST}::test_a", mine], (), ME, foreign)
    assert named == [mine]
    assert set(foreign) == {LIVE_TEST}
    assert cov.argv_named_untracked(repo, [LIVE_TEST]) == [LIVE_TEST]


def test_untracked_import_walk_skips_a_foreign_module(repo) -> None:
    mine = "coordinator_core/ops/dispatch_emit/tests/test_mine.py"
    helper = "coordinator_core/ops/dispatch_emit/tests/helper_mine.py"
    _write(repo, mine, "from coordinator_core.ops.dispatch_emit.tests import helper_mine\n")
    _write(repo, helper)
    tracked = frozenset({MY_SOURCE})
    owned = {mine, helper}
    assert cov._untracked_imports(repo, [mine], tracked, owned) == [helper]
    assert cov._untracked_imports(repo, [mine], tracked, owned, lambda rel: rel == helper) == []


def test_untracked_import_walk_asks_for_the_owner_of_existing_files_only_and_once(repo) -> None:
    """The owner probe reads the run records: asked for every stdlib name under every anchor, one overlay build took over 270s."""
    helper = "tests/helper_mod.py"
    _write(repo, helper)
    seeds = [f"tests/deep/er/test_{i}.py" for i in range(3)]
    for seed in seeds:
        _write(repo, seed, "import os\nimport json\nfrom pathlib import Path\nimport helper_mod\n")
    asked: list = []

    def skip(rel: str) -> bool:
        asked.append(rel)
        return True

    assert cov._untracked_imports(repo, seeds, frozenset(), cov._AnyPath(), skip) == []
    assert asked == [helper]


def test_importer_scan_drops_a_foreign_hit(repo, monkeypatch) -> None:
    seeds = (TRACKED_TEST,)
    hits = f"{LIVE_TEST}\0coordinator_core/ops/dispatch_emit/tests/test_other.py\0"
    monkeypatch.setattr(cov, "_run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=hits, stderr=""))
    picked, _note = cov._with_importers(repo, seeds, [MY_SOURCE], None, skip=lambda names: {LIVE_TEST} & set(names))
    assert picked == (TRACKED_TEST, "coordinator_core/ops/dispatch_emit/tests/test_other.py")


def test_verify_excludes_a_foreign_untracked_seed_and_names_it(repo, monkeypatch) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    _parked(repo, PARKED, [PARKED_MOD])
    seen: dict = {}

    def fake(root, run_id, sha, seeds, *rest):
        seen["seeds"] = tuple(seeds)
        return cov.OverlayVerdict("green", "ok", tuple(seeds))

    monkeypatch.setattr(cov, "_verify_seeds", fake)
    outcome = cov.verify(repo, ME, "a" * 40, [TRACKED_TEST, LIVE_TEST, PARKED_MOD], touched=[MY_SOURCE])
    assert seen["seeds"] == (TRACKED_TEST,)
    assert outcome.verdict == "green"
    assert outcome.foreign_untracked == (LIVE_TEST,)
    assert outcome.foreign_untracked_parked == (PARKED_MOD,)
    written = cov.write_verdict(repo, ME, {"base_sha": "b" * 40, "blobs": {}}, outcome)
    body = json.loads(written.read_text(encoding="utf-8"))
    assert body["foreign_untracked"] == [LIVE_TEST]
    assert body["foreign_untracked_parked"] == [PARKED_MOD]


def test_verify_with_only_foreign_seeds_launches_no_pytest(repo, monkeypatch) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    monkeypatch.setattr(cov, "_verify_seeds", lambda *a, **k: pytest.fail("pytest must not launch"))
    outcome = cov.verify(repo, ME, "a" * 40, [LIVE_TEST])
    assert outcome.verdict == "inconclusive"
    assert outcome.cause == cov.CAUSE_EMPTY_ARGV
    assert outcome.foreign_untracked == (LIVE_TEST,)


def test_verify_without_a_claim_passes_every_seed(repo, monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(cov, "_verify_seeds", lambda root, run_id, sha, seeds, *rest: seen.setdefault("seeds", tuple(seeds)) and cov.OverlayVerdict("green", "", tuple(seeds)))
    outcome = cov.verify(repo, ME, "a" * 40, [TRACKED_TEST, LIVE_TEST])
    assert seen["seeds"] == (TRACKED_TEST, LIVE_TEST)
    assert outcome.foreign_untracked == () and outcome.foreign_untracked_parked == ()


def test_test_leg_selection_drops_a_sibling_untracked_test_and_reports_it(repo, monkeypatch) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    _parked(repo, PARKED, [PARKED_MOD])
    mine = "coordinator_core/ops/dispatch_emit/tests/test_mine.py"
    for rel in (LIVE_TEST, PARKED_MOD, mine, TRACKED_TEST):
        _write(repo, rel)
    ran: dict = {}

    def phase(first, run_cwd, left, all_reds, shown, red_non, batch):
        ran["targets"] = list(first)
        return 0, ["1 passed"], [], "", ""

    monkeypatch.setattr(tlr, "_own_tree", lambda stack, root, *a, **k: str(root))
    monkeypatch.setattr(tlr, "_cwd_phase", phase)
    monkeypatch.setattr(tlr, "_declared_writes", lambda root, run_id: [MY_SOURCE])
    result = tlr._run_once(
        [TRACKED_TEST, mine, LIVE_TEST, PARKED_MOD], base_sha=None, head_sha=None, base_export_out=None, budget_s=30.0,
        cwd=str(repo), run_id=ME, in_place=True,
    )
    assert LIVE_TEST not in ran["targets"] and PARKED_MOD not in ran["targets"]
    assert TRACKED_TEST in ran["targets"] and mine in ran["targets"]
    assert result["foreign_untracked"] == [LIVE_TEST]
    assert result["foreign_untracked_parked"] == [PARKED_MOD]
    assert result["foreign_untracked_owners"] == {LIVE_TEST: LIVE, PARKED_MOD: PARKED}


def test_test_leg_keeps_a_sibling_claimed_test_the_run_itself_touched(repo, monkeypatch) -> None:
    _live(repo, LIVE, [LIVE_TEST])
    _write(repo, LIVE_TEST)
    ran: dict = {}

    def phase(first, run_cwd, left, all_reds, shown, red_non, batch):
        ran["targets"] = list(first)
        return 0, ["1 passed"], [], "", ""

    monkeypatch.setattr(tlr, "_own_tree", lambda stack, root, *a, **k: str(root))
    monkeypatch.setattr(tlr, "_cwd_phase", phase)
    monkeypatch.setattr(tlr, "_declared_writes", lambda root, run_id: [])
    own_edit_journal.append(record_dir(repo, ME), LIVE_TEST, "write", "", "x = 1\n", run_id=ME)
    result = tlr._run_once(
        [LIVE_TEST], base_sha=None, head_sha=None, base_export_out=None, budget_s=30.0, cwd=str(repo), run_id=ME,
        in_place=True,
    )
    assert ran["targets"] == [LIVE_TEST]
    assert "foreign_untracked" not in result


def test_mirror_closure_leaves_out_a_parked_package_and_names_it(repo, monkeypatch) -> None:
    _parked(repo, PARKED, [PARKED_MOD, PARKED_INIT])
    monkeypatch.setattr(tlr, "_dirty_closure", lambda root, overlay, **kw: [PARKED_MOD, PARKED_INIT, "coordinator_core/ops/dispatch_emit/own_helper.py"])
    found: dict = {}
    carried: list = []
    tlr._prepare_live(repo, repo, "a" * 40, [MY_SOURCE], None, carried, run_id=ME, foreign_found=found)
    assert carried == ["coordinator_core/ops/dispatch_emit/own_helper.py"]
    assert set(found) == {PARKED_MOD, PARKED_INIT}
