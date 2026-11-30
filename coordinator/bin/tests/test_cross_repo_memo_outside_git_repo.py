"""cross-repo-memo from a cwd outside any git repo: receiver listing needs no repo, and
every sender verb takes the sending repo's path instead of the cwd."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[1] / "cross-repo-memo.py"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PROBE = textwrap.dedent(
    """
    import json, runpy, sys
    sys.path.insert(0, {bin_dir!r})
    ns = runpy.run_path({cli!r}, run_name="probe")
    import lib
    import cc_invoke
    calls = []
    def fake(op, params, repo_root, legacy_fn, **kw):
        calls.append([op, params, repo_root])
        return {{"exit_code": 0, "acted": [{{"id": "/nonexistent/receiver.md"}}], "candidates": []}}
    cc_invoke.route_mutation = fake
    rc = ns["main"](json.loads({argv!r}))
    print("PROBE", json.dumps({{"rc": rc, "calls": calls}}))
    """
)


def _run_cli(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=_NO_WINDOW,
    )


def _probe(cwd: Path, *argv: str) -> tuple[int, list, str]:
    proc = subprocess.run(
        [sys.executable, "-c",
         _PROBE.format(bin_dir=str(CLI.parent), cli=str(CLI), argv=json.dumps(list(argv)))],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=_NO_WINDOW,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("PROBE ")]
    assert lines, (proc.stdout, proc.stderr)
    payload = json.loads(lines[-1][len("PROBE "):])
    return payload["rc"], payload["calls"], proc.stderr


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "not-a-repo"
    d.mkdir()
    return d


@pytest.fixture
def sender(tmp_path: Path) -> Path:
    d = tmp_path / "sender"
    (d / ".git").mkdir(parents=True)
    return d


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_list_receivers_from_non_repo_cwd_exits_zero(outside):
    proc = _run_cli(outside, "--list-receivers")
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "Valid --to receivers" in proc.stdout
    assert "not inside a git repo" not in proc.stderr


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_list_receivers_routes_through_the_engine_root_when_cwd_has_no_repo(outside):
    rc, calls, stderr = _probe(outside, "--list-receivers")
    assert rc == 0, stderr
    assert [c[0] for c in calls] == ["memo.list"]
    assert Path(calls[0][2]).is_dir()
    assert (Path(calls[0][2]) / "coordinator_core").is_dir()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_list_receivers_names_engine_root_when_it_does_not_resolve(outside):
    probe = _PROBE.format(bin_dir=str(CLI.parent), cli=str(CLI), argv=json.dumps(["--list-receivers"]))
    probe = probe.replace(
        "cc_invoke.route_mutation = fake",
        "cc_invoke.route_mutation = fake\n_orig = cc_invoke.ensure_engine_on_path\ncc_invoke.ensure_engine_on_path = lambda *a, **k: (_orig(*a, **k), None)[1]",
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=outside, capture_output=True, text=True, timeout=60, creationflags=_NO_WINDOW,
    )
    assert '"rc": 1' in proc.stdout
    assert "engine root does not resolve" in proc.stderr
    assert "current directory" not in proc.stderr


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("verb_argv", [
    ["draft", "t1", "--to", "x-em", "--title", "t", "--kind", "friction"],
    ["send", "t1"],
])
def test_delivering_verbs_refuse_without_sender_repo_before_any_engine_call(outside, verb_argv):
    rc, calls, stderr = _probe(outside, *verb_argv)
    assert rc == 2
    assert calls == []
    assert "--sender-repo" in stderr
    assert "issues" in stderr
    assert "unknown-sender-em" in stderr and "silently" in stderr
    assert list(outside.iterdir()) == []


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("verb_argv,op", [
    (["draft", "t1", "--to", "x-em", "--title", "t", "--kind", "friction"], "memo.draft"),
    (["send", "t1"], "memo.send"),
    (["list"], "memo.list_outbox"),
])
def test_verbs_take_the_sending_repo_from_a_non_repo_cwd(outside, sender, verb_argv, op):
    rc, calls, stderr = _probe(outside, *verb_argv, "--sender-repo", str(sender))
    assert op in [c[0] for c in calls], (calls, stderr)
    roots = {Path(c[2]).resolve() for c in calls}
    assert roots == {sender.resolve()}


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("verb_argv", [
    ["draft", "t1", "--to", "x-em", "--title", "t", "--kind", "friction"],
    ["compose", "t1"],
    ["list"],
    ["discard", "t1"],
    ["send", "t1"],
])
def test_sender_repo_that_is_not_a_git_working_tree_is_refused(outside, verb_argv):
    rc, calls, stderr = _probe(outside, *verb_argv, "--sender-repo", str(outside))
    assert rc == 2
    assert calls == []
    assert "not inside a git working tree" in stderr


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_sender_repo_path_inside_a_repo_resolves_to_its_root(outside, sender):
    sub = sender / "a" / "b"
    sub.mkdir(parents=True)
    rc, calls, stderr = _probe(outside, "send", "t1", "--sender-repo", str(sub))
    assert {Path(c[2]).resolve() for c in calls} == {sender.resolve()}


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_inside_a_repo_without_the_option_the_cwd_repo_is_the_sender(sender):
    rc, calls, stderr = _probe(sender, "send", "t1")
    assert {Path(c[2]).resolve() for c in calls} == {sender.resolve()}


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_check_addressee_outside_a_repo_names_what_to_do(outside):
    proc = _run_cli(outside, "--check-addressee", "x-em")
    assert proc.returncode == 1
    assert "cd there first" in proc.stderr
