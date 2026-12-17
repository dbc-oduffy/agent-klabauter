"""A landing behind a live foreign byte-gate holder past the gate step parks not-started and queued for
resume instead of halting with a land-deadline; the resume entry lands once the holder releases.

Drives the real `land_run._handler` over a git repo; the holder is a real child process holding the gate.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from coordinator_core import locked_write
from coordinator_core.ops.dispatch_emit import (
    halt_remedy_class, land_byte_gate, land_deadline, land_leg_record, land_refusal_registry, land_resume, land_run,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401
    RUN,
    _author,
    _declare,
    _git,
    _land,
    _record_dir,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PROJECT_ROOT = str(Path(__file__).resolve().parents[4])
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_HOLDER = textwrap.dedent("""\
    import sys, time
    sys.path.insert(0, sys.argv[2])
    from pathlib import Path
    from coordinator_core import locked_write
    locked_write._machine_lock_dir = lambda: Path(sys.argv[4])
    from coordinator_core.ops.dispatch_emit.land_byte_gate import admit

    with admit(Path(sys.argv[1]), 10, holder_label="foreign-holder"):
        sys.stdout.write("LOCKED\\n")
        sys.stdout.flush()
        sys.stdin.readline()
""")


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    locks = tmp_path / "locks"
    monkeypatch.setattr(locked_write, "_machine_lock_dir", lambda: locks)
    qdir = tmp_path / "land-resume-queue"
    monkeypatch.setattr(land_resume, "queue_dir", lambda root=None: qdir)
    monkeypatch.setattr(land_byte_gate, "GATE_STEP_SECS", 0.6)
    return locks


@pytest.fixture
def holder(tmp_path: Path, repo: Path, gate: Path):  # noqa: F811
    script = tmp_path / "holder.py"
    script.write_text(_HOLDER, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(script), str(repo), _PROJECT_ROOT, "unused", str(gate)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        creationflags=_NO_WINDOW,  # popup-safe-env-suppressed
    )
    assert proc.stdout.readline().strip() == b"LOCKED"
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _release(proc: subprocess.Popen) -> None:
    proc.stdin.write(b"\n")
    proc.stdin.flush()
    proc.wait(timeout=30)


def test_a_product_landing_behind_a_live_holder_parks_queued_and_the_resume_lands(repo, holder) -> None:  # noqa: F811
    _author(repo, "src/a.py", "a = 1\n")
    _declare(repo, "src/a.py")
    _record_dir(repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    parked = _land(repo)

    assert parked["refused"] == "gate-parked", parked
    assert parked["parked"] is True and parked["status"] == "not-started"
    assert parked["queued_for_resume"] is True
    assert parked["committed"] is False and parked["sha"] is None
    assert parked["step"] == land_byte_gate.GATE_STEP
    assert parked["holder"].get("holder") == "foreign-holder"
    assert parked["refused"] != land_deadline.REFUSED
    entry = land_resume.load(None, RUN)
    assert entry is not None and entry["last_leg"] == land_byte_gate.GATE_STEP
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
    legs_file = record_dir(repo, RUN) / land_leg_record.FILE_NAME
    assert not legs_file.exists() or '"outcome": "land-deadline"' not in legs_file.read_text(encoding="utf-8")
    assert '"halted"' not in (legs_file.read_text(encoding="utf-8") if legs_file.exists() else "")

    _release(holder)
    resumed = _land(repo)

    assert resumed["committed"] is True, resumed
    assert _git(["rev-list", "--count", f"{head}..HEAD"], repo).strip() == "1"


def test_a_product_landing_without_a_run_id_parks_but_is_not_queued(repo, holder) -> None:  # noqa: F811
    _author(repo, "src/a.py", "a = 1\n")
    _declare(repo, "src/a.py")

    reply = land_run._dispatch(
        {"script_path": "x", "session_id": "s"}, repo / ".git"
    )

    assert reply["refused"] == "gate-parked" and reply["parked"] is True
    assert "queued_for_resume" not in reply


def test_a_halted_mode_landing_behind_a_live_holder_answers_queued_not_parked(repo, holder, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(land_run.contract, "mode_of", lambda params: "halted")

    reply = land_run._dispatch({"run_id": RUN}, repo / ".git")

    assert reply["refused"] == "queued" and reply["committed"] is False
    assert "queued_for_resume" not in reply and "parked" not in reply
    assert land_resume.load(None, RUN) is None


def test_gate_parked_is_registered_as_a_park_with_a_mechanical_remedy() -> None:
    entry = land_refusal_registry.classify("gate-parked")
    assert entry is not None and entry.kind == "park"
    assert halt_remedy_class.HALT_REMEDY["gate-parked"] == (halt_remedy_class.MECHANICAL, "resume-queue-relands")
    assert land_refusal_registry.classify("land-deadline").kind == "park"
