"""Provider-free witnesses for the host-issued deadline contract."""

from contextlib import ExitStack
from dataclasses import asdict, replace
from functools import partial
import json
import os
from pathlib import Path
import runpy
import select
import socket
import subprocess
import sys
import uuid

import pytest

from coordinator_core.content_root import POINTER_NAME
from coordinator_core.testing.content_root import content_root_and_present
from coordinator_core.warm.tests.test_door_read_deadline_posix import runtime_base
from coordinator_core.testing import git_setup


def test_clock_is_same_boot_and_shared_across_processes():
    from coordinator_core.ops.workflow_fire.issued_deadline import boot_clock

    if sys.platform != "darwin":
        pytest.skip("Darwin issued allocation")
    before = boot_clock()
    result = subprocess.run(
        [sys.executable, "-c", "import json; from coordinator_core.ops.workflow_fire.issued_deadline "
         "import boot_clock; print(json.dumps(boot_clock()))"],
        cwd=Path(__file__).resolve().parents[4], capture_output=True, text=True, check=True, timeout=2,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    after = boot_clock()
    boot, tick = json.loads(result.stdout)
    assert before[0] == boot == after[0]
    assert before[1] <= tick <= after[1]


def test_approval_is_pinned_to_opened_private_member(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import issued_deadline as contract

    if os.name != "posix":
        pytest.skip("POSIX allocation directory")
    tmp_path.chmod(0o700)
    request = contract.request_digest({"ask": "fixture", "ask_source": "relayed"})
    boot = "8867b094-70f4-45d5-9f38-0aab2a0cf589"
    approval = contract.IssuedDeadline("fixture-allocation", request, boot, 100)
    monkeypatch.setattr(contract, "boot_clock", lambda: (boot, 70))
    member = tmp_path / "issued-deadline.json"
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)

    def snapshot(expected=approval, digest=request):
        return contract.snapshot_at(directory, approved=expected, request_sha256=digest)

    def write(value):
        member.write_text(json.dumps(value))
        member.chmod(0o600)

    try:
        assert snapshot(None) is None
        with pytest.raises(contract.DeadlineRefused, match="missing"):
            snapshot()
        write(asdict(approval))
        assert snapshot() == approval
        assert snapshot().remaining_ns() == 30
        with pytest.raises(contract.DeadlineRefused, match="unexpected"):
            snapshot(None)
        with pytest.raises(contract.DeadlineRefused, match="binding"):
            snapshot(digest="0" * 64)
        for other in (replace(approval, allocation_id="wrong-allocation"),
                      replace(approval, expires_ns=101)):
            write(asdict(other))
            with pytest.raises(contract.DeadlineRefused, match="binding"):
                snapshot()
        write({**asdict(approval), "expires_ns": True})
        with pytest.raises(contract.DeadlineRefused, match="invalid"):
            snapshot()
        write(asdict(approval))
        member.chmod(0o640)
        with pytest.raises(contract.DeadlineRefused, match="private"):
            snapshot()
        member.chmod(0o600)
        monkeypatch.setattr(contract, "boot_clock", lambda: (boot, 100))
        with pytest.raises(contract.DeadlineRefused, match="expired"):
            snapshot()
        monkeypatch.setattr(contract, "boot_clock", lambda: ("other-boot", 70))
        with pytest.raises(contract.DeadlineRefused, match="wrong-boot"):
            snapshot()
        target = member.rename(tmp_path / "replacement.json")
        member.symlink_to(target)
        with pytest.raises(contract.DeadlineRefused, match="unreadable"):
            snapshot()
        member.unlink()
        with pytest.raises(contract.DeadlineRefused, match="missing"):
            snapshot()
    finally:
        os.close(directory)


_NATIVE_CALLER = """
import json, os, pathlib, socket, struct, subprocess, sys, time

assert "exec" in sys.argv and "--json" in sys.argv
workspace = sys.argv[sys.argv.index("-C") + 1]
host, profile, thread = [os.environ[key] for key in ("FIXTURE_RUNTIME", "FIXTURE_SEATBELT", "FIXTURE_THREAD")]
host = pathlib.Path(host)
door = pathlib.Path(sys.argv[0]).parent / "coordinator-invoke"
approval_fd = os.environ.get("FIXTURE_CLOSED_APPROVAL_FD")
if approval_fd is not None:
    try:
        os.fstat(int(approval_fd))
    except OSError:
        pass
    else:
        raise RuntimeError("host approval FD reached native caller")
print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
for _ in range(100):
    if any(pathlib.Path(os.environ["COORDINATOR_SETTINGS_HOME"]).rglob("*.native")):
        break
    time.sleep(0.005)
else:
    raise RuntimeError("launcher never published registration observation")
options = ["sandbox-exec", "-p", profile]
probe = subprocess.run([*options, sys.executable, "-c", '''
import errno, os, sys
for path in sys.argv[1:]:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError as exc:
        assert exc.errno in (errno.EPERM, errno.EACCES), (path, exc)
    else:
        os.close(fd)
        raise RuntimeError(f"restricted caller can open {path} for writing")
''', *json.loads(os.environ["FIXTURE_HOST_PATHS"])], cwd=workspace)
assert not probe.returncode
env = dict(os.environ, COORDINATOR_HOST_SUBMIT_SOCKET=str(host / "submit.sock"))
command = [*options, str(door), "engine_ask.submit", "--params-file", ".coordinator-local/em-submit.json"]
with socket.socket(socket.AF_UNIX) as target:
    redirect = host / "redirect.sock"
    target.bind(str(redirect))
    target.listen(1)
    try:
        redirected = subprocess.run(command, cwd=workspace,
                                    env=dict(env, COORDINATOR_HOST_SUBMIT_SOCKET=str(redirect)),
                                    capture_output=True, timeout=2)
        assert redirected.returncode == 1 and not redirected.stdout
        assert b"endpoint unavailable" in redirected.stderr, redirected.stderr
    finally:
        redirect.unlink()
for _ in range(2):
    with socket.socket(socket.AF_UNIX) as notice:
        notice.settimeout(2)
        notice.connect(str(host / "spawn.sock"))
        notice.sendall(b"B")
        assert notice.recv(1) == b"Y"
        with subprocess.Popen(command, cwd=workspace, env=env, stdout=subprocess.PIPE, text=True) as submit:
            notice.sendall(struct.pack("!I", submit.pid))
            assert notice.recv(1) == b"Y"
            output, _ = submit.communicate(timeout=60)
    print(json.dumps({"type": "fixture.submit", "returncode": submit.returncode,
                      "response": json.loads(output)}), flush=True)
"""


@pytest.fixture
def installed_issued_door(tmp_path, monkeypatch, capsysbinary, runtime_base):
    if sys.platform != "darwin":
        pytest.skip("Darwin issued allocation")
    root = Path(__file__).resolve().parents[4]
    content_root, content_present = content_root_and_present()
    if not content_present:
        pytest.skip("no coordinator content root to supply the review roster")
    settings = tmp_path / "relocated-settings"
    package = settings / "native-host-submit-v1"
    generation = package / "build-fixture"
    package.mkdir(mode=0o700, parents=True)
    generation.mkdir()
    (package / "current").symlink_to(generation, target_is_directory=True)
    (generation / "codex-code-mode-host").touch(mode=0o700)
    door = root / "coordinator_core/warm/door"
    subprocess.run(
        ["cc", "-O2", "-std=c11", f'-DPYTHON_BIN="{sys.executable}"', "-o", str(generation / "coordinator-invoke"),
         str(door / "door_posix.c"), str(door / "door_core.c")],
        check=True, capture_output=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    native = generation / "codex"
    native.write_text(f"#!{sys.executable}\n" + _NATIVE_CALLER)
    native.chmod(0o700)
    workspace = tmp_path / "relocated-workspace"
    state = workspace / ".coordinator-local"
    state.mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(workspace)], check=True, timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    allocation = tmp_path / "host-allocation"
    allocation.mkdir(mode=0o700)
    params = {"ask": "Check duplicate Elm records in the isolated fixture", "ask_source": "relayed"}
    canonical = allocation / "request.json"
    canonical.write_text(json.dumps(params))
    (state / "em-submit.json").write_bytes(canonical.read_bytes())
    for name in ("COORDINATOR_SESSION_ID", "CODEX_THREAD_ID", "COORDINATOR_AGENT_ROLE",
                 "COORDINATOR_AGENT_WORKER", "CODEX_SANDBOX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", str(root))
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.syspath_prepend(str(root / "coordinator/bin"))
    from coordinator_core.bash_guards import _heavy_command_class
    from coordinator_core.ops.workflow_fire import backend_preflight
    from coordinator_core.session import host_session_registry
    from coordinator_core.warm import engine_root

    stamp = settings / "engine" / "coordinator_core" / engine_root.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True)
    stamp.write_text("sha:fixture\n")
    monkeypatch.setenv("COORDINATOR_DOOR_ENGINE_ROOT", str(stamp.parents[1]))
    monkeypatch.setattr(engine_root, "current_engine_clone", lambda: stamp.parents[1])

    pointer = settings / "machine-local" / POINTER_NAME
    pointer.parent.mkdir()
    pointer.write_text(content_root + "\n", encoding="utf-8")

    # Native registration events are synthetic. Both launcher and receiver still
    # verify their associated PID and birth against the running native fixture.
    thread = str(uuid.uuid4())
    observation_read = host_session_registry.lookup

    def lookup(sid, *args, **kwargs):
        if sid != thread:
            return observation_read(sid, *args, **kwargs)
        observed, = settings.rglob("*.native")
        info = json.loads(observed.read_text())
        return dict(session_id=sid, role="em", provider="codex", cwd=str(workspace),
                    pid=info["pid"], start_epoch=info["start_epoch"])

    def refuse_worker(*args):
        from types import SimpleNamespace

        return SimpleNamespace(admitted=False, reason="provider-free calibration boundary")

    monkeypatch.setattr(host_session_registry, "lookup", lookup)
    monkeypatch.setattr(_heavy_command_class, "admit_before_spawn_in_process", refuse_worker)
    monkeypatch.setattr(backend_preflight, "preflight", lambda backend: {"status": "ok"})
    launcher = runpy.run_path(str(root / "coordinator/bin/headless-em-launch.py"))["main"]
    runtime = runtime_base.resolve()
    (generation / "socket-directory").write_text(str(runtime))
    profile = (
        "(version 1)(allow default)(deny network*)(deny file-write*)"
        f"(allow file-write* (subpath {json.dumps(str(workspace))}))"
        "(allow system-socket (require-all (socket-domain AF_UNIX) (socket-type SOCK_STREAM)))"
        f"(allow network-outbound (remote unix-socket (literal {json.dumps(str(runtime / 'submit.sock'))})))"
    )
    monkeypatch.setenv("FIXTURE_RUNTIME", str(runtime))
    monkeypatch.setenv("FIXTURE_SEATBELT", profile)
    monkeypatch.setenv("FIXTURE_THREAD", thread)
    monkeypatch.setenv("FIXTURE_HOST_PATHS", json.dumps([
        str(canonical), str(allocation / "issued-deadline.json"), str(allocation / "host-submit.json"),
        str(generation / "coordinator-invoke"), str(generation / "socket-directory"), str(stamp),
        str(runtime / "replacement"),
    ]))

    def launch(approval=None):
        fd = None
        timing = []
        if approval is not None:
            host_record = tmp_path / "host-approval"
            host_record.touch(mode=0o600)
            host_record.write_text(json.dumps(asdict(approval)))
            fd = os.open(host_record, os.O_RDONLY)
            timing = ["--issued-deadline-fd", str(fd)]
            monkeypatch.setenv("FIXTURE_CLOSED_APPROVAL_FD", str(fd))
        code = launcher(["codex", "--cwd", str(workspace), "--issued-submit", str(canonical),
                         *timing, "--", "exec", "--json"])
        if fd is not None:
            with pytest.raises(OSError):
                os.fstat(fd)
        captured = capsysbinary.readouterr()
        events = [json.loads(line) for line in captured.out.splitlines()]
        return code, events, captured.err.decode()

    return launch, allocation, params


def test_installed_issued_door_control_mints_and_reaches_fire_admission(installed_issued_door):
    launch, allocation, _ = installed_issued_door
    code, events, stderr = launch()
    first, replay = [event for event in events if event["type"] == "fixture.submit"]
    result = first["response"]["result"]
    assert "run_id" in result, (code, result, stderr)
    assert "provider-free calibration boundary" in result.get("fire_error", ""), result
    assert replay == first
    assert json.loads((allocation / "host-submit.json").read_bytes())["result"] == result


def test_installed_issued_door_refuses_expired_approval_before_caller(installed_issued_door):
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        IssuedDeadline, boot_clock, request_digest,
    )

    launch, allocation, params = installed_issued_door
    boot, now = boot_clock()
    expired = IssuedDeadline("fixture-allocation", request_digest(params), boot, now - 1)
    member = allocation / "issued-deadline.json"
    member.write_text(json.dumps(asdict(expired)))
    member.chmod(0o600)
    code, events, stderr = launch(expired)
    assert not any(event.get("type") in ("thread.started", "fixture.submit") for event in events), events
    assert code != 0 and ("issued-deadline-expired" in stderr
                          or any(event.get("refused") == "issued-deadline-expired" for event in events))
    assert not (allocation / "host-submit.json").exists()


@pytest.mark.parametrize("member_state", ["valid", "missing", "late"])
def test_issued_door_consumes_approval_at_launch(installed_issued_door, monkeypatch, member_state):
    from contextlib import contextmanager
    from coordinator_core.ops.workflow_fire import issued_deadline as contract
    from coordinator_core.warm import restricted_endpoint

    launch, allocation, params = installed_issued_door
    boot, now = contract.boot_clock()
    approval = contract.IssuedDeadline("fixture-allocation", contract.request_digest(params), boot, now + 5_000_000_000)
    if member_state != "missing":
        member = allocation / "issued-deadline.json"
        member.touch(mode=0o600)
        member.write_text(json.dumps(asdict(approval)))
    if member_state == "late":
        original_listen = restricted_endpoint._listen

        @contextmanager
        def listen(address):
            with original_listen(address) as listener:
                if address.name == "spawn.sock":
                    monkeypatch.setattr(contract, "boot_clock", lambda: (boot, approval.expires_ns))
                yield listener

        monkeypatch.setattr(restricted_endpoint, "_listen", listen)
    code, events, stderr = launch(approval)
    if member_state == "valid":
        assert any(event["type"] == "thread.started" for event in events), (code, stderr)
        assert (allocation / "host-submit.json").is_file()
    else:
        reason = "missing" if member_state == "missing" else "expired"
        assert code != 0 and f"issued-deadline-{reason}" in stderr
        assert events == []
        assert not (allocation / "host-submit.json").exists()


def test_baseline_stop_leaves_unregistered_and_reparented_processes_unresolved(tmp_path):
    import psutil

    from coordinator_core.ops.dispatch_emit.fire_stop import stop_fire
    from coordinator_core.ops.workflow_fire.headless import _spawn_worker
    from coordinator_core.ops.workflow_fire.issued_deadline import QualifiedFire, TerminalWitness

    descendant = """
import socket, sys
with socket.socket(fileno=int(sys.argv[1])) as custody:
    custody.settimeout(2)
    if marker := custody.recv(1):
        custody.sendall(marker)
"""
    driver = """
import socket, subprocess, sys
exit_fd, child_fd = map(int, sys.argv[1:3])
child = subprocess.Popen([sys.executable, "-c", sys.argv[3], str(child_fd)], pass_fds=(child_fd,))
print(child.pid, flush=True)
with socket.socket(fileno=exit_fd) as exit_gate:
    exit_gate.settimeout(2)
    exit_gate.recv(1)
"""
    with ExitStack() as stack:
        exit_gate, exit_read, descendant_probe, descendant_fd = [
            stack.enter_context(channel) for channel in (*socket.socketpair(), *socket.socketpair())
        ]
        exit_gate.settimeout(2)
        descendant_probe.settimeout(2)
        unrelated = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; print(sys.stdin.readline(), end='')"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))
        record = tmp_path / "fire.json"
        argv = [sys.executable, "-c", driver, str(exit_read.fileno()), str(descendant_fd.fileno()),
                descendant, "coordinator_core.ops.workflow_fire.headless", "--record", str(record)]
        spawn = partial(subprocess.Popen, pass_fds=(exit_read.fileno(), descendant_fd.fileno()))
        with _spawn_worker(argv, cwd=tmp_path, env=os.environ, stdout=subprocess.PIPE, popen=spawn) as worker:
            exit_read.close()
            descendant_fd.close()
            assert select.select([worker.stdout], [], [], 2)[0], "driver never published its child"
            child_pid = int(worker.stdout.readline())
            child = psutil.Process(child_pid)
            birth = psutil.Process(worker.pid).create_time()
            assert child.ppid() == worker.pid
            assert stop_fire(record, {})["skipped"] == "record names no driver pid"
            assert worker.poll() is None
            exit_gate.sendall(b"x")
            assert worker.wait(timeout=2) == 0
            assert child.ppid() != worker.pid
            assert stop_fire(record, {"pid": worker.pid, "pid_birth": birth})["skipped"] == "driver not running"
            descendant_probe.sendall(b"x")
            assert descendant_probe.recv(1) == b"x"
            assert unrelated.communicate(b"survived\n", timeout=2)[0] == b"survived\n"
        identity = QualifiedFire("allocation", "run", "a" * 64, "reservation")
        assert not TerminalWitness(identity, "incomplete", "owned descendant still responsive").verified
        assert TerminalWitness(identity, "verified-not-started", "owner proved gate remained closed").verified


def _issued_member(allocation: Path, approval):
    member = allocation / "issued-deadline.json"
    member.write_text(json.dumps(asdict(approval)))
    member.chmod(0o600)
    return member


def test_mint_boundary_post_mint_expiry_and_no_ordinary_downgrade(tmp_path, monkeypatch):
    from coordinator_core.hooks import submit_engine_ask
    from coordinator_core.install.engine_root_for_install import InstallEngineRoot
    from coordinator_core.ops import engine_ask_submit
    from coordinator_core.ops.dispatch_emit import pending_oracle, requirements_ledger, run_token
    from coordinator_core.ops.workflow_fire import authority, headless, issued_deadline as contract, op
    from coordinator_core.ops.workflow_fire.tests.test_headless_published_root import _isolate

    if sys.platform != "darwin":
        pytest.skip("Darwin issued allocation")
    source, _ = _isolate(tmp_path, monkeypatch, InstallEngineRoot("published", tmp_path / "published", None))
    repo = source.parent
    (repo / ".git").mkdir(exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(authority, "caller_principal", lambda *args: authority.Principal("sess-1", "em", {}))
    monkeypatch.setattr(authority, "require_submission_em", lambda *args: None)
    monkeypatch.setattr(authority, "require_fire_authority",
                        lambda *a, **k: authority.Principal("sess-1", "em", {}))

    boot, start_ns = contract.boot_clock()
    now_ns = start_ns
    monkeypatch.setattr(contract, "boot_clock", lambda: (boot, now_ns))

    params = {"ask": "Verify issued mint boundary", "ask_source": "relayed",
              "session_id": "sess-1", "caller": "codex-em", "cwd": str(repo)}
    approval = contract.IssuedDeadline("alloc-mint", contract.request_digest(params), boot, start_ns + 500_000_000)

    real_fdopen = run_token.os.fdopen

    def expire_during_mint(*args, **kwargs):
        nonlocal now_ns
        now_ns = approval.expires_ns
        return real_fdopen(*args, **kwargs)

    with monkeypatch.context() as paused:
        paused.setattr(run_token.os, "fdopen", expire_during_mint)
        with contract.bind_issued_deadline(approval):
            with pytest.raises(contract.DeadlineRefused, match="expired"):
                run_token.mint(repo, "ask-20261204T120000-aa11bb", "scratch/warp/ask-20261204T120000-aa11bb.workflow.mjs",
                               session_id="sess-1")
    assert list(run_token.live_records(repo)) == []

    now_ns = start_ns
    script_rel = "scratch/warp/ask-20261204T120001-cc22dd.workflow.mjs"
    script_file = repo / script_rel
    script_file.parent.mkdir(parents=True, exist_ok=True)
    script_file.write_text("export const meta={};\nreturn {ok:true};\n", encoding="utf-8")

    def fake_eval(payload):
        nonlocal now_ns
        tok = run_token.mint(repo, "ask-20261204T120001-cc22dd", script_rel, session_id="sess-1")
        # The real emit binds the authenticated route to the run it mints.
        requirements_ledger.bind_verified_route(
            repo, "ask-20261204T120001-cc22dd", {"version": 1, "session_id": "sess-1", "provider": "codex"})
        now_ns = approval.expires_ns
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": str(script_file), "args": {"runToken": tok}},
                "permissionDecisionReason": "Submitted to the engine as run ask-20261204T120001-cc22dd.",
                "additionalContext": "Submitted to the engine as run ask-20261204T120001-cc22dd.",
            }
        }

    monkeypatch.setattr(submit_engine_ask, "evaluate", fake_eval)
    # Submit identity comes from the caller's environment, never from the claimed params.
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "sess-1")
    with contract.bind_issued_deadline(approval):
        post_mint = engine_ask_submit._engine_ask_submit(dict(params), repo)
    assert post_mint["run_id"] == "ask-20261204T120001-cc22dd"
    assert post_mint["fire_state"] == "refused"
    assert post_mint["fire"]["refused"] == "issued-deadline-expired"
    assert post_mint["fire"]["execution_started"] is False
    assert contract.issued_run_binding(repo, run_id="ask-20261204T120001-cc22dd") == approval

    for retry_kwargs in (
        {"script_path": str(script_file), "backend": "codex", "executor": "headless"},
        {"script_path": str(script_file), "backend": "codex", "executor": "headless", "refire": True},
    ):
        with pytest.raises(contract.DeadlineRefused):
            op._workflow_fire(retry_kwargs, repo)
    with pytest.raises(contract.DeadlineRefused, match="invalid-fire-binding"):
        op._workflow_fire({"script_path": str(script_file), "backend": "claude", "executor": "claude"}, repo)

    sizing = repo / "state/sizings/2026-12/s.yaml"
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text("deliverable_id: dlv-1\n", encoding="utf-8")
    pred = repo / "state/warp/ask-20261204T110000-000001/halted.json"
    pred.parent.mkdir(parents=True, exist_ok=True)
    pred.write_text(json.dumps({"status": "landed", "sha": "b" * 40}), encoding="utf-8")
    event = {"repo": str(repo.resolve()), "delivery_id": "dlv-1",
             "clearing_witness": {"kind": "run_landed", "ref": "ask-20261204T110000-000001", "sha": "b" * 40}}
    assert pending_oracle.spool_refire(repo, "ask-20261204T120001-cc22dd", "state/sizings/2026-12/s.yaml", 1,
                                       recovery_event=event) is False


def test_preflight_refusal_with_notify_target_is_returned_not_raised(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import authority, backend_preflight, headless, op

    root = tmp_path.resolve()
    (root / ".git").mkdir()
    script = root / "plain.workflow.mjs"
    script.write_text("export const meta={};\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(authority, "require_fire_authority",
                        lambda *a, **k: authority.Principal("sess1", "em", {}))
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: root)
    monkeypatch.setattr(backend_preflight, "preflight", lambda backend: {"refused": "backend-unavailable"})
    params = {"script_path": str(script), "backend": "codex", "executor": "headless", "notify_to": "peer"}

    assert op._workflow_fire(params, root) == {"refused": "backend-unavailable", "backend_family": "codex"}


def test_queued_issued_submit_drains_with_exact_bound_or_withdraws_when_expired(tmp_path, monkeypatch):
    import asyncio
    from coordinator_core.ask_spool import drain, record
    from coordinator_core.ipc import dispatch_message
    from coordinator_core.ops.dispatch_emit import blocker_check, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.workflow_fire import (
        authority, backend_preflight, fire as fire_reg, headless, issued_deadline as contract,
    )
    from coordinator_core.warm.server import _run_ask_spool_drain

    if sys.platform != "darwin":
        pytest.skip("Darwin issued allocation")
    root = tmp_path.resolve()
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")  # the drain parks a non-checkout
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: root)
    monkeypatch.setattr(backend_preflight, "preflight", lambda backend: {})  # no provider CLI is probed
    monkeypatch.setattr(fire_reg, "_LIVENESS_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(authority, "caller_principal", lambda *args: authority.Principal("sess1", "em", {}))
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "sess1")

    launches = []

    class StubWorker:
        pid = os.getpid()

        def poll(self):
            path = launches[-1]
            rec = fire_reg._read_record(path)
            fire_reg._write_record(path, {**rec, "execution_started": True, "state": "exited", "exit_code": 0})
            return 0

    monkeypatch.setattr(headless, "_spawn_worker", lambda cmd, **kw: launches.append(Path(cmd[-1])) or StubWorker())

    blocker = "ask-20261204T090000-aaaaaa"
    bscript = root / RUN_DIR_ROOT / f"{blocker}.workflow.mjs"
    bscript.parent.mkdir(parents=True, exist_ok=True)
    bscript.write_text("// blocker", encoding="utf-8")
    run_token.mint(root, blocker, str(bscript), session_id="other")

    boot, start_ns = contract.boot_clock()
    now_ns = start_ns
    monkeypatch.setattr(contract, "boot_clock", lambda: (boot, now_ns))

    def submit_queued(alloc_id: str, ask_text: str, ttl_ns: int):
        bound = contract.IssuedDeadline(alloc_id, contract.request_digest({"ask": ask_text}), boot, now_ns + ttl_ns)
        with contract.bind_issued_deadline(bound):
            reply = asyncio.run(dispatch_message({
                "jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit",
                "params": {"ask": ask_text, "ask_source": "pm", "session_id": "sess1",
                           "caller": "codex-em", "cwd": str(root), "after_run": {"run_id": blocker}},
                "_origin_worktree": str(root),
            }))["result"]
        return bound, reply

    expired_bound, expired_q = submit_queued("alloc-expired", "First queued ask that expires", 10_000_000)
    valid_bound, valid_q = submit_queued("alloc-valid", "Second queued ask that drains in window", 5_000_000_000)
    assert expired_q["queued"] is True and valid_q["queued"] is True
    assert expired_q["spool_id"] != valid_q["spool_id"]

    now_ns = expired_bound.expires_ns
    run_token.consume(root, blocker)
    assert blocker_check.evaluate(root, {"kind": "run_end", "ref": blocker}).cleared
    _run_ask_spool_drain(root)

    expired_hdr, _ = record.read_entry(record.entry_path(str(root), expired_q["spool_id"], record.WITHDRAWN_SUFFIX))
    assert "issued-deadline-expired" in expired_hdr["withdraw_reason"]
    assert len(launches) == 1
    launched_rec = fire_reg._read_record(launches[0])
    assert launched_rec["issued_deadline"] == asdict(valid_bound)
    assert launched_rec["qualified_fire"]["allocation_id"] == "alloc-valid"


def test_installed_door_custodian_reconciles_registration_gap_reparented_descendant_and_blocked_finalizer(
    installed_issued_door, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    import psutil
    import time

    from coordinator_core.bash_guards import _heavy_command_class
    from coordinator_core.install.engine_root_for_install import InstallEngineRoot
    from coordinator_core.ops.workflow_fire import fire, headless, issued_deadline as contract
    from coordinator_core.ops.workflow_fire.tests.test_headless_published_root import _isolate

    if sys.platform != "darwin":
        pytest.skip("Darwin issued allocation")
    launch, allocation, params = installed_issued_door
    real_root = Path(__file__).resolve().parents[4]
    monkeypatch.setattr(_heavy_command_class, "admit_before_spawn_in_process",
                        lambda *a: SimpleNamespace(admitted=True))
    monkeypatch.setattr(headless, "_worker_engine_root", lambda: real_root)

    # Cutoffs that setup work must beat; a loaded host needs seconds to reach each one.
    cutoff_ns = 8_000_000_000
    witness_grace_s = cutoff_ns / 1_000_000_000 + 10.0

    # 1. End-to-end installed issued door launch -> real custodian -> early caller exit -> cutoff witness + replay
    boot, now = contract.boot_clock()
    approval = contract.IssuedDeadline("alloc-e2e-live", contract.request_digest(params), boot, now + cutoff_ns)
    _issued_member(allocation, approval)
    code, events, stderr = launch(approval)
    first, replay = [e for e in events if e["type"] == "fixture.submit"]
    res = first["response"]["result"]
    assert code in (0, 3) and res.get("run_id") and res.get("fire_id"), (code, res, stderr)
    assert replay == first
    fire_dir = fire._registry_dir(str(allocation.parent / "relocated-workspace"))
    fire_rec_path = fire._record_path(fire_dir, res["fire_id"])
    saved_fire = fire._read_record(fire_rec_path)
    assert saved_fire["issued_deadline"] == asdict(approval)
    assert saved_fire["qualified_fire"] == {
        "allocation_id": "alloc-e2e-live",
        "run_id": res["run_id"],
        "script_sha256": res["sha256"],
        "fire_id": res["fire_id"],
    }
    wait_live = time.monotonic() + witness_grace_s
    live_witness = None
    while time.monotonic() < wait_live:
        live_witness = contract.read_terminal_witness(Path(saved_fire["artifact_dir"]))
        if live_witness is not None:
            break
        time.sleep(0.01)
    assert live_witness is not None and live_witness.verified
    assert live_witness.fire == contract.QualifiedFire(**saved_fire["qualified_fire"])

    # 2. Pre-gate registration-gap interruption -> verified-not-started & unrelated survivor unharmed
    iso_dir = tmp_path / "custody-trials"
    iso_dir.mkdir()
    real_build_env = fire.build_fire_env
    real_which = headless.shutil.which
    source, registry = _isolate(iso_dir, monkeypatch, InstallEngineRoot("published", real_root, None))
    monkeypatch.setattr(fire, "build_fire_env", real_build_env)
    monkeypatch.setattr(headless.shutil, "which", real_which)
    (source.parent / ".git").mkdir(exist_ok=True)
    with ExitStack() as stack:
        unrelated = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; print(sys.stdin.readline(), end='', flush=True)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ))

        boot, now = contract.boot_clock()
        gap_bound = contract.IssuedDeadline("alloc-gap", "b" * 64, boot, now + cutoff_ns)
        gap_script = source.parent / "scratch/warp/ask-20261204T120010-gap001.workflow.mjs"
        gap_script.parent.mkdir(parents=True, exist_ok=True)
        gap_effect = iso_dir / "gap-late-effect"
        gap_script.write_text(
            "export const meta={};\n"
            "const { writeFileSync } = await import('node:fs');\n"
            f"writeFileSync({json.dumps(str(gap_effect))}, 'ran');\n"
            "return {ok:true};\n",
            encoding="utf-8",
        )
        orig_write = fire._write_record
        interrupted_artifacts = []

        def interrupt_before_pid_publish(path, rec):
            out = orig_write(path, rec)
            if rec.get("pid") and rec.get("run_id") == "ask-20261204T120010-gap001":
                interrupted_artifacts.append((path, Path(rec["artifact_dir"])))
                raise RuntimeError("simulated caller death before start gate")
            return out

        with monkeypatch.context() as gap_ctx:
            gap_ctx.setattr(fire, "_write_record", interrupt_before_pid_publish)
            with pytest.raises(RuntimeError, match="simulated caller death"):
                headless.start(str(gap_script), cwd=str(source.parent), run_id="ask-20261204T120010-gap001",
                               issued_deadline=gap_bound)
        gap_rec_path, gap_art = interrupted_artifacts[0]
        deadline_wait = time.monotonic() + witness_grace_s
        witness = None
        while time.monotonic() < deadline_wait:
            witness = contract.read_terminal_witness(gap_art)
            if witness is not None:
                break
            time.sleep(0.01)
        assert witness is not None and witness.outcome == "verified-not-started"
        assert not gap_effect.exists()

        # 3. Running workflow spawning a descendant + early outer return across cutoff -> verified-gone, zero post-cutoff effect
        desc_pid_file = iso_dir / "descendant.pid"
        desc_late_file = iso_dir / "descendant.late"
        desc_script = source.parent / "scratch/warp/ask-20261204T120011-desc01.workflow.mjs"
        py_code = (
            f"import os, pathlib, time; "
            f"pathlib.Path({json.dumps(str(desc_pid_file))}).write_text(str(os.getpid())); "
            f"time.sleep(60); "
            f"pathlib.Path({json.dumps(str(desc_late_file))}).write_text('late')"
        )
        desc_script.write_text(
            "export const meta={};\n"
            "const { spawn } = await import('node:child_process');\n"
            f"const child = spawn({json.dumps(sys.executable)}, ['-c', {json.dumps(py_code)}], {{stdio: 'ignore'}});\n"
            "await new Promise(r => setTimeout(r, 60000));\n"
            "return {ok: true};\n",
            encoding="utf-8",
        )
        boot, now = contract.boot_clock()
        desc_bound = contract.IssuedDeadline("alloc-desc", "c" * 64, boot, now + cutoff_ns)
        desc_rec = headless.start(str(desc_script), cwd=str(source.parent), run_id="ask-20261204T120011-desc01",
                                  issued_deadline=desc_bound)
        desc_art = Path(desc_rec["artifact_dir"])
        wait_pid = time.monotonic() + witness_grace_s
        while not desc_pid_file.exists() and time.monotonic() < wait_pid:
            time.sleep(0.01)
        assert desc_pid_file.exists(), (desc_art / "runtime.stderr").read_text(errors="replace") if (desc_art / "runtime.stderr").exists() else ""
        spawned_desc_pid = int(desc_pid_file.read_text())

        wait_witness = time.monotonic() + witness_grace_s
        desc_witness = None
        while time.monotonic() < wait_witness:
            desc_witness = contract.read_terminal_witness(desc_art)
            if desc_witness is not None:
                break
            time.sleep(0.01)
        assert desc_witness is not None and desc_witness.outcome == "verified-gone"
        assert not psutil.pid_exists(spawned_desc_pid)
        assert not desc_late_file.exists()

        # 4. Blocked finalizer across cutoff + owner authority over terminal record
        fin_late_file = iso_dir / "finalizer.late"
        fin_script = source.parent / "scratch/warp/ask-20261204T120012-fin001.workflow.mjs"
        fin_script.write_text(
            "export const meta={};\n"
            "return {next_action: {op: 'dispatch.land_run', params: {run_id: 'ask-20261204T120012-fin001'}}};\n",
            encoding="utf-8",
        )
        boot, now = contract.boot_clock()
        fin_bound = contract.IssuedDeadline("alloc-fin", "d" * 64, boot, now + cutoff_ns)
        fin_art = registry / "headless" / "fin-trial"
        fin_art.mkdir(parents=True)
        (fin_art / "start").touch()
        fin_rec_path = registry / "fin-trial.json"
        fin_sha = __import__("hashlib").sha256(fin_script.read_bytes()).hexdigest()
        fin_qf = contract.QualifiedFire("alloc-fin", "ask-20261204T120012-fin001", fin_sha, "fin-trial")
        fin_rec_path.write_text(json.dumps({
            "fire_id": "fin-trial", "run_id": "ask-20261204T120012-fin001",
            "script_path": str(fin_script), "script_sha256": fin_sha,
            "repo_root": str(source.parent), "artifact_dir": str(fin_art),
            "backend": "codex", "journal_path": str(fin_art / "journal.jsonl"),
            "timeout_s": 5, "issued_deadline": asdict(fin_bound),
            "qualified_fire": asdict(fin_qf),
        }), encoding="utf-8")

        def blocking_finalizer(result, script_p, repo_p):
            rem = fin_bound.remaining_s()
            time.sleep(rem + 0.15)
            fin_late_file.write_text("late-finalizer")
            return {"committed": True, "sha": "f" * 40}

        fin_outcome = headless.execute(fin_rec_path, terminal_runner=blocking_finalizer)
        assert fin_outcome["exit_code"] == 1
        assert "issued-deadline-expired" in fin_outcome.get("error", "")

        # Owner authority: once terminal_witness is stamped on exited record, stale driver checkpoint cannot overwrite it
        contract._stamp_reconciled_record(
            fin_rec_path,
            contract.TerminalWitness(fin_qf, "verified-gone", "owner reconciled after finalizer cutoff"),
        )
        stale_copy = {"fire_id": "fin-trial", "state": "running", "outcome": "clean", "exit_code": 0}
        headless._save_record(fin_rec_path, stale_copy)
        persisted = json.loads(fin_rec_path.read_bytes())
        assert persisted["state"] == "exited" and persisted["terminal_witness"]["outcome"] == "verified-gone"

        # 5. Ordinary non-issued start preserves DEFAULT_TIMEOUT_S and spawns no custodian
        ord_script = source.parent / "scratch/warp/ordinary.workflow.mjs"
        ord_script.write_text("export const meta={};\nreturn {ok:true};\n", encoding="utf-8")
        ord_rec = headless.start(str(ord_script), cwd=str(source.parent))
        assert ord_rec["timeout_s"] == headless.DEFAULT_TIMEOUT_S
        assert "issued_deadline" not in ord_rec
        assert not (Path(ord_rec["artifact_dir"]) / "custody-owner.json").exists()

        unrelated.stdin.write("still-alive\n")
        unrelated.stdin.flush()
        assert unrelated.stdout.readline() == "still-alive\n"
        unrelated.stdin.close()
        assert unrelated.wait(timeout=2) == 0
