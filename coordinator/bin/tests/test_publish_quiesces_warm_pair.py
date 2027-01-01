"""publish.py quiesces the destination's warm pair only across the windows that change engine files.

One window, a marker hold with the old pair left answering: the land into the engine root, entered
only after every pre-sync and end-of-run gate passed and no row was refused; the old pair is stopped
only after the successor answers, after the body. A refusal takes no marker and stops nothing. The
destination refresh is a second window only when the fetch shows the root must move
(`env.moving`); a level root is never held before the gates. Live runs are read with the marker
held and logged; they never refuse the publish. Every test drives `publish_mod.main(["row-a"])` at
default arguments through the real `_run_round` and the real `land_diff`.

Run: python -m pytest coordinator/bin/tests/test_publish_quiesces_warm_pair.py -q
"""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_publish_lock_denies_fast as _h  # noqa: E402
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GATES = (
    "dispatch_end_of_run_identity_check",
    "dispatch_end_of_run_install_doc_payload_check",
    "dispatch_end_of_run_unscanned_published_check",
    "dispatch_end_of_run_function_gate",
    "dispatch_end_of_run_entrypoint_gate",
    "dispatch_end_of_run_live_identifier_gate",
    "dispatch_end_of_run_repo_key_literal_gate",
    "dispatch_end_of_run_private_name_gate",
    "dispatch_end_of_run_argv_parity_gate",
    "dispatch_end_of_run_plugin_payload_gate",
    "dispatch_end_of_run_plugin_provenance_gate",
)


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        creationflags=_NO_WINDOW,
    )


def _init_real_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    (root / ".gitkeep").write_text("", encoding="utf-8")
    _git(root, "add", ".gitkeep")
    _git(root, "commit", "-q", "-m", "chore: init")
    # Origin is the repo itself: writing the remote, the tracking branch and its ref directly
    # replaces three git spawns, each a process creation.
    git_dir = root / ".git"
    tip = (git_dir / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
    tracking = git_dir / "refs" / "remotes" / "origin" / "main"
    tracking.parent.mkdir(parents=True, exist_ok=True)
    tracking.write_text(tip + "\n", encoding="utf-8", newline="\n")
    with (git_dir / "config").open("a", encoding="utf-8", newline="\n") as cfg:
        cfg.write(
            f'[remote "origin"]\n\turl = {root.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
            '[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n'
        )


class _Env:
    """What a test needs after `_setup`: the module, the destination repo, and the ordered `events`
    log of (kind, marker_held_at_that_moment) the stubs append."""

    def __init__(self, publish_mod, repo, breadcrumb, pair_stop):
        self.publish_mod = publish_mod
        self.repo = repo
        self.bc = breadcrumb
        self.ps = pair_stop
        self.events: list = []
        self.live_runs: list = []
        self.leg_in_flight = False
        self.stop_results: list = []
        self.pre_results: list = []
        self.moving = False
        self.refused: set = set()
        self.hold_calls: list = []
        self.span: list = []

    def held(self) -> bool:
        return self.bc.publish_marker_held(self.bc.svc_dir(self.repo))

    def ok(self):
        return self.ps.PairStopResult(stopped=(), survivors=())

    def names(self, *kinds: str) -> list:
        return [e for e in self.events if e[0] in kinds]

    def gate_events(self) -> list:
        return [(i, e) for i, e in enumerate(self.events) if e[0] in GATES]


def _install_in_process_lease(monkeypatch) -> dict:
    """Replace the origin-ref publish lease with a per-call in-memory table.

    The real lease is ~16 git spawns per publish and these tests assert on marker, breadcrumb and
    slot ordering, never on the lease wire protocol (covered by the publish_lease tests). The table
    dies with the fixture, so no lease survives into the next test.
    """
    import time

    from coordinator_core.percolate import publish_lease

    leases: dict = {}

    def acquire(cwd, remote="origin", *, holder=None, ttl_secs=publish_lease.DEFAULT_TTL_SECS, reclaimable=None, live_check=None):
        holder = holder or publish_lease.default_holder()
        key = (str(cwd), remote)
        current = leases.get(key)
        if (
            current is not None
            and current[2] > time.time()
            and current[1] != holder
            and not (reclaimable is not None and reclaimable(current[1]))
        ):
            raise publish_lease.PublishLeaseHeldError(current[1], current[2])
        sha = f"lease-{len(leases)}-{time.monotonic_ns()}"
        leases[key] = (sha, holder, time.time() + ttl_secs)
        return sha

    def read(cwd, remote="origin"):
        return leases.get((str(cwd), remote))

    def release(cwd, remote, lease_sha):
        current = leases.get((str(cwd), remote))
        if current is None or current[0] != lease_sha:
            return False
        del leases[(str(cwd), remote)]
        return True

    def release_holder(cwd, remote, holder):
        current = leases.get((str(cwd), remote))
        return current is not None and current[1] == holder and release(cwd, remote, current[0])

    monkeypatch.setattr(publish_lease, "acquire", acquire)
    monkeypatch.setattr(publish_lease, "read", read)
    monkeypatch.setattr(publish_lease, "release", release)
    monkeypatch.setattr(publish_lease, "release_holder", release_holder)
    monkeypatch.setattr(publish_lease, "has_remote", lambda cwd, remote="origin": True)
    return leases


def _setup(tmp_path, monkeypatch, engine_root: bool, rows: tuple = ("row-a",)) -> _Env:
    from coordinator_core.warm import breadcrumb, engine_root as er, live_runs, pair_stop

    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
    monkeypatch.delenv("COORDINATOR_ALLOW_PERCOLATE_QUEUE", raising=False)
    publish_mod = _h._load_publish_module()
    repo = tmp_path / "dest"
    _init_real_repo(repo)
    _h._wire_common_fakes(
        publish_mod, monkeypatch, tmp_path, {name: repo / f"sub-{name[-1]}" for name in rows}
    )
    env = _Env(publish_mod, repo, breadcrumb, pair_stop)
    _install_in_process_lease(monkeypatch)

    real_hold = breadcrumb.hold_publish_marker
    monkeypatch.setattr(
        breadcrumb, "hold_publish_marker", lambda *a, **k: (env.hold_calls.append(1), real_hold(*a, **k))[1]
    )

    monkeypatch.setattr(er, "is_engine_root", lambda p: engine_root)
    monkeypatch.setattr(publish_mod, "_stale_index_lock", lambda root: None)
    monkeypatch.setattr(publish_mod, "write_publish_provenance_record", lambda **kw: None)
    publish_mod._bootstrap_engine()

    def find(*a, **k):
        env.events.append(("find_live_runs", env.held()))
        return list(env.live_runs)

    monkeypatch.setattr(live_runs, "find_live_runs", find)

    def legs(root):
        env.events.append(("engine_legs_in_flight", breadcrumb.handover_pending_held(root)))
        return env.leg_in_flight

    monkeypatch.setattr(live_runs, "engine_legs_in_flight", legs)

    def stop(root, **k):
        env.events.append(("stop", env.held()))
        return env.ok()

    monkeypatch.setattr(pair_stop, "stop_warm_pair", stop)

    from coordinator_core.percolate import round as round_mod

    env.real_start = round_mod.start_successor_pair_in_hold

    def start(root, **k):
        env.events.append(("successor", env.held()))
        return True

    monkeypatch.setattr(round_mod, "start_successor_pair_in_hold", start)

    import percolate.dest_refresh as dr
    from percolate import diff_commit

    def fetch(repo_root, **k):
        env.events.append(("fetch", env.held()))
        return dr.RefreshResult(
            repo_root=repo_root,
            ok=True,
            behind=1 if env.moving is True else 0,
            pending_abort=env.moving == "pending_abort",
            subsumed=("x",) if env.moving == "subsumed" else (),
        )

    def fast_forward(result, **k):
        env.events.append(("refresh", env.held()))
        return result

    monkeypatch.setattr(dr, "fetch_dest_upstream", fetch)
    monkeypatch.setattr(dr, "fast_forward_dest", fast_forward)
    # The fetch stub returns a synthetic result for a non-repo; the real preflight would refuse it.
    monkeypatch.setattr(dr, "preflight_dest_refresh", lambda result: result)

    for gate in GATES:
        monkeypatch.setattr(
            publish_mod, gate,
            lambda *a, _n=gate, **k: (env.events.append((_n, env.held())), True)[1],
        )

    real_stage = diff_commit._staged.stage_tree
    real_swap = diff_commit._staged.swap_root

    def stage_tree(*a, **k):
        env.span.append(("stage_tree", env.held(), env.bc.handover_pending_held(env.repo)))
        return real_stage(*a, **k)

    def swap_root(*a, **k):
        env.span.append(("land_diff", env.held(), env.bc.handover_pending_held(env.repo)))
        env.events.append(("land_diff", env.held()))
        return real_swap(*a, **k)

    monkeypatch.setattr(diff_commit._staged, "stage_tree", stage_tree)
    monkeypatch.setattr(diff_commit._staged, "swap_root", swap_root)

    real_commit_paths = diff_commit._gcommit.commit_paths

    def commit_paths(*a, **k):
        env.span.append(("commit", env.held(), env.bc.handover_pending_held(env.repo)))
        return real_commit_paths(*a, **k)

    monkeypatch.setattr(diff_commit._gcommit, "commit_paths", commit_paths)

    def process_target(target, setup_dir, totals, **kwargs):
        if target.name in env.refused:
            return None
        totals.processed += 1
        staging = Path(
            tempfile.mkdtemp(prefix=f".{target.dest_dir.name}.publish-staging-", dir=str(target.dest_dir.parent))
        )
        (staging / "payload.txt").write_text("published\n", encoding="utf-8", newline="\n")
        return publish_mod.StagedRowResult(
            staging_dir=staging,
            row_visited=set(),
            row_changed_files=None,
            row_removed_files=set(),
            row_published_files={Path("payload.txt")},
            report_text="",
            synced=1,
            deleted=0,
        )

    monkeypatch.setattr(publish_mod, "process_target", process_target)
    return env


def _run(env: _Env, *names: str):
    err = io.StringIO()
    out = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        rc = env.publish_mod.main([",".join(names) or "row-a"])
    return rc, err.getvalue()


def _window_shape(env: _Env) -> list:
    return env.names("refresh", "land_diff", "successor")


def _nothing_quiesced(env: _Env) -> None:
    assert env.names("stop", "land_diff", "successor") == []
    assert all(held is False for _, held in env.names("refresh"))
    assert env.hold_calls == []
    assert not env.held()


def test_gates_run_unquiesced_and_the_old_pair_is_not_stopped_across_the_land(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    rc, err = _run(env)
    assert rc == 0, err
    assert _window_shape(env) == [("refresh", False), ("land_diff", True), ("successor", True)]
    assert env.names("stop") == []
    gates = env.gate_events()
    assert {e[0] for _, e in gates} == set(GATES)
    assert all(held is False for _, (_, held) in gates), gates
    assert max(i for i, _ in gates) < env.events.index(("land_diff", True))
    assert env.hold_calls == [1]
    assert not env.held()


def test_moving_root_fast_forwards_in_its_own_window_before_the_gates(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    env.moving = True
    rc, err = _run(env)
    assert rc == 0, err
    assert _window_shape(env) == [("refresh", True), ("successor", True), ("land_diff", True), ("successor", True)]
    assert env.names("stop") == []
    gates = env.gate_events()
    assert env.events.index(("refresh", True)) < min(i for i, _ in gates)
    assert all(held is False for _, (_, held) in gates), gates
    assert not env.held()


@pytest.mark.parametrize("trigger", ["pending_abort", "subsumed"])
def test_a_worktree_write_without_behind_still_opens_the_refresh_window(tmp_path, monkeypatch, trigger):
    env = _setup(tmp_path, monkeypatch, True)
    env.moving = trigger
    rc, err = _run(env)
    assert rc == 0, err
    assert _window_shape(env) == [("refresh", True), ("successor", True), ("land_diff", True), ("successor", True)]
    assert env.names("stop") == []


def test_pre_sync_refusal_takes_no_marker_and_stops_nothing(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    env.refused.add("row-a")
    rc, err = _run(env)
    assert rc == 1, err
    _nothing_quiesced(env)


def test_a_refused_sibling_row_keeps_the_staged_row_out_of_the_engine_root(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True, rows=("row-a", "row-b"))
    env.refused.add("row-b")
    rc, err = _run(env, "row-a", "row-b")
    assert rc == 1, err
    assert "Not landing row-a into engine root" in err
    _nothing_quiesced(env)
    assert not (env.repo / "sub-a" / "payload.txt").exists()


def test_a_refused_sibling_row_still_lands_into_a_non_engine_root(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, False, rows=("row-a", "row-b"))
    env.refused.add("row-b")
    rc, err = _run(env, "row-a", "row-b")
    assert rc == 1, err
    assert env.names("land_diff") == [("land_diff", False)]
    assert env.hold_calls == []


def test_end_of_run_gate_failure_takes_no_marker(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    monkeypatch.setattr(
        env.publish_mod,
        "dispatch_end_of_run_function_gate",
        lambda *a, **k: (env.events.append(("dispatch_end_of_run_function_gate", env.held())), False)[1],
    )
    rc, err = _run(env)
    assert rc == 2, err
    assert ("dispatch_end_of_run_function_gate", False) in env.events
    _nothing_quiesced(env)


def test_live_midstage_runs_refuse_the_handover_naming_each_run(tmp_path, monkeypatch):
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "HOLD_BOUND_S", 0.0)
    env = _setup(tmp_path, monkeypatch, True)
    env.live_runs[:] = [
        live_runs.LiveRun("repo-a", "ask-be779d", "implement", "2026-10-31T22:46:00Z"),
        live_runs.LiveRun("repo-b", "ask-aaaaaa", "staged", "2026-10-31T22:47:00Z"),
    ]
    env.leg_in_flight = True
    rc, text = _run(env)
    assert rc == 1, text
    assert "repo-a ask-be779d" in text and "repo-b ask-aaaaaa" in text
    assert "--allow" not in text and "--cut-run" not in text
    assert env.names("land_diff") == []
    assert env.names("stop") == []
    assert not env.bc.handover_pending_held(env.repo)


def test_staged_idle_run_does_not_hold_the_handover(tmp_path, monkeypatch):
    from coordinator_core.warm import live_runs

    env = _setup(tmp_path, monkeypatch, True)
    env.live_runs[:] = [live_runs.LiveRun("repo-b", "ask-aaaaaa", "staged", "2026-10-31T22:47:00Z")]
    env.leg_in_flight = False
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("successor") != []
    assert not env.bc.handover_pending_held(env.repo)


def test_handover_pending_is_held_across_the_drain_and_the_successor(tmp_path, monkeypatch):
    from coordinator_core.warm import live_runs

    env = _setup(tmp_path, monkeypatch, True)
    env.live_runs[:] = [live_runs.LiveRun("repo-b", "ask-aaaaaa", "staged", "2026-10-31T22:47:00Z")]
    successor_pending: list = []

    from coordinator_core.percolate import round as round_mod

    def start(root, **k):
        successor_pending.append(env.bc.handover_pending_held(root))
        return True

    monkeypatch.setattr(round_mod, "start_successor_pair_in_hold", start)
    rc, err = _run(env)
    assert rc == 0, err
    assert successor_pending and all(successor_pending)
    drains = env.names("engine_legs_in_flight")
    assert drains and all(held for _, held in drains)


def test_successor_start_gets_the_stamp_read_before_the_body_wrote_the_new_one(tmp_path, monkeypatch):
    from coordinator_core.percolate import round as round_mod
    from coordinator_core.warm import skew

    env = _setup(tmp_path, monkeypatch, True)
    stamp = env.repo / "coordinator_core" / skew.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_bytes(b"sha:old\n")
    handed: list = []
    monkeypatch.setattr(
        round_mod, "start_successor_pair_in_hold", lambda root, **k: handed.append(k.get("old_stamp")) or True
    )
    with env.publish_mod._quiesced_engine_roots([env.repo]):
        stamp.write_bytes(b"sha:new\n")
    assert handed == [b"sha:old\n"]


def test_the_copys_stamp_write_is_pinned_back_until_the_successor_start(tmp_path, monkeypatch):
    import time

    from coordinator_core.percolate import round as round_mod
    from coordinator_core.warm import skew

    env = _setup(tmp_path, monkeypatch, True)
    stamp = env.repo / "coordinator_core" / skew.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_bytes(b"sha:old\n")
    handed: list = []
    monkeypatch.setattr(
        round_mod,
        "start_successor_pair_in_hold",
        lambda root, **k: handed.append((stamp.read_bytes(), k.get("new_stamp"))) or True,
    )
    with env.publish_mod._quiesced_engine_roots([env.repo]):
        stamp.write_bytes(b"sha:new\n")
        time.sleep(0.2)
        assert stamp.read_bytes() == b"sha:old\n"
    assert handed == [(b"sha:old\n", b"sha:new\n")]


@pytest.mark.parametrize("explicit_override", [False, True])
def test_scratch_clone_leaves_the_copied_stamp_for_commit(tmp_path, monkeypatch, explicit_override):
    from coordinator_core.warm import skew

    env = _setup(tmp_path, monkeypatch, True)
    stamp = env.repo / "coordinator_core" / skew.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_bytes(b"sha:old\n")
    if explicit_override:
        env.publish_mod._bootstrap_engine()
        override = env.publish_mod.DestRootOverride.of(tmp_path / "live-mirror", env.repo)
        monkeypatch.setattr(env.publish_mod, "_DEST_ROOT_OVERRIDE", override)
    else:
        monkeypatch.setattr(env.publish_mod, "_round_mirror_key", lambda root: "mirror" if root == env.repo else None)

    with env.publish_mod._quiesced_engine_roots([env.repo]):
        stamp.write_bytes(b"sha:new\n")

    assert stamp.read_bytes() == b"sha:new\n"
    assert env.names("stop", "successor") == [("stop", True)]


@pytest.mark.parametrize("scenario", ["cold", "live-refused", "stale-copy"])
def test_outer_publish_sync_must_preserve_the_measured_stamp(tmp_path, monkeypatch, scenario):
    from coordinator_core.percolate import round as round_mod
    from coordinator_core.warm import breadcrumb, skew

    env = _setup(tmp_path, monkeypatch, True)
    from percolate.diff_commit import DestWrite, land_diff

    stamp_rel = f"coordinator_core/{skew.ENGINE_STAMP_FILENAME}"
    stamp = env.repo / stamp_rel
    stamp.parent.mkdir(parents=True)
    old = b"sha:7cb084f0b94e4257480a15ffe08a6622f955b4fb\n"
    measured = b"sha:a3b8c06a24522673a5e40530d596b5aeecc68d78\n"
    stamp.write_bytes(old)
    _git(env.repo, "add", stamp_rel)
    _git(env.repo, "commit", "-qm", "old mirror")
    pair = [object()] if scenario == "live-refused" else []
    monkeypatch.setattr(env.ps, "probe_pair_terminable", lambda *a, **k: [])
    monkeypatch.setattr(env.ps, "find_pair_processes", lambda root: pair)
    assert not breadcrumb.breadcrumb_path(env.repo).exists()
    starts = []

    def start(root, *, old_stamp, new_stamp, old_source_head=None, new_source_head=None):
        starts.append((old_stamp, new_stamp))
        assert stamp.read_bytes() == old
        return False

    monkeypatch.setattr(round_mod, "start_successor_pair_in_hold", start)
    if scenario == "stale-copy":
        from percolate import diff_commit

        real_swap = diff_commit._staged.swap_root

        def swap(staged, root):
            graveyard = real_swap(staged, root)
            stamp.write_bytes(old)
            return graveyard

        monkeypatch.setattr(diff_commit._staged, "swap_root", swap)

    def sync():
        return land_diff(
            env.repo, [DestWrite(stamp_rel, measured, 0o100644)], [], "fixture",
            commit=False,
            hold=lambda: env.publish_mod._quiesced_engine_roots([env.repo], publish_stamp=measured),
        )

    if scenario == "cold":
        assert sync().written == (stamp_rel,)
        assert stamp.read_bytes() == measured
    else:
        with pytest.raises(env.publish_mod._QuiesceRefused, match="_engine_stamp differs from the measured source stamp"):
            sync()
        assert stamp.read_bytes() == old
    assert starts == ([(old, measured)] if scenario == "live-refused" else [])
    assert env.names("stop") == []
    assert not env.held()


@pytest.mark.parametrize("mismatch", [False, True])
def test_round_checks_expected_manifest_against_assembled_commit(tmp_path, monkeypatch, mismatch):
    import json

    from coordinator_core.git.git_state import head_sha

    env = _setup(tmp_path, monkeypatch, False)
    publish = env.publish_mod
    original = head_sha(env.repo)
    assemble = publish._assemble_root_union
    manifest_path = publish._EXPECTED_MANIFEST_REL

    def with_manifest(*args, **kwargs):
        from percolate.diff_commit import DestWrite

        union = assemble(*args, **kwargs)
        raw = publish._expected_manifest_bytes(
            env.repo, union.survivors, union.deletions, "a" * 40,
            head_paths=publish._head_tree_blob_shas(env.repo),
        )
        doc = json.loads(raw)
        if mismatch:
            doc["paths"]["sub-a/payload.txt"] = "0" * 40
        raw = json.dumps(doc).encode("utf-8")
        union.survivors[manifest_path] = DestWrite(manifest_path, raw, 0o100644)
        return union

    monkeypatch.setattr(publish, "_assemble_root_union", with_manifest)
    rc, err = _run(env)
    if mismatch:
        assert rc != 0, err
        assert "worktree differs from the expected tree; nothing committed" in err
        assert "! sub-a/payload.txt: expected " + "0" * 40 in err
        assert head_sha(env.repo) == original
        assert not (env.repo / "sub-a" / "payload.txt").exists()
        assert not (env.repo / manifest_path).exists()
    else:
        assert rc == 0, err
        assert head_sha(env.repo) != original
        actual = publish._head_tree_blob_shas(env.repo)
        actual.pop(manifest_path)
        assert actual == json.loads((env.repo / manifest_path).read_bytes())["paths"]


def test_a_raising_body_never_starts_the_successor_or_hands_a_stamp(tmp_path, monkeypatch):
    from coordinator_core.percolate import round as round_mod
    from coordinator_core.warm import skew

    env = _setup(tmp_path, monkeypatch, True)
    stamp = env.repo / "coordinator_core" / skew.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_bytes(b"sha:old\n")
    handed: list = []
    monkeypatch.setattr(
        round_mod, "start_successor_pair_in_hold", lambda root, **k: handed.append(k.get("old_stamp")) or True
    )
    with pytest.raises(RuntimeError):
        with env.publish_mod._quiesced_engine_roots([env.repo]):
            raise RuntimeError("copy failed")
    assert handed == []


def test_a_leg_that_starts_after_the_drain_refuses_before_the_marked_stop(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    seen: list = []

    def legs(root):
        seen.append(1)
        return len(seen) > 1

    monkeypatch.setattr(env.publish_mod, "_swap_over_mid_stage", lambda *a, **k: False)
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "engine_legs_in_flight", legs)
    env.live_runs[:] = [live_runs.LiveRun("repo-b", "ask-aaaaaa", "staged", "2026-10-31T22:47:00Z")]
    rc, text = _run(env)
    assert rc == 1, text
    assert env.names("stop") == []
    assert not env.bc.handover_pending_held(env.repo)


def _trace_probe_and_staging(env, monkeypatch) -> None:
    """Log ("probe", breadcrumb held) at each live-run read and ("stage", ...) at each row staging."""
    from coordinator_core.warm import live_runs

    inner_find = live_runs.find_live_runs
    inner_stage = env.publish_mod.process_target

    def find(*a, **k):
        env.events.append(("probe", env.bc.handover_pending_held()))
        return inner_find(*a, **k)

    def stage(*a, **k):
        env.events.append(("stage", env.bc.handover_pending_held()))
        return inner_stage(*a, **k)

    monkeypatch.setattr(live_runs, "find_live_runs", find)
    monkeypatch.setattr(env.publish_mod, "process_target", stage)


def test_a_non_engine_root_takes_no_handover_breadcrumb_and_no_probe(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, False)
    _trace_probe_and_staging(env, monkeypatch)
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("probe") == []
    assert env.names("stage") == [("stage", False)]


def test_override_flags_are_retired(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    err = io.StringIO()
    with contextlib.redirect_stderr(err), pytest.raises(SystemExit) as ei:
        env.publish_mod.main(["row-a", "--cut-run", "ask-be779d"])
    assert ei.value.code == 2


def test_live_midstage_run_ignored_for_non_engine_root(tmp_path, monkeypatch):
    from coordinator_core.warm import live_runs

    env = _setup(tmp_path, monkeypatch, False)
    env.live_runs[:] = [live_runs.LiveRun("repo-a", "ask-be779d", "implement", "2026-10-31T22:46:00Z")]
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("find_live_runs") == []


def _exc_cases():
    from coordinator_core.session.core import MissingPsutilError, _WinLivenessAmbiguous

    return [MissingPsutilError, _WinLivenessAmbiguous, OSError]


_WINDOWS = [(True, 1), (True, 2), (False, 1)]
_WINDOW_IDS = ["refresh-window", "land-window-after-refresh", "land-window"]


@pytest.mark.parametrize("moving,window", _WINDOWS, ids=_WINDOW_IDS)
@pytest.mark.parametrize("where", ["hold", "probe"])
@pytest.mark.parametrize("exc_index", [0, 1, 2])
def test_marker_or_probe_exception_is_fatal_exit_1_and_releases_locks(
    tmp_path, monkeypatch, where, exc_index, moving, window
):
    exc_type = _exc_cases()[exc_index]
    env = _setup(tmp_path, monkeypatch, True)
    env.moving = moving
    bc, ps = env.bc, env.ps
    target_attr = (bc, "hold_publish_marker") if where == "hold" else (ps, "probe_pair_terminable")
    real = getattr(*target_attr)
    calls = []

    def maybe_boom(*a, **k):
        calls.append(1)
        if len(calls) == window:
            raise exc_type("induced")
        return real(*a, **k)

    monkeypatch.setattr(*target_attr, maybe_boom)

    rc, err = _run(env)
    assert rc == 1
    assert "FATAL" in err and exc_type.__name__ in err
    assert env.names("land_diff") == []
    assert (env.gate_events() == []) == (moving and window == 1)
    assert not env.held()

    monkeypatch.setattr(*target_attr, real)
    rc2, err2 = _run(env)
    assert rc2 == 0, err2


def test_nested_parent_marker_survives_publish_main(tmp_path, monkeypatch):
    import json
    import os
    import time

    env = _setup(tmp_path, monkeypatch, True)
    bc = env.bc
    parent_pid = 2**22 + 7
    monkeypatch.setattr(bc, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(bc, "_is_ancestor_pid", lambda p: p == parent_pid)
    marker = bc.publish_marker_path(env.repo)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "pid": parent_pid,
                "stable_pid_start_epoch": 1,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "holder": "percolate-round:abc123",
            }
        ),
        encoding="utf-8",
    )
    before = marker.read_bytes()
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("land_diff") == [("land_diff", True)]
    assert marker.read_bytes() == before
    assert os.getpid() != parent_pid


def test_non_engine_root_dest_neither_marks_nor_stops(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, False)

    def boom(*a, **k):
        raise AssertionError("must not run")

    monkeypatch.setattr(env.ps, "stop_warm_pair", boom)
    monkeypatch.setattr(env.bc, "hold_publish_marker", boom)
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("land_diff") == [("land_diff", False)]
    assert all(held is False for _, held in env.events)


@pytest.mark.parametrize("moving,window", _WINDOWS, ids=_WINDOW_IDS)
def test_unsignalable_pair_pid_refuses_before_that_windows_copy(tmp_path, monkeypatch, moving, window):
    env = _setup(tmp_path, monkeypatch, True)
    env.moving = moving
    probes = []

    def probe(root, **k):
        probes.append(1)
        return [(777, "server", "access denied")] if len(probes) == window else []

    monkeypatch.setattr(env.ps, "probe_pair_terminable", probe)
    rc, err = _run(env)
    assert rc == 1 and env.names("land_diff") == []
    assert len(env.names("successor")) == window - 1
    assert env.names("stop") == []
    assert "pid=777" in err and "access denied" in err
    assert not env.held()


def test_successor_starts_inside_the_window_after_the_body_and_before_release(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("refresh", "successor", "land_diff") == [
        ("refresh", False),
        ("land_diff", True),
        ("successor", True),
    ]
    assert not env.held()


def test_successor_starts_inside_each_window_of_a_moving_root(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    env.moving = True
    rc, err = _run(env)
    assert rc == 0, err
    assert env.names("refresh", "successor", "land_diff") == [
        ("refresh", True),
        ("successor", True),
        ("land_diff", True),
        ("successor", True),
    ]
    assert not env.held()


def test_successor_timeout_leaves_the_old_pair_running_and_publish_lands(tmp_path, monkeypatch):
    """Real `start_successor_pair_in_hold` with a successor that never answers: the old pair is never
    stopped, the remedy is logged, the marker is released, and the land stands."""
    from coordinator_core.percolate import round as round_mod
    from coordinator_core.warm import breadcrumb, client, skew

    env = _setup(tmp_path, monkeypatch, True)
    spawned = []
    monkeypatch.setattr(client, "spawn_detached", lambda *a, **k: spawned.append(1))
    monkeypatch.setattr(skew, "compute_client_token", lambda root=None: "tok")
    monkeypatch.setattr(breadcrumb, "should_spawn", lambda root=None: True)
    monkeypatch.setattr(breadcrumb, "wait_for_successor_answer", lambda *a, **k: None)
    entry = env.repo / client.SERVER_ENTRY_SCRIPT
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("", encoding="utf-8")
    # The entry script makes the dest an engine root, which arms the post-commit dry-refire gate;
    # it is outside what this test asserts and needs a real engine tree.
    from coordinator_core.publish import dry_refire_gate

    monkeypatch.setattr(dry_refire_gate, "run", lambda *a, **k: types.SimpleNamespace(ok=True, error=None))
    monkeypatch.setattr(round_mod, "start_successor_pair_in_hold", env.real_start)
    rc, err = _run(env)
    assert rc == 0, err
    assert spawned == [1]
    assert env.names("stop") == []
    assert "old pair was not stopped" in err
    assert not env.held()


def test_marker_and_handover_pending_span_the_swap_only_not_staging_or_commit(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, True)
    rc, err = _run(env)
    assert rc == 0, err
    assert env.span == [
        ("stage_tree", False, False),
        ("land_diff", True, True),
        ("commit", False, False),
    ]
