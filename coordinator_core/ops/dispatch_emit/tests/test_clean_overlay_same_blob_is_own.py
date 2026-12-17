"""A blob two runs keep for a path is each run's own bytes; a peer's hunks are split out of every overlay path or none."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner, kept_work, peer_hunk_gate, review_edits, run_write_prints
from coordinator_core.ops.dispatch_emit import own_delta_index as odi
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "runA"
PEER = "peerB"
SPLIT = "a.txt"
WHOLE = "b.txt"
TRIM = "c.txt"
HEAD_LINES = [f"line {i:02d}\n" for i in range(1, 21)]
OWN_LINES = [*HEAD_LINES[:1], "line 02 run edit\n", *HEAD_LINES[2:]]
BOTH_LINES = [*OWN_LINES[:17], "line 18 peer edit\n", *OWN_LINES[18:]]
PEER_ONLY_LINES = [*HEAD_LINES[:17], "line 18 peer edit\n", *HEAD_LINES[18:]]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args, stdin=None):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, input=None if stdin is None else stdin.encode("utf-8"),
        **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _text(lines) -> str:
    return "".join(lines)


def _blob(root, lines) -> str:
    return _git(root, "hash-object", "-w", "--stdin", stdin=_text(lines)).strip()


def _keep(root, run_id, paths) -> None:
    record = root / RECORD_DIR_ROOT / run_id
    record.mkdir(parents=True, exist_ok=True)
    kept_work.write(record, {"c1": {"paths": dict(paths)}}, None)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    for rel in (SPLIT, WHOLE, TRIM):
        (root / rel).write_text(_text(HEAD_LINES), encoding="utf-8", newline="")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    record = root / RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    baseline = {rel: _git(root, "rev-parse", f"HEAD:{rel}").strip() for rel in (SPLIT, WHOLE, TRIM)}
    (record / "manifest.json").write_text(
        json.dumps({"write_baseline": baseline, "review_declared_paths": [SPLIT, WHOLE, TRIM]}), encoding="utf-8",
    )
    (root / SPLIT).write_text(_text(OWN_LINES), encoding="utf-8", newline="")
    run_write_prints.record(root, RUN, [SPLIT])
    for rel in (SPLIT, WHOLE, TRIM):
        (root / rel).write_text(_text(BOTH_LINES), encoding="utf-8", newline="")
    _git(root, "update-index", "--cacheinfo", f"100644,{_blob(root, PEER_ONLY_LINES)},{SPLIT}")
    assert _git(root, "status", "--porcelain", "--", SPLIT).startswith("MM")
    named = {SPLIT, WHOLE, TRIM}
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {p: PEER for p in named})
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda _root, path, *, exclude_run_id: (PEER,) if path in named else ())
    monkeypatch.setattr(odi, "live_named", lambda _r, _id, paths: {p: [PEER] for p in paths if p in named})
    monkeypatch.setattr(odi, "peers", lambda _r, _id, paths: {p: [PEER] for p in paths if p in named})
    monkeypatch.setattr(odi, "live_holders", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    return root


def _delta(root):
    return cov.own_delta(root, RUN, [])


def _main_mirror(root, capsys, rel) -> str:
    probe = f"import sys; sys.stdout.buffer.write(open({rel!r}, 'rb').read())"
    code = cov.main(["--run-id", RUN, "--repo-root", str(root), "--export-run", "--", sys.executable, "-c", probe])
    out = capsys.readouterr()
    assert code == 0, out.err
    return out.out


def test_two_runs_keeping_one_blob_carry_it_whole_through_main(repo, capsys):
    shared = _blob(repo, BOTH_LINES)
    _keep(repo, RUN, {SPLIT: shared})
    _keep(repo, PEER, {SPLIT: shared})

    assert _main_mirror(repo, capsys, SPLIT) == _text(BOTH_LINES)


def test_own_delta_overrides_a_claims_split_path_with_the_blob_a_peer_also_keeps(repo):
    shared = _blob(repo, BOTH_LINES)
    _keep(repo, RUN, {SPLIT: shared})
    _keep(repo, PEER, {SPLIT: shared})

    _paths, overrides = _delta(repo)

    assert overrides.get(SPLIT, (repo / SPLIT).read_bytes()) == _text(BOTH_LINES).encode("utf-8")


def test_a_peer_kept_whole_in_one_overlay_path_is_not_split_out_of_another(repo):
    _keep(repo, RUN, {SPLIT: _blob(repo, OWN_LINES)})
    _keep(repo, PEER, {SPLIT: _blob(repo, PEER_ONLY_LINES)})

    _paths, overrides = _delta(repo)

    assert overrides.get(WHOLE, (repo / WHOLE).read_bytes()) == _text(BOTH_LINES).encode("utf-8")
    assert overrides.get(SPLIT, (repo / SPLIT).read_bytes()) == _text(BOTH_LINES).encode("utf-8")


def test_a_peer_with_a_different_blob_is_still_trimmed_when_no_path_keeps_it_whole(repo):
    _keep(repo, RUN, {TRIM: _blob(repo, OWN_LINES)})
    _keep(repo, PEER, {TRIM: _blob(repo, PEER_ONLY_LINES)})
    for rel in (SPLIT, WHOLE):
        (repo / rel).write_text(_text(HEAD_LINES), encoding="utf-8", newline="")
    _git(repo, "update-index", "--cacheinfo", f"100644,{_blob(repo, HEAD_LINES)},{SPLIT}")

    _paths, overrides = _delta(repo)

    assert overrides[TRIM] == _text(OWN_LINES).encode("utf-8")


@pytest.mark.parametrize("fault", ["missing", "raises"])
def test_an_unreadable_shared_blob_leaves_the_path_to_the_split(repo, monkeypatch, fault):
    from coordinator_core.git import git_objects

    shared = _blob(repo, BOTH_LINES)
    real = git_objects.read_object

    def unreadable(git_dir, sha, *a, **k):
        if sha != shared:
            return real(git_dir, sha, *a, **k)
        if fault == "raises":
            raise OSError("object store unreadable")
        return None

    monkeypatch.setattr(git_objects, "read_object", unreadable)
    _keep(repo, RUN, {SPLIT: shared})
    _keep(repo, PEER, {SPLIT: shared})
    for rel in (WHOLE, TRIM):
        (repo / rel).write_text(_text(HEAD_LINES), encoding="utf-8", newline="")

    _paths, overrides = _delta(repo)

    assert overrides[SPLIT] == _text(OWN_LINES).encode("utf-8")
