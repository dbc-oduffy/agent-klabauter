"""A path a halted run names as co-tenant reaches review at HEAD plus the asking run's own hunks, the halted run's hunks excluded."""
from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_withheld_index, peer_hunk_gate, review_edits, run_write_prints, stage_wait
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halted_record_ledger import _co_tenant_print
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ASKER = "ask-20261128T064754-423d66"
HALTED = "warp-2026-11-28-takeover-own-writes-not-foreign-cdffc5-20261128T051056-f97c57"
PATH = "a.py"
HEAD_LINES = [f"line {i:02d}\n" for i in range(1, 31)]
OWN_LINES = [*(f"own {i:02d}\n" for i in range(1, 4)), *HEAD_LINES[3:]]
HALTED_LINES = [*HEAD_LINES[:19], *(f"halted {i:02d}\n" for i in range(20, 23)), *HEAD_LINES[22:]]
BOTH_LINES = [*OWN_LINES[:19], *HALTED_LINES[19:22], *OWN_LINES[22:]]


def _git(root, *args, stdin=None):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, input=None if stdin is None else stdin.encode("utf-8"),
        **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _write(root, lines):
    (root / PATH).write_text("".join(lines), encoding="utf-8", newline="")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """HEAD holds a.py; the asking run X edited lines 1-3 (write print recorded), halted run H edited lines
    20-22 and its record withholds and keeps a.py; the worktree carries both runs' hunks."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, HEAD_LINES)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    head_blob = _git(root, "rev-parse", f"HEAD:{PATH}").strip()
    asker = root / RECORD_DIR_ROOT / ASKER
    asker.mkdir(parents=True)
    (asker / "manifest.json").write_text(
        json.dumps({"write_baseline": {PATH: head_blob}, "review_declared_paths": [PATH]}), encoding="utf-8",
    )
    _write(root, OWN_LINES)
    run_write_prints.record(root, ASKER, [PATH])
    _write(root, BOTH_LINES)
    halted = root / RECORD_DIR_ROOT / HALTED
    halted.mkdir(parents=True)
    (halted / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "ledger-check", "run_artifacts": {"withheld": {PATH: "kept"}}}),
        encoding="utf-8",
    )
    halted_blob = _git(root, "hash-object", "-w", "--stdin", stdin="".join(HALTED_LINES)).strip()
    (halted / "withheld-prints.json").write_text(json.dumps({PATH: halted_blob}), encoding="utf-8")
    (halted / "kept.json").write_text(
        json.dumps({"chunks": {"C0": {"paths": {PATH: halted_blob}}}}), encoding="utf-8",
    )
    index = root / halted_withheld_index.INDEX_DIR
    index.mkdir(parents=True, exist_ok=True)
    (index / f"{HALTED}.json").write_text(
        json.dumps({"paths": [PATH], "declared": [PATH], "at_ns": 1_000}), encoding="utf-8",
    )
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    return root


def _own_bytes() -> bytes:
    return "".join(OWN_LINES).encode("utf-8")


def test_ac1_a_halted_run_naming_the_path_is_not_its_owner(repo) -> None:
    assert co_tenant_owner.owner_of(repo, PATH, exclude_run_id=ASKER) == {"run_id": None, "state": None}


def test_ac2_peer_hunk_runs_names_the_halted_run_and_drops_the_asker(repo) -> None:
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=ASKER) == (HALTED,)
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=HALTED) == ()


def test_ac2_peer_hunk_runs_ignores_a_path_no_run_names_and_spawns_nothing(repo, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", boom)

    assert co_tenant_owner.peer_hunk_runs(repo, "other.py", exclude_run_id=ASKER) == ()
    assert co_tenant_owner.peer_hunk_runs(repo, PATH, exclude_run_id=ASKER) == (HALTED,)


@pytest.mark.parametrize("parked_behind_asker", [False, True])
def test_ac3_the_withheld_print_is_head_plus_the_own_hunks_never_a_typed_entry(repo, parked_behind_asker) -> None:
    if parked_behind_asker:
        stage_wait.park(repo, HALTED, [ASKER], [PATH])
    printed = _co_tenant_print(repo, ASKER, PATH)

    assert isinstance(printed, str), printed
    assert _git(repo, "cat-file", "blob", printed) == _own_bytes().decode("utf-8")


def test_ac4_own_delta_overrides_the_path_to_head_plus_the_own_hunks_without_the_halted_hunks(repo) -> None:
    paths, overrides = cov.own_delta(repo, ASKER, [PATH])

    assert paths == [PATH]
    assert overrides == {PATH: _own_bytes()}
    assert b"halted" not in overrides[PATH]


FOREIGN_LINES = [*HEAD_LINES[:9], *(f"foreign {i:02d}\n" for i in range(10, 13)), *HEAD_LINES[12:]]
MISSING = "missing"


def _lines(*edits, base=None):
    """`base` (HEAD lines by default) with each `(first, replacement lines)` edit applied; `first` is 1-based."""
    out = list(HEAD_LINES if base is None else base)
    for first, new in edits:
        out[first - 1:first - 1 + len(new)] = new
    return out


def _blob(root, lines) -> str:
    return _git(root, "hash-object", "-w", "--stdin", stdin="".join(lines)).strip()


def _ledger(root, run_id, entries) -> None:
    """Append `(lines, at, window_start)` prints to the run's ledger and name the last as its latest print."""
    sink = run_write_prints._log_path(root, run_id)
    sink.parent.mkdir(parents=True, exist_ok=True)
    sha = None
    with sink.open("a", encoding="utf-8", newline="\n") as fh:
        for lines, at, start in entries:
            sha = _blob(root, lines)
            fh.write(json.dumps({"path": PATH, "sha": sha, "at": at, "window_start": start}) + "\n")
    (sink.parent / run_write_prints.PRINTS_FILE).write_text(json.dumps({PATH: sha}), encoding="utf-8")


def _scenario(
    tmp_path, monkeypatch, *, tree, head=None, asker_halted=False, asker_kept=None, peer_kept=None,
    asker_prints=(), peer_prints=(),
):
    """HEAD holds a.py; ASKER declares it; the halted peer's record names it (`peer_kept` lines are its kept blob);
    `asker_kept` is the asker's kept blob (lines, `MISSING` for a sha the object store lacks, None for none)."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, HEAD_LINES if head is None else head)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    asker = root / RECORD_DIR_ROOT / ASKER
    asker.mkdir(parents=True)
    (asker / "manifest.json").write_text(json.dumps({"review_declared_paths": [PATH]}), encoding="utf-8")
    if asker_halted:
        (asker / "halted.json").write_text(json.dumps({"status": "halted", "halted": "ledger-check"}), encoding="utf-8")
    if asker_kept is not None:
        sha = "0" * 40 if asker_kept == MISSING else _blob(root, asker_kept)
        (asker / "kept.json").write_text(json.dumps({"chunks": {"C0": {"paths": {PATH: sha}}}}), encoding="utf-8")
    halted = root / RECORD_DIR_ROOT / HALTED
    halted.mkdir(parents=True)
    (halted / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "ledger-check", "run_artifacts": {"withheld": {PATH: "kept"}}}),
        encoding="utf-8",
    )
    if peer_kept is not None:
        (halted / "kept.json").write_text(
            json.dumps({"chunks": {"C0": {"paths": {PATH: _blob(root, peer_kept)}}}}), encoding="utf-8",
        )
    index = root / halted_withheld_index.INDEX_DIR
    index.mkdir(parents=True, exist_ok=True)
    (index / f"{HALTED}.json").write_text(
        json.dumps({"paths": [PATH], "declared": [PATH], "at_ns": 1_000}), encoding="utf-8",
    )
    if asker_prints:
        _ledger(root, ASKER, asker_prints)
    if peer_prints:
        _ledger(root, HALTED, peer_prints)
    _write(root, tree)
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *_a, **_k: {})
    monkeypatch.setattr(cov, "_own_written", lambda *_a, **_k: [])
    return root


def _bytes(lines) -> bytes:
    return "".join(lines).encode("utf-8")


def test_c3_1_a_live_askers_path_whose_only_dirt_is_a_halted_peers_hunk_exports_head(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=HALTED_LINES, peer_kept=HALTED_LINES)

    paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert paths == [PATH]
    assert overrides == {PATH: _bytes(HEAD_LINES)}


def test_c3_2_mixed_dirt_keeps_a_live_askers_unprinted_hunk_and_drops_the_halted_hunk(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=BOTH_LINES, peer_kept=HALTED_LINES)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(OWN_LINES)}


def test_c3_3_a_halted_asker_with_a_readable_own_record_and_unrecorded_foreign_dirt_exports_head(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=FOREIGN_LINES, asker_halted=True, asker_kept=HEAD_LINES)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(HEAD_LINES)}


def test_c3_4_a_halted_asker_with_an_unreadable_own_record_and_no_live_holder_keeps_worktree_bytes(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=FOREIGN_LINES, asker_halted=True, asker_kept=MISSING)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert PATH not in overrides


def test_c3_5_a_halted_asker_with_an_unreadable_own_record_and_a_live_holder_exports_head(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=FOREIGN_LINES, asker_halted=True, asker_kept=MISSING)
    monkeypatch.setattr(co_tenant_owner, "owner_of", lambda *_a, **_k: {"run_id": "live-peer", "state": "live"})

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(HEAD_LINES)}


def test_c3_6_a_not_live_asker_without_a_halt_marker_keeps_its_unrecorded_hunk(tmp_path, monkeypatch) -> None:
    root = _scenario(tmp_path, monkeypatch, tree=FOREIGN_LINES, asker_kept=HEAD_LINES)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert PATH not in overrides


def test_c3_6_a_halted_asker_whose_token_is_still_live_keeps_its_unrecorded_hunk(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    root = _scenario(tmp_path, monkeypatch, tree=FOREIGN_LINES, asker_halted=True, asker_kept=HEAD_LINES)
    monkeypatch.setattr(run_token, "is_live", lambda _root, rid: rid == ASKER)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert PATH not in overrides


def test_c3_7_a_block_merging_an_own_recorded_line_with_a_peers_adjacent_line_keeps_the_own_line(tmp_path, monkeypatch, capsys) -> None:
    own_kept = _lines((20, ["own 20\n"]))
    peer_kept = _lines((21, ["peer 21\n"]))
    tree = _lines((20, ["own 20\n", "peer 21\n"]), (1, ["foreign 01\n"]))
    root = _scenario(tmp_path, monkeypatch, tree=tree, asker_halted=True, asker_kept=own_kept, peer_kept=peer_kept)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(_lines((20, ["own 20\n", "peer 21\n"])))}
    assert "merge own and peer lines" in capsys.readouterr().err


def test_c3_8_a_halted_asker_with_edits_at_both_ends_of_a_long_file_exports_head(tmp_path, monkeypatch) -> None:
    head = [f"line {i:03d}\n" for i in range(1, 401)]
    tree = ["foreign top\n", *head[1:399], "foreign bottom\n", head[399]]
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=head, asker_halted=True, asker_kept=head)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(head)}


def test_c3_9_a_peers_hunk_swept_into_a_later_own_print_is_dropped_and_an_own_hunk_swept_into_a_peers_print_is_kept(tmp_path, monkeypatch) -> None:
    own_only, peer_only = _lines((1, OWN_LINES[:3])), _lines((20, HALTED_LINES[19:22]))
    root = _scenario(
        tmp_path, monkeypatch, tree=BOTH_LINES,
        asker_prints=[(own_only, 50.0, 40.0), (BOTH_LINES, 200.0, 150.0)],
        peer_prints=[(peer_only, 100.0, 90.0), (BOTH_LINES, 300.0, 250.0)],
    )

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(OWN_LINES)}


def test_c3_10_an_own_record_with_edits_at_both_ends_proves_no_merge_and_the_foreign_hunk_is_dropped(tmp_path, monkeypatch) -> None:
    head = [f"line {i:03d}\n" for i in range(1, 401)]
    own_kept = ["line 001\n", "own top\n", *head[2:399], "own bottom\n", head[399]]
    tree = [*head[:199], "foreign middle\n", *head[200:]]
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=head, asker_halted=True, asker_kept=own_kept)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(head)}, "an own span must not keep the foreign hunk whole"


BIG_HEAD = [f"line {i:03d}\n" for i in range(1, 601)]


def _replaced(first: int, last: int, tag: str) -> list:
    """`BIG_HEAD` with 1-based lines `first..last` replaced by lines no other file line equals."""
    return [*BIG_HEAD[:first - 1], *(f"{tag} {i:03d}\n" for i in range(first, last + 1)), *BIG_HEAD[last:]]


def test_c3_11_a_replace_past_the_bound_keeps_its_span_and_drops_a_separate_foreign_hunk(tmp_path, monkeypatch, capsys) -> None:
    tree = _replaced(100, 400, "wide")
    tree[549] = "foreign 550\n"
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=BIG_HEAD, asker_halted=True, asker_kept=BIG_HEAD)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(_replaced(100, 400, "wide"))}
    assert "lines 100-400 past the match bound" in capsys.readouterr().err


def test_c3_12_a_live_askers_diff_past_the_bound_drops_the_peers_recorded_hunks_and_keeps_its_own(tmp_path, monkeypatch) -> None:
    peer_kept = [*BIG_HEAD]
    peer_kept[1], peer_kept[394] = "peer 002\n", "peer 395\n"
    tree = [*peer_kept]
    tree[199] = "own 200\n"
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=BIG_HEAD, peer_kept=peer_kept)

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    own = [*BIG_HEAD]
    own[199] = "own 200\n"
    assert overrides == {PATH: _bytes(own)}


def test_c3_13_a_block_inside_an_own_recorded_span_past_the_bound_stays_with_an_advisory(tmp_path, monkeypatch, capsys) -> None:
    tree = [*BIG_HEAD]
    tree[149] = "touched 150\n"
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=BIG_HEAD, asker_halted=True, asker_kept=_replaced(100, 400, "wide"))

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert PATH not in overrides
    assert "overlap an own span past the match bound" in capsys.readouterr().err


def test_c3_13_a_block_inside_an_own_ledger_span_past_the_bound_stays_with_an_advisory(tmp_path, monkeypatch, capsys) -> None:
    tree = [*BIG_HEAD]
    tree[149] = "touched 150\n"
    root = _scenario(
        tmp_path, monkeypatch, tree=tree, head=BIG_HEAD, asker_halted=True, asker_kept=BIG_HEAD,
        asker_prints=[(_replaced(100, 400, "wide"), 50.0, 40.0), (BIG_HEAD, 60.0, 55.0)],
    )

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert PATH not in overrides
    assert "overlap an own span past the match bound" in capsys.readouterr().err


def test_c3_13_a_block_outside_every_own_span_is_still_dropped(tmp_path, monkeypatch) -> None:
    tree = [*BIG_HEAD]
    tree[549] = "foreign 550\n"
    root = _scenario(tmp_path, monkeypatch, tree=tree, head=BIG_HEAD, asker_halted=True, asker_kept=_replaced(100, 400, "wide"))

    _paths, overrides = cov.own_delta(root, ASKER, [PATH])

    assert overrides == {PATH: _bytes(BIG_HEAD)}
