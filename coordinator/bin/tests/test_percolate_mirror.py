"""percolate-mirror.py — one entry point owns a whole mirror's publish.

Covers the two properties that make it worth existing over N `percolate-round`
invocations: it resolves a mirror's FULL row set from any of three selector
forms, and it publishes them in ONE `publish.py` invocation held under ONE dest
lock, with the lock taken before anything mutates the dest.

Spec backlink: state/sizings/2026-08-18-one-entry-point-owns-the-mirror-publish.yaml
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

pytestmark = pytest.mark.complete

_BIN_DIR = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "percolate_mirror", _BIN_DIR / "percolate-mirror.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


# ---------------------------------------------------------------------------
# Selector resolution. `load_targets` returns RESOLVED rows (field 3 is an
# absolute dest), so the grouping key is the dest's git worktree root, not the
# portable file's `publish-mirror:*` sigil -- which is already gone by then.
# ---------------------------------------------------------------------------

_GROUPS = {
    "C:/agent-klabauter": [
        "agent-klabauter-publish-repo-toplevel",
        "agent-klabauter-bin",
        "agent-klabauter",
    ],
    "C:/other-mirror": ["other-thing"],
}


def test_selector_accepts_worktree_root_verbatim():
    assert _mod._select_mirror("C:/agent-klabauter", _GROUPS) == "C:/agent-klabauter"


def test_selector_accepts_bare_mirror_name():
    assert _mod._select_mirror("agent-klabauter", _GROUPS) == "C:/agent-klabauter"


def test_selector_accepts_underscore_separator_form():
    assert _mod._select_mirror("agent_klabauter", _GROUPS) == "C:/agent-klabauter"


def test_selector_accepts_any_member_target_name():
    """A caller who knows only a row name must not have to learn the path."""
    assert _mod._select_mirror("agent-klabauter-bin", _GROUPS) == "C:/agent-klabauter"


def test_selector_unknown_returns_none():
    assert _mod._select_mirror("no-such-mirror", _GROUPS) is None


def test_selector_resolves_whole_row_set_not_just_the_named_row():
    """The bug this entry point exists to remove: naming one row must select
    every row landing in that mirror, so they publish in one invocation."""
    root = _mod._select_mirror("agent-klabauter-bin", _GROUPS)
    assert _GROUPS[root] == [
        "agent-klabauter-publish-repo-toplevel",
        "agent-klabauter-bin",
        "agent-klabauter",
    ]


# ---------------------------------------------------------------------------
# One invocation, one lock, lock before mutation.
# ---------------------------------------------------------------------------


class _RecordingLockCtx:
    def __init__(self, order: List[str], *a, **kw):
        self._order = order

    def __enter__(self):
        self._order.append("lock-acquired")
        return self

    def __exit__(self, *a):
        self._order.append("lock-released")
        return False


_ROW_DESTS = {
    "agent-klabauter-publish-repo-toplevel": "C:/agent-klabauter",
    "agent-klabauter-bin": "C:/agent-klabauter/bin",
    "agent-klabauter": "C:/agent-klabauter/coordinator",
}
_ROW_FILES = {
    "agent-klabauter-publish-repo-toplevel": "README.md",
    "agent-klabauter-bin": "bin/.percolate-ignore",
    "agent-klabauter": "coordinator/agents/apm.md",
}

scanned: dict = {}


def _scan_payload(medium_gating=0):
    return json.dumps({
        "schema": "scan-secrets.v1",
        "counts": {"high": 0, "medium_informational": 0,
                   "medium_gating": medium_gating, "low": 0},
        "render": "Content-leakage scan:\n  (none)\n",
    }) + "\n"


def _wire(monkeypatch, order, *, dirty=False, scan_rc=0, drift_anchor="marker", drift_real=False):
    targets = [
        "agent-klabauter-publish-repo-toplevel",
        "agent-klabauter-bin",
        "agent-klabauter",
    ]
    monkeypatch.setattr(
        _mod, "_mirror_groups", lambda root, target_filter="": {"C:/agent-klabauter": targets}
    )
    monkeypatch.setattr(_mod._round, "_resolve_dest", lambda t, r: "C:/agent-klabauter")
    monkeypatch.setattr(_mod._round, "_resolve_repo_root", lambda d: "C:/agent-klabauter")
    monkeypatch.setattr(
        _mod._round,
        "_round_held_lock",
        lambda target, **kw: _RecordingLockCtx(order, target, **kw),
    )
    # Chunk C4: the commit pathspec now comes from a `RoundManifest`
    # `_read_fresh_round_manifest` reads off disk, never from `_extract_
    # change_lines`/`_build_commit_pathspec` parsing publish.py's stdout
    # (both gone). Stubbed here the same way test_percolate_round.py's
    # `_install_manifest_stub` does -- a fixed manifest standing in for what
    # publish.py's real run would have persisted.
    monkeypatch.setattr(
        _mod._round,
        "_read_fresh_round_manifest",
        lambda repo_root, not_before: _mod._round._RoundManifest(
            round_id="test", added_or_updated=frozenset(_ROW_FILES.values())
        ),
    )
    monkeypatch.setattr(
        _mod._round, "_push_dest", lambda d: subprocess.CompletedProcess([], 0, "", "")
    )

    # Nested dests, like the real mirror: the toplevel row's dest IS the repo
    # root, so only deepest-prefix attribution keeps the other rows' files out
    # of its scan.
    monkeypatch.setattr(_mod, "_row_paths", lambda r, target_filter="": {n: ("C:/src", _ROW_DESTS[n]) for n in targets})
    monkeypatch.setattr(_mod._round, "_resolve_central_state", lambda: None)

    publish_calls = []

    def _fake_run(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "publish.py" in joined:
            order.append("publish")
            publish_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "Rows succeeded: 3/3", "")
        if "scan-secrets" in joined:
            order.append("scan")
            files_arg = Path(cmd[cmd.index("--files") + 1])
            scanned[cmd[cmd.index("--target") + 1]] = files_arg.read_text(encoding="utf-8").split()
            return subprocess.CompletedProcess(cmd, scan_rc, _scan_payload(), "")
        if "inverse-drift" in joined:
            order.append("drift")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "anchor_mode": drift_anchor,
                        "anchor_reliable": drift_anchor == "marker",
                        "anchor_ref": "deadbeef",
                        "commits": 1 if drift_real else 0,
                        "commit_lines": ["abc123 2026-08-18 hand edit"] if drift_real else [],
                        "dismissed_crlf_only": [],
                        "content_differs": ["a.py"] if drift_real else [],
                        "real_drift": drift_real,
                    }
                ),
                "",
            )
        if "scoped-git-commit" in joined:
            order.append("commit")
            return subprocess.CompletedProcess(cmd, 0, '{"committed": true}', "")
        if cmd and str(cmd[0]) == "git":
            # Pre-flight's own dirty probe. Clean tree unless the test asked
            # for residue, so the reconcile path stays out of the ordering
            # assertions that are not about it.
            return subprocess.CompletedProcess(
                cmd, 0, " M stranded.py\n" if dirty else "", ""
            )
        raise AssertionError(f"unhandled: {cmd!r}")

    monkeypatch.setattr(_mod._round, "_run", _fake_run)

    # The commit pathspec comes from the manifest publish.py PERSISTS, never from
    # parsing its stdout (`percolate-mirror.py`'s own comment says so, matching
    # percolate-round's C4 fix). Nothing in this test process writes that manifest,
    # so without this stub `_pathspec_from_manifest` is empty, the mirror prints
    # "publish reported no changed files; nothing to commit" and returns before the
    # commit step -- which is why the ordering assertions stopped seeing "commit".
    # Mirrors `test_percolate_round.py::_install_manifest_stub`'s shape.
    declared = frozenset(_ROW_FILES.values())

    def _fake_read_fresh_manifest(repo_root, not_before):
        return _mod._round._RoundManifest(
            round_id="test",
            added_or_updated=declared,
            removed=frozenset(),
            declared_payload=declared,
        )

    monkeypatch.setattr(_mod._round, "_read_fresh_round_manifest", _fake_read_fresh_manifest)
    monkeypatch.setattr(
        _mod._round, "_pathspec_from_manifest", lambda manifest, repo_root: (sorted(declared), _mod._round._no_filter_drops())
    )
    # BV-20260927-05 fix 6: percolate-mirror.py now partitions the pathspec
    # into present/deletion before calling `commit_paths` (§ `_wire`'s own
    # `_fake_commit_paths` below never sees `deleted_paths` otherwise). No
    # deletions in this fixture's manifest, so present == the whole pathspec
    # and no real `git ls-tree` spawn is needed.
    monkeypatch.setattr(_mod._round, "_dest_head_tree", lambda repo_root: set())
    monkeypatch.setattr(
        _mod._round,
        "_partition_pathspec_for_commit",
        lambda pathspec, repo_root, head_tracked: (list(pathspec), [], []),
    )

    # The commit leg is an in-process `commit_paths` call (C4 repoint,
    # docs/plans/2026-08-29-the-push-subsystem-leaves-and-then-the-pipeline-
    # can-go.md, off the killed `run_commit_pipeline`), not a
    # `scoped-git-commit` spawn, so the "commit" ordering marker comes from
    # here rather than from `_fake_run`'s argv branch. Same reasoning as
    # `test_percolate_round.py::_install_commit_pipeline_stub`.
    from coordinator_core.git import commit as commit_mod

    def _fake_commit_paths(repo_root, paths, message, **kwargs):
        order.append("commit")
        return commit_mod.CommitOutcome(
            sha="deadbeef1234", staged_preferred=(), worktree_over_staged=()
        )

    monkeypatch.setattr(commit_mod, "commit_paths", _fake_commit_paths)
    return targets, publish_calls


def test_deletions_in_the_pathspec_are_forwarded_as_deleted_paths(tmp_path, monkeypatch):
    """BV-20260927-05 fix 6: a path this mirror's manifest marks removed must
    reach `commit_paths` via `deleted_paths`, not folded into `paths` — the
    real-run failure this closes: `commit_paths` refusing a gone-but-tracked
    path because percolate-mirror.py's single multi-row commit call never
    partitioned the pathspec before this fix."""
    order: List[str] = []
    targets, _ = _wire(monkeypatch, order)

    removed_path = "coordinator_core/ops/dispatch_emit/tests/test_gone.py"
    monkeypatch.setattr(
        _mod._round,
        "_partition_pathspec_for_commit",
        lambda pathspec, repo_root, head_tracked: (
            [p for p in pathspec if p != removed_path],
            [removed_path] if removed_path in pathspec else [],
            [],
        ),
    )
    monkeypatch.setattr(
        _mod._round,
        "_pathspec_from_manifest",
        lambda manifest, repo_root: (
            sorted(set(_ROW_FILES.values()) | {removed_path}),
            _mod._round._no_filter_drops(),
        ),
    )

    from coordinator_core.git import commit as commit_mod

    captured: dict = {}

    def _fake_commit_paths(repo_root, paths, message, **kwargs):
        order.append("commit")
        captured["paths"] = paths
        captured["deleted_paths"] = kwargs.get("deleted_paths")
        return commit_mod.CommitOutcome(
            sha="deadbeef1234", staged_preferred=(), worktree_over_staged=()
        )

    monkeypatch.setattr(commit_mod, "commit_paths", _fake_commit_paths)

    rc = _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    assert rc == _mod._round._EXIT_OK
    assert captured["deleted_paths"] == [removed_path]
    assert removed_path not in captured["paths"]


def test_commit_subject_names_the_removal_when_deletion_paths_is_non_empty(
    tmp_path, monkeypatch
):
    """`commit_tripwires.check_undeclared_staged_deletion` fails closed unless
    the commit MESSAGE itself contains a deletion verb -- a subject that only
    reports "(N row(s), M file(s))" never says so, so a real deny-listed path
    (e.g. this repo's own driver script moving to kl bin's deny list) trips
    the guard even though `deletion_paths` already told this leg it is
    removing tracked files. The subject must name the removal so the guard's
    verb-match passes without an operator override."""
    order: List[str] = []
    targets, _ = _wire(monkeypatch, order)

    removed_path = "coordinator_core/ops/dispatch_emit/tests/test_gone.py"
    monkeypatch.setattr(
        _mod._round,
        "_partition_pathspec_for_commit",
        lambda pathspec, repo_root, head_tracked: (
            [p for p in pathspec if p != removed_path],
            [removed_path] if removed_path in pathspec else [],
            [],
        ),
    )
    monkeypatch.setattr(
        _mod._round,
        "_pathspec_from_manifest",
        lambda manifest, repo_root: (
            sorted(set(_ROW_FILES.values()) | {removed_path}),
            _mod._round._no_filter_drops(),
        ),
    )

    from coordinator_core.git import commit as commit_mod

    captured: dict = {}

    def _fake_commit_paths(repo_root, paths, message, **kwargs):
        order.append("commit")
        captured["message"] = message
        return commit_mod.CommitOutcome(
            sha="deadbeef1234", staged_preferred=(), worktree_over_staged=()
        )

    monkeypatch.setattr(commit_mod, "commit_paths", _fake_commit_paths)

    rc = _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    assert rc == _mod._round._EXIT_OK
    from coordinator_core.bash_guards.commit_tripwires import _DELETION_VERBS

    assert _DELETION_VERBS.search(captured["message"]), captured["message"]


def test_all_rows_go_through_a_single_publish_invocation(tmp_path, monkeypatch):
    """The whole point: N rows, ONE publish.py process. `--delta` skips a row's
    work but never its verification, so N invocations re-scan the full dest N
    times."""
    order: List[str] = []
    targets, publish_calls = _wire(monkeypatch, order)

    rc = _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    assert rc == _mod._round._EXIT_OK
    assert order.count("publish") == 1, order
    assert ",".join(targets) in publish_calls[0], publish_calls[0]


def test_lock_spans_publish_and_commit(tmp_path, monkeypatch):
    order: List[str] = []
    _wire(monkeypatch, order)

    _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    # scan/drift run once per row (both gates are target-scoped), so assert the
    # SHAPE: lock first, publish, then every gate leg, then commit, then release.
    assert order[0] == "lock-acquired", order
    assert order[-1] == "lock-released", order
    assert order[1] == "publish", order
    assert order[-2] == "commit", order
    assert order.count("scan") == 3, order
    assert order.count("drift") == 3, order
    assert order.index("commit") > max(
        i for i, m in enumerate(order) if m in ("scan", "drift")
    ), order


def test_high_tier_leak_aborts_before_commit(tmp_path, monkeypatch):
    """scan-secrets exit 2 is a HIGH-tier credential shape. This entry point
    publishes to a PUBLIC mirror, so it must refuse to commit or push — the
    bytes are already synced to dest, but nothing is published until commit."""
    order: List[str] = []
    _wire(monkeypatch, order, scan_rc=2)

    rc = _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    assert rc == _mod._round._EXIT_FAIL
    assert "commit" not in order, order


def test_gate_legs_run_for_every_row_not_just_the_first(tmp_path, monkeypatch):
    """scan-secrets' peer-repo pattern and registry_codenames guard are both
    target-scoped, so one pass over the first row would leave the other rows
    unscanned."""
    order: List[str] = []
    targets, _ = _wire(monkeypatch, order)

    _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    assert order.count("scan") == len(targets), order


def test_no_publish_commits_but_does_not_push(tmp_path, monkeypatch):
    order: List[str] = []
    _wire(monkeypatch, order)
    pushed = []
    monkeypatch.setattr(
        _mod._round,
        "_push_dest",
        lambda d: pushed.append(d) or subprocess.CompletedProcess([], 0, "", ""),
    )

    rc = _mod.main(
        [
            "agent-klabauter",
            "--percolate-root",
            str(tmp_path),
            "--invocation-authorized",
            "--no-publish",
        ]
    )

    assert rc == _mod._round._EXIT_OK
    assert "commit" in order
    assert pushed == []


def test_non_tty_without_authorization_refuses_before_commit(tmp_path, monkeypatch):
    order: List[str] = []
    _wire(monkeypatch, order)
    monkeypatch.setattr(_mod.sys.stdin, "isatty", lambda: False)

    rc = _mod.main(["agent-klabauter", "--percolate-root", str(tmp_path)])

    assert rc == _mod._round._EXIT_CONFIRM_REQUIRED
    assert "commit" not in order


def test_list_prints_row_set_and_publishes_nothing(tmp_path, monkeypatch, capsys):
    order: List[str] = []
    _wire(monkeypatch, order)

    rc = _mod.main(["agent-klabauter", "--percolate-root", str(tmp_path), "--list"])

    assert rc == _mod._round._EXIT_OK
    assert order == []
    out = capsys.readouterr().out
    assert "agent-klabauter-bin" in out


# ---------------------------------------------------------------------------
# C2 — a contended row's `repo_root` refuses at once, naming that row's
# destination via the same `_lock_busy_message` builder `percolate-round.py`
# uses (the mirror takes exactly ONE lock, on the resolved worktree root, so
# a contended sweep refuses as a whole rather than per-row -- see C2's brief,
# "the per-row abort-vs-continue question is moot, not open").
# ---------------------------------------------------------------------------


class _TimeoutLockCtx:
    def __init__(self, target, **kwargs):
        pass

    def __enter__(self):
        raise _mod._round._RoundLockTimeout(
            "Could not acquire lock for C:/agent-klabauter within 0.0s "
            "(held by: pid=4242 holder='peer:percolate-round' "
            "acquired_at=2026-08-30T00:00:00+00:00)"
        )

    def __exit__(self, exc_type, exc, tb):
        return False


@pytest.mark.deliberate_wall_clock(
    reason="deny-at-once: the lock-busy path must return immediately rather than poll or block, "
    "a behaviour only wall clock can observe"
)
def test_percolate_mirror_denies_fast_on_contended_repo_root(tmp_path, monkeypatch, capsys):
    """Third leg (brief's own numbering): a row's `repo_root` held by a peer
    round refuses in well under a second and names that row's destination
    plus the holder — never a 180s sleep."""
    targets = [
        "agent-klabauter-publish-repo-toplevel",
        "agent-klabauter-bin",
        "agent-klabauter",
    ]
    monkeypatch.setattr(
        _mod, "_mirror_groups", lambda root, target_filter="": {"C:/agent-klabauter": targets}
    )
    monkeypatch.setattr(_mod._round, "_resolve_dest", lambda t, r: "C:/agent-klabauter")
    monkeypatch.setattr(_mod._round, "_resolve_repo_root", lambda d: "C:/agent-klabauter")
    monkeypatch.setattr(
        _mod._round,
        "_round_held_lock",
        lambda target, **kw: _TimeoutLockCtx(target, **kw),
    )

    import time

    start = time.monotonic()
    rc = _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )
    elapsed = time.monotonic() - start

    # Content contract (holder named, mechanism page present, override
    # key/re-run imperative absent) is asserted once, directly on
    # `wire_contract.lock_busy_message`
    # (test_wire_contract_publish_contention.py); this leg only checks the
    # per-entrypoint exit code, deny-at-once timing, and that the holder
    # metadata for THIS row's destination is folded in.
    assert rc == _mod._round._EXIT_LOCK_BUSY
    assert elapsed < 1.0
    err = capsys.readouterr().err
    assert "C:/agent-klabauter" in err
    assert "pid=4242" in err


# ---------------------------------------------------------------------------
# Engine-root axis. A publish tool binds the LOCATOR answer, never the DISPATCH
# one -- the chicken-and-egg this closes.
# ---------------------------------------------------------------------------


def test_the_engine_binds_from_source_even_when_dispatch_names_the_mirror(
    monkeypatch, tmp_path
):
    """The defect, stated as a property: with `COORDINATOR_ENGINE_ROOT` naming a
    published mirror -- the conformant shape on every cloud box -- this module
    must still resolve the SOURCE checkout it lives in.

    Binding a publish tool to the dispatch root made the mirror its own
    prerequisite: the mirror carries no `coordinator_core/percolate`, so the
    only tool that can refresh the mirror could not run, and the staler the
    mirror got the more certainly it could not be updated.
    """
    mirror = tmp_path / "published-mirror"
    (mirror / "coordinator_core").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(mirror))
    monkeypatch.delenv("COORDINATOR_ENGINE_SOURCE_ROOT", raising=False)

    fresh = _load_module()
    fresh._bootstrap_engine()

    import coordinator_core.percolate  # noqa: F401 -- binding it IS the assertion

    assert fresh._round is not None


def test_a_root_without_the_percolate_package_is_refused_by_name(tmp_path):
    """Resolvable-but-wrong must not die three frames later on a module name: a
    published engine mirror imports `coordinator_core` cleanly and then fails on
    `percolate.targets`, naming a module rather than the root that is wrong."""
    mirror = tmp_path / "published-mirror"
    (mirror / "coordinator_core").mkdir(parents=True)

    with pytest.raises(RuntimeError) as excinfo:
        _mod._require_percolate_engine(str(mirror))

    message = str(excinfo.value)
    assert "PUBLISHED ENGINE MIRROR" in message
    assert "COORDINATOR_ENGINE_SOURCE_ROOT" in message


def test_a_source_checkout_passes_the_percolate_engine_probe(tmp_path):
    source = tmp_path / "source"
    (source / "coordinator_core" / "percolate").mkdir(parents=True)
    _mod._require_percolate_engine(str(source))


def test_a_resolution_abort_is_not_reported_as_an_empty_target_set(monkeypatch, capsys):
    """`None` (resolution aborted, cause already printed) and `{}` (genuinely no
    targets) mean opposite things. Collapsing them printed "no registered
    publish targets" over a named, fixable registry failure, sending the
    operator to look for a missing topology file."""
    monkeypatch.setattr(_mod, "_mirror_groups", lambda root, target_filter="": None)
    monkeypatch.setattr(_mod._round, "_resolve_percolate_root", lambda override: "/p")

    rc = _mod.main(["agent-klabauter", "--list"])

    captured = capsys.readouterr()
    assert rc == _mod._round._EXIT_USAGE
    assert "no registered publish targets" not in captured.err
    assert "resolution failed" in captured.err


def test_each_row_scans_the_dest_copies_of_its_own_manifest_files(tmp_path, monkeypatch):
    """The scan list is the manifest's paths joined to the repo root -- the
    bytes that ship -- attributed to the deepest enclosing row dest. The
    stdout-derived list it replaced dropped the `--- <subdir> ---` header and
    joined basenames to the source root: `bin/.percolate-ignore` scanned as
    `<source>/.percolate-ignore`, and nested files were never scanned."""
    order: List[str] = []
    targets, _ = _wire(monkeypatch, order)
    scanned.clear()

    _mod.main(
        ["agent-klabauter", "--percolate-root", str(tmp_path), "--invocation-authorized"]
    )

    root = Path(os.path.realpath("C:/agent-klabauter"))
    assert scanned == {t: [str(root / _ROW_FILES[t])] for t in targets}, scanned
