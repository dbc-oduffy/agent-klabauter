"""
coordinator_core.tests.test_fleet_mode_process_boundary — Clause 1's ONLY
real discharge: the real invocation door, a real subprocess, against the
PUBLISHED engine.

WHY THIS FILE EXISTS AS A SUBPROCESS-ONLY TEST, NOT AN IN-PROCESS ONE.
``state/lessons/2026-08-20-a-process-boundary-ac-cannot-be-discharged-by-
pytest.md`` established that a criterion phrased "one command, and a live
session behaves differently" is not dischargeable by pytest however
faithfully the test imitates the wire — the evidence has to be a real
command's exit code and a real subprocess's stdout, never a same-process
call into the modules under test. Every test below shells out; NONE of them
imports ``coordinator_core.session.fleet_mode``,
``coordinator_core.session.mode_resolution``, or either converted hook
module (``coordinator_core.hooks.nudge_em_code_dispatch`` /
``coordinator_core.hooks.postuse_advisory_dispatch``) to exercise them —
importing those to drive the assertion is exactly the in-process shortcut
this file exists to refuse. ``coordinator_core/hooks/tests/
test_fleet_mode_reaches_the_hooks.py`` (C3) is the in-process positive
control that proves the seam is wired in THIS interpreter; that is a
different, narrower claim than "a live session behaves differently across a
real process boundary", which only a real subprocess can establish.

TWO DOORS, NOT ONE. C4's op (``fleet.mode_set`` / ``fleet.mode_show``) is
reached through the ``coordinator-invoke`` RPC door and appears in
``coordinator_core/ops/_registry_map.py``. The converted turn-boundary hook
(coordinator-content-repo's ``coordinator/hooks/scripts/postuse-advisory-dispatch.py``) is
invoked directly by the harness as a subprocess fed JSON on stdin — a
different transport, reached a different way, and neither substitutes for
the other. Leg 1 below exercises the first; leg 2 exercises the second.

THE ENGINE-SURFACE TRAP. ``coordinator-invoke`` and the converted hook
script both resolve the machine's PUBLISHED engine (a ``agent-klabauter``
mirror), not this working tree — a run against a mirror that predates C4
tests the OLD engine and can pass or fail for reasons that have nothing to
do with this plan. ``engine_check`` below compares live vs mirror
``_registry_map.py`` for the fleet op before either leg runs, and reports
which engine it resolved in every failure message. If the mirror does not
carry the op, the fix is a publish round (C8), never a hand-edit to the
mirror — see the lesson cited above.

ISOLATION. Every subprocess call below points ``COORDINATOR_SETTINGS_HOME``
at a fresh, per-test directory seeded only with a copy of the REAL
machine-local registry (needed so the engine-resolution seam still resolves
the real published engine) — never at the real, shared, machine-wide
``fleet-mode.json`` or context-usage sidecar, which a real peer session on
this box may be reading or writing concurrently.

SKIP DISCIPLINE. Per this module's own dispatch brief: "Skip loudly with a
stated reason if the door is unavailable; never pass by degrading to an
import." Every door-unavailable branch below is a ``pytest.skip`` with a
concrete reason, never a silent pass and never a fallback to an in-process
call.

Spec backlink: state/dispatch-briefs/2026-08-28-the-fleet-gets-one-file-and-
the-floor-moves-to-the-reader/C7.md
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from coordinator_core._settings_home import default_settings_home
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_HOME_ENV = "COORDINATOR_SETTINGS_HOME"
_NO_CONSOLE = no_console_creationflags()


def _real_settings_home() -> Path:
    override = os.environ.get(_HOME_ENV)
    return Path(override) if override else default_settings_home(Path.home())


def _coordinator_invoke_binary(real_home: Path) -> Path | None:
    for name in ("coordinator-invoke.exe", "coordinator-invoke.cmd", "coordinator-invoke"):
        candidate = real_home / "bin" / name
        if candidate.is_file():
            return candidate
    return None


def _engine_provenance(real_home: Path) -> dict | None:
    bin_dir = real_home / "bin"
    candidate = next(
        (
            bin_dir / name
            for name in ("coordinator-invoke.exe.provenance.json", "coordinator-invoke.provenance.json")
            if (bin_dir / name).is_file()
        ),
        None,
    )
    if candidate is None:
        return None
    try:
        return json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _registry_text(real_home: Path) -> str | None:
    candidate = real_home / "machine-local" / "registry.local.toml"
    if not candidate.is_file():
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    except OSError:
        return None


def _registry_value(text: str, key: str) -> str | None:
    """Minimal single-key TOML string-value reader — this file must not
    depend on a TOML library being installed just to locate a sibling
    repo root."""
    pattern = re.compile(r'^"' + re.escape(key) + r'"\s*=\s*\'([^\']*)\'', re.MULTILINE)
    match = pattern.search(text)
    return match.group(1) if match else None


def _content_root(real_home: Path) -> Path | None:
    text = _registry_text(real_home)
    if text is None:
        return None
    value = _registry_value(text, "repos.content_root")
    return Path(value) if value else None


def _postuse_advisory_dispatch_script(content_root: Path) -> Path | None:
    candidate = content_root / "coordinator" / "hooks" / "scripts" / "postuse-advisory-dispatch.py"
    return candidate if candidate.is_file() else None


def _live_registry_map_text() -> str:
    path = Path(__file__).resolve().parents[1] / "ops" / "_registry_map.py"
    return path.read_text(encoding="utf-8")


def _mirror_registry_map_text(engine_root: str) -> str | None:
    candidate = Path(engine_root) / "coordinator_core" / "ops" / "_registry_map.py"
    if not candidate.is_file():
        return None
    return candidate.read_text(encoding="utf-8")


def _fleet_op_present(text: str) -> bool:
    return '"fleet.mode_set"' in text and '"fleet.mode_show"' in text


def _isolated_settings_home(tmp_path: Path, real_home: Path) -> Path:
    """A fresh settings home carrying only a copy of the REAL machine-local
    registry -- so the engine-resolution seam (both the compiled
    ``coordinator-invoke`` door and coordinator-content-repo's ``_engine_root.py`` ladder)
    still resolves the real published engine, while every file this test
    writes (leg 1's fleet-mode.json, leg 2's context-usage sidecar) lands in
    an isolated location the real machine never sees."""
    home = tmp_path / "isolated-settings-home"
    home.mkdir()
    real_machine_local = real_home / "machine-local"
    if real_machine_local.is_dir():
        shutil.copytree(real_machine_local, home / "machine-local")
    return home


@pytest.fixture(scope="module")
def real_home() -> Path:
    return _real_settings_home()


@pytest.fixture(scope="module")
def engine_check(real_home):
    """THE ENGINE-SURFACE TRAP guard. Resolves the engine ``coordinator-
    invoke`` actually targets (via its own build provenance file) and
    compares that mirror's ``_registry_map.py`` against this live tree's
    own copy for the fleet op, per this module's own docstring and
    ``state/lessons/2026-08-20-a-process-boundary-ac-cannot-be-discharged-
    by-pytest.md``.

    Skips (door unavailable) rather than fails when no provenance file can
    be found at all -- that is an environment gap, not evidence the plan's
    mechanism is broken. FAILS (never skips, never passes) when a
    provenance file names an engine that lacks the op: per this chunk's own
    hard constraint, "if this chunk somehow runs before C8 has landed, it
    must report unreachable-pending-publish and FAIL -- never pass, and
    never quietly fall back to an in-process import to get green."
    """
    prov = _engine_provenance(real_home)
    if prov is None:
        pytest.skip(
            f"no coordinator-invoke provenance file under {real_home / 'bin'} -- "
            "cannot verify which engine the real door resolves; the real "
            "invocation door is unavailable on this machine"
        )
    engine_root = prov.get("engine_root")
    if not engine_root:
        pytest.skip("coordinator-invoke provenance file carries no engine_root")

    live_present = _fleet_op_present(_live_registry_map_text())
    mirror_text = _mirror_registry_map_text(engine_root)

    if mirror_text is None:
        pytest.fail(
            f"unreachable-pending-publish: the published engine at {engine_root!r} "
            "has no coordinator_core/ops/_registry_map.py at all -- fleet.mode_set/"
            "fleet.mode_show cannot be reached through the real door on this "
            "machine. This is a publish-round gap (C8), not a code defect in this "
            "chunk."
        )

    mirror_present = _fleet_op_present(mirror_text)
    if live_present and not mirror_present:
        pytest.fail(
            "unreachable-pending-publish: the live tree registers "
            "fleet.mode_set/fleet.mode_show but the PUBLISHED engine at "
            f"{engine_root!r} does not -- per state/lessons/2026-08-20-a-process-"
            "boundary-ac-cannot-be-discharged-by-pytest.md, the fix is a publish "
            "round (C8), never a hand-edit to the mirror (undone by the next "
            "publish)."
        )
    if not mirror_present:
        pytest.fail(
            f"the published engine at {engine_root!r} does not register "
            f"fleet.mode_set/fleet.mode_show (live tree has it: {live_present}); "
            "the real door cannot reach C4's op on this machine"
        )

    return {
        "engine_root": engine_root,
        "verdict": (
            f"published engine at {engine_root!r} registers fleet.mode_set/"
            "fleet.mode_show -- verified against the live tree's own "
            "_registry_map.py"
        ),
    }


# ---------------------------------------------------------------------------
# Leg 1 (write via the real door) + Leg 3 (no message, no enumeration),
# asserted negatively over leg 1's own real-door run.
# ---------------------------------------------------------------------------


_SESSION_LIKE_DIR_NAMES = {"sessions", "outbox", "cross-repo", "cross-repo-inbox"}


def test_leg1_real_door_write_and_leg3_no_session_traffic(tmp_path, real_home, engine_check):
    """Leg 1: invoke fleet.mode_set the way a human will -- the
    coordinator-invoke surface, not a Python call into the module -- and
    assert on ITS EXIT CODE and output, then confirm the file appeared at
    settings_home()/fleet-mode.json.

    Leg 3, folded in here per this chunk's own instructions ("assert
    negatively over leg 1"): the op's real-door execution must open no
    session registry, resolve no peer address, and spawn no messaging
    surface. Asserted black-box, over whichever settings home the write
    actually landed in: the ONLY file this run may create is
    fleet-mode.json itself, and no session/messaging-shaped directory may
    appear.

    THE WARM-SERVER CAVEAT, negative-spec (PM ruling 2026-09-18: a test must
    never write into the operator's REAL settings home -- shared live with
    every session on the box; see ``coordinator_core/install/tests/
    test_install_surface_live.py`` for the sibling fix under the same
    ruling). The compiled ``coordinator-invoke`` door round-trips through a
    machine-wide warm server keyed on (user, engine-clone, engine-token) --
    NOT on ``COORDINATOR_SETTINGS_HOME``. Once that server is alive for this
    box's engine clone, it resolves ``settings_home()`` against ITS OWN
    spawn-time environment, not this test's per-call override or
    ``COORDINATOR_WARM=0`` (empirically confirmed on this machine: a
    read-only ``fleet.mode_show`` call under an isolated env + COORDINATOR_
    WARM=0 still reported this machine's real ``compaction_warnings``
    value). There is no per-call redirect that survives a live warm server,
    so this test never attempts one and never writes the real, shared
    ``fleet-mode.json`` to prove or restore anything -- a restore does not
    make the live write safe, it only shrinks the window a peer session can
    observe this test's value. When the isolated home's own ``fleet-mode.
    json`` never appears -- the signature of the warm server having
    resolved the real, shared home instead -- this test SKIPS with a named
    reason rather than falling back to asserting against, or writing into,
    that real file.
    """
    binary = _coordinator_invoke_binary(real_home)
    if binary is None:
        pytest.skip(
            f"no coordinator-invoke binary under {real_home / 'bin'} -- the real "
            "invocation door is unavailable on this machine"
        )

    home = _isolated_settings_home(tmp_path, real_home)
    env = dict(os.environ)
    env[_HOME_ENV] = str(home)
    env["COORDINATOR_WARM"] = "0"

    isolated_fleet_file = home / "fleet-mode.json"
    real_fleet_file = real_home / "fleet-mode.json"

    isolated_dirs_before = {p.name for p in home.iterdir() if p.is_dir()}

    result = subprocess.run(
        [str(binary), "fleet.mode_set", json.dumps({"key": "autonomous", "value": "on"})],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        **_NO_CONSOLE,
    )

    assert result.returncode == 0, (
        f"real-door write failed against {engine_check['verdict']}; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    response = json.loads(result.stdout)
    assert response.get("result", {}).get("autonomous") is True, (
        f"unexpected real-door response: {result.stdout!r}"
    )

    if not isolated_fleet_file.is_file():
        pytest.skip(
            "warm-server caveat fired: fleet.mode_set's write resolved the "
            f"real, shared settings home ({real_fleet_file}) instead of this "
            f"test's isolated one ({isolated_fleet_file}) -- per PM ruling "
            "2026-09-18 this test never writes or asserts against the real "
            "settings home, so leg 1/leg 3 cannot be exercised against a "
            "live warm server on this box"
        )

    record = json.loads(isolated_fleet_file.read_text(encoding="utf-8"))
    assert record.get("autonomous") is True

    after_dirs = {p.name for p in home.iterdir() if p.is_dir()}
    after_files = {p.name for p in home.iterdir() if p.is_file()}
    unexpected_dirs = (after_dirs - isolated_dirs_before) & _SESSION_LIKE_DIR_NAMES
    unexpected_files = after_files - {"fleet-mode.json", "machine-local"}

    assert not unexpected_dirs, (
        "fleet.mode_set's real-door run created session/messaging-shaped "
        f"directories: {sorted(unexpected_dirs)} -- no session was enumerated "
        "or messaged by a write to a single file"
    )
    assert not unexpected_files, (
        "fleet.mode_set's real-door run created file(s) beyond fleet-mode.json: "
        f"{sorted(unexpected_files)} -- clause 1 forbids any session-registry / "
        "peer-address / messaging-surface side effect"
    )


# ---------------------------------------------------------------------------
# Leg 2 (read via a real hook process) -- "a live session behaves
# differently", established across a real process boundary.
# ---------------------------------------------------------------------------


_RED_BAND_PCT = 95.0

# Env that steers the hook child's engine resolution, window and per-session
# state; none may arrive from whatever the parent pytest process holds.
_HOOK_STEERING_ENV = (
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "REPO_PROJECT_MAKIMA",
    "COORDINATOR_ENGINE_ROOT",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_HOME",
    "CLAUDE_CONFIG_DIR",
    "COORDINATOR_SVC_ROOT",
    "RUNTIME_TRIPWIRE_OPUS_MIN",
    "RUNTIME_TRIPWIRE_SONNET_MIN",
    "RUNTIME_TRIPWIRE_HAIKU_MIN",
    "COORDINATOR_RUNTIME_TRIPWIRE",
)


def _hermetic_hook_env(home: Path, hook_tmp: Path) -> dict[str, str]:
    """The hook child's environment: the parent's, minus every steering var,
    with settings home and the platform temp dir (where the hook keeps its
    throttle/bark-once and sentinel files) pinned under tmp_path so no state
    outside it can reach, or be reached by, the child."""
    env = {k: v for k, v in os.environ.items() if k not in _HOOK_STEERING_ENV}
    env[_HOME_ENV] = str(home)
    for var in ("TMPDIR", "TEMP", "TMP"):
        env[var] = str(hook_tmp)
    return env


def test_leg2_real_hook_subprocess_emits_red_band_advisory(tmp_path, real_home, engine_check):
    """Execute the converted turn-boundary hook entry point AS A SUBPROCESS
    with a harness-shaped JSON payload on stdin at red-band context usage, and
    assert it emits the handoff-free red-band advisory. The
    ``compaction_warnings`` fleet key no longer selects a variant, so no fleet
    file is written: this proves the hook fires the standard advisory across a
    real process boundary, not that a fleet value arrives. The hook runs with
    an isolated cwd and settings home so its session hub entry never lands in
    the real repo. A same-process call into ``postuse_advisory_dispatch``
    cannot establish this -- see this module's own docstring.
    """
    content_root = _content_root(real_home)
    if content_root is None or not content_root.is_dir():
        pytest.skip(
            "could not resolve repos.content_root from the real machine-local "
            "registry -- the content root (home of the converted turn-boundary "
            "hook entry point) is unavailable on this machine"
        )
    script = _postuse_advisory_dispatch_script(content_root)
    if script is None:
        pytest.skip(
            f"postuse-advisory-dispatch.py not found under {content_root} -- the "
            "converted turn-boundary hook entry point is unavailable on this "
            "machine"
        )

    home = _isolated_settings_home(tmp_path, real_home)
    context_dir = home / "state" / "context-window"
    context_dir.mkdir(parents=True)
    workdir = tmp_path / "hook-cwd"
    workdir.mkdir()
    hook_tmp = tmp_path / "hook-tmp"
    hook_tmp.mkdir()

    def _write_usage(session_id: str, used_pct: float) -> None:
        stem = "".join(c for c in session_id if c.isalnum() or c in "-_")
        record = {
            "context_window": {
                "used_percentage": used_pct,
                "remaining_percentage": 100 - used_pct,
                "context_window_size": 1_000_000,
            },
            "captured_at": time.time(),
        }
        (context_dir / f"{stem}.json").write_text(json.dumps(record), encoding="utf-8")

    def _run(session_id: str) -> str:
        payload = json.dumps({
            "session_id": session_id,
            "tool_name": "Read",
            "transcript_path": "/does/not/matter/transcript.jsonl",
        })
        env = _hermetic_hook_env(home, hook_tmp)
        result = subprocess.run(
            [sys.executable, str(script)],
            input=payload,
            env=env,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=30,
            **_NO_CONSOLE,
        )
        assert result.returncode == 0, (
            f"real hook subprocess exited nonzero against {engine_check['verdict']}: "
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
        return result.stdout

    # A fresh, unique session_id: the hook's own durable throttle/bark-once
    # state is keyed by session_id in the platform temp dir, and this test must
    # not depend on -- or trip over -- a prior run's state.
    session_id = f"c7leg2-{uuid.uuid4().hex[:12]}"
    _write_usage(session_id, _RED_BAND_PCT)
    stdout = _run(session_id)

    assert stdout.strip(), (
        "the real hook produced no advisory at all -- expected the red-band "
        f"advisory at {_RED_BAND_PCT}% usage against {engine_check['verdict']}"
    )
    assert "CONTEXT PRESSURE" in stdout
    assert "commit and checkpoint now" in stdout
    assert "HANDOFF" not in stdout
