"""review.prep never stale-pins a declared path whose only drift from base is a live peer's uncommitted hunk; a foreign
commit past base on that path still does."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import review_prep as rp
from coordinator_core.ops.dispatch_emit import co_tenant_owner
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "warp-2026-12-11-peer-held-pin-aaaaaa-20261211T100000-bbbbbb"
SESSION = "sess-own"
OWN = "pkg/own.py"
SHARED = "tests/test_shared.py"
HEAD_TEXT = "".join(f"line {i:02d}\n" for i in range(1, 21))
PEER_TEXT = HEAD_TEXT.replace("line 18\n", "line 18 peer edit\n")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "core.autocrlf", "false")
    for rel in (OWN, SHARED):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(HEAD_TEXT, encoding="utf-8", newline="")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    record = record_dir(tmp_path, RUN)
    record.mkdir(parents=True, exist_ok=True)
    (record / "measured-touched.json").write_text(json.dumps([OWN]), encoding="utf-8")
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: ("peer-run",))
    return tmp_path


def _stale(repo: Path, base: str) -> list:
    held = {SHARED: ["59f2713a"]}
    stale, _status = rp.stale_pins(repo, RUN, base, [OWN, SHARED], SESSION, held)
    return stale


def test_a_peer_s_uncommitted_hunk_on_a_pinned_path_is_not_a_stale_pin(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / SHARED).write_text(PEER_TEXT, encoding="utf-8", newline="")

    assert _stale(repo, base) == []


def test_a_foreign_commit_past_base_on_the_pinned_path_is_still_a_stale_pin(repo):
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / SHARED).write_text(PEER_TEXT, encoding="utf-8", newline="")
    _git(repo, "add", SHARED)
    _git(repo, "commit", "-q", "-m", "foreign commit")

    stale = _stale(repo, base)

    assert len(stale) == 1 and stale[0].startswith(SHARED)


def test_an_undeclared_peer_free_drift_is_still_a_stale_pin(repo, monkeypatch):
    base = _git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: ())
    (repo / SHARED).write_text(PEER_TEXT, encoding="utf-8", newline="")

    stale, _status = rp.stale_pins(repo, RUN, base, [OWN, SHARED], SESSION, {})

    assert stale == [SHARED]


def test_a_pinned_path_the_run_owns_as_a_coordination_artifact_is_not_a_stale_pin(repo, monkeypatch):
    base = _git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(rp, "_own_coordination_artifacts", lambda *_a, **_k: frozenset({SHARED}))
    (repo / SHARED).write_text(PEER_TEXT, encoding="utf-8", newline="")

    stale, _status = rp.stale_pins(repo, RUN, base, [OWN, SHARED], SESSION, {})

    assert stale == []


def test_an_unresolvable_own_artifact_lookup_exempts_no_pinned_path(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_artifact_ownership as rao

    def _boom(*_a, **_k):
        raise OSError("record unreadable")

    base = _git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(rao, "own_artifact_paths", _boom)
    (repo / SHARED).write_text(PEER_TEXT, encoding="utf-8", newline="")

    assert rp._own_coordination_artifacts(repo, RUN) == frozenset()
    stale, _status = rp.stale_pins(repo, RUN, base, [OWN, SHARED], SESSION, {})

    assert stale == [SHARED]
