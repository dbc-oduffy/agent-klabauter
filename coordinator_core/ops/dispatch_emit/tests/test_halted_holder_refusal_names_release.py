"""A landing refusal naming a halted holder of a path prints its release call; a resumed holder gets none."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import combined_landing as cl
from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit import release_halted_path as rhp
from coordinator_core.ops.dispatch_emit.tests import test_land_run_evicted_product_test_refused as evicted
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_cross_run_hunk import (  # noqa: F401
    RUN_A,
    X,
    _fire_b,
    repo,
)

PATH = "src/mod.py"
PEER = "ask-20261101T000000-bbbbbb"


def _peer(root, status: str, path: str = PATH) -> None:
    """A peer record holding ``path``; ``live`` writes no halt marker."""
    rdir = root / "state" / "warp" / PEER
    rdir.mkdir(parents=True, exist_ok=True)
    if status == "live":
        return
    doc = {"status": status, "run_id": PEER, "run_artifacts": {"withheld": {path: "halt-record-only"}}}
    (rdir / "halted.json").write_text(json.dumps(doc), encoding="utf-8")


def _call(root, path: str = PATH) -> str:
    return f'dispatch.release_halted_path {{"run_id": "{PEER}", "path": "{path}"'


def _hold(monkeypatch, root, status: str, path: str) -> None:
    """``path`` comes out of the hold scan as withheld by ``PEER``, whose record reads ``status``."""
    _peer(root, status, path)
    monkeypatch.setattr(land_run, "_new_red_gate", lambda *a, **k: {})
    monkeypatch.setattr(
        land_run, "foreign_halted_withheld",
        lambda _r, _run, _plan, paths, holders_out=None: {p: PEER for p in paths if p == path},
    )


@pytest.mark.spawns_process
@pytest.mark.parametrize("status", ["halted", "resumed", "live"])
def test_no_credited_landing_refusal_names_the_call(product_repo, monkeypatch, status):
    """C1's only path is held by the peer and C2, which shares it, did not finish: nothing is credited."""
    prod._author(product_repo, "src/a.py", "a = 1\n")
    prod._author(product_repo, "src/b.py", "b = 1\n")
    request = prod.CommitRequest(
        chunks=(
            prod.ChunkCommit(id="C1", title="t1", paths=("src/a.py",)),
            prod.ChunkCommit(id="C2", title="t2", paths=("src/a.py", "src/b.py")),
        ),
        plan_path=prod.PLAN,
    )
    prod._write(product_repo, prod.SCRIPT, "// emitted\n" + prod.render_marker(request) + "\n")
    prod._record_dir(product_repo)
    _hold(monkeypatch, product_repo, status, "src/a.py")

    out = prod._land(product_repo, incomplete_chunks=["C2"])

    assert out.get("refused") == "no-credited-chunk-landed", out
    assert (f"src/a.py is withheld by {PEER}" in out["error"]) is (status == "halted"), out
    assert (_call(product_repo, "src/a.py") in out["error"]) is (status == "halted"), out


@pytest.mark.spawns_process
@pytest.mark.parametrize("status", ["halted", "resumed", "live"])
def test_evicted_product_test_refusal_names_the_call(product_repo, monkeypatch, status):
    target = "pk/tests/support.py"
    _hold(monkeypatch, product_repo, status, target)

    out = evicted._helper_run(product_repo, withhold=False)

    assert out.get("refused") == land_run.TEST_PRODUCT_EVICTED, out
    assert (_call(product_repo, target) in out["error"]) is (status == "halted"), out


@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_overlay_refusal_text_names_the_call_only_for_a_halted_holder(tmp_path, status):
    _peer(tmp_path, status)
    for foreign, own in (({PATH: PEER}, {}), ({PATH: "unattributed"}, {PATH: f"withheld by {PEER}"})):
        text = land_run._overlay_refusal_text(foreign, own, "red", "d", "remedy", tmp_path)
        assert (_call(tmp_path) in text) is (status == "halted")


@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_nothing_to_commit_refusal_names_the_call(tmp_path, status):
    _peer(tmp_path, status)
    reply = land_run._halted_held_not_landed({PATH: PEER}, tmp_path)
    details = json.dumps([e["detail"] for e in reply["provenance"]])
    assert PEER in details
    assert (_call(tmp_path).replace('"', '\\"') in details) is (status == "halted")


@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_withheld_reason_suffix_and_holder_text(tmp_path, status):
    _peer(tmp_path, status)
    reason = f"withheld by {PEER}"
    suffix = land_run._release_suffix(tmp_path, land_run._withholder(reason), PATH)
    assert (_call(tmp_path) in suffix) is (status == "halted")
    assert land_run._withholder("peer-held") is None

    holder = {"kind": "halted-run", "run_id": PEER}
    if rhp.release_call(tmp_path, PEER, PATH):
        holder["release"] = {"op": rhp.OP_NAME, "params": {"run_id": PEER, "path": PATH, "reason": "r"}}
    text = land_run._holders_text({"holders": [holder]})
    assert PEER in text and (_call(tmp_path) in text) is (status == "halted")


@pytest.mark.parametrize("status", ["halted", "resumed"])
def test_combined_landing_held_refusal_names_the_call(tmp_path, monkeypatch, status):
    _peer(tmp_path, status)
    monkeypatch.setattr(cl, "main_worktree_root", lambda _p: tmp_path)
    monkeypatch.setattr(cl, "_staged_set", lambda *_a: ({PATH}, None))
    monkeypatch.setattr(cl, "_peer_holder", lambda *_a: (PATH, PEER))
    monkeypatch.setattr("coordinator_core.git.git_state.head_sha", lambda *_a, **_k: "a" * 40)

    reply = cl._handler({"paths": [PATH], "run_ids": ["ask-x"], "message": "m"}, tmp_path)

    assert "held by halted run" in json.dumps(reply)
    assert (rhp.OP_NAME in json.dumps(reply)) is (status == "halted")


@pytest.mark.spawns_process
@pytest.mark.parametrize("status", ["halted", "resumed", "live"])
def test_terminal_commit_settled_hunk_detail_names_the_call(repo, status):
    marker = repo / "state" / "warp" / RUN_A / "halted.json"
    doc = json.loads(marker.read_text(encoding="utf-8"))
    if status == "live":
        marker.unlink()
    else:
        marker.write_text(json.dumps({**doc, "status": status}), encoding="utf-8")

    out = _fire_b(repo)

    if status == "live":
        assert rhp.OP_NAME not in json.dumps(out), out
        return
    details = [e["detail"] for e in out["provenance"] if e["reason"] == "foreign-hunk-settled"]
    assert len(details) == 1 and RUN_A in details[0], out
    call = f'release with {rhp.OP_NAME} {{"run_id": "{RUN_A}", "path": "{X}"'
    assert (call in details[0]) is (status == "halted")
