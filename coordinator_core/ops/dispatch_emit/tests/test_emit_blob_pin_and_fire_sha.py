"""End-to-end CLI coverage for `--pin-blob`, `--expect-script-sha256` and `--fire-script`.

CLI cases drive `cli.main`. Fire tests intercept the fire call or its
reservation so they never launch a child workflow.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli
from coordinator_core.ops.dispatch_emit.blob_pins import git_blob_sha
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PLAN = (
    "---\n---\n\n# A plan\n\n## Tasks\n\n```yaml plan-tasks\n"
    '- id: C1\n  title: Do a thing\n  writes: ["a.txt"]\n  body: |\n'
    "    Write a.txt.\n```\n"
)
_PINNED_BYTES = b"hello\n"
_HELLO_BLOB = "ce013625030ba8dba906f756967f9e9ca394464a"


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, **no_console_creationflags()
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")
    from coordinator_core import machine_resolver
    from coordinator_core.session.caller_env import bind_caller_env

    real = machine_resolver.registry_get
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: None if key == cli.BOX_TERMS_KEY else real(key)
    )
    with bind_caller_env({"COORDINATOR_SESSION_ID": "11111111-2222-4333-8444-555555555555"}):
        yield


@pytest.fixture(autouse=True)
def _write_set_reads_clean():
    """Overrides conftest's stub: the real write-set guard runs, as in production."""


@pytest.fixture
def fire_calls(monkeypatch):
    calls: "list[str]" = []

    def record(path, *, cwd, run_id, expected=None):
        calls.append(path)
        return {"recorded": True}

    monkeypatch.setattr(cli, "_fire_or_hand_off", record)
    return calls


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "docs" / "plans" / "p.md").write_text(_PLAN, encoding="utf-8", newline="\n")
    (root / "pinned.txt").write_bytes(_PINNED_BYTES)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fixture")
    return root


def _emit_argv(repo: Path, *extra: str) -> "list[str]":
    return [
        "--plan", str(repo / "docs" / "plans" / "p.md"),
        "--out", str(repo / "out" / "p.workflow.mjs"),
        "--repo-root", str(repo),
        *extra,
    ]


def test_fixture_blob_constant_is_what_git_computes():
    assert git_blob_sha(_PINNED_BYTES) == _HELLO_BLOB


def test_pin_blob_mismatch_refuses_names_both_shas_and_writes_no_script(repo, capsys, fire_calls):
    argv = _emit_argv(repo, "--pin-blob", "pinned.txt=0000000", "--fire")
    assert cli.main(argv) == cli.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "BlobPinMismatchError" in err
    assert "pinned.txt" in err and "0000000" in err and _HELLO_BLOB in err
    assert not (repo / "out" / "p.workflow.mjs").exists()
    assert fire_calls == []


def test_pin_blob_refuses_when_the_tree_draft_differs_from_the_reviewed_blob(repo, capsys):
    (repo / "pinned.txt").write_bytes(b"a peer's dirty draft\n")
    assert cli.main(_emit_argv(repo, "--pin-blob", f"pinned.txt={_HELLO_BLOB}")) == cli.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "BlobPinMismatchError" in err and _HELLO_BLOB in err
    assert not (repo / "out" / "p.workflow.mjs").exists()


def test_pin_blob_missing_path_refuses(repo, capsys):
    assert cli.main(_emit_argv(repo, "--pin-blob", f"nope.txt={_HELLO_BLOB}")) == cli.EXIT_DATA_ERROR
    assert "BlobPinMismatchError" in capsys.readouterr().err
    assert not (repo / "out" / "p.workflow.mjs").exists()


@pytest.mark.parametrize("sha", [_HELLO_BLOB, _HELLO_BLOB[:7]])
def test_pin_blob_matching_full_or_abbreviated_sha_emits(repo, sha):
    assert cli.main(_emit_argv(repo, "--pin-blob", f"pinned.txt={sha}")) == cli.EXIT_OK
    assert (repo / "out" / "p.workflow.mjs").is_file()


def test_pin_blob_is_forwarded_to_the_op_as_blob_pins(repo, monkeypatch):
    seen: "list[dict]" = []
    real = cli._dispatch_emit

    def spy(params, **kwargs):
        seen.append(dict(params))
        return real(params, **kwargs)

    monkeypatch.setattr(cli, "_dispatch_emit", spy)
    assert cli.main(_emit_argv(repo, "--pin-blob", f"pinned.txt={_HELLO_BLOB}")) == cli.EXIT_OK
    assert seen and seen[0]["blob_pins"] == [f"pinned.txt={_HELLO_BLOB}"]


def test_fire_with_wrong_expected_sha_refuses_and_never_fires(repo, capsys, fire_calls):
    argv = _emit_argv(repo, "--fire", "--expect-script-sha256", "0" * 64)
    assert cli.main(argv) == cli.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "0" * 64 in err and "not fired" in err
    assert fire_calls == []


def test_fire_with_matching_expected_sha_fires_once(repo, fire_calls):
    out = repo / "out" / "p.workflow.mjs"
    assert cli.main(_emit_argv(repo)) == cli.EXIT_OK
    expected = hashlib.sha256(out.read_bytes()).hexdigest()
    assert cli.main(_emit_argv(repo, "--force", "--fire", "--expect-script-sha256", expected.upper())) == cli.EXIT_OK
    assert len(fire_calls) == 1 and Path(fire_calls[0]).resolve() == out.resolve()


def test_expect_script_sha256_alone_is_a_usage_error(repo, capsys):
    assert cli.main(_emit_argv(repo, "--expect-script-sha256", "a" * 64)) == cli.EXIT_USAGE
    assert "--fire" in capsys.readouterr().err


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "reviewed.workflow.mjs"
    path.write_bytes(b"export const x = 1;\n")
    return path


def test_fire_script_wrong_digest_refuses_naming_both_and_never_fires(script, capsys, fire_calls):
    actual = hashlib.sha256(script.read_bytes()).hexdigest()
    assert cli.main(["--fire-script", str(script), "--expect-script-sha256", "0" * 64]) == cli.EXIT_DATA_ERROR
    err = capsys.readouterr().err
    assert "0" * 64 in err and actual in err
    assert fire_calls == []


def test_fire_script_matching_digest_fires_once(script, capsys, fire_calls):
    actual = hashlib.sha256(script.read_bytes()).hexdigest()
    assert cli.main(["--fire-script", str(script), "--expect-script-sha256", actual]) == cli.EXIT_OK
    assert fire_calls == [str(script)]
    doc = json.loads(capsys.readouterr().out)
    assert doc["sha256"] == actual and doc["fire"] == {"recorded": True}


def test_fire_script_missing_script_refuses_and_never_fires(tmp_path, capsys, fire_calls):
    missing = tmp_path / "missing.workflow.mjs"
    assert cli.main(["--fire-script", str(missing), "--expect-script-sha256", "a" * 64]) == cli.EXIT_DATA_ERROR
    assert "not a file" in capsys.readouterr().err
    assert fire_calls == []


def test_fire_script_without_expected_digest_is_a_usage_error(script, capsys, fire_calls):
    assert cli.main(["--fire-script", str(script)]) == cli.EXIT_USAGE
    assert "--expect-script-sha256" in capsys.readouterr().err
    assert fire_calls == []


def test_fire_script_refuses_blob_pins_instead_of_ignoring_them(script, capsys, fire_calls):
    actual = hashlib.sha256(script.read_bytes()).hexdigest()
    assert cli.main([
        "--fire-script", str(script), "--expect-script-sha256", actual,
        "--pin-blob", "pinned.txt=0000000",
    ]) == cli.EXIT_USAGE
    assert "--pin-blob requires a dispatch emit route" in capsys.readouterr().err
    assert fire_calls == []


@pytest.mark.parametrize("emit_first", [False, True])
@pytest.mark.parametrize("drift", [None, "before_reservation", "after_reservation"])
def test_expected_digest_reaches_checked_fire(script, emit_first, drift, monkeypatch, capsys):
    from coordinator_core.ops.workflow_fire import fire, native_route

    expected = hashlib.sha256(script.read_bytes()).hexdigest()
    real_fire = fire.fire_workflow
    reservations = []
    digests = []

    def checked_fire(path, **kwargs):
        digests.append(kwargs.get("expected"))
        if drift == "before_reservation":
            script.write_bytes(b"// changed after the CLI accepted the digest\n")
        return real_fire(path, **kwargs)

    record_path = script.parent / "reservation.json"

    def reserve(*args, **kwargs):
        reservations.append(kwargs.get("expected"))
        if drift == "after_reservation":
            record_path.write_text("{}", encoding="utf-8")
            return script.parent, "test-fire", record_path, {}
        return None, None, None, {"already_fired": True}

    def build_command(*args, **kwargs):
        script.write_bytes(b"// changed after fire reserved a handle\n")
        return ["unused"]

    monkeypatch.setattr(native_route, "handoff_notice", lambda *args: pytest.fail("unexpected handoff"))
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *args: str(script.parent))
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(script.parent))
    monkeypatch.setattr(fire, "build_fire_command", build_command)
    monkeypatch.setattr(fire.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected spawn"))
    monkeypatch.setattr(fire, "fire_workflow", checked_fire)
    monkeypatch.setattr(fire, "reserve_fire", reserve)
    if emit_first:
        # Model the emit reply without submitting a run from the test worker.
        plan = script.parent / "p.md"
        plan.write_text(_PLAN, encoding="utf-8")
        monkeypatch.setattr(cli, "_dispatch_emit", lambda *args, **kwargs: {
            "ok": True, "path": str(script), "sha256": expected,
        })
        argv = ["--plan", str(plan), "--out", str(script), "--fire"]
    else:
        argv = ["--fire-script", str(script)]

    assert cli.main([*argv, "--expect-script-sha256", expected]) == (
        cli.EXIT_DATA_ERROR if drift else cli.EXIT_OK
    )
    assert digests == [expected]
    assert reservations == ([] if drift == "before_reservation" else [expected])
    assert not record_path.exists()
    if drift:
        assert expected in capsys.readouterr().err


def _second_repo(tmp_path: Path, pinned: bytes) -> Path:
    other = tmp_path / "other"
    other.mkdir()
    (other / "pinned.txt").write_bytes(pinned)
    _git(other, "init", "-q")
    return other


def test_cli_and_op_hash_the_plan_repos_file_for_a_cross_repo_plan(repo, tmp_path, monkeypatch):
    """cwd is another repo whose pinned.txt differs: pre-check and op must both hash the plan repo's file."""
    other = _second_repo(tmp_path, b"other repo bytes\n")
    monkeypatch.chdir(other)
    argv = [
        "--plan", str(repo / "docs" / "plans" / "p.md"),
        "--out", str(repo / "out" / "p.workflow.mjs"),
        "--pin-blob", f"pinned.txt={_HELLO_BLOB}",
    ]
    assert cli.main(argv) == cli.EXIT_OK
    assert (repo / "out" / "p.workflow.mjs").is_file()


def test_cross_repo_plan_pin_refuses_when_the_plan_repos_file_differs(repo, tmp_path, monkeypatch, capsys):
    other = _second_repo(tmp_path, _PINNED_BYTES)
    (repo / "pinned.txt").write_bytes(b"plan repo draft\n")
    monkeypatch.chdir(other)
    argv = [
        "--plan", str(repo / "docs" / "plans" / "p.md"),
        "--out", str(repo / "out" / "p.workflow.mjs"),
        "--pin-blob", f"pinned.txt={_HELLO_BLOB}",
    ]
    assert cli.main(argv) == cli.EXIT_DATA_ERROR
    assert "BlobPinMismatchError" in capsys.readouterr().err
    assert not (repo / "out" / "p.workflow.mjs").exists()


def test_op_hashes_the_plan_repos_file_not_the_caller_cwd_repo(repo, tmp_path):
    """No repo_root: the op resolves the plan's repo even though the caller-cwd key names another repo."""
    from coordinator_core.ops.dispatch_emit.op import _CALLER_CWD_KEY, _dispatch_emit

    other = _second_repo(tmp_path, b"other repo bytes\n")
    plan = str(repo / "docs" / "plans" / "p.md")
    base = {"plan_path": plan, _CALLER_CWD_KEY: str(other)}

    ok = _dispatch_emit({**base, "output_path": str(repo / "out" / "ok.workflow.mjs"), "blob_pins": [f"pinned.txt={_HELLO_BLOB}"]})
    assert "BlobPinMismatchError" not in str(ok.get("error", ""))

    bad_out = repo / "out" / "bad.workflow.mjs"
    bad = _dispatch_emit({**base, "output_path": str(bad_out), "blob_pins": [f"pinned.txt={git_blob_sha(b'other repo bytes\n')}"]})
    assert bad["error"].startswith("BlobPinMismatchError")
    assert _HELLO_BLOB in bad["error"]
    assert not bad_out.exists()


def test_op_refuses_a_mismatched_blob_pin_without_the_cli(repo):
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    out = repo / "out" / "p.workflow.mjs"
    params = {
        "plan_path": str(repo / "docs" / "plans" / "p.md"),
        "output_path": str(out),
        "blob_pins": ["pinned.txt=0000000"],
    }
    result = _dispatch_emit(params, repo_root=repo)
    assert result["error"].startswith("BlobPinMismatchError")
    assert _HELLO_BLOB in result["error"]
    assert not out.exists()


def test_op_consumes_the_plan_bytes_it_checked(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit import blob_pins
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    rel = "docs/plans/p.md"
    plan = repo / rel
    expected = git_blob_sha(plan.read_bytes())
    check = blob_pins.check_blob_pins

    def replace_after_check(*args):
        captured = check(*args)
        plan.write_text("A concurrent draft without a task spine.\n", encoding="utf-8")
        return captured

    monkeypatch.setattr(blob_pins, "check_blob_pins", replace_after_check)
    out = repo / "out" / "checked.workflow.mjs"
    result = _dispatch_emit(
        {"plan_path": str(plan), "output_path": str(out), "blob_pins": [f"{rel}={expected}"]},
        repo_root=repo,
    )
    assert result.get("path") == str(out)
    assert "Write a.txt." in out.read_text(encoding="utf-8")
