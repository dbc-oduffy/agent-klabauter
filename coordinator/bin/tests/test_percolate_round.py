"""test_percolate_round — binds C2's stop-before-push contract
(docs/plans/2026-08-13-percolate-round-one-command-and-scan-register.md
§ C2/AC6-AC10) to real assertions instead of the module's own docstring.

Every sibling CLI `percolate-round.py` sequences is stubbed at the
`subprocess.run` boundary (never via a source grep, which passes on a file
that greps its own docstring, and never via `mod._run` alone, which would
miss a hypothetical direct `subprocess.run`/`Popen` call bypassing that
wrapper) — no real publish, commit, or CI process ever spawns.

Push-detection threat model (Review: code-reviewer, hardened by
review-integrator): `test_never_invokes_git_push` patches `os.system` and
`subprocess.Popen` in addition to the `subprocess.run` boundary, so a future
edit routing a push through either would fail the test loudly instead of
slipping past a `subprocess.run`-only spy.

Run: python -m pytest coordinator/bin/tests/test_percolate_round.py -q
"""
from __future__ import annotations

import contextlib
import importlib.util
import inspect
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Tuple

import pytest

import coordinator_core.git.commit as _commit_mod
from coordinator_core.locked_write import CONTENDED_LOCK_WAIT_ENV

# Declares a real external-process spawn (spawn ratchet Rule 2). Tiering onto the
# cadence suite is the separate threshold ruling, not this declaration.
pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

# No `cadence` marker: subprocess.run is fully
# monkeypatched below, nothing here spawns a real process, so this suite
# belongs in the per-commit tier, not deferred to cadence gates.

_BIN_DIR = Path(__file__).resolve().parent.parent

# `percolate` is not on sys.path by default — same rung `percolate-round.py` itself
# adds (`_BIN_DIR.parent / "lib"`). Needed here at import time so the withhold
# assertions below can reference the owning constant rather than a retyped literal.
_LIB_DIR = _BIN_DIR.parent / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

# The module `percolate.targets` binds `_machine_local_get` from, and so the owner
# of the `_dump_cache` the round actually reads: `percolate.resolve_target` is a
# distinct module object with its own cache.
from coordinator.lib.percolate import resolve_target as _resolve_target  # noqa: E402
from percolate.wire_contract import COORDINATOR_ALLOW_PERCOLATE_QUEUE_ENV  # noqa: E402


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "percolate_round", _BIN_DIR / "percolate-round.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


_mod = _load_module()


@pytest.fixture(autouse=True)
def _no_origin_slot(monkeypatch):
    """The fake dest is a plain directory under a Popen-forbidden spy: the slot
    gate sees no origin. Slot behaviour is pinned in test_percolate_round_publish_slot."""
    monkeypatch.setattr(_mod._publish_slot, "slot_remote", lambda repo_root: None)
    monkeypatch.setattr(_mod, "_early_engine_import_refusal", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _never_clone_the_live_repo(monkeypatch):
    """A cold commit clone of the live repo costs seconds; a test reaching one fails fast
    instead of stalling the leg. Build the repo under tmp_path or stub the clone."""
    commit_clone = _mod._commit_clone_module()

    def _refuse(*_a, **_k):
        raise AssertionError("test reached materialise_commit_clone; stub it or use a tmp_path repo")

    monkeypatch.setattr(commit_clone, "materialise_commit_clone", _refuse)


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _scan_payload(medium_gating=0, render="Content-leakage scan:\n  (none)\n"):
    return json.dumps({
        "schema": "scan-secrets.v1",
        "counts": {"high": 0, "medium_informational": 0,
                   "medium_gating": medium_gating, "low": 0},
        "render": render,
    }) + "\n"


class _SubprocessSpy:
    """Stands in for the module-level `subprocess.run` boundary. Dispatches
    a canned CompletedProcess by matching argv shape — never actually spawns
    anything, so a real `git push`, if the code under test ever emitted one,
    would surface as an unrecognized/unhandled call rather than silently
    doing nothing."""

    def __init__(self, *, dryrun_stdout, real_stdout, parse2_stdout,
                 scan_stdout=None,
                 scan_returncode=0,
                 drift_stdout="anchor_mode: 30day-fallback\n",
                 commit_stdout='{"status": "ok"}',
                 ci_returncode=0,
                 ci_stdout="all green\n",
                 dest_status_stdout="",
                 dest_status_returncode=0,
                 push_returncode=0,
                 dest_ahead_stdout="",
                 dest_ahead_returncode=0,
                 reset_returncode=0,
                 clean_returncode=0,
                 rev_parse_stdout="deadbeef1234\n",
                 check_ignore_stdout="",
                 check_ignore_returncode=1,
                 ls_files_returncode=0,
                 toplevel_stdout=None,
                 toplevel_returncode=0):
        self.calls: List[List[str]] = []
        self.call_kwargs: List[dict] = []
        #: `--pathspec-from-file <path>`'s file content, captured AT CALL
        #: TIME (never after `_run_round` returns) -- `_cmd_round`'s own
        #: `tempfile.TemporaryDirectory` is torn down before control
        #: returns to the test, so the file itself is gone by the time an
        #: assertion could read it back any other way.
        self.pathspec_from_file_content: list[str] | None = None
        self._dryrun_stdout = dryrun_stdout
        self._real_stdout = real_stdout
        self._parse2_stdout = parse2_stdout
        self._scan_stdout = _scan_payload() if scan_stdout is None else scan_stdout
        self._scan_returncode = scan_returncode
        self._drift_stdout = drift_stdout
        self._commit_stdout = commit_stdout
        self._ci_returncode = ci_returncode
        self._ci_stdout = ci_stdout
        # Historical: `_cmd_round` used to run a `_dest_dirty_status`
        # crash-recovery pre-flight (bare `git status --porcelain` on
        # `dest`) between the Step 3 gate and Step 4 -- retired by chunk C4
        # (docs/plans/2026-08-23-rebuild-the-percolate-round-as-six-steps.md
        # AC5), superseded by the manifest's own freshness check. These two
        # params/the bare-`--porcelain` branch below are dead in practice
        # now (no surviving caller issues that exact git invocation) but
        # kept rather than stripped -- harmless, and stripping them would
        # widen this diff for no behavioral gain.
        self._dest_status_stdout = dest_status_stdout
        self._dest_status_returncode = dest_status_returncode
        # C3: a clean round now pushes by default — `git push` and the
        # no-op paths' `git status --porcelain=v2 --branch` ahead-count
        # check both need stub responses too.
        self._push_returncode = push_returncode
        self._dest_ahead_stdout = dest_ahead_stdout
        self._dest_ahead_returncode = dest_ahead_returncode
        self._reset_returncode = reset_returncode
        self._clean_returncode = clean_returncode
        self._rev_parse_stdout = rev_parse_stdout
        # `_filter_commit_pathspec`'s pathspec-filter leg (§ gitignored /
        # already-absent deletion-intent drops, still live -- reused
        # unchanged by chunk C4's manifest-sourced pathspec, § `_pathspec_
        # from_manifest`) probes `git check-ignore` and `git ls-files` at
        # dest -- default to "nothing ignored" / "tracked" so existing
        # fixtures (no DELETE/REMOVE tags in the default real-run stdout)
        # stay unaffected.
        self._check_ignore_stdout = check_ignore_stdout
        self._check_ignore_returncode = check_ignore_returncode
        self._ls_files_returncode = ls_files_returncode
        # `_resolve_repo_root`'s `git rev-parse --show-toplevel` probe.
        # Defaults to `None` so the caller (`_run_round`) can bind it to the
        # fixture's own `dest`, preserving today's "dest is already the
        # worktree root" behaviour for every existing test unchanged.
        self._toplevel_stdout = toplevel_stdout
        self._toplevel_returncode = toplevel_returncode

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        # Kwargs were
        # discarded, so no test could assert `timeout=` actually reaches
        # the two `publish.py` legs.
        self.call_kwargs.append(dict(kwargs))
        joined = " ".join(str(c) for c in cmd)

        if "machine-local" in joined:
            return _completed(1, "", "")

        if cmd and str(cmd[0]) == "git" and any(str(t) == "push" for t in cmd):
            return _completed(self._push_returncode, "", "")

        if cmd and str(cmd[0]) == "git" and "reset" in cmd and "--hard" in cmd:
            return _completed(self._reset_returncode, "", "")

        if cmd and str(cmd[0]) == "git" and "clean" in cmd:
            return _completed(self._clean_returncode, "", "")

        if cmd and str(cmd[0]) == "git" and "rev-parse" in cmd and "--show-toplevel" in cmd:
            # Default (no explicit `toplevel_stdout`): echo back the `-C
            # <path>` argument itself, matching every existing fixture's
            # "dest is already the worktree root" shape unchanged.
            if self._toplevel_stdout is not None:
                return _completed(self._toplevel_returncode, self._toplevel_stdout, "")
            dash_c_path = ""
            for i, tok in enumerate(cmd):
                if str(tok) == "-C" and i + 1 < len(cmd):
                    dash_c_path = str(cmd[i + 1])
                    break
            return _completed(self._toplevel_returncode, f"{dash_c_path}\n", "")

        if cmd and str(cmd[0]) == "git" and "rev-parse" in cmd:
            return _completed(0, self._rev_parse_stdout, "")

        if cmd and str(cmd[0]) == "git" and "check-ignore" in cmd:
            return _completed(self._check_ignore_returncode, self._check_ignore_stdout, "")

        if cmd and str(cmd[0]) == "git" and "ls-files" in cmd:
            return _completed(self._ls_files_returncode, "", "")

        # C2 (docs/plans/2026-08-26-a-refused-round-strands-its-payload-
        # forever.md): `_pathspec_from_manifest` now reads dest HEAD via
        # these two spawns instead of trusting the manifest's own two sets
        # directly. Default to the fixture's own DELETE/REMOVE-tagged paths
        # for `ls-tree` (so the removal side, `head_tree - declared_
        # payload`, still names exactly what these pre-existing fixtures
        # expect) and an empty `diff --name-only` (the add side already
        # covers NEW/UPDATE via head-tree non-membership -- see `_install_
        # manifest_stub`'s `declared_payload=added`). Dedicated pathspec-
        # derivation tests spawn a REAL git repo instead of this spy.
        if cmd and str(cmd[0]) == "git" and "ls-tree" in cmd:
            removed = [
                p for tag, p in _parse_fixture_change_lines(self._real_stdout)
                if tag in ("DELETE", "REMOVE")
            ]
            stdout = "".join(f"{p}\n" for p in removed)
            return _completed(0, stdout, "")

        if cmd and str(cmd[0]) == "git" and "diff" in cmd and "--name-only" in cmd:
            return _completed(0, "", "")

        if "status" in cmd and "--porcelain=v2" in cmd:
            return _completed(self._dest_ahead_returncode, self._dest_ahead_stdout, "")

        # Matches the flag by PREFIX, not by list membership: the module spells
        # it `--porcelain` in one caller and `--porcelain=v1` in another
        # (`_pending_removal_warning` pins the format explicitly), and an
        # equality test silently misses the pinned spelling -- the stub then
        # falls through to its unhandled-call assertion, which reads as a defect
        # in the calling code rather than as a stub that does not know the flag.
        if "status" in cmd and any(str(c).startswith("--porcelain") for c in cmd):
            return _completed(self._dest_status_returncode, self._dest_status_stdout, "")

        if str(_mod._PUBLISH) in joined and "--dry-run" in cmd:
            return _completed(0, self._dryrun_stdout, "")
        if str(_mod._PUBLISH) in joined:
            return _completed(0, self._real_stdout, "")
        if str(_mod._PERCOLATE_GATE) in joined and "scan-secrets" in cmd:
            return _completed(self._scan_returncode, self._scan_stdout, "")
        if str(_mod._PERCOLATE_GATE) in joined and "inverse-drift" in cmd:
            return _completed(0, self._drift_stdout, "")
        if str(_mod._PARSE_DRYRUN) in joined:
            return _completed(0, self._parse2_stdout, "")
        if "run-all-checks.py" in joined:
            return _completed(self._ci_returncode, self._ci_stdout, "")

        # Step 2b's gate runs IN-PROCESS now (`_run_step` -> `module.main(argv)`,
        # the spawn-elimination change), so `percolate-gate`'s own git legs land
        # HERE instead of the gate's whole stdout being answered by the
        # `_PERCOLATE_GATE` branch above. That branch is not dead -- it still
        # answers a spawned gate -- but `_cmd_inverse_drift`'s `git log` reaches
        # the stub directly and had nothing to match.
        #
        # No lines == no inverse drift, which is exactly what `drift_stdout`'s
        # "anchor_mode: 30day-fallback\n" stood for while the gate was spawned:
        # the fixture has only ever modelled a clean dest. A test that wants
        # drift feeds commit lines here, not gate stdout.
        if cmd and str(cmd[0]) == "git" and "log" in cmd:
            return _completed(0, "", "")
        if cmd and str(cmd[0]) == "git" and "rev-parse" in cmd:
            return _completed(1, "", "unknown revision")

        raise AssertionError(f"unhandled subprocess.run call in test stub: {cmd!r}")


def _dryrun_stdout() -> str:
    # Deliberately different from the real-run change lines below — proves
    # the commit pathspec is derived from the REAL run, not the dry run.
    return "NEW: dryrun-only-file.md\n"


def _real_stdout() -> str:
    return "NEW: added-file.md\nUPDATE: changed-file.md\n"


def _parse2_stdout(gate_fires: bool = False) -> str:
    return json.dumps(
        {
            "gates": {"step3_gate_fires": gate_fires},
            "judgment_points": [
                {
                    "id": "jp_step3_percolate_confirmation_gate",
                    "evidence": "1 medium hit(s)",
                }
            ],
        }
    )


_FIXTURE_CHANGE_LINE_RE = re.compile(r"^(NEW|UPDATE|DELETE|REMOVE):\s*(\S+)\s*$")


def _parse_fixture_change_lines(stdout_text: str) -> "List[Tuple[str, str]]":
    """A tiny, LOCAL stand-in for the retired `_extract_change_lines` --
    that function (and the whole stdout-scrape family it belonged to) is
    gone from percolate-round.py (chunk C4 AC5, further retired 2026-08-23
    with `--dry-run-first`, its last caller). This file's own fixtures
    (`_real_stdout` and friends) only ever author the plain, unindented,
    no-rename `TAG: path` shape, so a full reimplementation of the block-
    prefix/rename parser that used to live in the module under test is not
    needed here -- just enough to keep authoring fixtures in the same
    shape these tests already use."""
    changes: "List[Tuple[str, str]]" = []
    for line in stdout_text.splitlines():
        match = _FIXTURE_CHANGE_LINE_RE.match(line.strip())
        if match:
            changes.append((match.group(1), match.group(2)))
    return changes


def _install_sibling_cli_stub(monkeypatch, spy: "_SubprocessSpy") -> None:
    """Re-open the fixture's injection point after the spawn-elimination change.

    `_run_step` used to `subprocess.run([python, script, *argv])`, so stubbing
    `subprocess.run` (§ `_SubprocessSpy`) answered every step CLI wholesale. It
    now imports the sibling via `_sibling_cli(script)` and calls `module.main(argv)`
    IN-PROCESS, which means the spy's `_PERCOLATE_GATE` / `_PARSE_DRYRUN` branches
    stopped being reachable: the real modules ran instead, and only their internal
    git legs reached the spy. The visible symptom was `step3_gate_fires` coming
    from a real parse of a fixture-less dry run -- always false -- so every
    gate-fires test silently exercised the no-gate path.

    This stubs `_sibling_cli`, NOT `_run_step`: `_run_step`'s own contract (its
    exception-to-returncode mapping, its stdout/stderr capture, the ordering the
    call-sequence assertions read) stays under test. Only the module it hands back
    is fixture-supplied, and only for the argv shapes the fixture models -- anything
    else falls through to the real sibling, so a newly-added step is a visible
    failure rather than a silent stub hit.
    """
    real_sibling_cli = _mod._sibling_cli

    def _fake_sibling_cli(script):
        real_module = real_sibling_cli(script)

        def _main(argv):
            if str(script) == str(_mod._PARSE_DRYRUN):
                print(spy._parse2_stdout, end="")
                return 0
            if str(script) == str(_mod._PERCOLATE_GATE):
                if "scan-secrets" in argv:
                    print(spy._scan_stdout, end="")
                    return spy._scan_returncode
                if "inverse-drift" in argv:
                    print(spy._drift_stdout, end="")
                    return 0
            # Unmodelled step or subcommand (`resolve-root`, and anything added
            # later): run the real thing rather than invent an answer for it.
            return real_module.main(argv)

        class _StubModule:
            main = staticmethod(_main)
            # The round's up-front field-7 gate; its own tests own the red case.
            _round_pin_source_sha = staticmethod(lambda root, pins: None)
            _field7_declaration_check = staticmethod(lambda pinned: (True, "", None))
            _verified_manifest_push_head = staticmethod(lambda root, sha: None)

        return _StubModule

    monkeypatch.setattr(_mod, "_sibling_cli", _fake_sibling_cli)
    monkeypatch.setattr(_mod, "_SIBLING_CLI_MODULES", {})


def _stub_destination_head(monkeypatch, dest):
    from coordinator_core.git import git_state

    real_head_sha = git_state.head_sha
    monkeypatch.setattr(
        git_state, "head_sha",
        lambda repo, **kwargs: "1" * 40 if Path(repo) == dest else real_head_sha(repo, **kwargs),
    )


def _install_manifest_stub(monkeypatch, spy: "_SubprocessSpy") -> None:
    """Chunk C4 (docs/plans/2026-08-23-rebuild-the-percolate-round-as-six-
    steps.md AC4/AC5): the commit pathspec is now built from a `RoundManifest`
    `_read_fresh_round_manifest` reads off disk, never from a re-parse of the
    real run's stdout -- so a stub of the REAL subprocess boundary alone (§
    `_SubprocessSpy`) is no longer sufficient; nothing in this test process
    ever writes a manifest publish.py would have persisted for real.

    Monkeypatches `_mod._read_fresh_round_manifest` to derive its answer from
    `spy._real_stdout` via `_parse_fixture_change_lines` (a local parser --
    never a new, second stdout-format fixture shape to maintain, just no
    longer borrowed from the module under test since that parser is gone
    from it). Returns `None` (genuine no-op, matching publish.py's own
    `main()` -- it writes no manifest when nothing changed) when the derived
    sets are both empty.

    A monkeypatch, not a real file write: the freshness check itself
    (mtime-vs-`not_before`) is `_read_fresh_round_manifest`'s own concern and
    has its own dedicated unit coverage -- re-deriving correct timing across
    every one of this file's ~90 behavioral tests would test the freshness
    check by accident, not on purpose, and inconsistently."""

    def _fake_read_fresh_manifest(repo_root, not_before):
        changes = _parse_fixture_change_lines(spy._real_stdout)
        added = frozenset(p for tag, p in changes if tag in ("NEW", "UPDATE"))
        removed = frozenset(p for tag, p in changes if tag in ("DELETE", "REMOVE"))
        if not added and not removed:
            return None
        # `declared_payload` is the row's own claim of what should exist --
        # the NEW/UPDATE-tagged fixture paths, never the DELETE/REMOVE ones
        # (those are declared ABSENT). Matches the spy's `ls-tree` default
        # above: the removal side (`head_tree - declared_payload`) needs
        # `removed` to be HEAD-tracked-but-undeclared, not itself declared.
        return _mod._RoundManifest(
            round_id="test",
            added_or_updated=added,
            removed=removed,
            declared_payload=added,
        )

    monkeypatch.setattr(_mod, "_read_fresh_round_manifest", _fake_read_fresh_manifest)


def _default_commit_outcome(**overrides) -> _commit_mod.CommitOutcome:
    """A landed, clean commit -- the shape most callers of § `_install_
    commit_pipeline_stub` want when they are not exercising the commit leg's
    own failure/decline modes."""
    fields = dict(sha="deadbeef1234", staged_preferred=(), worktree_over_staged=())
    fields.update(overrides)
    return _commit_mod.CommitOutcome(**fields)


def _install_commit_pipeline_stub(monkeypatch, *, result=None) -> list:
    """The commit leg is an in-process call to
    `coordinator_core.git.commit.commit_paths` (C4 repoint, docs/plans/
    2026-08-29-the-push-subsystem-leaves-and-then-the-pipeline-can-go.md,
    off the killed `commit_pipeline.run_commit_pipeline`) -- so a test
    driving the commit leg's own outcome (failure, declined paths, ...)
    patches the function directly here rather than adding another argv-shape
    branch to `_SubprocessSpy`.

    `_cmd_round_default` resolves `commit_paths` via a lazy `from
    coordinator_core.git.commit import commit_paths` at call time, but that
    reads the SAME module object this file imports at collection time --
    patching `commit_paths` on it here is visible to that later call
    regardless of import order.

    Returns the list of (args, kwargs) tuples the fake was called with --
    `assert calls == []` proves the commit leg was never reached at all
    (the stronger, more direct claim than inferring it from subprocess.run
    call absence, now that commit no longer rides that boundary)."""
    calls: list = []
    fixed_result = result if result is not None else _default_commit_outcome()

    def _fake_commit_paths(*args, **kwargs):
        calls.append((args, kwargs))
        return fixed_result

    monkeypatch.setattr(_commit_mod, "commit_paths", _fake_commit_paths)
    return calls


def _commit_call_summary(call: tuple) -> "Tuple[List[str], List[str], str]":
    """Reduce one `_install_commit_pipeline_stub` call `(args, kwargs)` to
    what the round asked `commit_paths` to commit: the paths, the
    deleted_paths, and the message subject (its first line). C11-C13 read
    this instead of grepping the retired commit sentinel out of `spy.calls`
    -- the commit leg is an in-process call now, so it never reaches the
    subprocess spy at all."""
    args, kwargs = call
    paths = list(args[1])
    message = args[2]
    subject = message.splitlines()[0] if message else ""
    deleted_paths = list(kwargs.get("deleted_paths", ()))
    return paths, deleted_paths, subject


def _run_round(tmp_path, monkeypatch, *, ci_returncode=0, ci_exists=True, gate_fires=False, yes=True,
                scan_returncode=0, scan_stdout=None, commit_stdout='{"status": "ok"}', dest_status_stdout="",
                dest_status_returncode=0, no_publish=False, push_returncode=0,
                dest_ahead_stdout="", dest_ahead_returncode=0, percolate_root=None,
                reset_returncode=0, clean_returncode=0,
                rev_parse_stdout="deadbeef1234\n", no_delta=False,
                check_ignore_stdout="", check_ignore_returncode=1,
                ls_files_returncode=0, toplevel_stdout=None,
                toplevel_returncode=0, invocation_authorized=False,
                stdin_isatty=True):
    dest = tmp_path / "dest"
    dest.mkdir()
    if ci_exists:
        ci_dir = dest / ".github" / "scripts"
        ci_dir.mkdir(parents=True)
        (ci_dir / "run-all-checks.py").write_text("", encoding="utf-8")

    source_dir = tmp_path / "source"
    source_dir.mkdir()

    if percolate_root is None:
        percolate_root = tmp_path / "percolate-root"
        (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(gate_fires),
        ci_returncode=ci_returncode,
        scan_returncode=scan_returncode,
        scan_stdout=scan_stdout,
        commit_stdout=commit_stdout,
        dest_status_stdout=dest_status_stdout,
        dest_status_returncode=dest_status_returncode,
        push_returncode=push_returncode,
        dest_ahead_stdout=dest_ahead_stdout,
        dest_ahead_returncode=dest_ahead_returncode,
        reset_returncode=reset_returncode,
        clean_returncode=clean_returncode,
        rev_parse_stdout=rev_parse_stdout,
        check_ignore_stdout=check_ignore_stdout,
        check_ignore_returncode=check_ignore_returncode,
        ls_files_returncode=ls_files_returncode,
        toplevel_stdout=toplevel_stdout,
        toplevel_returncode=toplevel_returncode,
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _stub_destination_head(monkeypatch, dest)
    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    argv = ["alpha", "--percolate-root", str(percolate_root)]
    if yes:
        argv.append("--yes")
    if no_publish:
        argv.append("--no-publish")
    if no_delta:
        argv.append("--no-delta")
    if invocation_authorized:
        argv.append("--invocation-authorized")
    args = parser.parse_args(argv)

    monkeypatch.setattr(_mod.sys.stdin, "isatty", lambda: stdin_isatty)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    return rc, buf.getvalue(), spy, dest


# ---------------------------------------------------------------------------
# Load-bearing: absence of git push / allow-xrepo-write, asserted directly
# at the subprocess boundary and on the filesystem — not via source grep.
# ---------------------------------------------------------------------------

def test_no_publish_flag_prints_notice_and_does_not_push(tmp_path, monkeypatch):
    """`--no-publish` keeps the old print-and-stop terminus: no `git push`
    argv is ever spawned, and the printed command names the short
    `percolate-push` entry point, not a raw `git -C <abs-path> push` line
    (state/handoffs/2026-08-13-one-command-publish.md, shape 2)."""
    # Harden past the subprocess.run boundary:
    # a future edit routing a push through os.system or a direct
    # subprocess.Popen call would previously slip past this test silently
    # (see this module's own docstring). Any call to either now fails loud.
    def _forbidden_system(cmd, *a, **kw):
        raise AssertionError(f"os.system invoked: {cmd!r}")

    def _forbidden_popen(cmd, *a, **kw):
        raise AssertionError(f"subprocess.Popen invoked: {cmd!r}")

    # `percolate-round.py` has no module-level `os` import (only local
    # `import os`/`import os as _os` inside individual functions) — patch
    # the shared `os` module object directly rather than a nonexistent
    # `_mod.os` attribute; any `import os` anywhere resolves to the same
    # cached module.
    monkeypatch.setattr(os, "system", _forbidden_system)
    monkeypatch.setattr(_mod.subprocess, "Popen", _forbidden_popen)

    # The commit leg is an in-process call to `commit_paths` now, not a
    # subprocess.run boundary -- stub it so the round actually lands (a
    # real call would fail: `dest` here is a bare tmp_path dir, not a git
    # repo) and patch `Path.exists` so the fixture's synthetic change-line
    # paths (never actually written to disk) read as present rather than
    # declined by `_partition_pathspec_for_commit`.
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, no_publish=True)
    assert rc == _mod._EXIT_OK
    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)
    assert "percolate-push alpha" in out
    assert f"git -C {dest} push" not in out


def test_clean_round_pushes_by_default(tmp_path, monkeypatch):
    """AC2: a clean round publishes with no `--no-publish` opt-out and no
    operator step after the first command."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK

    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert len(push_calls) == 1
    assert push_calls[0] == ["git", "-C", str(dest), "-c", "credential.interactive=never", "push"]
    assert f"Published: pushed to {dest}." in out

    # The commit leg no longer shares `push`'s subprocess call-order list --
    # it is an in-process `commit_paths` call, reached and returned before
    # `_cmd_round_default`'s own linear body ever gets to the push
    # subprocess call below it. One landed commit plus one successful push
    # IS the ordering claim; there is no longer a shared index to compare.
    assert len(commit_calls) == 1


def test_source_scan_no_allow_xrepo_write_marker_creation():
    """AC5: no code path creates or clears an `allow-xrepo-write` marker —
    a source scan, not just a runtime assertion, so a marker constructed
    but never exercised at runtime would still fail loud. The string still
    appears legitimately in prose (docstring/comments explaining this
    module does NOT touch it) — only a path/write construction is
    forbidden."""
    src = (_BIN_DIR / "percolate-round.py").read_text(encoding="utf-8")
    for line in src.splitlines():
        stripped = line.strip()
        if "allow-xrepo-write" not in stripped:
            continue
        assert not any(
            marker in stripped for marker in ("Path(", ".write_text(", ".touch(", "open(")
        ), f"allow-xrepo-write appears in a path/write construction: {stripped!r}"


def test_never_writes_allow_xrepo_write_marker(tmp_path, monkeypatch):
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK
    hits = list(tmp_path.rglob("*allow-xrepo-write*"))
    assert hits == []
    for call in spy.calls:
        joined = " ".join(str(c) for c in call)
        assert "allow-xrepo-write" not in joined


# ---------------------------------------------------------------------------
# AC7 — commit pathspec has no directory element and is derived from the
# REAL run's change lines, not the dry-run's.
# ---------------------------------------------------------------------------

def test_commit_pathspec_derived_from_real_run_not_dry_run(tmp_path, monkeypatch):
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK

    # AC (WinError 206 fix, re-derived): the commit leg is now an in-process
    # `commit_paths` call, not a `subprocess.run` argv at all -- there is no
    # `--pathspec-from-file` flag or bare `--` separator to assert on any
    # more. What still applies is AC7's actual claim: the PATHS handed to
    # the commit come from the real run, not the dry run, and carry no
    # directory element.
    assert len(commit_calls) == 1
    pathspec, _deleted, _subject = _commit_call_summary(commit_calls[0])

    # `5858489a8` (repo-relative pathspec entries) predates these
    # assertions; `_run_round`'s default `repo_root` echoes `dest` itself
    # (§ `_SubprocessSpy`'s `--show-toplevel` stub), so entries are
    # `dest`-relative, not absolute.
    assert "added-file.md" in pathspec
    assert "changed-file.md" in pathspec
    # The dry-run-only file must NOT leak into the pathspec.
    assert "dryrun-only-file.md" not in pathspec

    # `Path(entry).suffix` is not a valid file-ness
    # proxy (an extensionless tracked file like LICENSE would fail it); test
    # the actual AC7 claim instead: no entry is the dest root, and no entry
    # is a path-prefix of another entry (which a directory element would be).
    for entry in pathspec:
        assert entry != str(dest)
        assert Path(entry).name  # non-empty basename
        for other in pathspec:
            if other == entry:
                continue
            assert not other.startswith(entry + "/"), (
                f"{entry!r} is a directory prefix of {other!r}"
            )


# ---------------------------------------------------------------------------
# `test_large_pathspec_commit_argv_stays_bounded_not_on_argv` DELETED (C11,
# R5): it pinned a WinError 206 regression -- a several-thousand-path
# pathspec must never ride the commit subprocess's argv -- by asserting on
# the `subprocess.run` argv shape (`--pathspec-from-file`, a bounded token
# count). C3 (docs/plans/2026-08-29-the-push-subsystem-leaves-and-then-the-
# pipeline-can-go.md) repointed the commit leg onto `coordinator_core.git.
# commit.commit_paths`, which is an in-process Python call with "Zero git
# spawns" (its own docstring) -- there is no argv at all for a pathspec to
# ride, bounded or not, so the property this test asserted no longer
# exists. The WinError 206 exposure it guarded against is now structurally
# impossible rather than merely bounded.
# ---------------------------------------------------------------------------


def test_round_spawns_no_run_all_checks_even_when_the_script_exists(tmp_path, monkeypatch):
    """The in-round CI smoke is deleted: a landed commit, no run-all-checks
    spawn, and no ci-smoke verdict line."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK

    assert len(commit_calls) == 1
    ci_calls = [c for c in spy.calls if "run-all-checks.py" in " ".join(str(x) for x in c)]
    assert ci_calls == []
    assert "ci-smoke" not in out


# ---------------------------------------------------------------------------
# The gate_fires=True branch (evidence-print,
# --yes skipping the blocking input(), and the declined -> cancelled path)
# had no coverage; today's suite would pass identically if --yes were
# silently ignored, since the gate never fired to exercise it.
# ---------------------------------------------------------------------------

def test_gate_fires_with_yes_skips_input_and_prints_evidence(tmp_path, monkeypatch):
    """gate_fires=True, --yes: the evidence is printed, input() is never
    called (--yes's actual job), and the round proceeds to a real publish
    and commit."""
    input_calls = []
    monkeypatch.setattr("builtins.input", lambda *a, **k: input_calls.append(1) or "n")
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, gate_fires=True, yes=True)

    assert rc == _mod._EXIT_OK
    assert input_calls == []
    assert "Step 3 gate fired: 1 medium hit(s)" in out
    assert "Proceed with commit + publish? [y/N] y (--yes)" in out

    assert len(commit_calls) == 1


def test_gate_fires_with_no_publish_falls_through_and_skips_only_push(tmp_path, monkeypatch):
    """gate_fires=True, --no-publish (--yes stays at `_run_round`'s default
    True): control falls through the gate to the real run, commits land,
    and `--no-publish` skips only the final `git push` -- it does not
    re-block on the gate a second time or skip the commit (DR-301)."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, gate_fires=True, no_publish=True)

    assert rc == _mod._EXIT_OK
    assert "Step 3 gate fired: 1 medium hit(s)" in out
    assert "Proceed with commit + publish? [y/N] y (--yes)" in out

    assert len(commit_calls) == 1

    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)
    assert "percolate-push alpha" in out
    assert f"git -C {dest} push" not in out


def test_gate_fires_without_yes_declined_cancels_before_real_run(tmp_path, monkeypatch):
    """gate_fires=True, no --yes, operator declines: the round cancels with
    exit 0 and never reaches the commit step.

    REVISED 2026-08-23 (PM ruling retiring `--dry-run-first`): the real run
    is unconditionally Step 1 in the only round shape left, so "never
    reaches the real publish step" is no longer the safety boundary a
    decline protects -- it protects against COMMITTING or PUSHING an
    un-confirmed change. The sync itself is a locally-revertible git clone
    (module docstring, PM ruling 2026-08-15), so its running is not the
    escape; a commit or push landing without confirmation is. This test
    used to assert `real_run_calls == []`, which only held because the
    old harness default silently routed it through the now-deleted
    `--dry-run-first` branch -- it never actually exercised this
    architecture before.

    Asserting `commit_calls == []`/`push_calls == []` alone is currently
    true for EVERY round regardless of the operator's answer, because the
    commit leg itself is down (docs/plans/2026-08-23-the-scoped-commit-
    rebuilt-from-first-principles.md) -- so that alone cannot distinguish
    a decline from an accept. What still distinguishes them: an ACCEPTED
    round prints the commit banner (`=== ... — commit (...) ===`) before
    hitting that block; a DECLINED round never reaches it at all. Asserting
    the banner's absence is what keeps this test able to fail if a decline
    ever started reaching the commit step, commit leg dead or not."""
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")

    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, gate_fires=True, yes=False)

    assert rc == _mod._EXIT_OK
    assert "Publish cancelled." in out
    assert "— commit (" not in out

    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert commit_calls == []
    assert push_calls == []


# ---------------------------------------------------------------------------
# cross-repo/inbox/2026-08-14-coordinator-content-repo-em-percolate-round-non-tty-confirm-
# crashes.md + ...-depersonalize-corrupts-python-identifiers.md § 4: the
# Step 3 confirm must ride an explicit invocation token (not a bare
# isatty() check), else a cron/nested-agent caller could auto-proceed.
# ---------------------------------------------------------------------------

def test_gate_fires_with_invocation_authorized_skips_input_and_proceeds(tmp_path, monkeypatch):
    """--invocation-authorized (the skill-wrapper token): input() is never
    called and the round proceeds to a real publish and commit, exactly
    like --yes but via the distinct flag (--yes stays forbidden on an
    interactive PM session per the invoking skill's own rules)."""
    input_calls = []
    monkeypatch.setattr("builtins.input", lambda *a, **k: input_calls.append(1) or "n")
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, gate_fires=True, yes=False, invocation_authorized=True,
    )

    assert rc == _mod._EXIT_OK
    assert input_calls == []
    assert "Step 3 gate fired: 1 medium hit(s)" in out
    assert "Proceed with commit + publish? [y/N] y (--invocation-authorized)" in out

    assert len(commit_calls) == 1


def test_gate_fires_tty_without_token_still_prompts(tmp_path, monkeypatch):
    """A bare interactive tty invocation with no token behaves exactly as
    before: input() is called, unchanged from today's prompt."""
    input_calls = []
    monkeypatch.setattr("builtins.input", lambda *a, **k: input_calls.append(1) or "n")

    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, gate_fires=True, yes=False, invocation_authorized=False,
        stdin_isatty=True,
    )

    assert rc == _mod._EXIT_OK
    assert input_calls == [1]
    assert "Publish cancelled." in out


def test_gate_fires_non_tty_without_token_named_refusal_no_eoferror(tmp_path, monkeypatch):
    """The regression that matters: a non-tty caller with no token must
    NOT hit input() (which would raise EOFError under redirected/closed
    stdin) -- it gets a named refusal at the distinct exit code instead,
    and never reaches the commit step.

    REVISED 2026-08-23 (PM ruling retiring `--dry-run-first`): the real
    run is unconditionally Step 1, so "never reaches the real publish
    step" (this test's old `real_run_calls == []`) stopped being true or
    meaningful the moment that flag's branch -- the only path where the
    gate could still fire before the sync -- was deleted; the old
    assertion only ever passed because the harness silently defaulted
    onto that branch. `_EXIT_CONFIRM_REQUIRED` (== 3) is itself already
    the real, distinguishing refusal signal here -- unlike a clean OK or
    the commit leg's own FAIL, this exit code exists ONLY for this named
    refusal, so it alone already proves the round did not silently
    proceed. `commit_calls == []` still holds but no longer distinguishes
    ANYTHING on its own (the commit leg is down for every round right
    now, accepted or not, docs/plans/2026-08-23-the-scoped-commit-
    rebuilt-from-first-principles.md) -- the commit banner's absence is
    what still proves this refusal stopped the round before the commit
    step was ever reached, not merely that the dead leg never spawned."""
    def _raise_eof(*a, **k):
        raise EOFError("EOF when reading a line")
    monkeypatch.setattr("builtins.input", _raise_eof)

    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, gate_fires=True, yes=False, invocation_authorized=False,
        stdin_isatty=False,
    )

    assert rc == _mod._EXIT_CONFIRM_REQUIRED
    assert rc == 3
    assert "Step 3 confirm required" in out
    assert "Step 3 gate fired: 1 medium hit(s)" in out  # verdict-so-far still printed
    assert "— commit (" not in out

    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert commit_calls == []
    assert push_calls == []


# ---------------------------------------------------------------------------
# The HIGH-tier content-leak abort path (Step 2c)
# had no coverage; `_SubprocessSpy`'s default `scan_stdout` always yields
# rc 0, so a regression that stopped scan-secrets from returning 2 on a
# HIGH hit, or stopped round.py from checking for it, would pass unnoticed.
# ---------------------------------------------------------------------------

def test_high_tier_scan_hit_aborts_before_step3(tmp_path, monkeypatch, capsys):
    """A HIGH-tier content leak must abort before Step 3/commit -- no commit,
    no push.

    REVISED 2026-08-23 (PM ruling retiring `--dry-run-first`): the real
    run is unconditionally Step 1, so "no publish real-run" (this test's
    old `real_run_calls == []`) is no longer true -- the sync always runs
    before Step 2's leak scan can even see anything to abort over; that
    old assertion only ever passed because the harness silently defaulted
    onto the deleted `--dry-run-first` branch. The sync itself is a
    locally-revertible git clone (module docstring, PM ruling 2026-08-15),
    so its running is not the leak; committing/pushing the leaked content
    would be.

    Plain `rc == _mod._EXIT_FAIL` no longer distinguishes THIS refusal
    from every other round right now, because the commit leg itself is
    down (docs/plans/2026-08-23-the-scoped-commit-rebuilt-from-first-
    principles.md) and returns `_EXIT_FAIL` too, for an unrelated reason,
    on any round that would otherwise have committed. What still proves
    this is the HIGH-tier abort specifically, not the dead commit leg: the
    named HIGH-tier stderr message, and that the round never even reached
    the commit banner Step 2c would have to clear first."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, scan_returncode=2)

    assert rc == _mod._EXIT_FAIL
    err = capsys.readouterr().err
    assert "HIGH-tier content leak detected" in err
    assert "— commit (" not in out

    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert commit_calls == []
    assert push_calls == []


# ---------------------------------------------------------------------------
# `test_commit_landed_with_declined_paths_reports_partial_and_fails` DELETED
# (C11, R5): it drove the "committed but some paths declined" outcome by
# feeding a `commit_stdout` JSON payload with `committed`/`declined_paths`
# keys -- the shape the old subprocess-based commit CLI printed to stdout.
# C3 (docs/plans/2026-08-29-the-push-subsystem-leaves-and-then-the-pipeline-
# can-go.md) moved the commit leg onto the in-process `commit_paths`
# (returns a `CommitOutcome`, no stdout JSON at all) and moved declined-path
# computation OUT of the commit leg entirely, into `_cmd_round_default`'s own
# real filesystem/`.gitignore` pre-check ahead of the call
# (`_partition_pathspec_for_commit`). The property this test asserted --
# commit lands, declined paths still fail the round, CI smoke never runs --
# is already covered by `test_declined_paths_refuses_with_reason_and_no_push`
# (this file), which drives that same real pre-check directly.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# early-return failure branches in `_cmd_round` had
# no coverage; every one of these calls `_print_step_failure` and returns
# _EXIT_FAIL/_EXIT_USAGE, none previously asserted.
# ---------------------------------------------------------------------------

def test_resolve_percolate_root_failure_returns_usage_error(tmp_path, monkeypatch):
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(tmp_path / "unused"))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(tmp_path / "unused"))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    # `resolve-root` is a `_run_step` call, so it resolves through `_sibling_cli`
    # in-process; a `subprocess.run` interceptor is downstream of the thing under
    # test and let the REAL gate answer instead.
    def _fail_resolve_root(script):
        class _Failing:
            @staticmethod
            def main(argv):
                if "resolve-root" in argv:
                    print("no root", file=sys.stderr)
                    return 1
                raise AssertionError(f"unexpected step before percolate-root resolution: {argv!r}")

        return _Failing

    monkeypatch.setattr(_mod, "_sibling_cli", _fail_resolve_root)
    monkeypatch.setattr(_mod, "_SIBLING_CLI_MODULES", {})

    def _fail_run(cmd, **kwargs):
        raise AssertionError(f"unexpected call before percolate-root resolution: {cmd!r}")

    monkeypatch.setattr(_mod.subprocess, "run", _fail_run)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_USAGE


def test_branch0_gate_failure_returns_usage_error(tmp_path, monkeypatch):
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: None)
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(tmp_path / "unused"))

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_USAGE


def test_resolve_dest_failure_returns_usage_error(tmp_path, monkeypatch):
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_USAGE


def test_scan_secrets_non2_nonzero_failure_returns_fail(tmp_path, monkeypatch):
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, scan_returncode=1)
    assert rc == _mod._EXIT_FAIL


def test_scan_secrets_non_json_stdout_fails_closed(tmp_path, monkeypatch, capsys):
    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, scan_returncode=0, scan_stdout="not json at all\n"
    )
    assert rc == _mod._EXIT_FAIL
    assert "Step 2 (scan-secrets)" in capsys.readouterr().err
    assert "Step 2b" not in out


def test_parse_scan_secrets_json_rejects_contract_breaks():
    ok = _mod._parse_scan_secrets_json(_scan_payload(3, "R"))
    assert (ok.render, ok.medium_gating) == ("R", 3)
    for bad in ("", "{}", json.dumps({"schema": "x", "counts": {"medium_gating": 0}, "render": ""}),
                json.dumps({"schema": "scan-secrets.v1", "counts": {}, "render": ""}),
                json.dumps({"schema": "scan-secrets.v1", "counts": {"medium_gating": "1"}, "render": ""})):
        with pytest.raises(ValueError):
            _mod._parse_scan_secrets_json(bad)


def test_inverse_drift_failure_returns_fail(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    # Fails the step at `_sibling_cli`, not at `subprocess.run`: Step 2b runs
    # IN-PROCESS now, so a `subprocess.run` interceptor never sees the gate at
    # all and this test silently exercised a SUCCEEDING drift step.
    _install_sibling_cli_stub(monkeypatch, spy)
    _real_sibling_cli = _mod._sibling_cli

    def _drift_fail_sibling(script):
        real_module = _real_sibling_cli(script)

        class _Failing:
            @staticmethod
            def main(argv):
                if str(script) == str(_mod._PERCOLATE_GATE) and "inverse-drift" in argv:
                    print("drift exploded", file=sys.stderr)
                    return 1
                return real_module.main(argv)

        return _Failing

    monkeypatch.setattr(_mod, "_sibling_cli", _drift_fail_sibling)
    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_FAIL


def test_real_run_failure_returns_fail(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _real_fail(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(1, "", "real run exploded")
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_fail)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_FAIL


def test_real_run_partial_row_failure_exits_nonzero_with_verdict(tmp_path, monkeypatch):
    """Regression for the coordinator-content-repo-em-reported defect: a Step 4 real run
    that reports some rows failed (`Rows succeeded: 3/5`, `Rows FAILED: ...`
    on stderr, `STATUS: PARTIAL` on stderr) must never let the round exit 0
    or end silently — assert BOTH the exit code AND the printed verdict,
    since either alone would have missed the original regression (a caller
    that only checks exit code, or only greps output, each missed half of
    it)."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _real_partial(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(
                1,
                _real_stdout() + "Rows succeeded: 3/5 (a, b, c)\n",
                "Rows FAILED:    2 (coordinator-claude, coordinator-claude-publish-repo-toplevel)\n"
                "STATUS: PARTIAL — this publish is now PARTIALLY synced (3 row(s) landed, 2 did not).\n",
            )
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_partial)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)
    out = buf.getvalue()

    assert rc == _mod._EXIT_FAIL
    assert "percolate-round alpha — FAIL" in out
    assert "Rows succeeded: 3/5" in out


def test_real_run_partial_row_failure_via_stderr_only_still_fails(tmp_path, monkeypatch):
    """Defense-in-depth case: `publish.py` reports failed rows on stderr
    (`Rows FAILED:` / `STATUS: PARTIAL`) but its own exit code somehow comes
    back 0 — the round must not trust the exit code alone and must still
    fail loud with a verdict, since a future `publish.py` exit-code
    regression is exactly the shape of the original incident."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _real_mismatch(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(
                0,
                _real_stdout() + "Rows succeeded: 3/5 (a, b, c)\n",
                "Rows FAILED:    2 (coordinator-claude, coordinator-claude-publish-repo-toplevel)\n"
                "STATUS: PARTIAL — this publish is now PARTIALLY synced (3 row(s) landed, 2 did not).\n",
            )
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_mismatch)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)
    out = buf.getvalue()

    assert rc == _mod._EXIT_FAIL
    assert "percolate-round alpha — FAIL" in out
    assert "Rows succeeded: 3/5" in out


def test_all_rows_succeeded_still_exits_ok_with_verdict(tmp_path, monkeypatch):
    """A clean all-rows-succeeded run keeps exiting 0 and still prints its
    (PASS) verdict — the partial-failure fix must not regress the happy
    path into a false failure."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, ci_returncode=0, gate_fires=False)

    assert rc == _mod._EXIT_OK
    assert "percolate-round alpha — PASS" in out


def test_fully_failed_real_run_keeps_existing_exit_code(tmp_path, monkeypatch):
    """A real run where every requested row failed (`Rows succeeded: 0/2`,
    nonzero exit) keeps the existing `_EXIT_FAIL` contract — this fix only
    adds the verdict line and the stderr-only fail-safe; it does not move
    the fully-failed case's exit code."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _real_all_failed(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(
                1,
                "Rows succeeded: 0/2\n",
                "Rows FAILED:    2 (a, b)\n",
            )
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_all_failed)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)
    out = buf.getvalue()

    assert rc == _mod._EXIT_FAIL
    assert "percolate-round alpha — FAIL" in out
    assert "Rows succeeded: 0/2" in out


def test_failed_real_run_verdict_block_carries_one_line_cause(tmp_path, monkeypatch):
    """The cause of a failed row sits among `[timing]` lines far above the
    verdict; the verdict block itself must carry a one-line `cause:`."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _real_failed(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(
                1,
                "Rows succeeded: 0/1\n",
                "  [timing]   a: run_percolate: 0.100s wall / 0.010s cpu (x)\n"
                "  Error: payload parity gate FAILED for a: 2 file(s) differ\n"
                "  Skipping a.\n"
                "  Error: downstream fallout\n"
                "Rows FAILED:    1 (a)\n",
            )
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_failed)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    args = _mod._build_parser().parse_args(
        ["alpha", "--percolate-root", str(percolate_root), "--yes"]
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)
    out = buf.getvalue()

    assert rc == _mod._EXIT_FAIL
    verdict = out[out.index("percolate-round alpha — FAIL"):]
    assert "  cause:     Error: payload parity gate FAILED for a: 2 file(s) differ\n" in verdict
    assert "downstream fallout" not in verdict


def _round_with_publish_stub(tmp_path, monkeypatch, publish_stub):
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)
    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(), real_stdout=_real_stdout(), parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)

    def _run(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if "publish.py" in joined and "--dry-run" not in cmd:
            return publish_stub(cmd, kwargs)
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _run)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
    args = _mod._build_parser().parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)
    return rc, buf.getvalue()


def test_dirty_publisher_refusal_is_not_retried_from_a_clean_export(tmp_path, monkeypatch):
    """The round already runs from a commit clone, so a publisher-code refusal is reported, not retried."""
    refusal = (
        "publish: refused -- publisher code differs from aa24a0395993: "
        "coordinator/bin/lib/x.py; commit them, or run from a clean export\n"
    )
    calls = []

    def _publish(cmd, kwargs):
        calls.append(list(cmd))
        return _completed(1, "", refusal)

    monkeypatch.setattr(_mod, "_commit_sha", lambda _root, _ref: "a" * 40)
    rc, out = _round_with_publish_stub(tmp_path, monkeypatch, _publish)
    assert rc == _mod._EXIT_FAIL
    assert len(calls) == 1
    assert not hasattr(_mod, "_clean_export_publish_cmd")


def test_non_publisher_refusal_does_not_retry_from_export(tmp_path, monkeypatch):
    calls = []

    def _publish(cmd, kwargs):
        calls.append(list(cmd))
        return _completed(1, "", "publish: refused -- fold bar: red\n")

    rc, out = _round_with_publish_stub(tmp_path, monkeypatch, _publish)
    assert rc == _mod._EXIT_FAIL
    assert len(calls) == 1
    assert "cause:     publish: refused -- fold bar: red" in out


def test_extract_failure_cause_fallbacks():
    assert _mod._extract_failure_cause("", "") is None
    refused = "  [timing]   row-a: REFUSED: pre-sync gate declined: 0.000s wall / 0.000s cpu (d)\n"
    assert _mod._extract_failure_cause(refused, "") == "row-a: REFUSED: pre-sync gate declined"
    assert _mod._extract_failure_cause("", "  Error: " + "x" * 500).__len__() == _mod._CAUSE_MAX_CHARS


def test_extract_failure_cause_fatal_prefixed():
    line = (
        "[publish.py] FATAL: origin/candidate carries a peer publish of source abc "
        "that ... HEAD does not contain; publishing now reverts it."
    )
    assert _mod._extract_failure_cause("noise\n" + line + "\n", "") == line
    refused = "  [timing]   row-a: REFUSED: x: 1.0s wall / 0.0s cpu\n"
    assert _mod._extract_failure_cause(refused, "") == "row-a: REFUSED: x"
    mixed = "  Error: first\n" + line + "\n"
    assert _mod._extract_failure_cause(mixed, "") == "Error: first"


def test_extract_failure_cause_names_a_script_prefixed_fatal():
    line = (
        "    publish.py: FATAL \u2014 door.exe provenance for /x/agent-klabauter does not match "
        "the mirror's door sources (door_env_set.h); the shipped binary is behind them."
    )
    assert _mod._extract_failure_cause("", "      [sweep] ok\n" + line + "\n") == line.strip()[: _mod._CAUSE_MAX_CHARS]


def test_extract_failure_cause_names_the_gate_not_interpreter_noise():
    noise = "Error in sitecustomize; set PYTHONVERBOSE for traceback:\nKeyError: sitecustomize\n"
    gate = "  Error: payload parity gate FAILED for agent-klabauter: 3 files differ\n"
    other = "  Error: some downstream fallout\n"
    assert _mod._extract_failure_cause("", noise + other + gate) == gate.strip()
    assert _mod._extract_failure_cause("", noise + other) == other.strip()
    refused = "  [timing]   row-a: REFUSED: x: 1.0s wall / 0.0s cpu\n"
    assert _mod._extract_failure_cause(refused, noise) == "row-a: REFUSED: x"
    assert _mod._extract_failure_cause("", noise).startswith("Error in sitecustomize")


def test_extract_failure_cause_publish_refused_line_verbatim():
    refusal = (
        "publish: refused -- publisher code differs from aa24a0395993: "
        "coordinator/bin/lib/box_memory_host.py; commit them, or run from a clean export"
    )
    assert _mod._extract_failure_cause("", "noise\n" + refusal + "\n") == refusal
    long_refusal = refusal + " " + "x" * 500
    assert _mod._extract_failure_cause("", long_refusal) == long_refusal
    # Not a refusal prefix: still no cause.
    assert _mod._extract_failure_cause("", "publish: advisory, proceeding: x") is None


def test_generic_commit_failure_returns_fail(tmp_path, monkeypatch):
    """RETIRED BY C3 (docs/plans/2026-08-29-the-push-subsystem-leaves-and-
    then-the-pipeline-can-go.md): the commit leg used to run through
    `commit_pipeline.run_commit_pipeline`, whose own `commit_failed=True`
    result was this generic-failure signal. C3 repointed the commit leg
    onto `coordinator_core.git.commit.commit_paths`, which has no
    `commit_failed` result at all -- a failed commit RAISES `CommitRefused`/
    `FilterUnsupported` instead. What this test now pins is the equivalent
    outcome on the repointed target: a raised `CommitRefused` surfaces as
    `_EXIT_FAIL`, whatever the exception's own message names."""
    def _raise_commit_refused(*a, **k):
        raise _commit_mod.CommitRefused("commit exploded")

    monkeypatch.setattr(_commit_mod, "commit_paths", _raise_commit_refused)

    # `commit_paths` is only reached when at least one pathspec entry exists
    # on disk at `dest` (percolate-round.py's own pre-stage existence check
    # runs first) -- `_run_round` creates `dest` itself, so the fixture
    # paths cannot be pre-populated on disk before it runs. Patch
    # `Path.exists` to answer True instead, so both fixture paths
    # (`added-file.md`/`changed-file.md`) are treated as present and
    # `commit_paths` is actually reached -- this test exercises ITS raise,
    # not the unrelated declined-paths pre-check.
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_FAIL


# ---------------------------------------------------------------------------
# The no-op path, PASS-WITH-WARNINGS verdict, and
# ci_exists=False branch were untested.
# ---------------------------------------------------------------------------

def test_review_warnings_yield_pass_with_warnings_verdict(tmp_path, monkeypatch):
    real_stdout_with_warning = _real_stdout() + "REVIEW WARNING: check this file\n"

    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    percolate_root = tmp_path / "percolate-root2"
    (percolate_root / "setup").mkdir(parents=True)
    dest2 = tmp_path / "dest2"
    dest2.mkdir()
    source_dir2 = tmp_path / "source2"
    source_dir2.mkdir()

    spy2 = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=real_stdout_with_warning,
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy2)
    # Missing before this row's re-derivation: Step 2b's gate runs IN-PROCESS
    # (`_run_step` -> `module.main(argv)`, the spawn-elimination change §
    # `_install_sibling_cli_stub`'s own docstring) -- without this stub the
    # gate's real `percolate-gate.py inverse-drift` runs for real against
    # `dest2`, which is not a git repository, and fails outright. Every
    # other harness in this file installs it; this one predates the
    # spawn-elimination change and was never updated (only reachable once
    # the commit leg below stopped being skipped).
    _install_sibling_cli_stub(monkeypatch, spy2)
    monkeypatch.setattr(_mod.subprocess, "run", spy2)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir2))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest2))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc2 = _mod._cmd_round(args)

    assert rc2 == _mod._EXIT_OK
    out2 = buf.getvalue()
    assert "PASS-WITH-WARNINGS" in out2
    assert "Phase 4 audit found REVIEW items" in out2


def test_gate_fires_without_yes_accepted_proceeds(tmp_path, monkeypatch):
    """gate_fires=True, no --yes, operator accepts: input() is consulted
    and the round proceeds through commit. Re-derived (C12): the commit leg
    is now an in-process `commit_paths` call, so it is counted via §
    `_install_commit_pipeline_stub` rather than sniffed off the killed
    sentinel's subprocess argv."""
    input_calls = []

    def _fake_input(prompt=""):
        input_calls.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", _fake_input)
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, gate_fires=True, yes=False)

    assert rc == _mod._EXIT_OK
    assert len(input_calls) == 1
    assert "Proceed with commit + publish?" in input_calls[0]

    assert len(commit_calls) == 1


# ---------------------------------------------------------------------------
# state/audits/2026-08-13-percolate-round-race-repro.md — Step 4's real-run
# subprocess and the scoped-git-commit subprocess must be held under one
# `held_lock(dest)` acquired by `_cmd_round` itself, spanning the whole
# sequence (closing the gap `publish.py`'s own internal held_lock leaves
# open between its own release and the commit subprocess starting).
# ---------------------------------------------------------------------------

class _RecordingLockCtx:
    """Stands in for `_round_held_lock`'s real context manager: records
    'acquire'/'release' markers into the same call-order list the subprocess
    spy appends to, so a test can assert the lock's acquire precedes the
    Step 4 real-run call and its release follows the commit call — proving
    the lock SPANS both, not merely that it is acquired somewhere."""

    def __init__(self, order: List[str], target, **kwargs):
        self._order = order

    def __enter__(self):
        self._order.append("lock-acquired")
        return self

    def __exit__(self, exc_type, exc, tb):
        self._order.append("lock-released")
        return False


def test_lock_spans_real_run_and_commit(tmp_path, monkeypatch):
    """The held lock's acquire happens before Step 4's real-run subprocess
    and its release happens after the commit call — not narrower.
    Re-derived (C12): the commit leg is now an in-process `commit_paths`
    call, not a subprocess -- record its call directly instead of sniffing
    subprocess argv for the killed sentinel."""
    order: List[str] = []

    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _stub_destination_head(monkeypatch, dest)

    def _recording_run(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            order.append("real-run")
        return spy(cmd, **kwargs)

    def _recording_commit(*args, **kwargs):
        order.append("commit")
        return _default_commit_outcome()

    monkeypatch.setattr(_mod.subprocess, "run", _recording_run)
    monkeypatch.setattr(_commit_mod, "commit_paths", _recording_commit)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
    monkeypatch.setattr(
        _mod, "_round_held_lock", lambda target, **kw: _RecordingLockCtx(order, target, **kw)
    )

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_OK
    assert order == ["lock-acquired", "real-run", "commit", "lock-released"], order


def test_advance_lastsync_marker_anchors_inverse_drift_on_the_rounds_own_commit(tmp_path):
    """The Step 2b anchor must end where this round's commit landed. Left at
    publish.py's pre-commit HEAD, every round's own commit fell inside the
    next round's inverse-drift window."""
    percolate_root = tmp_path / "percolate-root"
    marker = percolate_root / "setup" / "percolate-state" / "alpha.lastsync"
    marker.parent.mkdir(parents=True)
    marker.write_text("b3c62e8dbc9cd3f27ad01f5445659d54ae343693\n", encoding="utf-8")

    _mod._advance_lastsync_marker("alpha", str(percolate_root), "50febb6ce9b279ed6b4fc7608b59b21c5dcce3c4")

    assert marker.read_text(encoding="utf-8") == "50febb6ce9b279ed6b4fc7608b59b21c5dcce3c4\n"


def test_clean_dest_proceeds_through_commit(tmp_path, monkeypatch):
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, dest_status_stdout="")

    assert rc == _mod._EXIT_OK
    assert len(commit_calls) == 1


# ---------------------------------------------------------------------------
# `_dest_ahead_count`/`_dest_ahead_probe` -- still live (push-ahead-count
# logic, unrelated to the retired dirtiness gate): the three-state
# distinction (ahead-by-N / no-upstream / probe-failed) these tests pin
# matters for the "nothing to commit, is dest ahead of its upstream" no-op
# leg (§ AC2b) as much as it ever did for `_reconcile_dest_discard`.
# ---------------------------------------------------------------------------


def test_dest_ahead_count_no_upstream_line_is_undetermined_not_zero(tmp_path, monkeypatch):
    """Git omits the
    `# branch.ab` line entirely when the checked-out branch has no
    upstream tracking ref (or dest is detached HEAD). That must return
    `None` (undetermined), the same as a probe failure -- never fall
    through to `ahead = 0`, which is indistinguishable from a real
    zero-ahead dest to every consumer."""
    def _fake_run(cmd, **kwargs):
        if "status" in cmd and "--porcelain=v2" in cmd:
            # Exit 0, but no `# branch.ab` line at all -- the real shape
            # git emits for a branch with no upstream configured.
            return _completed(0, "# branch.oid deadbeef\n? untracked.txt\n", "")
        raise AssertionError(f"unhandled: {cmd!r}")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)
    assert _mod._dest_ahead_count(str(tmp_path)) is None


def test_dest_ahead_count_genuine_zero_is_distinguished(tmp_path, monkeypatch):
    """The real +0 case (upstream configured, genuinely in sync) must
    still return `0`, not `None` -- this and the no-upstream case above
    must be distinguishable."""
    def _fake_run(cmd, **kwargs):
        if "status" in cmd and "--porcelain=v2" in cmd:
            return _completed(0, "# branch.ab +0 -0\n", "")
        raise AssertionError(f"unhandled: {cmd!r}")

    monkeypatch.setattr(_mod.subprocess, "run", _fake_run)
    assert _mod._dest_ahead_count(str(tmp_path)) == 0


def test_dest_ahead_probe_distinguishes_no_upstream_from_probe_failure():
    """`_dest_ahead_probe` is the three-way source of truth `_dest_ahead_
    count` collapses: no-upstream is `(None, False, True)` -- definite,
    probe succeeded -- never conflated with a genuine probe failure
    `(None, False, False)`."""
    def _fake_run_no_upstream(cmd, **kwargs):
        return _completed(0, "# branch.oid deadbeef\n? untracked.txt\n", "")

    def _fake_run_failure(cmd, **kwargs):
        return _completed(128, "", "fatal: not a git repository")

    import unittest.mock as mock

    with mock.patch.object(_mod.subprocess, "run", _fake_run_no_upstream):
        ahead, has_upstream, probe_ok = _mod._dest_ahead_probe("/fake/dest")
    assert ahead is None
    assert has_upstream is False
    assert probe_ok is True

    with mock.patch.object(_mod.subprocess, "run", _fake_run_failure):
        ahead, has_upstream, probe_ok = _mod._dest_ahead_probe("/fake/dest")
    assert ahead is None
    assert has_upstream is False
    assert probe_ok is False


def test_lock_timeout_fails_loud_before_real_run(tmp_path, monkeypatch):
    """A contended dest fails FAST via `_print_step_failure`'s `_EXIT_FAIL`
    path, naming that another round is running against the dest, and never
    reaches the real-run or commit subprocesses."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    commit_calls = _install_commit_pipeline_stub(monkeypatch)

    class _TimeoutLockCtx:
        def __init__(self, target, **kwargs):
            pass

        def __enter__(self):
            raise _mod._RoundLockTimeout("another holder has target locked")

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
    monkeypatch.setattr(_mod, "_round_held_lock", lambda target, **kw: _TimeoutLockCtx(target, **kw))

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        rc = _mod._cmd_round(args)

    # A held dest is a queue, not a defect: distinct exit code (EX_TEMPFAIL),
    # and a message that names the wait knob instead of inviting a respawn
    # loop. Regressing either one is what let a session retry 17 times against
    # a lock that was never going to free faster for the pressure.
    assert rc == _mod._EXIT_LOCK_BUSY
    assert _mod._EXIT_LOCK_BUSY != _mod._EXIT_FAIL
    err = buf.getvalue()
    assert "is held by another round" in err
    # B6 pointer-only rewrite (C2/C3): names the mechanism page, never the
    # override env var — the old shape invited exactly the respawn-pressure
    # loop this refusal exists to stop.
    assert CONTENDED_LOCK_WAIT_ENV not in err
    # Parity with test_percolate_push.py: the registry declares both knobs
    # withheld on both paths (docs/reference/withheld-knobs.md).
    assert COORDINATOR_ALLOW_PERCOLATE_QUEUE_ENV not in err
    assert "docs/reference/percolate-lock-contention.md" in err

    real_run_calls = [
        c for c in spy.calls
        if str(_mod._PUBLISH) in " ".join(str(x) for x in c) and "--dry-run" not in c
    ]
    assert real_run_calls == []
    assert commit_calls == []


# ---------------------------------------------------------------------------
# C2/AC3 — `_round_refusal_reason` predicate coverage: one test per real
# early-return path in `_cmd_round` (failed row, non-empty `declined_paths`,
# CI-red), each asserting refusal, the named reason, and that no push occurs.
# Per the C2 calibration, the first two conditions never reach the
# predicate's own call site (post-CI-smoke) at all — `_cmd_round` already
# returns FAIL earlier, with its own existing reason text; forcing those
# conditions at the gate site itself would mean monkeypatching states
# unreachable in production. Only the CI-red case reaches the predicate's
# call site and surfaces its own `refusal_reason` string.
# ---------------------------------------------------------------------------

def test_failed_row_refuses_with_reason_and_no_push(tmp_path, monkeypatch):
    """A failed real-run row (`publish.py` exits non-zero) is the first
    refusing condition `_round_refusal_reason` names
    ("the real publish run did not succeed") — `_cmd_round` returns FAIL for
    it at Step 4, before CI smoke or the predicate's own call site are ever
    reached."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    commit_calls = _install_commit_pipeline_stub(monkeypatch)

    def _real_fail(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            return _completed(1, "", "real run exploded")
        return spy(cmd, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", _real_fail)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_FAIL
    assert "Step 1 (real run) failed" in err_buf.getvalue()

    assert _mod._round_refusal_reason(
        real_returncode=1,
        declined_paths=[],
        has_review_warnings=False,
    ) == "the real publish run did not succeed"

    ci_calls = [c for c in spy.calls if "run-all-checks.py" in " ".join(str(x) for x in c)]
    assert commit_calls == []
    assert ci_calls == []
    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)


def test_declined_paths_refuses_with_reason_and_no_push(tmp_path, monkeypatch):
    """Non-empty *material* `declined_paths` is the second refusing
    condition `_round_refusal_reason` names — `_cmd_round` returns FAIL for
    it at the commit branch, before CI smoke or the predicate's own call
    site are ever reached.

    Exercises `_partition_gitignored_declines`'s material-vs-gitignored
    split in the same call: `stage.missing_caller_paths` names a genuinely
    absent path (material -- refuses the round) and `stage.
    ignored_caller_paths` names a separate, `.gitignore`-excluded one
    (must NOT itself refuse). `_declined_paths_from_stage` derives both
    entries' `reason` text itself — this fabricates only the stage's raw
    path buckets, never a reason string, so the assertion below reuses the
    REAL reason `_declined_paths_from_stage` produces rather than an
    invented one `_partition_gitignored_declines` would never actually see."""
    # RETIRED BY C3 (docs/plans/2026-08-29-the-push-subsystem-leaves-and-
    # then-the-pipeline-can-go.md): the missing/ignored-path decline used to
    # be reported by `commit_pipeline.run_commit_pipeline`'s own
    # `StageOutcome`. C3 repointed the commit leg onto `coordinator_core.
    # git.commit.commit_paths`, and moved the declined-paths computation
    # INTO `percolate-round.py` itself (a real filesystem/`.gitignore`
    # pre-check ahead of the commit call, not a stage result the commit
    # function reports back) -- see `_cmd_round`'s own comment "commit_paths
    # has no tolerant pre-stage". This test now drives that same real
    # pre-check: `added-file.md` reads as present (committed for real via a
    # stubbed `commit_paths`), `changed-file.md` reads as absent (material
    # decline) -- the same two-fixture-path split the retired stub used to
    # fabricate via `missing_caller_paths`.
    from types import SimpleNamespace

    def _fake_exists(self):
        return self.name != "changed-file.md"

    monkeypatch.setattr(Path, "exists", _fake_exists)
    monkeypatch.setattr(
        _commit_mod,
        "commit_paths",
        lambda *a, **k: SimpleNamespace(sha="abc123def456"),
    )

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_FAIL

    material_reason = (
        "not found in the worktree or index, and not attributable "
        "to a deletion (never existed, or already removed by "
        "something other than a tracked deletion)"
    )
    assert _mod._round_refusal_reason(
        real_returncode=0,
        declined_paths=[{"path": "some/declined.md", "reason": material_reason}],
        has_review_warnings=False,
    ) == "1 path(s) were declined during commit"
    # A gitignored-only decline batch is partitioned away inside
    # `_round_refusal_reason` itself and must NOT refuse on its own.
    assert _mod._round_refusal_reason(
        real_returncode=0,
        declined_paths=[{"path": "cache/ignored.pyc", "reason": "excluded by .gitignore"}],
        has_review_warnings=False,
    ) is None

    ci_calls = [c for c in spy.calls if "run-all-checks.py" in " ".join(str(x) for x in c)]
    assert ci_calls == []
    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)


# ---------------------------------------------------------------------------
# PM ruling 1 (2026-08-14) — the round-failure marker. C4's own reader
# (`percolate-push.py::_round_failure_marker_path`) MUST agree byte-for-byte
# with this module's writer on path and JSON shape.
# ---------------------------------------------------------------------------

def _marker_path(percolate_root: Path, target: str = "alpha") -> Path:
    return percolate_root / "setup" / "percolate-state" / f"{target}.round-failed.json"


def test_declined_paths_failure_writes_round_failure_marker(tmp_path, monkeypatch):
    """Re-derived (C12): declined paths are now computed by a real
    filesystem/`.gitignore` pre-check ahead of `commit_paths`, not reported
    back by a killed `commit_pipeline` stage result -- the same
    present/absent fixture split `test_declined_paths_refuses_with_reason_
    and_no_push` (C11) drives: `added-file.md` present (lands via a stubbed
    `commit_paths`), `changed-file.md` absent (material decline)."""
    def _fake_exists(self):
        return self.name != "changed-file.md"

    monkeypatch.setattr(Path, "exists", _fake_exists)
    monkeypatch.setattr(
        _commit_mod,
        "commit_paths",
        lambda *a, **k: _default_commit_outcome(sha="abc123def456"),
    )

    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, percolate_root=percolate_root)
    assert rc == _mod._EXIT_FAIL

    marker = _marker_path(percolate_root)
    assert marker.is_file()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["reason"] == "declined_paths"
    assert data["sha"] == "abc123def456"
    assert "timestamp" in data


def test_subsequent_clean_round_clears_marker_before_publishing(tmp_path, monkeypatch):
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup" / "percolate-state").mkdir(parents=True)
    marker = _marker_path(percolate_root)
    marker.write_text(
        json.dumps({"reason": "ci_red", "sha": "stale0001", "timestamp": "2026-08-01T00:00:00Z"}),
        encoding="utf-8",
    )

    _install_commit_pipeline_stub(monkeypatch)
    # Narrow patch, not blanket `True`: this test asserts the marker is
    # ABSENT after a clean round, so `Path.exists` must still answer
    # honestly for the marker path itself -- only the fixture pathspec
    # entries need to read as present on disk.
    _orig_exists = Path.exists

    def _fake_exists(self):
        if self.name in ("added-file.md", "changed-file.md"):
            return True
        return _orig_exists(self)

    monkeypatch.setattr(Path, "exists", _fake_exists)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, percolate_root=percolate_root)

    assert rc == _mod._EXIT_OK
    assert not marker.exists()
    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert len(push_calls) == 1


# ---------------------------------------------------------------------------
# The round-failure
# marker is now written IMMEDIATELY once a commit lands (before CI smoke and
# the gate), not only on a failure path, so a crash anywhere after the
# commit lands leaves the marker standing (fail-safe) instead of leaving a
# landed-but-uncertified commit unmarked. It is cleared only on a genuinely
# clean verdict (`refusal_reason is None`), whether or not this round
# itself pushes.
# ---------------------------------------------------------------------------

def test_crash_after_commit_before_clear_leaves_marker_standing(tmp_path, monkeypatch):
    """A process death between the commit landing and the clean-verdict
    clear must leave the marker in place -- simulated by making
    `_clear_round_failure_marker` raise. The commit outcome is driven via
    `_install_commit_pipeline_stub`."""
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _install_commit_pipeline_stub(monkeypatch, result=_default_commit_outcome(sha="cafebabe0001"))
    monkeypatch.setattr(Path, "exists", lambda self: True)

    class _SimulatedCrash(Exception):
        pass

    def _crash_on_clear(*_a, **_k):
        raise _SimulatedCrash("process died before the clean-verdict clear")

    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_clear_round_failure_marker", _crash_on_clear)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    with pytest.raises(_SimulatedCrash):
        _mod._cmd_round(args)

    marker = _marker_path(percolate_root)
    assert marker.is_file()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["reason"] == "uncommitted-verdict"
    assert data["sha"] == "cafebabe0001"

    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert push_calls == []


def test_clean_round_clears_marker_before_pushing_itself(tmp_path, monkeypatch):
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    _install_commit_pipeline_stub(monkeypatch)
    # Narrow patch: the marker's own `exists()` must still answer honestly.
    _orig_exists = Path.exists

    def _fake_exists(self):
        if self.name in ("added-file.md", "changed-file.md"):
            return True
        return _orig_exists(self)

    monkeypatch.setattr(Path, "exists", _fake_exists)

    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, percolate_root=percolate_root)

    assert rc == _mod._EXIT_OK
    marker = _marker_path(percolate_root)
    assert not marker.exists()
    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert len(push_calls) == 1


def test_clean_round_with_no_publish_still_clears_marker(tmp_path, monkeypatch):
    """`--no-publish` only defers the push, not certification — a genuinely
    clean round must clear the marker even though it doesn't push itself,
    so a subsequent manual `percolate-push` is not falsely refused."""
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    _install_commit_pipeline_stub(monkeypatch)
    # Narrow patch: the marker's own `exists()` must still answer honestly.
    _orig_exists = Path.exists

    def _fake_exists(self):
        if self.name in ("added-file.md", "changed-file.md"):
            return True
        return _orig_exists(self)

    monkeypatch.setattr(Path, "exists", _fake_exists)

    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, no_publish=True, percolate_root=percolate_root
    )

    assert rc == _mod._EXIT_OK
    marker = _marker_path(percolate_root)
    assert not marker.exists()
    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert push_calls == []


def test_review_warnings_refusal_leaves_marker_standing_even_with_no_publish(tmp_path, monkeypatch):
    """A `refusal_reason`-refused round (unacknowledged review warnings)
    leaves the marker standing regardless of `--no-publish` — that commit
    is genuinely uncertified, not merely deferred. Re-derived (C12): the
    commit leg is now an in-process `commit_paths` call, driven via §
    `_install_commit_pipeline_stub` rather than a `commit_stdout` JSON
    payload."""
    real_stdout_with_warning = _real_stdout() + "REVIEW WARNING: check this file\n"
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=real_stdout_with_warning,
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _install_commit_pipeline_stub(monkeypatch, result=_default_commit_outcome(sha="deadbeefcafe"))
    monkeypatch.setattr(Path, "exists", lambda self: True)
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()

    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(
        ["alpha", "--percolate-root", str(percolate_root), "--yes", "--no-publish"]
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_OK
    marker = _marker_path(percolate_root)
    assert marker.is_file()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["reason"] == "uncommitted-verdict"
    assert data["sha"] == "deadbeefcafe"
    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)


def test_review_warnings_refuse_publish_and_print_notice_naming_reason(tmp_path, monkeypatch):
    """PASS-WITH-WARNINGS is a refusing condition (C2) — `_print_push_notice`
    names it rather than pushing or failing silently."""
    real_stdout_with_warning = _real_stdout() + "REVIEW WARNING: check this file\n"
    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=real_stdout_with_warning,
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    out = buf.getvalue()
    assert rc == _mod._EXIT_OK
    assert "PASS-WITH-WARNINGS" in out
    assert "Publish refused — Phase 4 audit found unacknowledged REVIEW warnings" in out
    assert "percolate-push alpha" in out
    for call in spy.calls:
        assert not any(str(token) == "push" for token in call)


# ---------------------------------------------------------------------------
# AC2b — a no-op round still evaluates the gate and publishes unpushed dest
# commits from an earlier round that stopped at the old print-and-stop
# terminus; a no-op round with a dest already in sync does nothing and says
# so. Covered for both no-op branches: the dry-run-detects-nothing branch
# (before Step 4 ever runs) and the real-run-reports-nothing-to-commit
# branch (after Step 4, still under the held lock).
# ---------------------------------------------------------------------------

def test_noop_with_dest_already_in_sync_does_nothing(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout="",
        real_stdout="",
        parse2_stdout=_parse2_stdout(),
        dest_ahead_stdout="# branch.ab +0 -0\n",
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    out = buf.getvalue()
    assert rc == _mod._EXIT_OK
    assert "already in sync with its upstream" in out
    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert push_calls == []


def test_realrun_noop_with_unpushed_dest_commits_still_publishes(tmp_path, monkeypatch):
    """The real-run-reports-nothing-to-commit branch, exercised while the
    round's own lock is already held (must not re-acquire it)."""
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout="",
        parse2_stdout=_parse2_stdout(),
        dest_ahead_stdout="# branch.ab +1 -0\n",
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _stub_destination_head(monkeypatch, dest)
    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    out = buf.getvalue()
    assert rc == _mod._EXIT_OK
    assert "real run reported no changed files; nothing to commit" in out
    push_calls = [c for c in spy.calls if c and str(c[0]) == "git" and any(str(t) == "push" for t in c)]
    assert len(push_calls) == 1


# ---------------------------------------------------------------------------
# The push runs INSIDE the held lock, not after it releases (Anti-scope /
# state/audits/2026-08-13-percolate-round-race-repro.md, extended by C3).
# ---------------------------------------------------------------------------

def test_push_happens_inside_held_lock(tmp_path, monkeypatch):
    """The push must run before the held lock releases -- the same order
    guard as `test_lock_spans_real_run_and_commit` (C12), extended one leg
    further to the push. Re-derived: the commit leg is now an in-process
    `commit_paths` call, so it is recorded directly instead of being
    sniffed off the retired commit sentinel's subprocess argv."""
    order: List[str] = []

    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout=_dryrun_stdout(),
        real_stdout=_real_stdout(),
        parse2_stdout=_parse2_stdout(),
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    _stub_destination_head(monkeypatch, dest)

    def _recording_run(cmd, **kwargs):
        joined = " ".join(str(c) for c in cmd)
        if str(_mod._PUBLISH) in joined and "--dry-run" not in cmd:
            order.append("real-run")
        elif cmd and str(cmd[0]) == "git" and any(str(t) == "push" for t in cmd):
            order.append("push")
        return spy(cmd, **kwargs)

    def _recording_commit(*args, **kwargs):
        order.append("commit")
        return _default_commit_outcome()

    monkeypatch.setattr(_mod.subprocess, "run", _recording_run)
    monkeypatch.setattr(_commit_mod, "commit_paths", _recording_commit)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)
    monkeypatch.setattr(
        _mod, "_round_held_lock", lambda target, **kw: _RecordingLockCtx(order, target, **kw)
    )

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])
    rc = _mod._cmd_round(args)

    assert rc == _mod._EXIT_OK
    assert order == ["lock-acquired", "real-run", "commit", "push", "lock-released"], order


# ---------------------------------------------------------------------------
# --delta-by-default wiring (PM ruling: --delta is the round's default mode).
# ---------------------------------------------------------------------------

def _publish_calls(spy):
    return [c for c in spy.calls if str(_mod._PUBLISH) in " ".join(str(x) for x in c)]


def _publish_call_kwargs(spy):
    return [
        kw
        for c, kw in zip(spy.calls, spy.call_kwargs)
        if str(_mod._PUBLISH) in " ".join(str(x) for x in c)
    ]



# `_non_publish_call_kwargs` was deleted with the assertion it served
# ("every other leg carries the shared default"). There is no shared
# default any more, so a helper that partitions legs into "publish" and
# "everything else" would encode the very grouping G1 retired -- the legs
# are grouped by cost model now, and
# `test_every_leg_bound_comes_from_a_declared_family` checks the whole set
# at once.


def test_delta_default_is_the_engine_s_not_forwarded_per_call(tmp_path, monkeypatch):
    """PM ruling 2026-08-19: delta is `publish.py`'s own default, so no caller
    has to remember to ask for it. The round therefore forwards NEITHER flag on
    a default run — passing `--delta` here would just re-state the engine's
    default, and every new caller would have to know to do the same.
    Re-derived: the commit leg is now an in-process `commit_paths` call, so
    it needs its own stub to keep the round green -- unrelated to this
    test's own claim about the publish call's flags."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_OK
    publish_calls = _publish_calls(spy)
    assert publish_calls, "expected at least one publish.py invocation"
    for call in publish_calls:
        assert "--delta" not in call, call
        assert "--no-delta" not in call, call


def test_no_delta_flag_forwards_the_opt_out_to_every_publish_call(tmp_path, monkeypatch):
    """The opt-out MUST be forwarded explicitly. Once the engine defaults delta
    on, a round that merely withheld `--delta` would silently fail to opt out —
    `--no-delta` would become a no-op flag that reads as if it worked.
    Re-derived: the commit leg is now an in-process `commit_paths` call, so
    it needs its own stub to keep the round green -- unrelated to this
    test's own claim about the publish call's flags."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch, no_delta=True)

    assert rc == _mod._EXIT_OK
    publish_calls = _publish_calls(spy)
    assert publish_calls, "expected at least one publish.py invocation"
    for call in publish_calls:
        assert "--no-delta" in call, call


#: The complete set of bounds a `_run` leg is allowed to carry. Anything
#: else reaching a spawn means a leg was given a number instead of a cost
#: model — which is the defect
#: docs/problems/2026-08-21-the-over-budget-timeout-hitlist.md § G1 names.
_DECLARED_LEG_BOUNDS = {
    "_GIT_PLUMBING_TIMEOUT_SECS",
    "_GIT_PUSH_TIMEOUT_SECS",
    "_REGISTRY_CLI_TIMEOUT_SECS",
    "_MACHINE_LOCAL_DUMP_TIMEOUT_SECS",
    "_ROUND_SCAN_LEG_TIMEOUT_SECS",
    "_PUBLISH_LEG_TIMEOUT_SECS",
}
#: `_COMMIT_LEG_TIMEOUT_SECS` (was 300.0) is retired, not merely renamed:
#: chunk C6 (docs/plans/2026-08-25-the-dispatchable-committer-comes-back-
#: as-an-envelope.md) re-points the commit leg at an in-process
#: `commit_pipeline.run_commit_pipeline` call, which spawns no `subprocess.
#: run` of its own and so carries no `_run`-style `timeout=` bound to
#: declare here at all -- removed from the set outright rather than kept
#: as a name with no live spawn behind it (which is exactly the kind of
#: killed-op residue `killed-op names live on in string-keyed guards`
#: warns against).


def test_local_bounds_are_cost_plus_the_named_scheduling_term():
    """The two local families must stay `<cost> + <scheduling headroom>`,
    with the headroom as its own named term.

    Collapsing them to a single literal is the change this pins against:
    it reads as a simplification and silently destroys the ability to
    tell "this leg got slower" from "the box got busier", which is the
    whole distinction CLAUDE.md § Load norm turns on. The cost term is
    recovered here by subtraction precisely so a future edit that folds
    the headroom in fails loudly.
    """
    headroom = _mod._SPAWN_SCHEDULING_HEADROOM_SECS
    assert headroom > 0
    assert _mod._GIT_PLUMBING_TIMEOUT_SECS - headroom == pytest.approx(2.0)
    assert _mod._REGISTRY_CLI_TIMEOUT_SECS - headroom == pytest.approx(2.0)


#: Legs allowed to sit on a value that was once a blanket, each for a
#: reason recorded at the constant, not for the value's own sake.
#:   `_PUBLISH_LEG_TIMEOUT_SECS` (3600) — held on measurement: one row's
#:     `publish.py --dry-run` costs 88.75s of process time over 211
#:     spawns, and a nine-row mirror publish extrapolates past 1,200s, so
#:     lowering it hard-kills working publishes. That is a PM scope call
#:     (DR-349 § "What this record does not decide"), not this rebuild's.
_BLANKET_VALUE_EXEMPT = {"_PUBLISH_LEG_TIMEOUT_SECS"}


def test_no_leg_silently_inherits_a_retired_blanket_value():
    """600.0 (`_SUBPROCESS_TIMEOUT_SECS`, inherited by ~24 sites) and
    3600.0 (the publish/commit blanket) may not reappear as a leg's bound
    except at a constant that names why.

    The exemption is by NAME, never by value: that is the whole point.
    G1's defect was not the size of 600, it was that ~24 legs arrived at
    it without anyone choosing it, so a leg landing on a retired value
    must do so through a constant whose docstring carries its own
    measurement. A new leg cannot join the exemption set by coincidence.
    """
    for name in _DECLARED_LEG_BOUNDS - _BLANKET_VALUE_EXEMPT:
        assert getattr(_mod, name) not in (600.0, 3600.0), name
    assert not hasattr(_mod, "_SUBPROCESS_TIMEOUT_SECS")


def test_run_takes_its_bound_as_a_required_keyword():
    """`_run` must have NO default `timeout`, so a new call site cannot
    acquire a bound by omitting an argument.

    This is the artifact that discharges G1's rule rather than restating
    it: a shared `_SUBPROCESS_TIMEOUT_SECS = 600.0` default is what let a
    24ms `git rev-parse --show-toplevel` and a full-tree publish sit under
    one ten-minute grant, and the next author would have inherited it the
    same way. Signature-level enforcement makes every inheriting site a
    call-time error instead of a silent decision.
    """
    sig = inspect.signature(_mod._run)
    param = sig.parameters["timeout"]
    assert param.default is inspect.Parameter.empty, sig
    assert param.kind is inspect.Parameter.KEYWORD_ONLY, sig

    with pytest.raises(TypeError):
        _mod._run(["git", "--version"])


def test_every_leg_bound_comes_from_a_declared_family(tmp_path, monkeypatch):
    """Every spawn a round makes must carry one of the module's named
    family constants — never a bare literal, and never a bound inherited
    from a sibling leg with an unrelated cost model. Re-derived: the commit
    leg no longer spawns at all (in-process `commit_paths`), so it needs a
    stub to keep the round green and contributes no `subprocess.run` call
    for this loop to check."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    # `_dump_cache` is process-global; a warm entry would hide the dump spawn.
    monkeypatch.setattr(_resolve_target, "_dump_cache", {})
    # The in-process kernel read answers without a spawn; force the fallback spawn leg.
    monkeypatch.setattr(_resolve_target, "_dump_in_process", lambda _bin: None)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_OK
    assert any("machine-local" in str(c[0]) for c in spy.calls), "dump spawn not exercised"
    declared = {getattr(_mod, name) for name in _DECLARED_LEG_BOUNDS}
    assert spy.call_kwargs, "expected at least one spawn"
    for call, kw in zip(spy.calls, spy.call_kwargs):
        assert "timeout" in kw, call
        assert kw["timeout"] in declared, (call, kw["timeout"])


def test_resolve_target_dump_bound_matches_round_family():
    assert _resolve_target._REGISTRY_CLI_TIMEOUT_SECS == _mod._MACHINE_LOCAL_DUMP_TIMEOUT_SECS


def test_dump_registry_timeout_is_a_transport_failure_and_not_cached(monkeypatch):
    """A hung `machine-local dump` must raise rc 4 (transport), never degrade
    to an empty registry that reads as "key unset", and must not poison the
    cache."""
    monkeypatch.setattr(_resolve_target, "_dump_cache", {})
    seen = {}

    def hang(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(_resolve_target.ResolveError) as ei:
        _resolve_target._dump_registry("machine-local-x")
    assert ei.value.code == 4
    assert "did not finish" in ei.value.message
    assert seen["timeout"] == _resolve_target._REGISTRY_CLI_TIMEOUT_SECS
    assert "machine-local-x" not in _resolve_target._dump_cache


def test_local_git_legs_carry_the_plumbing_bound_not_a_publish_bound(tmp_path, monkeypatch):
    """The purest specimen G1 names: a local `git` spawn against dest
    answering one question. Measured process time at the live mirror is
    24.2ms for `rev-parse`, 190.6ms for the family's worst member
    (`status --porcelain`), so its COST term is the tree's existing 2.0s
    local-git budget — never the publish legs' runaway guard, and never
    the bare 2.0 either (see the module's unit-mismatch block: a
    `subprocess` timeout is wall clock, and the same spawn measured a
    4,588ms wall maximum on this box under its design load). Re-derived:
    the commit leg needs a stub to keep the round green -- it no longer
    spawns, so it contributes no `git` call this test would see anyway."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_OK
    git_kwargs = [
        kw
        for c, kw in zip(spy.calls, spy.call_kwargs)
        if c and str(c[0]) == "git" and "push" not in [str(x) for x in c]
    ]
    assert git_kwargs, "expected at least one local git leg"
    for kw in git_kwargs:
        assert kw.get("timeout") == _mod._GIT_PLUMBING_TIMEOUT_SECS, kw


def test_publish_legs_use_the_publish_bound(tmp_path, monkeypatch):
    """`_SubprocessSpy` previously
    discarded `**kwargs`, so no test asserted `timeout=_PUBLISH_LEG_TIMEOUT_SECS`
    actually reached the `publish.py` leg (`519cc8baf7`'s whole point).

    Its companion assertion (every other leg carries the shared default)
    was deleted, not weakened: there is no shared default any more, and
    `test_every_leg_bound_comes_from_a_declared_family` covers the same
    ground without licensing one. Re-derived twice: the commit leg needs a
    stub to keep the round green (unrelated to this test's own claim about
    the publish leg's bound), and the count is now ONE call, not two --
    `--dry-run-first` (the second publish leg this test used to see) was
    retired 2026-08-23 (PM ruling, § the module's own "one sync, not two"
    comment above), so a default round only ever calls `publish.py` once."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_OK
    publish_kwargs = _publish_call_kwargs(spy)
    assert len(publish_kwargs) == 1, publish_kwargs
    for kw in publish_kwargs:
        assert kw.get("timeout") == _mod._PUBLISH_LEG_TIMEOUT_SECS, kw


def test_commit_leg_makes_no_subprocess_call(tmp_path, monkeypatch):
    """Re-derived from `test_commit_leg_has_its_own_bound_not_the_publish_leg_s`:
    that test asserted `timeout=_COMMIT_LEG_TIMEOUT_SECS` on a subprocess
    call, but the commit leg was repointed onto the in-process
    `coordinator_core.git.commit.commit_paths` (C4, docs/plans/2026-08-29-
    the-push-subsystem-leaves-and-then-the-pipeline-can-go.md) and
    `_COMMIT_LEG_TIMEOUT_SECS` is retired along with the subprocess call it
    used to bound -- asserting a `timeout` kwarg on it now asserts something
    that no longer exists.

    No sibling test asserts the commit leg's absence from `subprocess.run`
    directly:
    `test_percolate_round_step_legs_do_not_spawn_interpreters.py` only
    guards interpreter-spawning STEP CLIs, not this leg. This test carries
    that claim instead: the commit leg lands entirely through the in-process
    `commit_paths` call, and no `subprocess.run` call the round makes names
    anything commit-shaped. Checked on each call's argv token and script
    BASENAME only, never the full joined argv string -- a flag
    (`publish.py`'s own `--no-commit`) or an incidental substring in a
    `tmp_path`-derived fixture directory (this very test's own name)
    would otherwise false-positive."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK

    assert len(commit_calls) == 1, commit_calls
    for call in spy.calls:
        tokens = [str(x) for x in call]
        assert "commit" not in tokens, call
        for tok in tokens:
            if tok.startswith("-"):
                continue
            assert "commit" not in os.path.basename(tok).lower(), call


# ---------------------------------------------------------------------------
# `dest` can be a subdirectory of the mirror's actual git worktree root;
# `--repo` and the pathspec's `repo_root` must resolve to, and share, that
# worktree root rather than `dest` itself.
# ---------------------------------------------------------------------------

def test_commit_uses_resolved_worktree_root_not_dest(tmp_path, monkeypatch):
    """`dest` is a `dest_subdir` beneath the worktree root -- the
    `commit_paths` call's `repo_root` (its first positional argument) must
    be the RESOLVED root, not `dest`, and it must be the identical value
    used to build the pathspec. Re-derived: the commit leg is now an
    in-process `commit_paths` call, so its `repo_root` argument is read
    directly from `_install_commit_pipeline_stub`'s recorded call rather
    than a `--repo` argv token off a killed `scoped-git-commit` subprocess
    invocation."""
    # `_run_round`'s own fixture `dest` is `tmp_path / "dest"` -- bind the
    # fake worktree root to its parent so `dest` genuinely resolves beneath
    # it, matching the real `dest_subdir` shape this finding describes.
    worktree_root = tmp_path
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, _dest = _run_round(
        tmp_path, monkeypatch,
        toplevel_stdout=f"{worktree_root}\n",
    )
    assert commit_calls, "expected a commit_paths invocation"
    args, _kwargs = commit_calls[0]
    assert args[0] == str(worktree_root)
    assert rc == _mod._EXIT_OK


def test_worktree_root_ci_script_is_never_spawned_for_a_dest_subdir_row(tmp_path, monkeypatch):
    """A `run-all-checks.py` at the worktree root is not run: the in-round CI
    smoke is deleted."""
    worktree_root = tmp_path
    script = worktree_root / ".github" / "scripts" / "run-all-checks.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)

    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, ci_exists=False, toplevel_stdout=f"{worktree_root}\n",
    )

    ci_calls = [c for c in spy.calls if "run-all-checks.py" in " ".join(str(x) for x in c)]
    assert rc == _mod._EXIT_OK
    assert ci_calls == []


def test_repo_root_resolution_failure_returns_fail(tmp_path, monkeypatch):
    """`git rev-parse --show-toplevel` failing (e.g. dest not inside a git
    worktree) must fail the round loudly rather than fall back to `dest`
    silently."""
    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch,
        toplevel_stdout="",
        toplevel_returncode=1,
    )
    assert rc == _mod._EXIT_FAIL


# ---------------------------------------------------------------------------
# D1 regression -- inherited-holder handoff (§ docs/plans/2026-08-14-
# percolate-round-deadlock-and-gate-attribution.md, chunk C1). `_cmd_round`
# spans `_round_held_lock(Path(dest))` across the Step 4 real-run subprocess;
# `publish.py::main`'s own lock loop re-acquires the SAME key
# (`held_lock`'s `sha1(realpath(target))`) whenever a row's dest resolves to
# that same repo root. `held_lock` is a real flock, non-reentrant even
# WITHIN one process (its own module docstring: "Do NOT call held_lock
# re-entrantly on the same target in the same process") -- these tests
# reproduce the collision directly, in-process, with no subprocess spawn
# needed, exactly the hazard that docstring warns about.
#
# Pre-fix failure evidence (this docstring, not a stashed file): before this
# chunk's fix, `publish.py::main`'s lock loop had no knowledge of
# `PERCOLATE_ROUND_INHERITED_LOCK_ROOTS` at all -- it unconditionally
# attempted `_publish_held_lock` for every resolved root, so
# `test_inherited_root_does_not_deadlock` below (which holds the parent lock
# over root A, sets the inheritance env var for A only, and expects `main`
# to complete both rows) reproduces the exact D1 timeout: with the fix
# reverted (env var absent from the check, or the `continue` skip removed),
# `main` blocks on root A until `LOCK_TIMEOUT_SECS`, returns 1, and
# `rows_reached` never gets past the lock loop -- confirmed by temporarily
# reverting the `publish.py` lock-loop edit and re-running this test locally
# (`could not acquire the per-destination publish lock for <A>` on stderr,
# `rc == 1`, `rows_reached == []`).
# ---------------------------------------------------------------------------

def _init_git_repo_for_lock(root: Path) -> None:
    """Minimal git init so `_dest_repo_root` resolves `root` as a repo root
    (a bare `.git` directory is sufficient -- `held_lock`'s key derivation
    is pure path arithmetic over `os.path.realpath`, it never inspects git
    history)."""
    (root / ".git").mkdir(parents=True, exist_ok=True)


def _init_publishable_dest(root: Path) -> None:
    """A real clone on `main`, tracking an origin it is level with.

    For a test whose `publish.main` gets PAST the lock loop: the destination
    refresh then runs (§ `percolate.dest_refresh.refresh_dest_from_origin`)
    and refuses a dest whose checked-out branch tracks nothing, so the bare
    `.git` directory `_init_git_repo_for_lock` builds is not a dest this
    driver will publish to. The repo is its own origin -- the same shape, and
    rationale, as `coordinator/tests/test_publish_mirror_bare_name_expansion.py
    :: _init_git_repo`.
    """

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    _git("init", "-b", "main")
    _git(
        "-c", "user.email=percolate-round-lock-test@agent-klabauter.test",
        "-c", "user.name=Percolate Round Lock Test",
        "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-m", "chore: init",
    )
    _git("remote", "add", "origin", str(root))
    _git("fetch", "--no-tags", "origin")
    _git("branch", "--set-upstream-to=origin/main", "main")


def _load_publish_module_for_lock_test():
    spec = importlib.util.spec_from_file_location(
        "publish_percolate_round_lock_handoff_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    import sys as _sys

    _sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _wire_lock_test_fakes(publish_mod, monkeypatch, tmp_path, row_dests: "dict[str, Path]", *, rows_reached: list):
    """Same shape as `test_publish_row_isolation.py`'s `_wire_common_fakes`
    -- stubs every precondition `main()` runs before its OWN lock loop (Part
    B) and row loop, so this test drives the REAL lock-acquisition code
    (the code under test for D1) rather than a hand-rolled stand-in for it.

    `main()` writes the machine-local publish-provenance record at round end;
    `COORDINATOR_SETTINGS_HOME` is pointed under `tmp_path` so that write never
    reaches the real settings home."""

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))

    def fake_row(name: str, dest: Path) -> str:
        src = tmp_path / f"src-{name}"
        src.mkdir(parents=True, exist_ok=True)
        return f"{name}|mirror|{src}|{dest}"

    monkeypatch.setattr(
        publish_mod, "_resolve_percolate_root_and_rung", lambda **kw: (tmp_path, "test-rung")
    )
    monkeypatch.setattr(
        # `**_` absorbs `err=` (and any future keyword) so this fake tracks the
        # real `load_targets` signature rather than pinning one call site's
        # argument list: `_declared_repo_roots_carrying_coordinator_core`
        # passes `err=io.StringIO()` to keep a second unfiltered resolution
        # from reprinting main()'s shadow-collision diagnostics.
        publish_mod, "load_targets", lambda setup_dir, target_filter=None, **_: [
            fake_row(name, dest) for name, dest in row_dests.items()
        ]
    )

    class _FakeAgentKlabauter:
        def resolve_target(self, store, name):
            raise KeyError(name)

        def run_parse_sweep(self, repo_root, **_):
            return type("ParseResult", (), {"ok": True, "failures": [], "scanned": 0})()

        def enumerate_gate_entrypoints(self, repo_root):
            return ()

    # A green `main` writes the machine-local publish-provenance record under
    # the settings home; redirect it so the run never touches the real one.
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))

    monkeypatch.setattr(publish_mod, "_import_agent_klabauter_percolate", lambda: _FakeAgentKlabauter())
    monkeypatch.setattr(publish_mod, "assert_percolate_store_ready", lambda engine_agent_klabauter, path: {})
    monkeypatch.setattr(publish_mod, "locate_percolate_store", lambda setup_dir: tmp_path / "store.yaml")
    monkeypatch.setattr(publish_mod, "resolve_percolate_identity_path", lambda setup_dir: tmp_path / "id")
    monkeypatch.setattr(publish_mod, "check_identity_file_present", lambda path, setup_dir: tmp_path / "id")
    monkeypatch.setattr(publish_mod, "check_identity_file_safe", lambda path: None)
    monkeypatch.setattr(
        publish_mod,
        "parse_percolate_identity",
        lambda path: publish_mod.PercolateIdentity(review=["dummy-pattern"]),
    )
    monkeypatch.setattr(publish_mod, "_resolve_publish_sync_module_path", lambda setup_dir: tmp_path / "publish_sync.py")
    monkeypatch.setattr(publish_mod, "_import_publish_sync", lambda setup_dir: object())
    monkeypatch.setattr(publish_mod, "check_publish_sync_contract", lambda *a, **k: None)
    monkeypatch.setattr(publish_mod, "dispatch_end_of_run_private_name_gate", lambda *a, **k: True)
    monkeypatch.setattr(publish_mod, "dispatch_end_of_run_identity_check", lambda *a, **k: True)
    monkeypatch.setattr(publish_mod, "dispatch_end_of_run_install_doc_payload_check", lambda *a, **k: True)
    monkeypatch.setattr(publish_mod, "dispatch_end_of_run_unscanned_published_check", lambda *a, **k: True)

    def fake_process_target(target, setup_dir, totals, **kwargs):
        rows_reached.append(target.name)
        totals.processed += 1

    monkeypatch.setattr(publish_mod, "process_target", fake_process_target)


@pytest.mark.spawns_process
def test_inherited_root_does_not_deadlock(tmp_path, monkeypatch):
    """AC2, half 1 -- the parent (`percolate-round.py`) already holds
    `_round_held_lock` over root A when it spawns Step 4; `publish.py` must
    NOT re-attempt to acquire A when A's realpath is named in
    `PERCOLATE_ROUND_INHERITED_LOCK_ROOTS`. Root B (a second row's dest,
    NOT held by anyone) must still get acquired and the row loop reached for
    both rows -- proves the skip is per-root, not a blanket disable.

    C3 re-verify (staff-eng finding 8) -- under the new default 0s
    contention wait (`percolate.wire_contract.publish_contention_wait_secs`,
    deny-at-once unless `COORDINATOR_ALLOW_PERCOLATE_QUEUE` is set), this
    test doubles as BOTH re-verify observables the inherited-holder handoff
    needs:
      (a) the parent-handed realpath and the child-computed `_lock_root`
          resolve to the SAME key for the registered target -- asserted
          directly below via `locked_write._lock_key`, not merely inferred
          from `rc == 0`.
      (b) an end-to-end leg -- Step 4 (root B, genuinely uncontended)
          completes green under a 0 wait, which is the assertion that
          actually catches a re-entrancy regression: a bug that made the
          child re-attempt root A's already-held lock would now fail FAST
          (instant refusal, not a 180s stall) and this test's `rc == 0`
          would flip to `75` immediately.

    Both dests are real clones level with an origin, so the destination
    refresh also runs on root A while the parent still holds its lock --
    the "refresh runs inside the same held lock" leg `publish.main` names.
    """
    import coordinator_core.locked_write as locked_write

    publish_mod = _load_publish_module_for_lock_test()

    root_a = tmp_path / "dest-a"
    root_b = tmp_path / "dest-b"
    root_a.mkdir()
    root_b.mkdir()
    _init_publishable_dest(root_a)
    _init_publishable_dest(root_b)

    # Speed up the timeout for this test only -- `held_lock` is a plain
    # function whose keyword-only `timeout` default lives in its own
    # `__kwdefaults__`. Governs the PARENT's own `_round_held_lock`
    # acquisition below; `publish.py`'s own lock loop no longer reads this at
    # all -- its wait now resolves via `publish_contention_wait_secs()` (0.0
    # by default, deny-at-once), which is exactly the C3 behaviour under
    # re-verify here.
    monkeypatch.setitem(locked_write.held_lock.__kwdefaults__, "timeout", 1.0)

    # `publish_mod.main` runs IN-PROCESS below (no subprocess spawn despite
    # this test's `spawns_process` marker), so `os.getppid()` observed
    # inside `main`'s PID-verification is THIS test process's own
    # `os.getppid()` -- not `os.getpid()` -- matching the real wire format
    # (`"<true parent pid>=<realpath>"`, § code-reviewer P2 fail-closed fix).
    monkeypatch.setenv(
        "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS",
        f"{os.getppid()}={os.path.realpath(str(root_a))}",
    )

    # (a) parent-handed realpath vs. child-computed `_lock_root` -- same key.
    assert locked_write._lock_key(root_a) == locked_write._lock_key(Path(os.path.realpath(str(root_a))))

    rows_reached: list = []
    _wire_lock_test_fakes(
        publish_mod, monkeypatch, tmp_path,
        {"row-a": root_a, "row-b": root_b},
        rows_reached=rows_reached,
    )

    with _mod._round_held_lock(Path(root_a), holder_label="percolate-round:test-target"):
        rc = publish_mod.main(["row-a,row-b"])

    # (b) end-to-end: root B (uncontended) completes green under the new 0
    # wait; root A's skip is what keeps this from stalling/deadlocking.
    assert rc == 0
    assert rows_reached == ["row-a", "row-b"]
    assert "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS" not in os.environ


@pytest.mark.spawns_process
@pytest.mark.deliberate_wall_clock(reason="bounds how long a contended lock acquire waits before LockTimeout, a wait CPU time cannot see")
def test_non_inherited_root_still_locked(tmp_path, monkeypatch):
    """AC2, half 2 -- a root NOT named in the inheritance env var must still
    go through real lock acquisition. Root A is inherited (parent holds it,
    skipped); root B is independently held by a THIRD party (not the
    parent, not this run) and is NOT inherited -- `publish.py` must still
    try to acquire B, time out, and fail the run, proving the skip did not
    silently widen into "skip all locking when the token is present."""
    import coordinator_core.locked_write as locked_write

    publish_mod = _load_publish_module_for_lock_test()

    root_a = tmp_path / "dest-a"
    root_b = tmp_path / "dest-b"
    root_a.mkdir()
    root_b.mkdir()
    _init_git_repo_for_lock(root_a)
    _init_git_repo_for_lock(root_b)

    monkeypatch.setitem(locked_write.held_lock.__kwdefaults__, "timeout", 1.0)

    # The override must be live: a contended default-timeout acquire gives up
    # near 1s, far under the 10s `LOCK_TIMEOUT_SECS` default.
    probe_root = tmp_path / "probe"
    probe_root.mkdir()
    with locked_write.held_lock(probe_root, holder_label="probe-holder"):
        started = time.monotonic()
        with pytest.raises(locked_write.LockTimeout):
            with locked_write.held_lock(probe_root, holder_label="probe-waiter"):
                pass
        assert time.monotonic() - started < locked_write.LOCK_TIMEOUT_SECS / 2
    # `publish.py`'s lock loop passes `timeout=` explicitly, resolved via
    # `percolate.wire_contract.publish_contention_wait_secs()` (0.0 by
    # default, deny-at-once) rather than `CONTENDED_LOCK_WAIT_ENV` -- the
    # kwdefaults patch above governs only the fixture's OWN `held_lock` call
    # below, not publish.py's lock loop. A held root now refuses instantly.

    monkeypatch.setenv(
        "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS",
        f"{os.getppid()}={os.path.realpath(str(root_a))}",
    )

    rows_reached: list = []
    _wire_lock_test_fakes(
        publish_mod, monkeypatch, tmp_path,
        {"row-a": root_a, "row-b": root_b},
        rows_reached=rows_reached,
    )

    with _mod._round_held_lock(Path(root_a), holder_label="percolate-round:test-target"):
        with locked_write.held_lock(Path(root_b), holder_label="third-party-holder"):
            rc = publish_mod.main(["row-a,row-b"])

    assert rc == 75
    assert rows_reached == []


@pytest.mark.spawns_process
def test_inherited_root_pid_mismatch_still_locked(tmp_path, monkeypatch):
    """§ code-reviewer P2 fail-closed fix -- a token whose PID does NOT
    match `os.getppid()` (a stray exported value, or a nested/second-order
    invocation) must be treated as absent: the named root still goes
    through real lock acquisition and the run fails exactly as if no token
    were present at all."""
    import coordinator_core.locked_write as locked_write

    publish_mod = _load_publish_module_for_lock_test()

    root_a = tmp_path / "dest-a"
    root_a.mkdir()
    _init_git_repo_for_lock(root_a)

    monkeypatch.setitem(locked_write.held_lock.__kwdefaults__, "timeout", 1.0)
    # `publish.py`'s lock loop passes `timeout=` explicitly, resolved via
    # `percolate.wire_contract.publish_contention_wait_secs()` (0.0 by
    # default, deny-at-once) rather than `CONTENDED_LOCK_WAIT_ENV` -- the
    # kwdefaults patch above governs only the fixture's OWN `held_lock` call
    # below, not publish.py's lock loop. A held root now refuses instantly.

    # A syntactically well-formed token, but with a PID that cannot be the
    # true parent (`os.getppid()` inside `main` below is this test
    # process's own getppid() -- guaranteed not equal to a PID one past the
    # max representable signed 32-bit value).
    monkeypatch.setenv(
        "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS",
        f"2147483647={os.path.realpath(str(root_a))}",
    )

    rows_reached: list = []
    _wire_lock_test_fakes(
        publish_mod, monkeypatch, tmp_path,
        {"row-a": root_a},
        rows_reached=rows_reached,
    )

    with locked_write.held_lock(Path(root_a), holder_label="third-party-holder"):
        rc = publish_mod.main(["row-a"])

    # 75 = EX_TEMPFAIL: the root was really locked (the point of the test);
    # a held destination reports as a queue, not as a broken publish.
    assert rc == 75
    assert rows_reached == []


@pytest.mark.spawns_process
def test_inherited_root_malformed_token_still_locked(tmp_path, monkeypatch):
    """§ code-reviewer P2 fail-closed fix -- a malformed entry (no `=`
    delimiter, or a non-integer PID) must not be treated as an inherited
    root: fail closed, still lock."""
    import coordinator_core.locked_write as locked_write

    publish_mod = _load_publish_module_for_lock_test()

    root_a = tmp_path / "dest-a"
    root_a.mkdir()
    _init_git_repo_for_lock(root_a)

    monkeypatch.setitem(locked_write.held_lock.__kwdefaults__, "timeout", 1.0)
    # `publish.py`'s lock loop passes `timeout=` explicitly, resolved via
    # `percolate.wire_contract.publish_contention_wait_secs()` (0.0 by
    # default, deny-at-once) rather than `CONTENDED_LOCK_WAIT_ENV` -- the
    # kwdefaults patch above governs only the fixture's OWN `held_lock` call
    # below, not publish.py's lock loop. A held root now refuses instantly.

    # No `=` delimiter at all -- the pre-fix bare-realpath format.
    monkeypatch.setenv(
        "PERCOLATE_ROUND_INHERITED_LOCK_ROOTS", os.path.realpath(str(root_a))
    )

    rows_reached: list = []
    _wire_lock_test_fakes(
        publish_mod, monkeypatch, tmp_path,
        {"row-a": root_a},
        rows_reached=rows_reached,
    )

    with locked_write.held_lock(Path(root_a), holder_label="third-party-holder"):
        rc = publish_mod.main(["row-a"])

    # 75 = EX_TEMPFAIL: the root was really locked (the point of the test);
    # a held destination reports as a queue, not as a broken publish.
    assert rc == 75
    assert rows_reached == []


def test_step4_inherited_lock_token_uses_producer_own_pid(tmp_path, monkeypatch):
    """Producer-side pin for the § `_INHERITED_LOCK_ROOTS_ENV` wire format.

    The consumer-side tests above (`test_inherited_root_*`) hand-build their
    own `f"{os.getppid()}=..."` fixture tokens and document, in comments,
    that this is an intentional inversion -- `publish.main` runs IN-PROCESS
    in those tests, so `os.getppid()` observed there is the test process's
    own value, standing in for "the real parent's pid" as seen from a
    simulated child. Nothing in that file exercises what `_cmd_round`
    itself actually writes.

    This test closes that gap: it runs `_cmd_round` for real (via
    `_run_round`, the module's own subprocess-boundary stub) and inspects
    the `env=` kwarg on the Step 4 real-run `publish.py` call -- proving
    the producer writes `f"{os.getpid()}=<realpath>"` using ITS OWN pid
    (`_cmd_round`'s pid, which is this test process's `os.getpid()`, since
    the test directly invokes `_cmd_round`), not `os.getppid()` or a bare
    realpath. A silent swap to `getppid()` here would never match a real
    child's `getppid()` -- publish.py's skip would never fire, and the D1
    deadlock this token exists to prevent would return with the whole
    suite still green."""
    orig_environ = dict(os.environ)

    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, _out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK

    real_run_kwargs = [
        kwargs
        for cmd, kwargs in zip(spy.calls, spy.call_kwargs)
        if str(_mod._PUBLISH) in " ".join(str(c) for c in cmd) and "--dry-run" not in cmd
    ]
    assert len(real_run_kwargs) == 1, "expected exactly one Step 4 real-run publish.py call"
    real_env = real_run_kwargs[0].get("env")
    assert real_env is not None, "Step 4 real-run call must pass an explicit env="

    token = real_env.get(_mod._INHERITED_LOCK_ROOTS_ENV)
    assert token is not None, f"{_mod._INHERITED_LOCK_ROOTS_ENV} missing from Step 4 env"

    pid_part, _, realpath_part = token.partition("=")
    assert pid_part == str(os.getpid()), (
        "token pid component must be the producer's OWN pid (os.getpid()), "
        f"not os.getppid() or anything else -- got {pid_part!r}, expected {os.getpid()!r}"
    )
    assert realpath_part == os.path.realpath(str(dest))

    # The token must exist only in the child's env copy -- never mutate the
    # parent (`_cmd_round`'s own, i.e. this test process's) os.environ.
    assert _mod._INHERITED_LOCK_ROOTS_ENV not in os.environ
    assert os.environ == orig_environ


# ---------------------------------------------------------------------------
# PM ruling, 2026-08-15: one sync, not two -- superseded 2026-08-23 (PM
# ruling, in-session, "I don't want a dry run, I never asked for a dry run")
# by retiring `--dry-run-first` outright rather than keeping it as an opt-in.
# The tests below cover the one remaining mode.
# ---------------------------------------------------------------------------

def test_default_never_invokes_publish_with_dry_run_flag(tmp_path, monkeypatch):
    """`publish.py` is invoked exactly once (the real run) -- `--dry-run`
    never appears in any `_PUBLISH` call. Re-derived: the commit leg is now
    an in-process `commit_paths` call, so it needs its own stub to keep the
    round green -- unrelated to this test's own claim about the publish
    call's flags."""
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)

    assert rc == _mod._EXIT_OK
    publish_calls = [c for c in spy.calls if str(_mod._PUBLISH) in " ".join(str(x) for x in c)]
    assert len(publish_calls) == 1
    assert "--dry-run" not in publish_calls[0]
    assert "Step 1: real run (sync)" in out
    assert "Step 2: content-leakage scan" in out
    assert "Step 2b: inverse-drift detection" in out


def test_default_gate_fires_evidence_sourced_from_real_run(tmp_path, monkeypatch):
    """The Step 3 gate fires on the real run's own evidence, and the printed
    change summary/first-10-paths come from that single real run's own
    change lines -- never a second materialization. Re-derived: the commit
    leg's own invocation is now read off `_install_commit_pipeline_stub`'s
    recorded calls rather than sniffed off the retired commit sentinel's
    subprocess argv."""
    input_calls = []
    monkeypatch.setattr("builtins.input", lambda *a, **k: input_calls.append(1) or "n")

    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, gate_fires=True, yes=True,
    )

    assert rc == _mod._EXIT_OK
    assert input_calls == []
    assert "Step 3 gate fired: 1 medium hit(s)" in out
    assert "added-file.md" in out  # from _real_stdout(), not _dryrun_stdout()
    assert "dryrun-only-file.md" not in out

    publish_calls = [c for c in spy.calls if str(_mod._PUBLISH) in " ".join(str(x) for x in c)]
    assert len(publish_calls) == 1

    assert len(commit_calls) == 1


def test_default_gate_fires_declined_leaves_synced_but_uncommitted(tmp_path, monkeypatch):
    """Gate fires, operator declines: the round already materialized the
    sync (revertible), so it must NOT re-run publish.py a second time and
    must NOT commit -- but the real run itself already happened before the
    decline (the sync-once ordering the retired `--dry-run-first` flag used
    to let an operator opt back out of)."""
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")

    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    rc, out, spy, dest = _run_round(
        tmp_path, monkeypatch, gate_fires=True, yes=False,
    )

    assert rc == _mod._EXIT_OK
    assert "Publish cancelled." in out

    publish_calls = [c for c in spy.calls if str(_mod._PUBLISH) in " ".join(str(x) for x in c)]
    assert len(publish_calls) == 1  # the sync already happened
    assert commit_calls == []


def test_default_no_op_reports_pass_noop_from_single_real_run(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    dest.mkdir()
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True)

    spy = _SubprocessSpy(
        dryrun_stdout="",
        real_stdout="",
        parse2_stdout=_parse2_stdout(),
        dest_ahead_stdout="# branch.ab +0 -0\n",
    )
    _install_manifest_stub(monkeypatch, spy)
    _install_sibling_cli_stub(monkeypatch, spy)
    monkeypatch.setattr(_mod.subprocess, "run", spy)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(dest))
    monkeypatch.setattr(_mod, "_resolve_central_state", lambda: None)

    parser = _mod._build_parser()
    args = parser.parse_args(["alpha", "--percolate-root", str(percolate_root), "--yes"])

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = _mod._cmd_round(args)

    out = buf.getvalue()
    assert rc == _mod._EXIT_OK
    assert "nothing to commit" in out
    assert "already in sync with its upstream" in out

    publish_calls = [c for c in spy.calls if str(_mod._PUBLISH) in " ".join(str(x) for x in c)]
    assert len(publish_calls) == 1
    assert "--dry-run" not in publish_calls[0]


def _branch0_stderr(monkeypatch, capsys, gate_stdout: str) -> str:
    """Drive `_branch0_gate` against a canned failing gate result and return
    what it wrote to stderr.

    Stubs `_sibling_cli`, which is the seam `_branch0_gate` actually reaches
    (`_run_step` -> `module.main(argv)`). It stubbed `_mod._run` until 2026-08-27,
    and `_branch0_gate` has never called `_run` -- so the REAL gate answered every
    time and the canned `gate_stdout` argument was inert. The routed case failed
    outright; the every-other-failure case passed for the wrong reason, because the
    real gate happened to emit a `MISSING_TARGETS` with no `route:` line.
    """
    def _canned_sibling_cli(script):
        class _Canned:
            @staticmethod
            def main(argv):
                print(gate_stdout, end="")
                return 1

        return _Canned

    monkeypatch.setattr(_mod, "_sibling_cli", _canned_sibling_cli)
    monkeypatch.setattr(_mod, "_SIBLING_CLI_MODULES", {})
    assert _mod._branch0_gate("klabauter", "/percolate-root") is None
    return capsys.readouterr().err


def test_branch0_gate_suppresses_setup_offer_when_the_gate_routed(monkeypatch, capsys):
    """A `route:` line means the gate already resolved the next move (several
    registered rows sharing one mirror — a coordinator-publish job). Offering
    the first-run setup walk on top of it would contradict that line and send
    an operator to re-register rows that already exist, which is exactly what
    `/percolate klabauter` used to do against nine `agent-klabauter*` rows."""
    err = _branch0_stderr(
        monkeypatch,
        capsys,
        "MISSING_TARGET_ENTRY\nroute: 9 rows match 'klabauter' and share one "
        "destination; percolate-round is single-target. Use: coordinator-publish\n",
    )
    assert "coordinator-publish" in err
    assert "first-run setup" not in err


@pytest.mark.parametrize("flag", ["--percolate-root", "--dest-root"])
def test_round_refuses_a_repo_relative_root_naming_it(flag, monkeypatch, capsys, tmp_path):
    """A `repo:path` root is refused naming the flag, the value and the absolute
    form, before the gate runs; an existing directory passes the check."""
    gate_calls = []
    monkeypatch.setattr(_mod, "_branch0_gate", lambda t, r, *_: gate_calls.append(r) or None)
    bad = "agent-klabauter:scratch/agent-klabauter-pub"
    args = _mod._build_parser().parse_args(["alpha", flag, bad, "--yes"])
    assert _mod._cmd_round(args) == _mod._EXIT_USAGE
    err = capsys.readouterr().err
    assert flag in err and bad in err and "absolute" in err
    assert "first-run setup" not in err and "MISSING_TARGETS" not in err
    assert gate_calls == []

    good = _mod._build_parser().parse_args(["alpha", flag, str(tmp_path), "--yes"])
    assert _mod._unresolved_root_flag(good) is None


def test_branch0_gate_still_offers_setup_for_every_other_failure(monkeypatch, capsys):
    """Suppression is scoped to the routed case: a target that genuinely is not
    set up still gets the setup walk, which remains the correct offer."""
    err = _branch0_stderr(monkeypatch, capsys, "MISSING_IGNORE\n")
    assert "first-run setup" in err


# ---------------------------------------------------------------------------
# C2 (docs/plans/2026-08-26-a-refused-round-strands-its-payload-forever.md,
# AC2/AC2b/AC3) -- `_pathspec_from_manifest` now derives the commit set by
# comparing `declared_payload` against DEST HEAD, never dest's working tree.
# These drive the real `git` binary against a throwaway repo (no
# `subprocess.run` stub) -- the thing under test IS the two dest-HEAD reads
# (`_dest_head_tree`/`_dest_head_diff_names`) plus the union/difference
# built from them, so stubbing `_run` here would test the stub, not the
# derivation.
# ---------------------------------------------------------------------------


def _git_head(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.invalid")
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _init_head_repo(tmp_path: Path, files: "dict[str, str]") -> Path:
    """A real, throwaway git repo at `tmp_path / 'dest-repo'` with one commit
    naming `files` (dest-relative rel path -> content). This is the fixture's
    HEAD -- callers then mutate the worktree/add untracked paths to model a
    round's declared payload diverging from it."""
    repo = tmp_path / "dest-repo"
    repo.mkdir()
    _git_head(repo, "init", "-q")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git_head(repo, "add", "-A")
    _git_head(repo, "commit", "-q", "-m", "initial")
    return repo


def test_pathspec_from_manifest_names_untracked_declared_payload_path(tmp_path):
    """AC2: a declared-payload path absent from dest HEAD entirely (a genuine
    new file, or a prior round's stranded-but-never-committed sync) is named
    for the commit -- the `git diff HEAD` leg alone would miss it (it never
    reports untracked files), so this pins the `_dest_head_tree` membership
    check that covers that gap."""
    repo = _init_head_repo(tmp_path, {"kept.md": "orig\n"})
    (repo / "new.md").write_text("new content\n", encoding="utf-8")

    manifest = _mod._RoundManifest(
        round_id="r1", declared_payload=frozenset({"kept.md", "new.md"})
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert "new.md" in pathspec
    assert "kept.md" not in pathspec  # unchanged from HEAD -- not named


def test_pathspec_from_manifest_names_head_diverged_worktree_equal_path(tmp_path):
    """AC2: "a path byte-equal to dest's worktree but differing from dest
    HEAD reaches the pathspec" -- the exact residue shape a refused round
    strands. Modelled by committing HEAD with stale content, then leaving
    the worktree holding the already-synced (declared) content without
    committing it -- the worktree/declared-payload comparison this module
    used to run would find no divergence at all (worktree already matches
    what publish just staged); only a HEAD-baseline comparison names it."""
    repo = _init_head_repo(tmp_path, {"stranded.md": "stale head content\n"})
    (repo / "stranded.md").write_text("already-synced content\n", encoding="utf-8")

    manifest = _mod._RoundManifest(
        round_id="r1", declared_payload=frozenset({"stranded.md"})
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert "stranded.md" in pathspec


def test_a_failed_diff_probe_names_tracked_paths_rather_than_dropping_them(tmp_path, monkeypatch):
    """A `git diff HEAD` probe that fails (timeout after a whole-tree swap)
    is unknown, not empty: every updated file must still reach the commit."""
    repo = _init_head_repo(tmp_path, {"updated.md": "old\n"})
    (repo / "updated.md").write_text("new\n", encoding="utf-8")
    monkeypatch.setattr(_mod, "_dest_head_diff_names", lambda _root: None)

    manifest = _mod._RoundManifest(
        round_id="r1", declared_payload=frozenset({"updated.md"})
    )
    assert "updated.md" in _mod._pathspec_from_manifest(manifest, str(repo))[0]


def test_removed_is_taken_verbatim_for_the_deletions(tmp_path):
    """A path gone from the worktree, tracked at HEAD and named in
    `manifest.removed` is deleted; nothing is derived from HEAD absence."""
    repo = _init_head_repo(
        tmp_path, {"gone.md": "will be deleted from source\n", "kept.md": "kept\n"}
    )
    (repo / "gone.md").unlink()

    manifest = _mod._RoundManifest(
        round_id="r1",
        removed=frozenset({"gone.md"}),
        declared_payload=frozenset({"kept.md"}),
        published_dest_dirs=frozenset({"."}),
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert "gone.md" in pathspec
    assert "kept.md" not in pathspec


def test_empty_declared_payload_deletes_only_removed(tmp_path):
    """The old `head_tree - declared_payload` derivation would delete every
    tracked path here; a diff-scaled manifest declares nothing."""
    repo = _init_head_repo(
        tmp_path,
        {"a.md": "a\n", "b.md": "b\n", "gone.md": "g\n"},
    )
    (repo / "a.md").unlink()
    (repo / "gone.md").unlink()

    manifest = _mod._RoundManifest(
        round_id="r1",
        removed=frozenset({"gone.md"}),
        published_dest_dirs=frozenset({"."}),
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert pathspec == ["gone.md"]


def test_nested_removed_path_is_deleted_and_a_head_only_path_is_not(tmp_path):
    """A nested `removed` path is deleted; a HEAD-tracked path absent from the
    worktree and from `removed` is left alone."""
    repo = _init_head_repo(
        tmp_path,
        {"whoami/cli.py": "retired package\n", "LICENSE": "license\n", "stray.md": "s\n"},
    )
    (repo / "whoami" / "cli.py").unlink()
    (repo / "stray.md").unlink()

    manifest = _mod._RoundManifest(
        round_id="r1",
        removed=frozenset({"whoami/cli.py"}),
        declared_payload=frozenset({"LICENSE"}),
        published_dest_dirs=frozenset({"."}),
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert "whoami/cli.py" in pathspec
    assert "stray.md" not in pathspec
    assert "LICENSE" not in pathspec


def test_head_only_path_is_not_derived_into_a_removal(tmp_path):
    """A manifest naming nothing in `removed` yields no deletion, whatever
    `published_dest_dirs` holds."""
    repo = _init_head_repo(
        tmp_path, {"gone.md": "will be deleted from source\n", "kept.md": "kept\n"}
    )
    (repo / "gone.md").unlink()

    manifest = _mod._RoundManifest(
        round_id="r1", declared_payload=frozenset({"kept.md"})
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert "gone.md" not in pathspec


def test_pathspec_from_manifest_never_names_undeclared_staging_directory(tmp_path):
    """AC3: reconstructs the `eebf1c67` shape -- a stranded publish-staging
    directory sitting at dest, differing from HEAD (untracked, so a raw
    HEAD-vs-worktree survey would name every file in it), but declared by no
    row. Only the declared-payload path is named; the staging directory's
    contents never reach the pathspec, by construction (they are never even
    considered -- the add side only ever iterates `declared_payload`)."""
    repo = _init_head_repo(tmp_path, {"kept.md": "orig\n"})
    (repo / "kept.md").write_text("changed\n", encoding="utf-8")
    staging_dir = repo / "coordinator" / ".bin.publish-staging-dsnce3r6.prior"
    staging_dir.mkdir(parents=True)
    (staging_dir / "leftover.py").write_text("stranded\n", encoding="utf-8")

    manifest = _mod._RoundManifest(
        round_id="r1", declared_payload=frozenset({"kept.md"})
    )
    pathspec = _mod._pathspec_from_manifest(manifest, str(repo))[0]
    assert pathspec == ["kept.md"]
    assert not any("publish-staging" in p for p in pathspec)


def test_report_commit_residual_reports_pathspec_larger_than_real_changes(capsys):
    """`_report_commit_residual`'s own divergence report must stay accurate
    now that `pathspec` can legitimately exceed `real_changes` (stranded
    residue landing, not narrower filtering) -- pinned separately from the
    filtering-narrows-it direction the original message text assumed."""
    real_changes = [("NEW", "a.md")]
    pathspec = ["a.md", "stranded.md", "gone.md"]
    _mod._report_commit_residual("alpha", real_changes, pathspec)
    err = capsys.readouterr().err
    assert "stranded residue" in err
    assert "2 carried into the pathspec beyond" in err


# ---------------------------------------------------------------------------
# `_classify_dropped_paths` / `_report_commit_residual`'s computed-cause
# detail (state/bug-backlog/2026-09-06-percolate-silently-drops-reported-
# changes.yaml, proposed action 2). Replaces the fixed, never-derived string
# "filtering/containment/dedup" with a per-path classification against dest
# repo state -- these drive the real `git` binary against a throwaway repo,
# same rationale as the `_pathspec_from_manifest` suite above: the thing
# under test IS the dest-state reads, so stubbing `_run` would test the
# stub.
# ---------------------------------------------------------------------------


def test_classify_dropped_paths_computes_real_causes(tmp_path):
    """Reconstructs the EM's measured live-round shape: a path rewritten
    with identical content (nothing to commit), a gitignored path, an
    absent-on-disk path, and one genuinely unexplained divergence -- each
    must land in its own bucket, never folded together."""
    repo = _init_head_repo(
        tmp_path,
        {
            "same.md": "unchanged content\n",
            "changed.md": "old content\n",
            ".gitignore": "*.pyc\n",
        },
    )
    # Tracked, worktree byte-identical to HEAD -- the dominant benign case.
    # (no mutation needed; "same.md" already matches what was committed)

    # Tracked, but its worktree bytes now diverge from HEAD, and it is
    # neither gitignored nor absent -- the classifier has no benign
    # explanation for this one; it belongs in "unaccounted".
    (repo / "changed.md").write_text("new content\n", encoding="utf-8")

    dropped = [
        ("NEW", "same.md"),
        ("NEW", "ignored.pyc"),  # matches .gitignore, never written to disk
        ("REMOVE", "missing.md"),  # never existed
        ("NEW", "changed.md"),
    ]

    buckets = _mod._classify_dropped_paths(str(repo), dropped)

    assert buckets["identical_to_head"] == ["same.md"]
    assert buckets["gitignored"] == ["ignored.pyc"]
    assert buckets["absent"] == ["missing.md"]
    assert buckets["unaccounted"] == ["changed.md"]


def test_refresh_rewritten_stat_clears_stat_only_dirt_from_an_lf_rewrite(tmp_path):
    """The agent-klabauter 2026-09-11 shape: dest's CRLF checkout (autocrlf=
    true) rewritten by the sync with the LF payload -- same blob, new size.
    `git status` read ` M` with an empty `git diff`, and percolate-push then
    refused on 151 such paths. The round must leave its own rewrites clean."""
    repo = _init_head_repo(tmp_path, {"seed.md": "seed\n"})
    _git_head(repo, "config", "core.autocrlf", "true")
    (repo / "same.py").write_bytes(b"one\r\ntwo\r\n")
    _git_head(repo, "add", "same.py")
    _git_head(repo, "commit", "-q", "-m", "crlf checkout")
    (repo / "same.py").write_bytes(b"one\ntwo\n")
    assert _git_head(repo, "status", "--porcelain").stdout == " M same.py\n"

    assert _mod._refresh_rewritten_stat(str(repo), ["same.py"]) == 1
    assert _git_head(repo, "status", "--porcelain").stdout == ""


def test_refresh_rewritten_stat_failure_never_ends_the_round(tmp_path, capsys, monkeypatch):
    """A peer holding `.git/index.lock` open makes the refresh fail; the round
    reports it and carries on, with dest exactly as the sync left it. (An
    ownerless lock nobody holds open is reclaimed, not a peer's.)"""
    from coordinator_core.git import index_write  # noqa: PLC0415

    monkeypatch.setattr(index_write, "_lock_held_open", lambda p: True)
    repo = _init_head_repo(tmp_path, {"same.md": "x\n"})
    # `write_text` emits CRLF on Windows; pin LF bytes so the refresh reaches the lock on every host.
    _git_head(repo, "config", "core.autocrlf", "false")
    (repo / "same.md").write_bytes(b"x\n")
    _git_head(repo, "add", "same.md")
    _git_head(repo, "commit", "-q", "--amend", "--no-edit")
    os.utime(repo / "same.md", (1_000_000_000, 1_000_000_000))
    index_before = (repo / ".git" / "index").read_bytes()
    (repo / ".git" / "index.lock").write_bytes(b"")
    try:
        assert _mod._refresh_rewritten_stat(str(repo), ["same.md"]) == 0
    finally:
        (repo / ".git" / "index.lock").unlink()
    assert "stat refresh failed" in capsys.readouterr().err
    assert (repo / ".git" / "index").read_bytes() == index_before


def test_describe_dropped_causes_names_unaccounted_paths():
    """The unaccounted bucket is the one that might be a real drop, so its
    paths must be named in the rendered detail, never only counted."""
    buckets = {
        "identical_to_head": ["a.md", "b.md"],
        "gitignored": ["c.pyc"],
        "absent": [],
        "unaccounted": ["d.md", "e.md"],
    }
    detail = _mod._describe_dropped_causes(buckets)
    assert "2 identical to HEAD" in detail
    assert "1 gitignored at dest" in detail
    assert "absent" not in detail  # empty bucket omitted entirely
    assert "2 unaccounted for: d.md, e.md" in detail


def test_report_commit_residual_reports_computed_causes_not_fixed_string(tmp_path, capsys):
    """`_report_commit_residual`'s deficit-branch message must state the
    COMPUTED reason a change was not carried, never the fixed guess
    "filtering/containment/dedup" this replaces."""
    repo = _init_head_repo(
        tmp_path, {"same.md": "unchanged content\n", "mystery.md": "old content\n"}
    )
    (repo / "mystery.md").write_text("new content\n", encoding="utf-8")

    real_changes = [("NEW", "same.md"), ("NEW", "mystery.md")]
    pathspec: "List[str]" = []  # neither path made it into the commit set

    warning = _mod._report_commit_residual(
        "alpha", real_changes, pathspec, repo_root=str(repo)
    )
    err = capsys.readouterr().err

    assert "filtering/containment/dedup" not in err
    assert "1 identical to HEAD" in err
    assert "1 unaccounted for: mystery.md" in err
    assert warning is not None
    assert "2 change(s)" in warning


def test_report_commit_residual_explained_gap_is_not_a_warning(tmp_path, capsys):
    """Every dropped path identical to HEAD or gitignored: the round lost
    nothing, so no counted warning -- the causes still print on stderr."""
    repo = _init_head_repo(tmp_path, {"same.md": "unchanged\n", ".gitignore": "*.pyc\n"})

    warning = _mod._report_commit_residual(
        "alpha",
        [("NEW", "same.md"), ("NEW", "cache.pyc")],
        [],
        repo_root=str(repo),
    )

    assert warning is None
    err = capsys.readouterr().err
    assert "1 identical to HEAD" in err
    assert "1 gitignored at dest" in err


def test_report_commit_residual_without_repo_root_names_the_gap_honestly(capsys):
    """A caller with no dest repo root to classify against gets an honest
    statement that no cause was derived -- never the old fixed guess, and
    never a fabricated classification."""
    real_changes = [("NEW", "a.md"), ("NEW", "b.md")]
    pathspec: "List[str]" = []
    _mod._report_commit_residual("alpha", real_changes, pathspec)
    err = capsys.readouterr().err
    assert "filtering/containment/dedup" not in err
    assert "no dest repo root given to classify" in err




# ---------------------------------------------------------------------------
# Step 2c — percolate.wiki_seed_count_match
# ---------------------------------------------------------------------------


def _seed_fixture(tmp_path, seed, published, *, renames=None):
    """A percolate root carrying `seed` as its shipped seed manifest (and a
    store whose `alpha` target renames per `renames`), and a dest repo whose
    `docs/wiki/` holds `published`."""
    root = tmp_path / "percolate-root"
    (root / "coordinator" / "schemas").mkdir(parents=True)
    (root / "coordinator" / "schemas" / "seed-wikis.json").write_text(
        json.dumps({"schema_version": 1, "seed_wikis": sorted(seed)}), encoding="utf-8"
    )
    if renames:
        store_dir = root / "setup" / "percolate-hooks"
        store_dir.mkdir(parents=True)
        pairs = "".join(f'    - src: "{s}"\n      dst: "{d}"\n' for s, d in renames.items())
        (store_dir / "percolate-store.yaml").write_text(
            "base:\n  basename_rename:\n" + pairs + "targets:\n  alpha:\n    hooks: []\n",
            encoding="utf-8",
        )
    else:
        (root / "setup").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "mirror"
    wiki = repo / "docs" / "wiki"
    wiki.mkdir(parents=True)
    for name in published:
        (wiki / name).parent.mkdir(parents=True, exist_ok=True)
        (wiki / name).write_text("x\n", encoding="utf-8")
    return root, repo


def test_wiki_seed_match_is_empty_on_both_sides(tmp_path):
    root, repo = _seed_fixture(tmp_path, {"a.md", "b.md"}, {"a.md", "b.md"})
    assert _mod._wiki_seed_mismatch(str(root), "alpha", str(repo)) == ([], [], 2)


def test_wiki_seed_mismatch_names_extra_and_missing(tmp_path):
    root, repo = _seed_fixture(
        tmp_path, {"a.md", "b.md"}, {"a.md", "leaked.md", "sub/nested.md", ".percolate-ignore"}
    )
    extra, missing, count = _mod._wiki_seed_mismatch(str(root), "alpha", str(repo))
    assert extra == ["leaked.md", "sub/nested.md"]
    assert missing == ["b.md"]
    assert count == 3


def test_wiki_seed_compares_in_published_names(tmp_path):
    """The seed is source names; the dest holds renamed ones. Without the
    target's `basename_rename` mapping, the live mirror mismatches forever."""
    renames = {"example-game-repo-for-x.md": "example-game-repo-for-x.md"}
    root, repo = _seed_fixture(
        tmp_path, {"a.md", "example-game-repo-for-x.md"}, {"a.md", "example-game-repo-for-x.md"},
        renames=renames,
    )
    assert _mod._wiki_seed_mismatch(str(root), "alpha", str(repo)) == ([], [], 2)


def test_wiki_seed_check_does_not_apply_without_seed_or_wiki_dir(tmp_path):
    root, repo = _seed_fixture(tmp_path, {"a.md"}, {"a.md"})
    assert _mod._wiki_seed_mismatch(str(tmp_path / "elsewhere"), "alpha", str(repo)) is None
    assert _mod._wiki_seed_mismatch(str(root), "alpha", str(tmp_path / "no-wiki")) is None


def test_round_hard_stops_on_wiki_seed_mismatch(tmp_path, monkeypatch):
    """A mismatch refuses before the Step 3 confirm and the commit, even
    under --yes: the confirm cannot ratify a seed change."""
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    root, repo = _seed_fixture(tmp_path, {"a.md"}, {"a.md", "leaked.md"})
    monkeypatch.setattr(_mod, "_resolve_repo_root", lambda dest: str(repo))

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc, out, _spy, _dest = _run_round(tmp_path, monkeypatch, percolate_root=root)

    assert rc == _mod._EXIT_FAIL
    assert commit_calls == []
    assert "percolate.wiki_seed_count_match: false" in err.getvalue()
    assert "extra:   leaked.md" in err.getvalue()


def test_round_reports_wiki_seed_match_and_proceeds(tmp_path, monkeypatch):
    commit_calls = _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    root, repo = _seed_fixture(tmp_path, {"a.md"}, {"a.md"})
    monkeypatch.setattr(_mod, "_resolve_repo_root", lambda dest: str(repo))

    rc, out, _spy, _dest = _run_round(tmp_path, monkeypatch, percolate_root=root)

    assert "percolate.wiki_seed_count_match: true (1 published" in out
    assert len(commit_calls) == 1


_REAL_FIELD7_PREFLIGHT = _mod._field7_preflight


@pytest.fixture(autouse=True)
def _stub_field7_preflight(monkeypatch):
    """Round tests fake the source repo; the real preflight runs the generator
    against this checkout. The field-7 tests below re-install the real one."""
    monkeypatch.setattr(_mod, "_field7_preflight", lambda _target: None)


class _FakePublish:
    def __init__(self, result):
        self._result = result
        self.checks = 0

    def _round_pin_source_sha(self, root, pinned):
        return "abc123"

    def _field7_declaration_check(self, pinned_sha=None):
        self.checks += 1
        assert pinned_sha == "abc123"
        return self._result


def _drive_field7_round(tmp_path, monkeypatch, result):
    publish = _FakePublish(result)
    monkeypatch.setattr(_mod, "_regenerate_field7", lambda pub, ref: "stale deny entry: x")
    monkeypatch.setattr(_mod, "_field7_preflight", _REAL_FIELD7_PREFLIGHT)
    monkeypatch.setattr(_mod, "_sibling_cli", lambda script: publish)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(tmp_path))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(tmp_path))
    reached: list = []
    monkeypatch.setattr(_mod, "_cmd_round_default", lambda *a, **k: reached.append(1) or _mod._EXIT_OK)
    args = _mod._build_parser().parse_args(["agent-klabauter", "--percolate-root", str(tmp_path), "--yes"])
    return _mod._cmd_round(args), reached, publish


def test_red_field7_for_an_owned_row_refuses_before_any_sync(tmp_path, monkeypatch, capsys):
    rc, reached, publish = _drive_field7_round(
        tmp_path, monkeypatch, (False, "stale deny entry: x", frozenset({"agent-klabauter"}))
    )
    assert rc == _mod._EXIT_FAIL
    assert reached == []
    err = capsys.readouterr().err
    assert "stale deny entry: x" in err and "Remedy" not in err


def test_unknown_owned_set_refuses_when_field7_is_red(tmp_path, monkeypatch):
    rc, reached, _publish = _drive_field7_round(tmp_path, monkeypatch, (False, "could not load", None))
    assert rc == _mod._EXIT_FAIL
    assert reached == []


def test_red_field7_for_an_unowned_target_proceeds(tmp_path, monkeypatch):
    rc, reached, _publish = _drive_field7_round(
        tmp_path, monkeypatch, (False, "stale", frozenset({"other-row"}))
    )
    assert rc == _mod._EXIT_OK
    assert reached == [1]


def test_green_field7_proceeds_with_one_check(tmp_path, monkeypatch):
    rc, reached, publish = _drive_field7_round(
        tmp_path, monkeypatch, (True, "", frozenset({"agent-klabauter"}))
    )
    assert rc == _mod._EXIT_OK
    assert reached == [1]
    assert publish.checks == 1


_BAR_SHA = "a" * 40


def _bar_repo(tmp_path, verdict=None):
    src = tmp_path / "bar-source"
    (src / ".git").mkdir(parents=True)
    (src / ".git" / "HEAD").write_text(_BAR_SHA + "\n", encoding="utf-8")
    if verdict is not None:
        vp = src / "state" / "warp" / "suite-verdicts" / f"{_BAR_SHA}.json"
        vp.parent.mkdir(parents=True)
        vp.write_text(json.dumps(verdict), encoding="utf-8")
    return src


def _green(**over):
    v = {"sha": _BAR_SHA, "tier": "full", "failed": 0, "passed": 5, "skipped": 0, "reds": [], "grant_ref": "g1"}
    v.update(over)
    return v


def _drive_bar_round(tmp_path, monkeypatch, src, capsys, source_ref=None, fake_resolve=True):
    if fake_resolve:
        monkeypatch.setattr(_mod, "_resolve_shipped_sha", lambda root, ref: _BAR_SHA)
    percolate_root = tmp_path / "percolate-root"
    (percolate_root / "setup").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_mod, "_branch0_gate", lambda target, root, source_ref=None: str(src))
    monkeypatch.setattr(_mod, "_resolve_dest", lambda target, root, source_ref=None: str(tmp_path / "dest"))
    reached = []
    import coordinator_core.percolate.source_preflight as sp

    def _stop(*a, **k):
        reached.append(1)
        return "stop-here"

    monkeypatch.setattr(sp, "check_source_published", _stop)
    argv = ["alpha", "--percolate-root", str(percolate_root), "--yes"]
    if source_ref:
        argv += ["--source-ref", source_ref]
    args = _mod._build_parser().parse_args(argv)
    rc = _mod._cmd_round(args)
    return rc, reached, capsys.readouterr().err


def _detached_git_repo(tmp_path):
    import subprocess

    src = tmp_path / "detached-source"
    src.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*a):
        import os

        r = subprocess.run(["git", "-C", str(src), *a], capture_output=True, text=True, env={**os.environ, **env},
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "one")
    shipped = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "two")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach", head)
    git("-c", "tag.gpgsign=false", "-c", "tag.forceSignAnnotated=false", "update-ref", "refs/tags/ship", shipped)
    return src, shipped, head


@pytest.mark.fold_bar_real
class TestFoldBarRefusal:
    def test_no_verdict_is_advisory_and_round_proceeds(self, tmp_path, monkeypatch, capsys):
        _rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, _bar_repo(tmp_path), capsys)
        assert reached == [1]
        assert "advisory, proceeding: fold bar: no recorded" in err

    def test_red_without_first_red_commit_is_advisory(self, tmp_path, monkeypatch, capsys):
        v = _green(failed=1, reds=[{"nodeid": "t.py::x"}])
        _rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, _bar_repo(tmp_path, v), capsys)
        assert reached == [1]
        assert "advisory, proceeding" in err and "t.py::x" in err and "failed=1" in err

    def test_failed_with_bisected_red_is_advisory(self, tmp_path, monkeypatch, capsys):
        v = _green(failed=1, reds=[{"nodeid": "t.py::x", "first_red_commit": "b" * 40}])
        _rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, _bar_repo(tmp_path, v), capsys)
        assert reached == [1]
        assert "advisory, proceeding" in err and "failed=1" in err

    def test_detached_head_with_source_ref_is_gated_on_the_ref_verdict(self, tmp_path, monkeypatch, capsys):
        src, shipped, head = _detached_git_repo(tmp_path)
        seen = []
        from coordinator_core.ops import fold_bar

        def _verdict(sha, repo_root):
            seen.append(sha)
            return fold_bar.FoldBarResult(sha == shipped, sha)

        monkeypatch.setattr(fold_bar, "verdict", _verdict)
        rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, src, capsys, source_ref="ship", fake_resolve=False)
        assert seen == [shipped]
        assert reached == [1]
        assert "fold bar" not in err
        seen.clear()
        rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, src, capsys, fake_resolve=False)
        assert seen == [head]
        assert "advisory, proceeding" in err
        assert reached == [1]

    def test_unresolvable_ref_advises_naming_the_ref(self, tmp_path, monkeypatch, capsys):
        src, _shipped, _head = _detached_git_repo(tmp_path)
        _rc, _reached, err = _drive_bar_round(
            tmp_path, monkeypatch, src, capsys, source_ref="no-such-ref", fake_resolve=False
        )
        assert "no-such-ref" in err
        assert "no sha given" not in err

    def test_green_full_tier_verdict_lets_the_round_proceed(self, tmp_path, monkeypatch, capsys):
        _rc, reached, err = _drive_bar_round(tmp_path, monkeypatch, _bar_repo(tmp_path, _green()), capsys)
        assert reached == [1]
        assert "fold bar" not in err


def test_spooled_text_run_decodes_utf8_and_spawns_python_utf8(tmp_path):
    code = r"import os,sys; sys.stdout.buffer.write(b'a\xe2\x80\x94b ' + os.environ['PYTHONUTF8'].encode())"
    done = _mod._spooled_run([sys.executable, "-c", code], timeout=30, text=True)
    assert done.stdout == "a\u2014b 1"


def test_spooled_text_run_replaces_undecodable_bytes(tmp_path):
    code = r"import sys; sys.stdout.buffer.write(b'x\x97y')"
    done = _mod._spooled_run([sys.executable, "-c", code], timeout=30, text=True)
    assert done.stdout == "x\ufffdy"


class TestResolveCloneShaOneSpawn:
    def _count(self, monkeypatch):
        calls = []
        real = _mod._spooled_run

        def spy(cmd, **kw):
            calls.append(cmd)
            return real(cmd, **kw)

        monkeypatch.setattr(_mod, "_spooled_run", spy)
        return calls

    def test_source_ref_resolves_in_one_git_call(self, tmp_path, monkeypatch):
        src, shipped, _head = _detached_git_repo(tmp_path)
        calls = self._count(monkeypatch)
        assert _mod._resolve_clone_sha(src, "ship") == shipped
        assert len(calls) == 1

    def test_unresolvable_ref_refuses_naming_ref_and_head_in_one_git_call(self, tmp_path, monkeypatch):
        src, _shipped, head = _detached_git_repo(tmp_path)
        calls = self._count(monkeypatch)
        with pytest.raises(RuntimeError, match="no-such-ref") as caught:
            _mod._resolve_clone_sha(src, "no-such-ref")
        assert head in str(caught.value)
        assert len(calls) == 1

    def test_no_ref_resolves_head(self, tmp_path):
        src, _shipped, head = _detached_git_repo(tmp_path)
        assert _mod._resolve_clone_sha(src, None) == head

    def test_unborn_head_raises(self, tmp_path):
        repo = tmp_path / "empty"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with pytest.raises(RuntimeError, match="HEAD does not resolve"):
            _mod._resolve_clone_sha(repo, "no-such-ref")


# ---------------------------------------------------------------------------
# Shadow-store reap: after the push, outside the publish leg, on every exit.
# ---------------------------------------------------------------------------

def test_shadow_reap_runs_after_push_on_default_round(tmp_path, monkeypatch):
    _install_commit_pipeline_stub(monkeypatch)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    reaped_at = []
    holder = {}
    monkeypatch.setattr(_mod, "_reap_shadow_store", lambda dest: reaped_at.append(len(holder["spy"].calls)))

    orig = _mod._cmd_round_default

    def capture_spy(*a, **k):
        holder["spy"] = _mod.subprocess.run
        return orig(*a, **k)

    monkeypatch.setattr(_mod, "_cmd_round_default", capture_spy)
    rc, out, spy, dest = _run_round(tmp_path, monkeypatch)
    assert rc == _mod._EXIT_OK
    push_idx = max(i for i, c in enumerate(spy.calls) if c and str(c[0]) == "git" and "push" in map(str, c))
    assert len(reaped_at) == 1
    assert reaped_at[0] > push_idx


def test_shadow_reap_runs_after_body_returns_or_raises(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(_mod, "_reap_shadow_store", lambda dest: events.append("reap"))

    def body_ok(*a, **k):
        events.append("body")
        return 7

    monkeypatch.setattr(_mod, "_round_default_body", body_ok)
    assert _mod._cmd_round_default(None, "t", "p", "s", "d", tmp_path) == 7
    assert events == ["body", "reap"]

    events.clear()

    def body_boom(*a, **k):
        events.append("body")
        raise RuntimeError("leg timed out")

    monkeypatch.setattr(_mod, "_round_default_body", body_boom)
    with pytest.raises(RuntimeError):
        _mod._cmd_round_default(None, "t", "p", "s", "d", tmp_path)
    assert events == ["body", "reap"]


def test_reap_shadow_store_never_raises_and_honours_budget(monkeypatch):
    from coordinator_core.percolate.shadow_store import ShadowStore

    monkeypatch.setattr(ShadowStore, "store_roots", classmethod(lambda cls: (_ for _ in ()).throw(OSError("x"))))
    _mod._reap_shadow_store("dest")

    seen = []
    monkeypatch.setattr(ShadowStore, "store_roots", classmethod(lambda cls: [Path("a"), Path("b")]))
    monkeypatch.setattr(ShadowStore, "reap_doomed", lambda self, budget_s=None: seen.append((self.root, budget_s)) or 0)
    _mod._reap_shadow_store("dest")
    assert [r for r, _ in seen] == [Path("a"), Path("b")]
    assert all(0 < b <= _mod._SHADOW_REAP_BUDGET_SECS for _, b in seen)

    seen.clear()
    monkeypatch.setattr(_mod, "_SHADOW_REAP_BUDGET_SECS", 0.0)
    _mod._reap_shadow_store("dest")
    assert seen == []
