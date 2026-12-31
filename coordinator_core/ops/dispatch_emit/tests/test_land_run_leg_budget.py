"""Leg-budget pins for `dispatch.land_run`: sibling spines are read once per op, the
script_read-to-integrity span spawns nothing, an indexed sibling's claim costs no per-sibling parse, and
the halted-hold pass walks the git index once and spawns no git however many halted runs hold.
Counts, never wall clock (peer load moves wall)."""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks import land_run_leg_budget_profile as prof
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_withheld_index, peer_hunk_gate, run_token
from pathlib import Path

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

SIBLINGS = 6


@pytest.fixture(scope="module")
def rows(tmp_path_factory: pytest.TempPathFactory) -> dict:
    out = prof.run(tmp_path_factory.mktemp("lrlb"), SIBLINGS, prof.DEFAULT_TRACKED, prof.DEFAULT_CHAIN, attribute=False)
    return {r.axis: r for r in out}


def test_clean_landing_commits(rows) -> None:
    assert rows[prof.WHOLE_OP].attribution["outcome"] == "committed"


def test_each_sibling_spine_parsed_once_across_the_op(rows) -> None:
    whole = rows[prof.WHOLE_OP]
    assert whole.attribution["sizing_parses"] == SIBLINGS
    assert whole.attribution["plan_parses"] == 0


def test_holds_and_spine_legs_do_not_reparse(rows) -> None:
    assert rows[prof.AXIS_SPINE].spine_parses == SIBLINGS
    assert rows[prof.AXIS_HOLDS].spine_parses == rows[prof.AXIS_SPINE].spine_parses


def test_read_to_integrity_span_is_measured_and_spawns_nothing(rows) -> None:
    span = rows[prof.AXIS_READ_TO_INTEGRITY]
    assert span.attribution["measured"] is True
    assert span.spawns == 0


PATH = "pkg/shared.py"
OWN = "plan-20200101T000000-aaaaaa"


@pytest.fixture(autouse=True)
def _sessions_live(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import touch_record

    monkeypatch.setattr(touch_record, "session_live", lambda sid, cwd=None: True)


def _live_sibling(root, run_id: str, declared: str, *, indexed: bool) -> None:
    """An unlanded sibling with a fresh token and no manifest or spine on disk."""
    (root / ".git").mkdir(exist_ok=True)
    (root / "state" / "warp" / run_id).mkdir(parents=True, exist_ok=True)
    run_token.mint(root, run_id, "run-sib.mjs", session_id="00000000-0000-4000-8000-000000000001")
    if indexed:
        halted_withheld_index.record_declared(root, run_id, [declared])


def _count_parses(monkeypatch) -> dict:
    from coordinator_core.ops import warp_run_deliverable

    calls = {"manifest": 0, "spine": 0}
    real_manifest, real_spine = warp_run_deliverable._manifest_declared, peer_hunk_gate._sibling_spines

    def manifest(run_id, *a, **k):
        # The landing run's own manifest is read once for its exact paths; a sibling's is the per-sibling parse.
        if run_id != OWN:
            calls["manifest"] += 1
        return real_manifest(run_id, *a, **k)

    def spine(root, run_ids):
        calls["spine"] += len(list(run_ids))
        return real_spine(root, run_ids)

    monkeypatch.setattr(warp_run_deliverable, "_manifest_declared", manifest)
    monkeypatch.setattr(peer_hunk_gate, "_sibling_spines", spine)
    return calls


def test_indexed_sibling_is_named_from_the_index_with_no_per_sibling_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    halted_withheld_index.rebuild(tmp_path)
    siblings = [prof.sibling_run_id(i) for i in range(SIBLINGS)]
    for run_id in siblings:
        _live_sibling(tmp_path, run_id, PATH, indexed=True)
    calls = _count_parses(monkeypatch)

    holds = peer_hunk_gate.co_declared_peer_holds(tmp_path, OWN, [PATH], [PATH])

    assert sorted(s for _p, s in holds) == sorted(siblings)
    assert calls == {"manifest": SIBLINGS, "spine": 0}


def test_indexed_sibling_declaring_another_path_holds_nothing(tmp_path: Path) -> None:
    halted_withheld_index.rebuild(tmp_path)
    _live_sibling(tmp_path, prof.sibling_run_id(0), "pkg/other.py", indexed=True)

    assert peer_hunk_gate.co_declared_peer_holds(tmp_path, OWN, [PATH], [PATH]) == []


def test_unindexed_sibling_still_reads_its_own_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    halted_withheld_index.rebuild(tmp_path)
    run_id = prof.sibling_run_id(0)
    _live_sibling(tmp_path, run_id, PATH, indexed=False)
    calls = _count_parses(monkeypatch)

    peer_hunk_gate.co_declared_peer_holds(tmp_path, OWN, [PATH], [PATH])

    assert calls["manifest"] >= 1
    assert halted_withheld_index.entries(tmp_path) == {}


SIZING = "state/sizings/2026-10-29-some-sizing-abcdef.yaml"
MINE = "warp-x-20261029T111243-3cb988"


def _record(root, name: str, sizing: str) -> None:
    home = root / "state" / "warp" / name
    home.mkdir(parents=True)
    (home / "run.json").write_text('{"sizing_rel": "%s"}' % sizing, encoding="utf-8")


def test_superseded_scan_hands_only_earlier_same_sizing_records_to_the_parser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run, run_artifacts

    _record(tmp_path, "warp-a-20261029T100000-aaaaaa", SIZING)
    _record(tmp_path, "warp-b-20261029T100001-bbbbbb", "state/sizings/other.yaml")
    _record(tmp_path, "warp-c-20261029T120000-cccccc", SIZING)
    seen: list = []
    monkeypatch.setattr(run_artifacts, "superseded_runs", lambda root, rid, sizing, changed, live_run_ids=(): seen.append(list(changed)) or ())

    class Tokens:
        @staticmethod
        def held_records_for(_root, *, run_ids):
            return []

    assert land_run._superseded(tmp_path, MINE, SIZING, None, Tokens) == ((), set())
    assert seen == [["state/warp/warp-a-20261029T100000-aaaaaa/run.json"]]


def _handed_to_parser(tmp_path, monkeypatch, sizing: str) -> list:
    from coordinator_core.ops.dispatch_emit import land_run, run_artifacts

    seen: list = []
    monkeypatch.setattr(run_artifacts, "superseded_runs", lambda root, rid, s, changed, live_run_ids=(): seen.append(list(changed)) or ())

    class Tokens:
        @staticmethod
        def held_records_for(_root, *, run_ids):
            return []

    land_run._superseded(tmp_path, MINE, sizing, None, Tokens)
    return sorted(p.split("/")[2] for p in seen[0]) if seen else []  # seen[0]: run.json paths handed on


def test_superseded_scan_skips_records_older_than_the_sizing_but_keeps_zone_slack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(tmp_path, "warp-old-20261020T100000-111111", SIZING)
    _record(tmp_path, "warp-eve-20261028T230000-222222", SIZING)
    _record(tmp_path, "warp-day-20261029T010000-333333", SIZING)

    assert _handed_to_parser(tmp_path, monkeypatch, SIZING) == [
        "warp-day-20261029T010000-333333", "warp-eve-20261028T230000-222222",
    ]


def test_superseded_scan_reads_every_earlier_record_for_an_undated_sizing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    undated = "state/sizings/some-sizing.yaml"
    _record(tmp_path, "warp-old-20261020T100000-111111", undated)

    assert _handed_to_parser(tmp_path, monkeypatch, undated) == ["warp-old-20261020T100000-111111"]


def _commit(root, files: dict) -> None:
    """Point ``.git/HEAD`` at a fresh commit holding ``files``; written in-process, no git spawn."""
    from coordinator_core.git import git_objects

    gitdir = root / ".git"
    entries = {rel: (0o100644, git_objects.write_object(gitdir, b"blob", data.encode())) for rel, data in files.items()}
    tree = git_objects.build_tree(gitdir, entries)
    parent = (gitdir / "refs" / "heads" / "main")
    lines = [f"tree {tree}"]
    if parent.exists():
        lines.append(f"parent {parent.read_text().strip()}")
    lines += ["author t <t@t> 1 +0000", "committer t <t@t> 1 +0000", "", "m", ""]
    sha = git_objects.write_object(gitdir, b"commit", "\n".join(lines).encode())
    parent.parent.mkdir(parents=True, exist_ok=True)
    parent.write_text(sha + "\n")
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n")


def _git_repo(root) -> None:
    (root / ".git").mkdir(exist_ok=True)
    _commit(root, {"a/x.py": "a/x.py", "a/b/y.py": "a/b/y.py", "c/z.py": "c/z.py"})


def test_head_tree_directories_are_read_once_across_path_sets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import land_run

    _git_repo(tmp_path)
    land_run._HEAD_SPINES.clear()
    loaded: list = []
    real = git_state.read_tree_spine

    def spy(repo, paths, **kw):
        loaded.append(list(paths))
        return real(repo, paths, **kw)

    monkeypatch.setattr(git_state, "read_tree_spine", spy)

    first = land_run._head_entries(tmp_path, ["a/x.py", "a/b/y.py"])
    again = land_run._head_entries(tmp_path, ["a/x.py", "a/b/y.py", "a/b/new.py", "gone/q.py"])
    other = land_run._head_entries(tmp_path, ["c/z.py"])

    assert loaded == [["a/x.py", "a/b/y.py"], ["c/z.py"]]
    assert set(first) == {"a/x.py", "a/b/y.py"} and set(again) == set(first) and set(other) == {"c/z.py"}
    assert land_run._head_entries(tmp_path, ["a/x.py", "c/z.py"]) == git_state.head_blobs(tmp_path, ["a/x.py", "c/z.py"])


def test_head_entries_keys_on_head_so_a_new_commit_is_re_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    _git_repo(tmp_path)
    land_run._HEAD_SPINES.clear()
    before = land_run._head_entries(tmp_path, ["a/x.py"])
    _commit(tmp_path, {"a/x.py": "changed"})

    assert land_run._head_entries(tmp_path, ["a/x.py"])["a/x.py"] != before["a/x.py"]


def test_sizing_stamp_floor_refuses_an_impossible_date(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import land_run

    assert land_run._sizing_stamp_floor("2026-13-45-x.yaml") == ""
    assert land_run._sizing_stamp_floor("2026-10-29-x.yaml") == "20261028T000000-000000"


def _twelve_halted_runs(root) -> tuple:
    """A real repo with a dirty file per halted run (kept blob not at HEAD, so every run holds)."""
    import json
    import subprocess
    import time

    from coordinator_core.win_portability import no_console_creationflags

    def git(*args, stdin: str = ""):
        return git_setup.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, input=stdin,
            capture_output=True, text=True, check=True, **no_console_creationflags(),
        ).stdout.strip()

    base_text, kept_text = "x = 1\n", "x = 1\n\n\ndef g():\n    return 2\n"
    paths = [f"pkg/m{i}.py" for i in range(12)]
    git("init", "-q")
    for p in paths:
        (root / p).parent.mkdir(parents=True, exist_ok=True)
        (root / p).write_text(base_text, encoding="utf-8")
    git("add", *paths)
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    kept = git("hash-object", "-w", "--stdin", stdin=kept_text)
    (root / "state/sizings").mkdir(parents=True)
    (root / "state/sizings/s.yaml").write_text("status: open\n", encoding="utf-8")
    runs = []
    for i, p in enumerate(paths):
        run_id = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 300 - i))}-{i:06x}"
        rec = root / "state/warp" / run_id
        rec.mkdir(parents=True)
        (rec / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
        (rec / "manifest.json").write_text(json.dumps({"rows": [{"writes": [p]}]}), encoding="utf-8")
        (rec / "halted.json").write_text(json.dumps({
            "status": "halted", "sizing_rel": "state/sizings/s.yaml", "run_base_sha": base,
            "run_artifacts": {"withheld": {p: "halt-record-only"}},
        }), encoding="utf-8")
        (rec / "kept.json").write_text(json.dumps({"chunks": {"X1": {"paths": {p: kept}}}, "plan_gate": None}), encoding="utf-8")
        (root / p).write_text(kept_text, encoding="utf-8")
        runs.append(run_id)
    return runs, paths


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_halted_hold_pass_costs_one_index_walk_and_no_git_however_many_runs_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.git import git_index
    from coordinator_core.git import run as git_run
    from coordinator_core.ops.dispatch_emit import halted_hold_release, sibling_claims

    runs, paths = _twelve_halted_runs(tmp_path)
    walks, spawned, weighed = [], [], []
    real_walk, real_git, real_head = git_index.parse_index_identity, git_run.run_git, halted_hold_release._release_head
    monkeypatch.setattr(git_index, "parse_index_identity", lambda *a, **k: (walks.append(1), real_walk(*a, **k))[1])
    monkeypatch.setattr(git_run, "run_git", lambda args, *a, **k: (spawned.append(list(args)), real_git(args, *a, **k))[1])
    monkeypatch.setattr(halted_hold_release, "_release_head", lambda root, rid: (weighed.append(rid), real_head(root, rid))[1])

    with halted_hold_release.release_scope():
        first = sibling_claims.sibling_run_claims(tmp_path, "ask-20991231T000000-ffffff", paths)
        second = sibling_claims.sibling_run_claims(tmp_path, "ask-20991231T000000-fffffe", paths[:5])

    assert sorted(first) == sorted(paths) and set(first.values()) == set(runs)
    assert sorted(second) == sorted(paths[:5])
    assert spawned == []
    assert len(walks) <= 1
    assert sorted(weighed) == sorted(runs)
