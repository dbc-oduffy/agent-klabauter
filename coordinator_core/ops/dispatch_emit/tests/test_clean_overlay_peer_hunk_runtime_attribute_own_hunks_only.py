"""A run-touched file whose peer hunk calls a name only an uncommitted peer copy of a sibling module defines (an AttributeError at test runtime, not an ImportError) reaches the clean mirror at HEAD plus the run's own hunks; a block the run's and the peer's lines share halts by name (`overlay_inseparable`), never as a red fix attributed to the run."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import halted_withheld_index, run_token, run_write_prints
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "ask-20261213T000000-aaaaaa"
PEER = "ask-20261213T000000-bbbbbb"
MOD = "stage.py"
SIB = "staged.py"
TEST = "test_stage.py"
FILLER = "".join(f"FILL_{i:02d} = {i}\n" for i in range(12))
MOD_HEAD = "import staged\n\n\ndef base():\n    return 1\n\n" + FILLER
MOD_OWN = MOD_HEAD + "\n\ndef own():\n    return base() + 1\n"
PEER_CALL = "    return staged.verify(1)\n"
MOD_SEPARABLE = MOD_OWN.replace("    return 1\n", PEER_CALL, 1)
MOD_OWN_MERGE_BASE = MOD_OWN.replace("def base():\n", "def base():  # own\n", 1)
MOD_MERGED = MOD_OWN_MERGE_BASE.replace("    return 1\n", PEER_CALL, 1)
SIB_HEAD = "def other():\n    return 0\n"
SIB_PEER = SIB_HEAD + "\n\nclass StagedBodyRefused(Exception):\n    pass\n\n\ndef verify(value):\n    return value\n"
TEST_HEAD = "from stage import base\n\n\ndef test_base():\n    assert base() == 1\n"
TEST_OWN = "from stage import base, own\n\n\ndef test_base():\n    assert base() == 1\n\n\ndef test_own():\n    assert own() == 2\n"
PROBE = (
    "import hashlib, os, sys\n"
    "def held(a):\n"
    "    path, want = a.lstrip('?').split('=')\n"
    "    if a.startswith('?') and not os.path.exists(path):\n"
    "        return want\n"
    "    return hashlib.sha1(open(path, 'rb').read()).hexdigest()\n"
    "bad = [a for a in sys.argv[1:] if held(a) != a.split('=')[1]]\n"
    "print('NOT-AT-EXPECTED-BYTES', bad, file=sys.stderr)\n"
    "sys.exit(3 if bad else 0)\n"
)


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _manifest(root, run_id, **fields):
    manifest = cov.measured_rev_record_path(root, run_id).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(fields), encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


def _build(root, peer_view):
    """HEAD holds stage.py, staged.py and test_stage.py. The run edits stage.py and its test (prints recorded); then the halted peer PEER rewrites stage.py to `peer_view` (its hunk calls staged.verify) and rewrites staged.py to define the names (prints recorded), a file the run never touched."""
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, MOD, MOD_HEAD)
    _put(root, SIB, SIB_HEAD)
    _put(root, TEST, TEST_HEAD)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    head_blob = _git(root, "rev-parse", f"HEAD:{MOD}")
    _manifest(root, RUN, write_baseline={MOD: head_blob}, review_declared_paths=[MOD, TEST])
    _put(root, MOD, MOD_OWN_MERGE_BASE if peer_view == MOD_MERGED else MOD_OWN)
    _put(root, TEST, TEST_OWN)
    run_write_prints.record(root, RUN, [MOD, TEST])
    _put(root, MOD, peer_view)
    _put(root, SIB, SIB_PEER)
    _manifest(
        root, PEER, write_baseline={MOD: head_blob}, review_declared_paths=[MOD, SIB],
        rows=[{"writes": [MOD, SIB]}],
    )
    run_write_prints.record(root, PEER, [MOD, SIB])
    run_dir = record_dir(root, PEER)
    run_dir.mkdir(parents=True, exist_ok=True)
    withheld = {p: "kept" for p in (MOD, SIB)}
    (run_dir / "halted.json").write_text(json.dumps({"status": "halted", "run_artifacts": {"withheld": withheld}}), encoding="utf-8")
    halted_withheld_index.add_run(root, PEER, [MOD, SIB], declared=[MOD, SIB])


def _live_peer(monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *_a, **_k: (PEER,))
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *_a, **_k: {"run_id": PEER, "state": "live"})


@pytest.fixture
def separable(tmp_path, monkeypatch):
    _live_peer(monkeypatch)
    root = tmp_path / "sep"
    _build(root, MOD_SEPARABLE)
    return root


@pytest.fixture
def merged(tmp_path, monkeypatch):
    _live_peer(monkeypatch)
    root = tmp_path / "merged"
    _build(root, MOD_MERGED)
    return root


def _export(root, *cmd):
    return cov.main(["--export-run", "--run-id", RUN, "--repo-root", str(root), "--", *cmd])


def test_the_own_delta_export_is_green_though_a_peer_hunk_calls_a_name_only_an_uncommitted_sibling_defines(separable):
    code = _export(separable, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST)

    assert code == 0


def test_the_mirror_holds_the_run_touched_file_at_head_plus_the_run_s_hunk_only(separable):
    code = _export(separable, sys.executable, "-c", PROBE, f"{MOD}={_sha1(MOD_OWN)}")

    assert code == 0


def test_a_peer_only_sibling_the_run_never_touched_stays_at_head_in_the_mirror(separable):
    code = _export(separable, sys.executable, "-c", PROBE, f"{SIB}={_sha1(SIB_HEAD)}")

    assert code == 0


def test_a_block_the_run_and_the_peer_share_halts_as_overlay_inseparable_naming_file_peer_lines_owner_and_next_action(merged, capfd):
    _export(merged, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST)

    err = capfd.readouterr().err
    assert "overlay_inseparable" in err, err
    assert MOD in err and PEER in err and "peer hunk lines" in err and "next action" in err, err
    assert "ran zero tests" not in err and "test_infra_failure" not in err and "AttributeError" not in err, err
