"""coordinator_core.test_sizing_unwired_route: a sizing write that leaves the UNWIRED marker
is flagged with the `sizing.accept_exit_criterion` call that clears it; a stale marker is dropped."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import coordinator_core.sizing_assemble as sa
from coordinator_core.testing import git_setup
from coordinator_core.roadmap.wiring_clause import wiring_clause_refusal

_REPO = Path(__file__).resolve().parents[1]
_SIZING = "state/sizings/2026-12-01-x.yaml"
_HEREDOC = re.compile(r"<<'JSON'\n(.*)\nJSON", re.DOTALL)
_ENTRY = "from coordinator_core.sizing_assemble import main; import sys; sys.exit(main(sys.argv[1:]))"


def _env() -> dict[str, str]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (str(_REPO), *sys.path) if p)}
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[key] = "4"
    env.pop("COORDINATOR_SESSION_ID", None)
    return env


def _sizing_cli(root: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _ENTRY, *argv],
        cwd=root, env=_env(), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _git_root(tmp_path: Path) -> Path:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    git_setup.run(
        ["git", "init", "-q", str(tmp_path)], check=True, env=_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return tmp_path


def _criterion(root: Path) -> dict:
    return yaml.safe_load((root / _SIZING).read_text(encoding="utf-8"))["exit_criterion"]


def _write(root: Path, statement: str) -> subprocess.CompletedProcess:
    return _sizing_cli(
        root, "--tshirt", "S", "--intent", "ship it", "--exit-criterion", statement,
        "--interaction-mode", "ceo", "--write", _SIZING,
    )


def test_cli_flags_an_unwired_write_and_the_printed_call_clears_it(tmp_path: Path) -> None:
    root = _git_root(tmp_path)
    proc = _write(root, "Ship it")
    assert proc.returncode == 0
    assert proc.stdout.strip().startswith("Workflow(")
    assert "UNWIRED" in proc.stderr and _SIZING in proc.stderr
    assert sa.UNWIRED_MARKER in _criterion(root)["statement"]
    assert yaml.safe_load((root / _SIZING).read_text(encoding="utf-8"))["ask_class"] == "code"

    params = json.loads(_HEREDOC.search(proc.stderr).group(1))
    assert params["sizing"] == _SIZING
    assert "coordinator-invoke sizing.accept_exit_criterion --params-file -" in proc.stderr

    as_printed = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "sizing.accept_exit_criterion",
         "--params-file", "-", "--repo", str(root)],
        input=json.dumps(params), cwd=root, env=_env(), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert "refus" in (as_printed.stdout + as_printed.stderr).lower()
    assert sa.UNWIRED_MARKER in _criterion(root)["statement"]

    params["statement"] = (
        params["statement"].replace("<op>", "sizing.accept_exit_criterion")
        .replace("<test path>", "coordinator_core/test_sizing_unwired_route.py")
    )
    fixed = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "sizing.accept_exit_criterion",
         "--params-file", "-", "--repo", str(root)],
        input=json.dumps(params), cwd=root, env=_env(), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr
    statement = _criterion(root)["statement"]
    assert sa.UNWIRED_MARKER not in statement
    assert wiring_clause_refusal(statement) is None

    again = _write(root, statement)
    assert again.returncode == 0
    assert "UNWIRED" not in again.stderr


def test_stdout_stays_the_fire_call_with_the_advisory_on_stderr(tmp_path: Path) -> None:
    proc = _write(_git_root(tmp_path), "Ship it")
    assert "UNWIRED" not in proc.stdout
    assert proc.stdout.count("\n") == 1


def _engine_skip_sizing(root: Path) -> Path:
    (root / ".git").mkdir()
    path = root / _SIZING
    path.parent.mkdir(parents=True)
    path.write_text(
        'schema: sizing-object\nintent: "Ship the thing"\nestimate:\n  tshirt: XS\n  provisional: true\n'
        "route: dispatch\ndetents: []\nfork: null\nxl_exit: null\nstatus: draft\n"
        "premise:\n  provenance: unrecorded\n  evidence: PLACEHOLDER - cite the evidence\n"
        "deliverable_id: null\n",
        encoding="utf-8",
    )
    return path


def test_write_back_returns_the_advisory(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    path = _engine_skip_sizing(tmp_path)
    result = sa.write_back(
        tmp_path, str(path), sa.route(estimate={"tshirt": "XS"}, intent="x"),
        exit_criterion="Ship it", interaction_mode="ceo",
    )
    assert _SIZING in result["unwired_advisory"]
    assert result["unwired_advisory"] in capsys.readouterr().err


def test_a_later_write_supplying_both_drops_the_stale_marker(tmp_path: Path) -> None:
    path = _engine_skip_sizing(tmp_path)
    decision = sa.route(estimate={"tshirt": "XS"}, intent="x")
    sa.write_back(tmp_path, str(path), decision, exit_criterion="Ship it", interaction_mode="ceo")
    assert sa.UNWIRED_MARKER in _criterion(tmp_path)["statement"]

    wired = f"Ship it; {sa.UNWIRED_MARKER}; `coordinator-invoke sizing.accept_exit_criterion` runs; `python -m pytest coordinator_core/test_sizing_unwired_route.py` passes"
    result = sa.write_back(tmp_path, str(path), decision, exit_criterion=wired, interaction_mode="ceo")
    statement = _criterion(tmp_path)["statement"]
    assert sa.UNWIRED_MARKER not in statement
    assert "pytest coordinator_core/test_sizing_unwired_route.py" in statement
    assert "unwired_advisory" not in result


def test_marker_dropped_when_only_the_marker_changes(tmp_path: Path) -> None:
    path = _engine_skip_sizing(tmp_path)
    decision = sa.route(estimate={"tshirt": "XS"}, intent="x")
    wired = "`coordinator-invoke sizing.accept_exit_criterion` runs; `python -m pytest coordinator_core/test_sizing_unwired_route.py` passes"
    sa.write_back(tmp_path, str(path), decision, exit_criterion=wired, interaction_mode="ceo")
    text = path.read_text(encoding="utf-8").replace(
        wired, f"{wired}; {sa.UNWIRED_MARKER}"
    )
    path.write_text(text, encoding="utf-8")
    assert sa.UNWIRED_MARKER in _criterion(tmp_path)["statement"]

    result = sa.write_back(tmp_path, str(path), decision, interaction_mode="ceo")
    assert _criterion(tmp_path)["statement"] == wired
    assert "unwired_advisory" not in result


def test_a_marker_with_nothing_supplied_stays_and_is_flagged_again(tmp_path: Path) -> None:
    path = _engine_skip_sizing(tmp_path)
    decision = sa.route(estimate={"tshirt": "XS"}, intent="x")
    sa.write_back(tmp_path, str(path), decision, exit_criterion="Ship it", interaction_mode="ceo")
    result = sa.write_back(tmp_path, str(path), decision, interaction_mode="ceo")
    assert _criterion(tmp_path)["statement"].count(sa.UNWIRED_MARKER) == 1
    assert "unwired_advisory" in result


@pytest.mark.parametrize(
    "statement",
    [
        f"Ship it; {sa.UNWIRED_MARKER}; `python -m pytest x.py` passes",
        f"{sa.UNWIRED_MARKER}; Ship it; `python -m pytest x.py` passes",
        f"Ship it; `python -m pytest x.py` passes; {sa.UNWIRED_MARKER}",
    ],
)
def test_marker_strip_leaves_no_dangling_separator(statement: str) -> None:
    stripped = sa._without_unwired_marker(statement)
    assert sa.UNWIRED_MARKER not in stripped
    assert stripped == "Ship it; `python -m pytest x.py` passes"
