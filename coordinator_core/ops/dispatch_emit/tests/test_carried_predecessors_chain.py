"""`carried_predecessors` keeps halted or superseded never-landed predecessors; `chain_recorded_own_delta` merges their deltas under the run's own."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import closure_recovery, halted_run, hunk_provenance as hp, landing_integrity

ROOT = Path("/nonexistent-root")


def _wire(monkeypatch, chain, markers, landed=()):
    monkeypatch.setattr(landing_integrity, "_resumed_chain", lambda root, rid: list(chain))
    monkeypatch.setattr(halted_run, "read_strict", lambda d: markers[Path(d).name])
    monkeypatch.setattr(closure_recovery, "run_landed_sha", lambda root, rid: "f" * 40 if rid in landed else None)


def test_only_halted_or_superseded_unlanded_predecessors_are_carried(monkeypatch):
    markers = {
        "p-halted": {"status": halted_run.STATUS_HALTED},
        "p-super": {"status": halted_run.STATUS_SUPERSEDED},
        "p-landed": {"status": halted_run.STATUS_HALTED},
        "p-resumed": {"status": halted_run.STATUS_RESUMED},
        "p-none": None,
    }
    _wire(monkeypatch, list(markers), markers, landed={"p-landed"})

    assert hp.carried_predecessors(ROOT, "me") == ["p-halted", "p-super"]


def test_an_unreadable_marker_is_skipped_with_an_advisory(monkeypatch, capsys):
    _wire(monkeypatch, ["p-bad", "p-ok"], {"p-ok": {"status": halted_run.STATUS_HALTED}})
    real = halted_run.read_strict

    def read(d):
        if Path(d).name == "p-bad":
            raise ValueError("torn")
        return real(d)

    monkeypatch.setattr(halted_run, "read_strict", read)

    assert hp.carried_predecessors(ROOT, "me") == ["p-ok"]
    assert "p-bad" in capsys.readouterr().err


def test_an_unreadable_chain_carries_nothing_with_an_advisory(monkeypatch, capsys):
    def boom(root, rid):
        raise RuntimeError("ledger gone")

    monkeypatch.setattr(landing_integrity, "_resumed_chain", boom)

    assert hp.carried_predecessors(ROOT, "me") == []
    assert "chain not read" in capsys.readouterr().err


def test_the_runs_own_delta_wins_over_a_predecessors(monkeypatch):
    deltas = {"me": {"a.py": "own"}, "p1": {"a.py": "pred", "b.py": "pb"}}
    monkeypatch.setattr(hp, "carried_predecessors", lambda root, rid: ["p1"])
    monkeypatch.setattr(hp, "recorded_own_delta", lambda root, name: deltas[name])

    assert hp.chain_recorded_own_delta(ROOT, "me") == {"a.py": "own", "b.py": "pb"}
