"""A landing file that calls a changed top-level name of a run-edited file the commit omits.

A free file rides the commit; a file a peer or duplicate run holds refuses the landing and leaves HEAD
unmoved; an omitted file whose changed names nothing in the landing reads stays out without a refusal.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo as product_repo  # noqa: F401
from coordinator_core.session import touch_record
from coordinator_core.ops.dispatch_emit.tests._git_fixture import head_before_record_commits, journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

CALLEE = "pk/m.py"
CALLER = "pk/u.py"
M_BASE = "def f(a):\n    return a\n\n\ndef g():\n    return 0\n"
M_SIGNATURE = M_BASE.replace("def f(a):", "def f(a, base_ref=None):")
M_UNRELATED = M_BASE.replace("return 0", "return 1")
U_BASE = "from pk.m import f\n\n\ndef run():\n    return f(1)\n"
U_NEW = U_BASE.replace("f(1)", 'f(1, base_ref="main")')


def _seed(root: Path) -> None:
    prod._write(root, "pk/__init__.py", "")
    prod._write(root, CALLEE, M_BASE)
    prod._write(root, CALLER, U_BASE)
    prod._git(["add", "."], root)
    prod._git(["commit", "-q", "-m", "seed pk"], root)


def _run(root: Path, callee_text: str, monkeypatch, *, holder: str | None, declare: tuple = (CALLER,)) -> dict:
    """The run declares ``declare`` (``CALLER`` only by default) and edits both files; ``CALLEE`` is in the review-prep whole diff."""
    _seed(root)
    for rel, text in ((CALLER, U_NEW), (CALLEE, callee_text)):
        journaled_write(root, prod.RUN, rel, text)
        prod._author(root, rel, text)
    prod._declare(root, *declare)
    prod._record_dir(root)
    digest = touch_record.compute_content_hash(root / CALLEE)
    monkeypatch.setattr(land_run, "_reconcile_prep", lambda *a, **k: ({CALLEE: digest}, None, True))
    if holder:
        real = land_run._peer_held

        def held(r, paths, *a, **kw):
            out = real(r, paths, *a, **kw)
            out.update({p: [holder] for p in paths if p == CALLEE})
            return out

        monkeypatch.setattr(land_run, "_peer_held", held)
    return prod._land(root, inline_review=reviewed())


def test_free_callee_with_a_changed_signature_rides_the_commit(product_repo, monkeypatch):
    out = _run(product_repo, M_SIGNATURE, monkeypatch, holder=None)

    assert out["committed"] is True and out.get("refused") is None, out
    tree = prod._tree(product_repo)
    assert CALLEE in tree and CALLER in tree, tree


def test_duplicate_run_holding_the_callee_refuses_and_leaves_head(product_repo, monkeypatch):
    out = _run(product_repo, M_SIGNATURE, monkeypatch, holder="dup-run-session")

    assert out["committed"] is False and out["refused"] == land_run.NEEDED_PATH_OMITTED, out
    assert out["paths"] == [CALLEE], out
    entry = out["needed_by"][0]
    assert entry["path"] == CALLEE and entry["needed_by"] == [{"importer": CALLER, "name": "f"}], out
    assert entry["holder"], out
    assert entry["holders"] == [{"kind": "session", "session_id": "dup-run-session"}], out
    assert "session dup-run-session" in out["error"], out
    assert prod._git(["log", "-1", "--format=%s", head_before_record_commits(product_repo)], product_repo).strip() == "seed pk"


def test_callee_whose_unrelated_name_changed_lands_without_it(product_repo, monkeypatch):
    out = _run(product_repo, M_UNRELATED, monkeypatch, holder="dup-run-session")

    assert out["committed"] is True and out.get("refused") is None, out
    tree = prod._tree(product_repo)
    assert CALLER in tree and CALLEE not in tree, tree


def test_gate_splits_free_from_barred_and_names_the_withhold(product_repo):
    root = product_repo
    _seed(root)
    prod._write(root, CALLER, U_NEW)
    prod._write(root, CALLEE, M_SIGNATURE)
    kw = dict(
        session_id=prod.SELF, rid=prod.RUN, script_path=prod.SCRIPT, plan_rel=None, run_base=None,
        minted_before=None, own_run_ids=(prod.RUN, None),
    )

    carry, refusal = land_run._needed_path_gate(root, [CALLER], [], {CALLEE}, reasons={}, barred=set(), **kw)
    assert carry == [CALLEE] and refusal == []

    carry, refusal = land_run._needed_path_gate(
        root, [CALLER], [], {CALLEE}, reasons={CALLEE: "withheld by run-x"}, barred={CALLEE}, **kw,
    )
    assert carry == [] and refusal[0]["holder"] == "withheld by run-x", refusal


HALTED_A = "warp-2026-12-01-a-20261201T000000-aaaaaa"
HALTED_B = "warp-2026-12-01-b-20261201T000000-bbbbbb"
LANDED = "ask-20261201T000000-cccccc"


def _truth(monkeypatch, *held: str) -> None:
    """The holder truth calls exactly ``held`` the runs holding ``CALLEE``."""
    from coordinator_core.ops.dispatch_emit import path_holders

    monkeypatch.setattr(path_holders, "held_by", lambda root, paths, **k: {p: sorted(held) for p in paths})


def _halted_index(monkeypatch, holder: str) -> None:
    """The halted index names ``holder`` for ``CALLEE``; the holder's hold is not released."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index

    monkeypatch.setattr(halted_withheld_index, "withheld_by_path", lambda root: {CALLEE: holder})
    monkeypatch.setattr(halted_hold_release, "still_held_by_index", lambda root, held, *a, **k: dict(held))


def test_gate_carries_a_halted_runs_withheld_path_and_names_it(product_repo, monkeypatch):
    root = product_repo
    _seed(root)
    prod._write(root, CALLER, U_NEW)
    prod._write(root, CALLEE, M_SIGNATURE)
    _halted_index(monkeypatch, "halted-run-x")
    kw = dict(
        session_id=prod.SELF, rid=prod.RUN, script_path=prod.SCRIPT, plan_rel=None, run_base=None,
        minted_before=None, own_run_ids=(prod.RUN, None),
    )

    advisories: list = []
    carry, refusal = land_run._needed_path_gate(
        root, [CALLER], [], {CALLEE}, reasons={}, barred=set(), advisories=advisories, **kw,
    )
    assert carry == [CALLEE] and refusal == []
    assert advisories == [{"path": CALLEE, "halted_run": "halted-run-x"}]

    carry, refusal = land_run._needed_path_gate(
        root, [CALLER], [], {CALLEE}, reasons={CALLEE: "withheld"}, barred={CALLEE}, advisories=advisories, **kw,
    )
    assert carry == [] and refusal[0]["holder"] == "withheld", (carry, refusal)


def test_refusal_names_each_halted_holder_with_its_release_call(product_repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index

    root = product_repo
    _seed(root)
    prod._write(root, CALLER, U_NEW)
    prod._write(root, CALLEE, M_SIGNATURE)
    # A release call is printed only for a run whose marker reads `halted`.
    prod._write(
        root, f"state/warp/{HALTED_A}/halted.json",
        '{"status": "halted", "run_artifacts": {"withheld": {"%s": "halt-record-only"}}}' % CALLEE,
    )
    entry = halted_withheld_index.RunEntry((CALLEE,), None, {}, (), 0)
    monkeypatch.setattr(halted_withheld_index, "entries", lambda r, unreadable=None: {HALTED_A: entry, HALTED_B: entry})
    monkeypatch.setattr(
        halted_hold_release, "still_held_by_index", lambda r, held, *a, **k: {} if HALTED_B in held.values() else dict(held),
    )
    _truth(monkeypatch, HALTED_A, HALTED_B)
    kw = dict(
        session_id=prod.SELF, rid=prod.RUN, script_path=prod.SCRIPT, plan_rel=None, run_base=None,
        minted_before=None, own_run_ids=(prod.RUN, None),
    )

    carry, refusal = land_run._needed_path_gate(
        root, [CALLER], [], {CALLEE}, reasons={CALLEE: "peer-held"}, barred={CALLEE}, **kw,
    )

    assert carry == [] and refusal[0]["holder"] == "peer-held", (carry, refusal)
    named = [h for h in refusal[0]["holders"] if h["kind"] == "halted-run"]
    assert [h["run_id"] for h in named] == [HALTED_A], refusal
    assert named[0]["release"]["op"] == "dispatch.release_halted_path"
    assert named[0]["release"]["params"]["run_id"] == HALTED_A and named[0]["release"]["params"]["path"] == CALLEE
    text = land_run._holders_text(refusal[0])
    assert HALTED_A in text and "dispatch.release_halted_path" in text and HALTED_B not in text, text
    assert "peer-held" not in text, text


def test_refusal_names_neither_a_landed_live_claim_nor_a_bucket_token(product_repo, monkeypatch):
    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_withheld_index

    root = product_repo
    _seed(root)
    prod._write(root, CALLER, U_NEW)
    prod._write(root, CALLEE, M_SIGNATURE)
    entry = halted_withheld_index.RunEntry((CALLEE,), None, {}, (), 0)
    monkeypatch.setattr(halted_withheld_index, "entries", lambda r, unreadable=None: {HALTED_A: entry, LANDED: entry})
    monkeypatch.setattr(halted_hold_release, "still_held_by_index", lambda r, held, *a, **k: dict(held))
    monkeypatch.setattr(warp_run_deliverable, "_live_claim_scan", lambda *a, **k: {CALLEE: [(0, LANDED, "sid-landed")]})
    _truth(monkeypatch, HALTED_A)
    kw = dict(
        session_id=prod.SELF, rid=prod.RUN, script_path=prod.SCRIPT, plan_rel=None, run_base=None,
        minted_before=None, own_run_ids=(prod.RUN, None),
    )

    carry, refusal = land_run._needed_path_gate(
        root, [CALLER], [], {CALLEE}, reasons={CALLEE: "withheld"}, barred={CALLEE}, **kw,
    )

    assert carry == [], carry
    assert [(h["kind"], h["run_id"]) for h in refusal[0]["holders"]] == [("halted-run", HALTED_A)], refusal
    text = land_run._holders_text(refusal[0])
    assert HALTED_A in text and LANDED not in text and "withheld" not in text and "note" not in text, text


def test_no_held_run_states_the_bucket_as_a_reason_not_a_holder(product_repo, monkeypatch):
    _truth(monkeypatch)
    text = land_run._holders_text({"holder": "withheld", "holders": []})

    assert text == "no run holds it (withheld)", text


def test_landing_carries_a_callee_a_halted_run_withholds_with_an_advisory(product_repo, monkeypatch):
    _halted_index(monkeypatch, "halted-run-x")
    monkeypatch.setattr(
        land_run, "foreign_halted_withheld", lambda *a, **k: {CALLEE: "halted-run-x"},
    )

    out = _run(product_repo, M_SIGNATURE, monkeypatch, holder=None, declare=(CALLER, CALLEE))

    assert out["committed"] is True and out.get("refused") is None, out
    assert CALLEE in prod._tree(product_repo)
    assert out.get("halted_hold_advisory") == [{"path": CALLEE, "halted_run": "halted-run-x"}], out
