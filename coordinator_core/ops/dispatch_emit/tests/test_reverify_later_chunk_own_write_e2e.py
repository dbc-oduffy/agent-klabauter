"""`python -m coordinator_core.ops.test_leg_run` (the review reverify leg) tests a mirror carrying every own write of the run, including a later chunk's: an earlier chunk's committed test imports a function and a new module only a later chunk wrote, the later chunk's writes recorded after the first own-delta capture, with a co-tenant also holding the shared module dirty."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_withheld_index, run_write_prints
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runLaterChunk"
PEER = "runCoTenant"
MOD = "pkg/mod.py"
NEWMOD = "pkg/newmod.py"
TEST = "pkg/tests/test_early.py"
NO_DETAIL = "pytest printed no exception or assertion detail"
ENGINE = Path(__file__).resolve().parents[4]
_PAD = "".join(f"PAD{i} = {i}\n" for i in range(12))
_BASE_MOD = f"VALUE = 1\nOTHER = 2\n{_PAD}"
_FILLER = "".join(f"    a{i} = {i}\n" for i in range(30))
_IMPORTS = "    import os\n    import sys\n    import json\n"
_PRINTED_BODY = f"{_FILLER}{_IMPORTS}    return 5\n"
_FINAL_BODY = f"{_IMPORTS}{_FILLER}    return 5\n"
_PRINTED_MOD = _BASE_MOD.replace(
    "OTHER = 2\n", f"OTHER = 2\n\n\ndef f():\n{_PRINTED_BODY}\n\n"
) + "\nRESULT = f()\n"
_PRINTED_PEER_MOD = _PRINTED_MOD.replace("OTHER = 2", "OTHER = 3")
_TEST_SRC = (
    "from pkg.mod import f\nfrom pkg.newmod import G\n\n\n"
    "def test_f():\n    assert f() == 5\n\n\ndef test_g():\n    assert G == 9\n"
)


def _git(root, *args, stdin=None):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, input=None if stdin is None else stdin.encode("utf-8"),
        **no_console_creationflags(),
    ).stdout.decode("utf-8").strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def run_repo(tmp_path, monkeypatch):
    """A repo whose HEAD holds chunk 1's test (importing `mod.f` and `newmod.G`, neither at HEAD) and the base
    module. Chunk 1's own-delta capture is on disk (`withheld-own-delta.json`, naming the test only); chunk 2's
    writes come from `_later_chunk`, after that capture."""
    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pytest.ini", "[pytest]\n")
    _put(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _put(root, "pkg/__init__.py", "")
    _put(root, "pkg/tests/__init__.py", "")
    _put(root, MOD, _BASE_MOD)
    _put(root, TEST, _TEST_SRC)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base with chunk 1 test")
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    baseline = {p: _git(root, "rev-parse", f"HEAD:{p}") for p in (MOD, TEST)}
    (record / "manifest.json").write_text(
        json.dumps({"review_declared_paths": [TEST, MOD], "write_baseline": baseline}), encoding="utf-8",
    )
    test_blob = _git(root, "rev-parse", f"HEAD:{TEST}")
    (record / "withheld-own-delta.json").write_text(json.dumps({TEST: test_blob}), encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _later_chunk(root, *, co_tenant=False):
    """Chunk 2: adds `f` to tracked `mod.py` and writes untracked `newmod.py`, recorded as write prints. With
    `co_tenant`, a halted peer run that declared and withheld `mod.py` edited the line `f` follows first, so
    the peer's change and `f` sit in one contiguous diff block. After the print, the worktree's `f` body moves
    its import lines (the shape of the cited run: the last print is not the final bytes)."""
    if co_tenant:
        peer = root / RECORD_DIR_ROOT / PEER
        peer.mkdir(parents=True)
        (peer / "manifest.json").write_text(json.dumps({"review_declared_paths": [MOD]}), encoding="utf-8")
        _put(root, MOD, _BASE_MOD.replace("OTHER = 2", "OTHER = 3"))
        run_write_prints.record(root, PEER, [MOD])
        halted_withheld_index.add_run(root, PEER, [MOD])
    _put(root, MOD, _PRINTED_PEER_MOD if co_tenant else _PRINTED_MOD)
    _put(root, NEWMOD, "G = 9\n")
    run_write_prints.record(root, RUN, [MOD, NEWMOD])
    _put(root, MOD, _PRINTED_PEER_MOD.replace(_PRINTED_BODY, _FINAL_BODY) if co_tenant else _PRINTED_MOD.replace(_PRINTED_BODY, _FINAL_BODY))


def _reverify(root, out):
    """The receipt of the live entry point as a subprocess: `--run-id` and `--out`, no other flag, no target."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ENGINE), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)}
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--repo-root", str(root), "--run-id", RUN,
         "--out", str(out), "--", TEST],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=300, **no_console_creationflags(),
    )
    assert out.is_file(), (proc.stdout, proc.stderr)
    return json.loads(out.read_text(encoding="utf-8"))


def _assert_mirror_verdict_is_the_runs_own(receipt):
    """The pass came from the own-bytes mirror itself, not from the leg's in-place rerun after a red mirror."""
    assert receipt["status"] == "pass", receipt
    assert receipt["tests_run"] == 2 and not receipt.get("failing"), receipt
    assert "own_tree" in receipt and "own_tree_skipped" not in receipt and "leg_retried" not in receipt, receipt
    assert "AttributeError" not in json.dumps(receipt) and NO_DETAIL not in json.dumps(receipt), receipt


def test_a_later_chunk_function_and_new_module_an_earlier_test_imports_pass_reverify(run_repo, tmp_path):
    _later_chunk(run_repo)

    receipt = _reverify(run_repo, tmp_path / "o.json")

    _assert_mirror_verdict_is_the_runs_own(receipt)


def test_the_same_run_with_a_co_tenant_also_holding_the_shared_module_passes_reverify_on_the_runs_bytes(run_repo, tmp_path):
    _later_chunk(run_repo, co_tenant=True)

    receipt = _reverify(run_repo, tmp_path / "o.json")

    _assert_mirror_verdict_is_the_runs_own(receipt)
    assert receipt["own_tree"]["overlaid"] == [], receipt
    assert "def f()" in (run_repo / MOD).read_text(encoding="utf-8") and (run_repo / NEWMOD).is_file()


def test_a_path_only_the_co_tenant_declared_stays_out_of_the_mirror(run_repo, tmp_path):
    _later_chunk(run_repo, co_tenant=True)
    _put(run_repo, "pkg/peer_only.py", "PEER = 1\n")
    peer_manifest = run_repo / RECORD_DIR_ROOT / PEER / "manifest.json"
    peer_manifest.write_text(json.dumps({"review_declared_paths": [MOD, "pkg/peer_only.py"]}), encoding="utf-8")

    receipt = _reverify(run_repo, tmp_path / "o.json")

    assert "pkg/peer_only.py" not in receipt.get("own_tree", {}).get("overlaid", []), receipt


def test_the_own_hunk_split_of_a_path_no_peer_holds_keeps_the_def_beside_its_call_site(run_repo):
    """The e495cc shape: one hunk holds the new def whose imports moved after the last print, a second the call site."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify

    _later_chunk(run_repo)

    split = clean_overlay_verify.own_hunk_overrides(run_repo, RUN, [MOD])

    text = split.get(MOD, b"").decode()
    assert not text or "def f()" in text, text
