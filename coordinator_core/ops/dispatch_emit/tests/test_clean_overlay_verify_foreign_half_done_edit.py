"""The commit gate's clean-export test leg refuses only on a failure the run's own delta causes, never on a live sibling's half-done hunk in a shared path."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner, peer_hunk_gate, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runOwn"
MOD = "pkg/mod.py"
SEED = "tests/test_seed.py"
HEAD_LINES = [f"V{i:02d} = {i}\n" for i in range(1, 21)]
OWN_LINES = [*HEAD_LINES[:1], "V02 = 'own'\n", *HEAD_LINES[2:]]
BOTH_LINES = [*OWN_LINES[:17], "V18 = 'half-done'\n", *OWN_LINES[18:]]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """HEAD holds MOD; the run edited line 2 (write print recorded) and a live sibling run then edited line 18 in the same file."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pkg/__init__.py", "")
    _put(root, SEED, "def test_seed(): pass\n")
    _put(root, MOD, "".join(HEAD_LINES))
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    head_blob = _git(root, "rev-parse", f"HEAD:{MOD}")
    (record / "manifest.json").write_text(
        json.dumps({"write_baseline": {MOD: head_blob}, "review_declared_paths": [MOD]}), encoding="utf-8",
    )
    _put(root, MOD, "".join(OWN_LINES))
    run_write_prints.record(root, RUN, [MOD])
    _put(root, MOD, "".join(BOTH_LINES))
    measured = cov.measured_rev_record_path(root, RUN)
    measured.parent.mkdir(parents=True, exist_ok=True)
    measured.write_text(json.dumps({"paths": [SEED]}), encoding="utf-8")
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {MOD: "peer-run"})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: ("peer-run",))
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *_a, **_k: {"run_id": "peer-run", "state": "live"})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    monkeypatch.setattr(cov, "_snapshot_scope", lambda *_a, **_k: [])
    return root


def _gate(root, probe):
    return cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(root), "--", sys.executable, "-c", probe])


_READ = "t = open('pkg/mod.py', encoding='utf-8').read();"
_BROKEN_BY_FOREIGN = f"import sys; {_READ} sys.exit(3 if 'half-done' in t else 0)"
_BROKEN_BY_OWN = f"import sys; {_READ} sys.exit(4 if \"V02 = 'own'\" in t else 0)"


def test_a_live_siblings_half_done_hunk_that_breaks_the_test_does_not_refuse_the_clean_run(world, capsys):
    assert _gate(world, _BROKEN_BY_FOREIGN) == 0
    assert "FOREIGN_LIVE_HUNK_RED" in capsys.readouterr().err


def test_a_failure_the_runs_own_hunk_causes_still_refuses(world):
    assert _gate(world, _BROKEN_BY_OWN) == 4


def test_a_failure_present_with_and_without_the_siblings_hunk_still_refuses(world):
    probe = "import sys; sys.exit(5)"

    assert _gate(world, probe) == 5


def test_a_green_command_is_never_rerun_and_stays_green(world, capsys):
    assert _gate(world, "import sys; sys.exit(0)") == 0
    assert "FOREIGN_LIVE_HUNK_RED" not in capsys.readouterr().err
