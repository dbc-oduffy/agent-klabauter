"""A `resumed_from` refire counts its same-sizing predecessor's delta as its own: the staged
`foreign_at_baseline` never lists a path the predecessor wrote, the clean-export mirror carries that delta,
and a path dirty before the chain began (never written by it) stays foreign.

The predecessor `ask-*` record halted WITHOUT `run_base_sha`, so the refire's first stage derives its marker
fresh against HEAD; a refire that already halted with a base inherits that poisoned marker."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_stage
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.kept_work import fingerprint
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SIZING_REL = "state/sizings/2026-11-24-fixture.yaml"
PRED = "ask-20261124T200536-e6b75f"
REFIRE = "warp-2026-11-24-fixture-e6b75f-20261124T211323-26e8bb"
MOD = "pkg/mod.py"
TEST = "tests/test_mod.py"
UNRELATED = "pkg/unrelated.py"
PAD = "".join(f"# pad {i:02d}\n" for i in range(30))
HEAD_MOD = "def old():\n    return 1\n" + PAD
PRED_MOD = "def old():\n    return 1\n\n\ndef added():\n    return 2\n" + PAD
PEER_MOD = PRED_MOD + "PEER = 1\n"
TEST_TEXT = "from pkg.mod import added\n\n\ndef test_added():\n    assert added() == 2\n"
WRITES = [MOD, TEST]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _put(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _record(root: Path, run_id: str, **files) -> Path:
    rec = ask_stage.record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    for name, doc in files.items():
        (rec / f"{name}.json").write_text(json.dumps(doc), encoding="utf-8", newline="\n")
    return rec


@pytest.fixture
def chain(tmp_path):
    """A repo at HEAD, the predecessor's halted record (no `run_base_sha`; its manifest baseline lists MOD
    and TEST as the stage found them), the predecessor's edits in the worktree, an unrelated dirty tracked
    file the predecessor never baselined, and a refire run.json naming it via `resumed_from`."""
    root = seed_repo(tmp_path / "repo")
    _put(root, ".gitignore", "state/\nscratch/\n.coordinator-local/\n")
    _put(root, "pkg/__init__.py", "")
    _put(root, MOD, HEAD_MOD)
    _put(root, UNRELATED, "U = 1\n")
    _git(["add", ".gitignore", "pkg"], root)
    _git(["commit", "-q", "-m", "pkg"], root)
    _put(root, SIZING_REL, yaml.safe_dump({
        "schema": "sizing-object",
        "name": "refire fixture",
        "intent": f"Fix {MOD} and {TEST}.",
        "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch",
        "detents": [],
        "fork": None,
        "xl_exit": None,
        "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "ok", "accepted": None},
    }))
    pred_baseline = {MOD: fingerprint(root, MOD), TEST: None}
    _record(root, PRED, halted={"status": "halted", "halted": "x"}, manifest={"write_baseline": pred_baseline})
    _record(root, PRED, run={"sizing_rel": SIZING_REL})
    _put(root, MOD, PRED_MOD)
    _put(root, TEST, TEST_TEXT)
    _put(root, UNRELATED, "U = 2  # dirty before the chain began\n")
    _record(root, REFIRE, run={"sizing_rel": SIZING_REL, "resumed_from": PRED})
    return root


def _stage(root: Path, writes=WRITES) -> dict:
    return ask_stage.stage(root, run_id=REFIRE, sizing_rel=SIZING_REL, writes=list(writes)).foreign_at_baseline


def test_a_fresh_refire_stage_does_not_mark_the_predecessor_written_paths_foreign(chain):
    marker = _stage(chain)

    assert not {MOD, TEST} & set(marker), marker


def test_a_refire_holding_a_poisoned_inherited_marker_drops_the_chain_written_paths_on_its_next_stage(chain):
    head = _git(["rev-parse", "HEAD"], chain).strip()
    baseline = {MOD: fingerprint(chain, MOD), TEST: fingerprint(chain, TEST)}
    _record(
        chain, REFIRE, halted={"status": "halted", "halted": "x", "run_base_sha": head},
        manifest={"write_baseline": baseline, "foreign_at_baseline": dict(baseline)},
    )

    marker = _stage(chain)

    assert not {MOD, TEST} & set(marker), marker


def _mirror(root: Path, probe: list, overrides_for=WRITES) -> "object":
    paths, overrides = cov.own_delta(root, REFIRE, list(overrides_for))
    return cov.run_in_export(root, REFIRE, paths, probe, overrides)


@pytest.fixture
def no_peer(monkeypatch):
    monkeypatch.setattr(odi, "live_named", lambda *_a, **_k: {})
    monkeypatch.setattr(odi, "peers", lambda *_a, **_k: {})
    monkeypatch.setattr(odi, "live_holders", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])


def test_the_default_export_mirror_carries_the_predecessor_bytes_and_the_importing_test_passes(chain, no_peer):
    assert not {MOD, TEST} & set(_stage(chain))

    ran = _mirror(chain, [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST])

    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_a_path_a_live_peer_also_declares_reaches_the_mirror_at_head_plus_the_chains_hunks_only(
    chain, monkeypatch
):
    assert not {MOD, TEST} & set(_stage(chain))
    run_write_prints.record(chain, REFIRE, [MOD])
    _put(chain, MOD, PEER_MOD)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {MOD: "warp-peer-run"})
    monkeypatch.setattr(odi, "live_named", lambda _r, _id, paths: {p: ["warp-peer-run"] for p in paths if p == MOD})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: ["warp-peer-run"] for p in paths if p == MOD})
    monkeypatch.setattr(odi, "live_holders", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    # The run executes in the live tree (no export copy), so the split is asserted on `own_delta_detail`.
    paths, overrides, excluded = cov.own_delta_detail(chain, REFIRE, list(WRITES))
    probe = "raise SystemExit(0 if 'PEER' in open('pkg/mod.py', encoding='utf-8').read() else 3)"
    ran = cov.run_in_export(chain, REFIRE, paths, [sys.executable, "-c", probe], overrides)

    own = overrides[MOD].decode("utf-8")
    assert "def added" in own and "def old" in own and "PEER" not in own, own
    assert excluded[MOD] == ["warp-peer-run"], excluded
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_a_path_dirty_before_the_chain_began_and_never_written_by_it_stays_foreign(chain):
    marker = _stage(chain, [*WRITES, UNRELATED])

    assert UNRELATED in marker and not {MOD, TEST} & set(marker), marker


OWN_EVICTED = "pkg/own_evicted.py"
OWN_KEPT = "pkg/own_kept.py"
OWN_HEAD_TEXT = "OWN = 0\n"
OWN_DELTA_TEXT = "OWN = 1  # the halted run's own uncommitted delta\n"


def _commit_at_head(root: Path, rel: str, text: str) -> None:
    _put(root, rel, text)
    _git(["add", rel], root)
    _git(["commit", "-q", "-m", f"seed {rel}"], root)


def _evict_own_delta(root: Path, run_id: str, rel: str) -> None:
    """HEAD holds `rel` at `OWN_HEAD_TEXT`; the run halts with its own delta in the tree and parks it."""
    from coordinator_core.ops.dispatch_emit import halt_tree_evict

    _commit_at_head(root, rel, OWN_HEAD_TEXT)
    _put(root, rel, OWN_DELTA_TEXT)
    halt_tree_evict.evict(root, ask_stage.record_dir(root, run_id), [rel])


def test_the_default_export_mirror_of_a_halted_run_carries_its_evicted_own_blob_not_head(chain, no_peer):
    _evict_own_delta(chain, PRED, OWN_EVICTED)
    probe = "raise SystemExit(0 if 'own uncommitted delta' in open('pkg/own_evicted.py', encoding='utf-8').read() else 3)"

    paths, overrides = cov.own_delta(chain, PRED, WRITES)
    ran = cov.run_in_export(chain, PRED, paths, [sys.executable, "-c", probe], overrides)

    assert ran.returncode == 0, f"export mirror holds HEAD bytes for the evicted own path: {ran.stdout + ran.stderr}"


def test_a_refires_inherited_scope_names_the_predecessors_kept_and_evicted_paths(chain):
    from coordinator_core.ops.dispatch_emit import kept_work, refire_inherited_scope

    _evict_own_delta(chain, PRED, OWN_EVICTED)
    _put(chain, OWN_KEPT, OWN_DELTA_TEXT)
    kept_work.write(
        ask_stage.record_dir(chain, PRED), {},
        None, post_checkpoint={OWN_KEPT: kept_work.blob_sha((chain / OWN_KEPT).read_bytes())},
    )

    scope = refire_inherited_scope.inherited_scope(chain, {"run_id": PRED})

    assert "kept" in scope.get(OWN_KEPT, "") and "evicted" in scope.get(OWN_EVICTED, ""), scope


def test_a_missing_symbol_defined_in_a_predecessors_evicted_path_is_own_not_foreign(chain):
    from coordinator_core.ops.dispatch_emit import halt_tree_evict

    halt_tree_evict.evict(chain, ask_stage.record_dir(chain, PRED), [MOD])

    with pytest.raises(cov.ExportError) as caught:
        cov._check_overlay_imports(chain, [TEST], run_id=REFIRE)

    assert isinstance(caught.value, cov.OwnDeltaMissing), f"{type(caught.value).__name__}: {caught.value}"


def test_a_refire_whose_predecessor_evicted_blob_differs_from_head_is_not_recorded_already_at_head(chain):
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    _evict_own_delta(chain, PRED, OWN_EVICTED)
    _record(chain, REFIRE, halted={"status": "halted", "halted": "x", "run_id": REFIRE})
    head = _git(["rev-parse", "HEAD"], chain).strip()

    reply = halted_run_landed._handler({"run_id": REFIRE, "sha": head}, repo_root=chain)

    assert reply.get("ok") is not True and OWN_EVICTED in json.dumps(reply), reply


def test_a_halt_with_own_bytes_off_head_records_the_own_blob_in_evicted_json(chain):
    _evict_own_delta(chain, PRED, OWN_EVICTED)

    recorded = json.loads((ask_stage.record_dir(chain, PRED) / "evicted.json").read_text(encoding="utf-8"))

    assert recorded[OWN_EVICTED]["blob"] == fingerprint_blob(OWN_DELTA_TEXT), recorded


def fingerprint_blob(text: str) -> str:
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    return blob_sha(text.encode("utf-8"))


def test_the_default_export_mirror_of_a_refire_carries_its_predecessors_kept_blob_not_head(chain, no_peer):
    from coordinator_core.ops.dispatch_emit import kept_work

    _commit_at_head(chain, OWN_KEPT, OWN_HEAD_TEXT)
    pred_home = ask_stage.record_dir(chain, PRED)
    blob = fingerprint_blob(OWN_DELTA_TEXT)
    (pred_home / "withheld-blobs").mkdir(parents=True, exist_ok=True)
    (pred_home / "withheld-blobs" / blob).write_bytes(OWN_DELTA_TEXT.encode("utf-8"))
    kept_work.write(pred_home, {}, None, post_checkpoint={OWN_KEPT: blob})
    _put(chain, OWN_KEPT, OWN_DELTA_TEXT)
    probe = "raise SystemExit(0 if 'own uncommitted delta' in open('pkg/own_kept.py', encoding='utf-8').read() else 3)"

    paths, overrides = cov.own_delta(chain, REFIRE, WRITES)
    ran = cov.run_in_export(chain, REFIRE, paths, [sys.executable, "-c", probe], overrides)

    assert ran.returncode == 0, f"refire export mirror holds HEAD bytes for the predecessor's kept path: {ran.stdout + ran.stderr}"


def _resolve_missing_symbol(root: Path) -> dict:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    exc = SimpleNamespace(peer=MOD, symbol="added", importer=TEST, missing="symbol", module="pkg.mod")
    return co_tenant_owner.resolve(root, REFIRE, exc)


def test_resolve_calls_a_predecessors_evicted_path_own_while_its_bytes_match_the_recorded_blob(chain):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_tree_evict

    halt_tree_evict.evict(chain, ask_stage.record_dir(chain, PRED), [MOD])

    reply = _resolve_missing_symbol(chain)

    assert reply.get("cause") == co_tenant_owner.CAUSE_OWN_DELTA and reply.get("own_run") == PRED, reply


def test_resolve_never_calls_an_evicted_path_own_once_a_foreign_run_rewrote_its_bytes(chain):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner, halt_tree_evict

    halt_tree_evict.evict(chain, ask_stage.record_dir(chain, PRED), [MOD])
    _put(chain, MOD, PEER_MOD)

    reply = _resolve_missing_symbol(chain)

    assert reply.get("cause") != co_tenant_owner.CAUSE_OWN_DELTA, reply


def test_the_default_export_mirror_carries_an_evicted_tracked_edit_and_an_evicted_untracked_test(chain, no_peer):
    from coordinator_core.ops.dispatch_emit import halt_tree_evict

    halt_tree_evict.evict(chain, ask_stage.record_dir(chain, REFIRE), WRITES)

    paths, overrides = cov.own_delta(chain, REFIRE, WRITES)
    ran = cov.run_in_export(
        chain, REFIRE, paths, [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST], overrides,
    )

    assert ran.returncode == 0, f"mirror holds HEAD relay-style bytes for evicted own paths: {ran.stdout + ran.stderr}"


HALT_RUN = "ask-20261124T230000-ab12cd"
HALT_SCRIPT = "run.mjs"


def test_a_land_run_halt_then_the_review_mirror_carries_both_evicted_files_at_their_recorded_blobs(
    chain, no_peer, monkeypatch
):
    from coordinator_core.ops.dispatch_emit import halted_record_commit, land_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM

    monkeypatch.setattr(halted_record_commit, "_run_written", lambda *_a, **_k: list(WRITES))
    _put(chain, HALT_SCRIPT, "// script\n")
    rec = _record(
        chain, HALT_RUN, run={"sizing_rel": SIZING_REL},
        manifest={"write_baseline": {MOD: fingerprint_blob(HEAD_MOD), TEST: None}},
    )
    (rec / "ask.md").write_text("ask\n", encoding="utf-8")
    params = {
        "script_path": HALT_SCRIPT, "run_id": HALT_RUN, "run_token": run_token.mint(chain, HALT_RUN, HALT_SCRIPT),
        HALTED_RECORD_PARAM: {"halted": "ledger-check", "detail": "row R1 open"},
    }
    on_disk = {MOD: (chain / MOD).read_bytes(), TEST: (chain / TEST).read_bytes()}

    out = land_run._handler(params, repo_root=chain / ".git")

    # `state/` is ignored here, so the halt has nothing to commit: its record stays on disk only.
    assert out.get("nothing_to_commit") is True and not out.get("refused"), out
    recorded = json.loads((rec / "evicted.json").read_text(encoding="utf-8"))
    assert {p: recorded[p]["blob"] for p in WRITES} == {p: fingerprint_blob(b.decode("utf-8")) for p, b in on_disk.items()}, recorded
    assert {MOD: (chain / MOD).read_bytes(), TEST: (chain / TEST).read_bytes()} == on_disk, "the halt moved the tree"
    probe = (
        "import hashlib\n"
        "def blob(rel):\n"
        "    try:\n"
        "        data = open(rel, 'rb').read()\n"
        "    except OSError:\n"
        "        return None\n"
        "    return hashlib.sha1(b'blob %d\\0' % len(data) + data).hexdigest()\n"
        f"want = {json.dumps({p: recorded[p]['blob'] for p in WRITES})}\n"
        "bad = [p for p, sha in want.items() if blob(p) != sha]\n"
        "print('mirror differs from the recorded blob:', bad)\n"
        "raise SystemExit(1 if bad else 0)\n"
    )

    paths, overrides = cov.own_delta(chain, HALT_RUN, WRITES)
    ran = cov.run_in_export(chain, HALT_RUN, paths, [sys.executable, "-c", probe], overrides)

    assert ran.returncode == 0, f"review mirror does not hold the evicted blobs: {ran.stdout + ran.stderr}"


def test_a_hand_landed_close_naming_a_sha_that_carries_the_kept_hunks_succeeds_beside_a_peer_hunk(chain):
    from coordinator_core.ops.dispatch_emit import halted_run_landed, kept_work

    _commit_at_head(chain, OWN_KEPT, OWN_HEAD_TEXT)
    pred_home = ask_stage.record_dir(chain, PRED)
    blob = fingerprint_blob(OWN_DELTA_TEXT)
    (pred_home / "withheld-blobs").mkdir(parents=True, exist_ok=True)
    (pred_home / "withheld-blobs" / blob).write_bytes(OWN_DELTA_TEXT.encode("utf-8"))
    kept_work.write(pred_home, {}, None, post_checkpoint={OWN_KEPT: blob})
    _commit_at_head(chain, OWN_KEPT, OWN_DELTA_TEXT)
    landed = _git(["rev-parse", "HEAD"], chain).strip()
    _put(chain, OWN_KEPT, OWN_DELTA_TEXT + "PEER = 1\n")
    _record(chain, REFIRE, halted={"status": "halted", "halted": "x", "run_id": REFIRE})

    reply = halted_run_landed._handler({"run_id": REFIRE, "sha": landed}, repo_root=chain)

    assert reply.get("ok") is True, reply
