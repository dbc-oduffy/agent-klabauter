"""dispatch.ask_gate recovers a chained run's linked-worktree checkout from its run record, and only then."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "warp-fixture-run"
PARAMS = {"sizing_path": "state/sizings/x.yaml", "run_id": RUN, "chain_emit": True}


class _Probe:
    def __init__(self) -> None:
        self.body_roots: list = []
        self.leg_roots: list = []


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> _Probe:
    seen = _Probe()

    def body(params, root):
        seen.body_roots.append(root)
        return {"arm": "m_plus"}

    def leg(params, out, root):
        seen.leg_roots.append(root)
        return out

    monkeypatch.setattr(ask_gate, "_gate_body", body)
    monkeypatch.setattr(ask_gate, "_close_gate_leg", leg)
    return seen


@pytest.fixture
def common(tmp_path: Path) -> Path:
    (tmp_path / "main" / ".git" / "worktrees").mkdir(parents=True)
    return tmp_path / "main" / ".git"


def _link(common: Path, name: str, *, foreign: bool = False, stale: bool = False) -> Path:
    """A linked checkout with forged admin files under `common`; `foreign` points commondir elsewhere."""
    checkout = common.parent.parent / name
    admin = common / "worktrees" / name
    checkout.mkdir()
    admin.mkdir()
    (admin / "gitdir").write_text(str(checkout / ".git") + "\n", encoding="utf-8")
    (admin / "commondir").write_text(("../../../other/.git" if foreign else "../..") + "\n", encoding="utf-8")
    if not stale:
        (checkout / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    return checkout


def _record(checkout: Path) -> None:
    rd = record_dir(checkout, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text("{}\n", encoding="utf-8")


def test_record_in_linked_checkout_binds_and_chain_emits_from_it(common, probe) -> None:
    wt = _link(common, "wt1")
    _record(wt)
    ask_gate._handler(dict(PARAMS), repo_root=common)
    assert probe.body_roots == [wt.resolve()] and probe.leg_roots == [wt.resolve()]


def test_no_owner_passes_repo_root_through_unchanged(common, probe) -> None:
    _link(common, "wt1")
    ask_gate._handler(dict(PARAMS), repo_root=common)
    assert probe.body_roots == [common] and probe.leg_roots == [common]


def test_record_only_in_main_checkout_passes_repo_root_through(common, probe) -> None:
    _link(common, "wt1")
    _record(common.parent)
    ask_gate._handler(dict(PARAMS), repo_root=common)
    assert probe.body_roots == [common] and probe.leg_roots == [common]


def test_two_owners_refuse(common, probe) -> None:
    for name in ("wt1", "wt2"):
        _record(_link(common, name))
    out = ask_gate._handler(dict(PARAMS), repo_root=common)
    assert out["halt"]["kind"] == "refusal" and "multiple worktrees" in out["halt"]["reason"]
    assert probe.body_roots == []


def test_main_and_linked_owners_refuse(common, probe) -> None:
    _record(_link(common, "wt1"))
    _record(common.parent)
    out = ask_gate._handler(dict(PARAMS), repo_root=common)
    assert out["halt"]["kind"] == "refusal"
    assert probe.body_roots == []


@pytest.mark.parametrize("kind", ["stale", "foreign"])
def test_stale_or_foreign_admin_dir_is_skipped(common, probe, kind) -> None:
    _record(_link(common, "bad", stale=kind == "stale", foreign=kind == "foreign"))
    good = _link(common, "good")
    _record(good)
    ask_gate._handler(dict(PARAMS), repo_root=common)
    assert probe.body_roots == [good.resolve()]


def test_without_chain_emit_nothing_is_scanned(common, probe, monkeypatch) -> None:
    _record(_link(common, "wt1"))
    monkeypatch.setattr(ask_gate, "_gate_worktree", lambda *a: pytest.fail("scanned"))
    params = {k: v for k, v in PARAMS.items() if k != "chain_emit"}
    ask_gate._handler(params, repo_root=common)
    assert probe.body_roots == [common]


@pytest.mark.parametrize("with_worktrees", [True, False])
def test_unsafe_run_id_refuses_before_the_scan(tmp_path, probe, with_worktrees) -> None:
    common = tmp_path / "main" / ".git"
    (common / "worktrees").mkdir(parents=True) if with_worktrees else common.mkdir(parents=True)
    out = ask_gate._handler({**PARAMS, "run_id": "../escape"}, repo_root=common)
    assert out["halt"]["kind"] == "refusal" and "safe path segment" in out["halt"]["reason"]
    assert probe.body_roots == []


def test_no_worktrees_dir_behaves_as_today(tmp_path, probe) -> None:
    common = tmp_path / "main" / ".git"
    common.mkdir(parents=True)
    ask_gate._handler(dict(PARAMS), repo_root=common)
    assert probe.body_roots == [common]
