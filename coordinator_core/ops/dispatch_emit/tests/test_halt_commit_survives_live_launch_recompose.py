"""A recompose that re-mints a run's token during its live launch leaves that launch's halt commit admitted."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, land_run_halt, run_token
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT, record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_MINT = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
RUN = f"ask-{_MINT}-aaaaaa"
OTHER_RUN = f"ask-{_MINT}-bbbbbb"
S1 = "scratch/warp/run-one.workflow.mjs"
S2 = "state/warp/recomposed/resume-script.workflow.mjs"
LEDGER = {"halted": "ledger-check", "reason": "row R1 open"}
TTL_PLUS = run_token.TTL_SECONDS + 3600


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags()
    ).stdout


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _exited_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"], **no_console_creationflags())
    child.wait()
    return child.pid


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.example")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.autocrlf", "false")
    _write(root, "docs/plans/peer.md", "peer\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    _write(root, f"{RECORD_DIR_ROOT}/{RUN}/run.json", "run\n")
    for script in (S1, S2):
        _write(root, script, "// script\n")
    monkeypatch.chdir(root)
    # Production: the minting process is the submit hook, which has exited by the time the script runs.
    pid = _exited_pid()
    monkeypatch.setattr(run_token, "_own_launcher_pid", lambda: pid)
    return root


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list:
    offset = [0.0]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + offset[0])
    return offset


def _halt_marker(root: Path) -> None:
    halted_run.write_halt_marker(record_dir(root, RUN), halted="criterion", sizing_rel=None)


def _land(root: Path, token: str, script: str, run_id: str = RUN) -> dict:
    params = {"script_path": script, "run_id": run_id, HALTED_RECORD_PARAM: LEDGER, "run_token": token}
    return land_run_halt.land(root, root, params)


def _assert_lands(out: dict) -> None:
    assert out.get("refused") != "run-token", out
    assert out.get("committed") is True and out.get("sha"), out


def _launch(root: Path) -> str:
    """The token the resume script S1 is launched with (`submit_engine_ask._ensure_launcher_run_token`)."""
    token = run_token.bind_resume_token(root, RUN, S1)
    assert token
    return token


def _recompose(root: Path, script: str) -> str:
    """`halt_resume_build._rebind_escrowed_token`: re-bind the escrowed token to `script`."""
    token = run_token.bind_resume_token(root, RUN, script)
    assert token
    return token


def test_halted_remint_keeps_the_launch_token_halt_committable(repo: Path) -> None:
    launched = _launch(repo)
    _halt_marker(repo)
    rebound = _recompose(repo, S2)
    assert rebound != launched

    out = _land(repo, launched, S1)

    _assert_lands(out)


def test_second_halted_remint_keeps_the_launch_token_halt_committable(repo: Path) -> None:
    launched = _launch(repo)
    _halt_marker(repo)
    _recompose(repo, S2)
    _recompose(repo, S1)
    _recompose(repo, S2)

    out = _land(repo, launched, S1)

    _assert_lands(out)


def test_remint_after_the_earlier_receipt_aged_past_ttl_keeps_the_launch_token(repo: Path, clock: list) -> None:
    launched = _launch(repo)
    _halt_marker(repo)
    _recompose(repo, S2)
    clock[0] += TTL_PLUS
    _recompose(repo, S1)

    out = _land(repo, launched, S1)

    _assert_lands(out)


def test_unhalted_remint_keeps_the_launch_token_halt_committable(repo: Path) -> None:
    launched = _launch(repo)
    _recompose(repo, S2)

    out = _land(repo, launched, S1)

    _assert_lands(out)


def test_unhalted_remint_leaves_product_admission_as_it_is_at_head(repo: Path) -> None:
    launched = _launch(repo)
    _recompose(repo, S2)

    assert run_token.admits(repo, RUN, launched, S1)


def test_unhalted_remint_under_a_warm_server_mint_does_not_raise(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(run_token._ROUTE_ENV, run_token._WARM_SERVER_ROUTE)
    launched = _launch(repo)
    _recompose(repo, S2)

    out = _land(repo, launched, S1)

    _assert_lands(out)


def test_a_live_foreign_launcher_pid_does_not_make_the_recompose_raise(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launched = _launch(repo)
    monkeypatch.setattr(run_token, "_own_launcher_pid", lambda: None)
    monkeypatch.setattr(run_token, "_holder_alive", lambda pid: True)
    live = run_token._read_rec(repo, RUN)
    assert live is not None and isinstance(live.get("launcher_pid"), int)

    _recompose(repo, S2)

    _assert_lands(_land(repo, launched, S1))


@pytest.mark.parametrize("token_of", ["forged", "other_run"])
def test_a_forged_or_other_runs_token_is_refused_after_a_halted_remint(repo: Path, token_of: str) -> None:
    _launch(repo)
    _halt_marker(repo)
    _recompose(repo, S2)
    token = "0" * 32 if token_of == "forged" else run_token.mint(repo, OTHER_RUN, S1)

    out = _land(repo, token, S1)

    assert out.get("refused") == "run-token", out


def test_the_launch_token_is_refused_for_a_different_script(repo: Path) -> None:
    launched = _launch(repo)
    _halt_marker(repo)
    _recompose(repo, S2)
    _write(repo, "scratch/warp/unrelated.mjs", "// other\n")

    out = _land(repo, launched, "scratch/warp/unrelated.mjs")

    assert out.get("refused") == "run-token", out


def test_a_token_admitted_at_head_after_its_launch_ended_stays_admitted(repo: Path) -> None:
    token = run_token.mint(repo, RUN, S1)
    assert run_token.redeem(repo, RUN, token, S1)
    run_token.consume(repo, RUN, landed={"sha": "0" * 40, "rows": ["C1"], "paths": ["prod.py"]})

    out = _land(repo, token, S1)

    _assert_lands(out)
