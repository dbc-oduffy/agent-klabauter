"""scripts/test_rag_ue_retrieval_install.py — the UE retrieval worker and its cloud_setup wiring.

Hermetic: no corpus is fetched and nothing is written outside `tmp_path`; the lock and
termination tests spawn only processes of their own. The addon's commands are stubbed at `ue._run_step`, and `scripts/conftest.py`
fails any arm that reaches a real one.

Run: python3 -m pytest scripts/test_rag_ue_retrieval_install.py -q
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent


@pytest.fixture()
def ue(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "_rag_ue_retrieval_install_under_test", _SCRIPTS / "rag_ue_retrieval_install.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATUS_PATH", tmp_path / "ue-readiness.json")
    monkeypatch.setattr(module, "LOG_PATH", tmp_path / "ue-install.log")
    monkeypatch.setattr(module, "LOCK_PATH", tmp_path / "ue-install.lock")
    monkeypatch.setattr(module.worker, "STATUS_PATH", tmp_path / "index-readiness.json")
    monkeypatch.setattr(module.cloud_setup, "RETRIEVAL_ENV_LOCK", tmp_path / "interpreter.lock")
    monkeypatch.delenv(module.ENGINE_VERSION_ENV, raising=False)
    monkeypatch.setattr(module.cloud_setup, "_claude_home", lambda: tmp_path / "claude-home" / ".claude")
    module.resolve_engine_version = module.engine_version
    module.started_from_a_test = module._started_from_a_test
    monkeypatch.setattr(module, "engine_version", lambda _root: "9.9")
    monkeypatch.setattr(module, "_started_from_a_test", lambda: False)
    monkeypatch.setattr(module, "_exit_on_terminate", lambda: None)
    return module


@pytest.fixture()
def addon(ue, tmp_path) -> Path:
    root = tmp_path / "mounts" / ue.cloud_setup.RETRIEVAL_UE_ADDON_SLUG
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture()
def on_cloud(ue, addon, monkeypatch):
    """`main` on a cloud host whose only checkout is the addon."""
    monkeypatch.setattr(ue.cloud_setup, "host_precondition_met", lambda: (True, "ok"))
    monkeypatch.setattr(ue.cloud_setup, "locate_existing_checkout", lambda name: addon)
    return addon


def _names(steps: list[dict]) -> list[str]:
    return [step["name"] for step in steps]


def _engine_status(ue, state: str = "served", **overrides) -> str:
    """The serving probe's output: `served`, `unmounted` (daemon up, nothing mounted), `warming` or `down`."""
    if state == "down":
        return "x.McpProtocolError: connection failure on /mcp\n"
    if state == "warming":
        return ue._STATUS_MARK + json.dumps({"verdict": "warming", "data": {}, "hint": "daemon is booting"}) + "\n"
    served = state == "served"
    return ue._STATUS_MARK + json.dumps({
        ue.STRUCTURAL_SERVED_FIELD: served,
        "engine_queryable": False,
        "bands": [
            {"band_name": "unreal_9.9_runtime", "collection_loaded": False, "error": "structural_only"},
            {"band_name": ue.DOCS_BAND, "collection_loaded": served},
        ],
        **overrides,
    }) + "\n"


def _stub_steps(ue, monkeypatch, exit_codes: dict | None = None, serving=("served",), outputs: dict | None = None):
    """Stub every step. `serving` is the daemon state per call; its last entry repeats."""
    ran: list[str] = []
    answers = list(serving)

    def _run_step(step, addon_root, log):
        name = step["name"]
        ran.append(name)
        if name == "serving":
            return 0, _engine_status(ue, answers.pop(0) if len(answers) > 1 else answers[0])
        code = (exit_codes or {}).get(name, 0)
        return (code.pop(0) if isinstance(code, list) else code), (outputs or {}).get(name, "")

    monkeypatch.setattr(ue, "_run_step", _run_step)
    return ran


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def test_plan_runs_the_addons_own_commands_in_order(ue, addon, tmp_path):
    host = tmp_path / "host"
    steps = ue.plan(str(addon), str(host), "9.9")

    assert _names(steps) == ["reach", "structural", "docs", "restart", "serving"]
    by_name = {step["name"]: step for step in steps}
    assert by_name["structural"]["argv"] == [
        ue.sys.executable, f"{ue.ADDON_PACKAGE}_scripts/agent-consumer-install.py",
        "--engine-version", "9.9", "--structural-only",
    ]
    assert by_name["docs"]["argv"] == [
        ue.sys.executable, "-m", f"{ue.ADDON_PACKAGE}_scripts.ops.corpus.download",
        "--engine-version", "9.9", "--docs-tag", "latest",
    ]
    assert by_name["reach"]["argv"] == [*by_name["docs"]["argv"], "--dry-run"]
    assert by_name["restart"]["argv"][1:3] == [
        str(host / f"{ue.cloud_setup.RETRIEVAL_MODULE_PREFIX}_cli.py"), "session-restart",
    ]
    assert by_name["serving"]["argv"] == [ue.sys.executable, "-c", ue.serving_probe_source()]
    compile(ue.serving_probe_source(), "probe", "exec")


@pytest.mark.parametrize(("listed", "called"), (
    (("engine_domain_status", "status"), "engine_domain_status"),
    (("search", "status"), "status"),
    (("search",), "engine_domain_status"),
))
def test_serving_probe_calls_the_status_tool_the_server_lists(ue, monkeypatch, capsys, listed, called):
    calls = []
    client = types.ModuleType("client")
    client.mcp_list_tools = lambda port: {"tools": [{"name": name} for name in listed]}
    client.mcp_call_tool = lambda port, name, arguments=None: calls.append((port, name, arguments)) or {"ok": True}
    client._resolve_http_port = lambda ctx: 8767
    client._make_daemon_ctx = lambda root: None
    for name in ("", ".doctor_probes", ".doctor_probes._host_mcp", ".doctor_probes._shared", ".verify_live"):
        monkeypatch.setitem(sys.modules, ue.ADDON_PACKAGE + name, client)
    exec(ue.serving_probe_source(), {})
    assert calls == [(8767, called, {})]
    assert capsys.readouterr().out == ue._STATUS_MARK + '{"ok": true}\n'


def test_plan_never_downloads_by_hand(ue, addon, tmp_path):
    for step in ue.plan(str(addon), str(tmp_path / "host"), "9.9"):
        argv = step["argv"]
        assert argv[0] == ue.sys.executable
        assert not any(token in " ".join(argv) for token in ("http://", "https://", "curl", "wget", "gh "))


def test_plan_repeats_no_step_of_the_host_installer(ue, addon, tmp_path):
    steps = ue.plan(str(addon), str(tmp_path / "host"), "9.9")

    assert "preinstall" not in _names(steps)
    assert not [step for step in steps if {"chain-preinstall", "--cloud"} & set(step["argv"])]


def test_plan_names_what_it_cannot_build(ue, tmp_path):
    bare = tmp_path / "bare-addon"
    bare.mkdir()

    steps = {step["name"]: step for step in ue.plan(str(bare), None, None)}

    assert ue.ENGINE_VERSION_ENV in steps["structural"]["error"]
    assert ue.ENGINE_VERSION_ENV in steps["docs"]["error"]
    assert "restart its daemon by hand" in steps["restart"]["error"]
    assert "argv" in steps["serving"]


def test_engine_version_is_the_addons_or_the_override(ue, monkeypatch):
    assert ue.parse_engine_version("warning\nENGINE_VERSION=5.8\n") == "5.8"
    assert ue.parse_engine_version("5.8\n") is None
    assert f"from {ue.ADDON_PACKAGE}_scripts.ops.install.wrappers import" in ue.engine_version_probe_source()
    monkeypatch.setenv(ue.ENGINE_VERSION_ENV, " 7.7 ")
    monkeypatch.setattr(ue.subprocess, "run", lambda *a, **k: pytest.fail("probed the addon"))
    assert ue.resolve_engine_version("unused") == "7.7"


# ---------------------------------------------------------------------------
# A run: what ready rests on
# ---------------------------------------------------------------------------


def test_a_daemon_that_does_not_serve_the_addon_is_restarted_then_proven(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch, serving=("unmounted", "served"))

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert ran == ["reach", "structural", "docs", "serving", "restart", "serving"]
    assert status["steps"]["restart"]["state"] == "ready"
    assert status["steps"]["restart"]["because"] == "the running daemon has no engine structural index mounted"
    assert status["verdict"] == "ready"
    assert status["degraded"] is False
    assert status["failed_steps"] == []
    assert ue.read_status()["verdict"] == "ready"


def test_a_daemon_that_already_serves_the_addon_is_not_restarted(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch)

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert "restart" not in ran
    assert status["steps"]["restart"] == {
        **status["steps"]["restart"], "state": "ready", "skipped": "the running daemon already serves the install",
    }
    assert status["verdict"] == "ready"


_HOST_CLI_REFUSAL = """Traceback (most recent call last):
  File "/host/cli.py", line 122, in <module>
    import boot
  File "/host/cotenant_check.py", line 229, in check_cotenant
    raise CotenantConflict(mismatches)
cotenant_check.CotenantConflict: Daemon interpreter has co-tenant package conflicts:
  - urllib3 2.7.0 violates >=2.8.0 (declared by pyproject.toml)
Reinstall the co-tenant honouring `-c daemon-constraints.txt`, or restore the named packages.
"""


def test_a_failed_restart_is_diagnosed_and_serving_still_decides(ue, addon, tmp_path, monkeypatch):
    _stub_steps(
        ue, monkeypatch, {"restart": 1}, serving=("unmounted", "served"), outputs={"restart": _HOST_CLI_REFUSAL}
    )

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    restart = status["steps"]["restart"]
    assert restart["state"] == "failed" and restart["rc"] == 1
    assert "CotenantConflict" in restart["reason"]
    assert "urllib3 2.7.0 violates >=2.8.0" in restart["reason"]
    assert status["verdict"] == "ready"
    assert status["degraded"] is True
    assert status["failed_steps"] == ["restart"]
    assert not status.get("not_served")


def test_a_daemon_that_never_serves_the_addon_is_not_ready(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch, {"restart": 1}, serving=("down",), outputs={"restart": _HOST_CLI_REFUSAL})
    waits: list[float] = []

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=waits.append)

    assert ran.count("serving") == 1 + ue.SERVING_ATTEMPTS
    assert waits == [ue.worker.BUNDLE_PULL_RETRY_S] * (ue.SERVING_ATTEMPTS - 1)
    assert status["steps"]["structural"]["state"] == "ready"
    assert status["steps"]["serving"]["state"] == "failed"
    assert status["steps"]["serving"]["reason"].startswith("the daemon gave no engine status")
    assert status["verdict"] == "not_ready"
    assert status["degraded"] is False
    assert ue.main(["--status"]) == 1


def test_a_failed_install_is_not_ready_whatever_the_daemon_serves(ue, addon, tmp_path, monkeypatch):
    output = "[Phase 6] download-engine-corpus: ran\n[setup] VERDICT: FAILED at Phase 6 (download), exit 1 -- remedy: x\n"
    ran = _stub_steps(ue, monkeypatch, {"structural": 1}, outputs={"structural": output})

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert ran[:3] == ["reach", "structural", "docs"]
    assert status["steps"]["structural"]["state"] == "failed"
    assert status["steps"]["structural"]["reason"].startswith("[setup] VERDICT: FAILED at Phase 6")
    assert status["steps"]["docs"]["state"] == "ready"
    assert status["verdict"] == "not_ready"
    assert status["failed_steps"] == ["structural"]


def test_nothing_landed_means_no_restart(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch, {"structural": 1, "docs": 10}, serving=("unmounted",))

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert "restart" not in ran
    assert status["steps"]["restart"]["state"] == "failed"
    assert status["verdict"] == "not_ready"


def test_reach_is_retried_until_the_release_answers(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch, {"reach": [10, 10, 0]})
    waits: list[float] = []

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=waits.append)

    assert ran.count("reach") == 3
    assert waits == [ue.worker.BUNDLE_PULL_RETRY_S] * 2
    assert status["steps"]["reach"]["state"] == "ready"


def test_restart_waits_for_an_indexing_run(ue, monkeypatch):
    answers = iter([{"verdict": "indexing"}, {"verdict": "indexing"}, {"verdict": "ready"}])
    monkeypatch.setattr(ue.worker, "read_status", lambda: next(answers))
    waits: list[float] = []

    ue._wait_for_indexing(waits.append, clock=lambda: 0.0)

    assert waits == [ue.RESTART_POLL_S] * 2


def test_a_run_waits_for_a_host_install_left_in_the_background(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch)
    alive = [True, True, False]
    monkeypatch.setattr(ue.cloud_setup, "_pid_alive", lambda pid: pid == 777 and alive.pop(0))
    ue.write_status({"steps": {}, "after_pid": 777, "needed_because": ["a mounted game"]})
    waits: list[float] = []

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=waits.append)

    assert waits == [ue.RESTART_POLL_S]
    assert "waited_for_host_install_s" in status
    assert ran[0] == "reach"
    assert status["needed_because"] == ["a mounted game"]


# ---------------------------------------------------------------------------
# What a failed step and the addon's live report say
# ---------------------------------------------------------------------------


def test_the_reason_is_the_line_that_says_why():
    spec = importlib.util.spec_from_file_location("_ue_reason", _SCRIPTS / "rag_ue_retrieval_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.failure_reason(_HOST_CLI_REFUSAL) == (
        "cotenant_check.CotenantConflict: Daemon interpreter has co-tenant package conflicts: "
        "- urllib3 2.7.0 violates >=2.8.0 (declared by pyproject.toml)"
    )
    assert module.failure_reason("step one\nstep two\n") == "step two"
    assert module.failure_reason("") == "the step wrote no output"


def test_serving_needs_the_structural_index_and_docs_band_not_vectors(ue):
    assert ue.serving_problem(_engine_status(ue)) is None
    assert ue.serving_problem("warning line\n" + _engine_status(ue)) is None
    assert ue.serving_problem(_engine_status(ue, "warming")) == "the daemon answered warming: daemon is booting"
    assert "no engine structural index" in ue.serving_problem(_engine_status(ue, "unmounted"))
    assert ue.serving_problem(_engine_status(ue, bands=[])) == "the running daemon does not serve the ue_docs band"
    assert "connection failure" in ue.serving_problem(_engine_status(ue, "down"))


def test_a_step_returns_the_output_it_wrote_to_the_log(ue, addon, monkeypatch):
    def _run_tree(argv, log, **kwargs):
        log.write(b"this step's line\nERROR: it broke\n")
        return 3

    monkeypatch.setattr(ue.worker, "run_tree", _run_tree)
    ue.LOG_PATH.write_bytes(b"an earlier run's output\n")

    with open(ue.LOG_PATH, "ab") as log:
        rc, output = ue._run_step({"name": "docs", "argv": ["tool", "--flag"]}, str(addon), log)

    assert rc == 3
    assert output == "this step's line\nERROR: it broke\n"
    assert ue.LOG_PATH.read_bytes().startswith(b"an earlier run's output\n\n$ tool --flag\n")


def test_a_long_step_keeps_the_end_of_its_output_where_the_reason_is(ue, addon, monkeypatch):
    def _run_tree(argv, log, **kwargs):
        log.write(b"progress\n" * 64 + b"ERROR: it broke\n")
        return 3

    monkeypatch.setattr(ue.worker, "run_tree", _run_tree)
    monkeypatch.setattr(ue, "_STEP_OUTPUT_MAX_BYTES", 64)

    with open(ue.LOG_PATH, "ab") as log:
        _rc, output = ue._run_step({"name": "docs", "argv": ["tool"]}, str(addon), log)

    assert len(output) == 64
    assert ue.failure_reason(output) == "ERROR: it broke"


def test_run_installs_from_an_addon_only_the_mounts_name(ue, on_cloud, monkeypatch, capsys):
    addon_key = ue.cloud_setup.MACHINE_LOCAL_REPO_KEYS[ue.cloud_setup.RETRIEVAL_UE_ADDON_SLUG]
    monkeypatch.setattr(ue.cloud_setup, "mounted_sibling_checkouts", lambda: {addon_key: on_cloud})
    monkeypatch.setattr(ue.cloud_setup, "locate_existing_checkout", lambda _name: None)

    assert ue.main(["--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["cwd"] == str(on_cloud)


# ---------------------------------------------------------------------------
# One run at a time
# ---------------------------------------------------------------------------


def test_two_concurrent_starts_run_exactly_once(ue, on_cloud, monkeypatch, capsys):
    entered, release = threading.Event(), threading.Event()
    runs: list[int] = []

    def _run(addon_root, rag_root, **kwargs):
        runs.append(threading.get_ident())
        entered.set()
        assert release.wait(10)
        return {"verdict": "ready"}

    monkeypatch.setattr(ue, "run", _run)
    results: dict = {}
    first = threading.Thread(target=lambda: results.__setitem__("first", ue.main(["--run"])))
    first.start()
    assert entered.wait(10)

    results["second"] = ue.main(["--run"])
    held_during_the_first_run = ue.lock_holder() is not None
    release.set()
    first.join(10)

    assert results == {"first": 0, "second": 2}
    assert len(runs) == 1
    assert held_during_the_first_run
    assert ue.lock_holder() is None
    assert "a run is in flight" in capsys.readouterr().err


def test_starts_that_race_for_the_lock_admit_exactly_one(ue):
    gate = threading.Barrier(8)
    admitted: list[int | None] = []

    def _start():
        gate.wait(10)
        admitted.append(ue.acquire_lock())

    threads = [threading.Thread(target=_start) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    won = [fd for fd in admitted if fd is not None]
    assert len(admitted) == 8 and len(won) == 1
    ue.cloud_setup.release_file_lock(won[0])
    assert ue.lock_holder() is None


def test_a_refused_start_changes_nothing(ue, on_cloud, monkeypatch):
    held = ue.acquire_lock()
    ue.write_status({"steps": {"structural": {"state": "running"}}, "pid": 4242})
    before = ue.STATUS_PATH.read_bytes()
    monkeypatch.setattr(ue, "run", lambda *a, **k: pytest.fail("ran beside a live run"))

    assert ue.main(["--run"]) == 2

    assert ue.STATUS_PATH.read_bytes() == before
    assert ue.lock_holder() == 4242
    assert not ue.LOG_PATH.exists()
    ue.cloud_setup.release_file_lock(held)


def test_a_dead_runs_pid_reused_by_a_live_process_blocks_nothing(ue, on_cloud, monkeypatch, capsys):
    reused = os.getppid()
    ue.LOCK_PATH.write_text(str(reused), encoding="utf-8")
    ue.write_status({"pid": reused, "steps": {"docs": {"state": "running"}}})

    assert ue.main(["--status"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "interrupted"
    monkeypatch.setattr(ue, "run", lambda *a, **k: {"verdict": "ready"})
    assert ue.main(["--run"]) == 0


_HOLDER = """
import sys, time
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import cloud_setup
from pathlib import Path
assert cloud_setup.try_file_lock(Path(sys.argv[2])) is not None
print("held", flush=True)
time.sleep(120)
"""


@pytest.mark.spawns_process
def test_a_killed_process_leaves_its_lock_free(ue):
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(_SCRIPTS), str(ue.LOCK_PATH)], stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert ue.lock_holder() == 0
        assert ue.acquire_lock(sleep=lambda _s: None) is None
    finally:
        holder.kill()
        holder.wait(30)
        holder.stdout.close()

    held = ue.acquire_lock()
    assert held is not None
    ue.cloud_setup.release_file_lock(held)


def test_a_probe_of_the_lock_does_not_turn_a_starter_away(ue):
    probe = ue.cloud_setup.try_file_lock(ue.LOCK_PATH)

    held = ue.acquire_lock(sleep=lambda _s: ue.cloud_setup.release_file_lock(probe))

    assert held is not None
    ue.cloud_setup.release_file_lock(held)


def test_the_lock_is_given_up_when_the_run_raises(ue, on_cloud, monkeypatch):
    def _boom(*a, **k):
        assert ue.lock_holder() is not None
        raise RuntimeError("a step blew up")

    monkeypatch.setattr(ue, "run", _boom)

    with pytest.raises(RuntimeError):
        ue.main(["--run"])

    assert ue.lock_holder() is None


_TERMINATED_RUN = """
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
import rag_ue_retrieval_install as ue
from pathlib import Path
tmp = Path(sys.argv[2])
ue.STATUS_PATH, ue.LOG_PATH, ue.LOCK_PATH = tmp / "status", tmp / "log", tmp / "lock"
ue.worker.STATUS_PATH = tmp / "index-status"
ue.cloud_setup.RETRIEVAL_ENV_LOCK = tmp / "interpreter.lock"
ue.cloud_setup.host_precondition_met = lambda: (True, "ok")
ue.cloud_setup.locate_existing_checkout = lambda _name: tmp
ue.engine_version = lambda _root: "9.9"
ue._started_from_a_test = lambda: False
ue.plan = lambda *_a: [{"name": "structural", "argv": [sys.executable, "-c", *sys.argv[3:6]]}]
sys.exit(ue.main(["--run"]))
"""
_GRANDCHILD = """
import sys, time
while True:
    with open(sys.argv[1], "a") as beat:
        beat.write("x")
    time.sleep(0.05)
"""
_CHILD = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]])
time.sleep(120)
"""


@pytest.mark.spawns_process
@pytest.mark.skipif(os.name == "nt", reason="Windows delivers no SIGTERM; a killed run frees its lock by dying")
def test_a_terminated_run_ends_its_whole_step_then_gives_up_its_lock(ue, tmp_path):
    beat = tmp_path / "beat"
    driver = tmp_path / "driver.py"
    driver.write_text(_TERMINATED_RUN, encoding="utf-8")
    run = subprocess.Popen(
        [sys.executable, str(driver), str(_SCRIPTS), str(tmp_path), _CHILD, _GRANDCHILD, str(beat)],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 60
        while not beat.exists() and time.monotonic() < deadline and run.poll() is None:
            time.sleep(0.05)
        assert beat.exists()
        ue.LOCK_PATH = tmp_path / "lock"
        assert ue.lock_holder() is not None

        run.send_signal(signal.SIGTERM)

        assert run.wait(60) == 143
    finally:
        if run.poll() is None:
            run.kill()
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size
    assert ue.lock_holder() is None


# ---------------------------------------------------------------------------
# One install into the interpreter at a time
# ---------------------------------------------------------------------------


def test_the_structural_step_waits_for_the_write_profile(ue, monkeypatch):
    answers = iter([
        {"verdict": "indexing"},
        {"verdict": "indexing", "phase": "write_profile", "pid": 7},
        {"verdict": "indexing", "phase": "index", "pid": 7},
    ])
    monkeypatch.setattr(ue.worker, "read_status", lambda: next(answers))
    monkeypatch.setattr(ue.cloud_setup, "_pid_alive", lambda _pid: True)
    waits: list[float] = []

    ue._wait_for_write_profile(waits.append, clock=lambda: 0.0)

    assert waits == [ue.RESTART_POLL_S] * 2


def test_a_dead_indexing_worker_is_not_waited_for(ue, monkeypatch):
    monkeypatch.setattr(ue.cloud_setup, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(ue.worker, "read_status", lambda: {"verdict": "indexing", "phase": "write_profile", "pid": 7})

    ue._wait_for_write_profile(lambda _s: pytest.fail("waited"), clock=lambda: 0.0)


def test_the_structural_step_holds_the_interpreter_and_no_other_step_does(ue, addon, tmp_path, monkeypatch):
    held: dict[str, bool] = {}
    _stub_steps(ue, monkeypatch)
    stubbed = ue._run_step

    def _run_step(step, addon_root, log):
        with ue.cloud_setup.interpreter_install_lock() as free:
            held[step["name"]] = not free
        return stubbed(step, addon_root, log)

    monkeypatch.setattr(ue, "_run_step", _run_step)

    ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert held == {"reach": False, "structural": True, "docs": False, "serving": False}


def test_the_structural_step_is_not_run_beside_another_install(ue, addon, tmp_path, monkeypatch):
    ran = _stub_steps(ue, monkeypatch)
    monkeypatch.setattr(ue.worker, "RUN_TIMEOUT_S", 0.0)

    with ue.cloud_setup.interpreter_install_lock():
        status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert "structural" not in ran
    assert "held the retrieval interpreter" in status["steps"]["structural"]["reason"]


def test_a_run_started_from_a_test_is_refused(ue, on_cloud, monkeypatch):
    monkeypatch.setattr(ue, "_started_from_a_test", ue.started_from_a_test)
    monkeypatch.setattr(ue, "run", lambda *a, **k: pytest.fail("ran under a test"))

    assert ue.main(["--run"]) == 2

    assert not ue.LOCK_PATH.exists()
    assert not ue.STATUS_PATH.exists()


def test_an_unstubbed_install_spawn_fails_the_test_that_asked(ue, refuse_real_install_spawns):
    for argv in (
        [ue.sys.executable, str(Path(ue.__file__).resolve()), "--run"],
        [ue.sys.executable, f"{ue.ADDON_PACKAGE}_scripts/agent-consumer-install.py", "--structural-only"],
        [ue.sys.executable, "-m", f"{ue.ADDON_PACKAGE}_scripts.ops.corpus.download", "--docs-tag", "latest"],
        [ue.sys.executable, "cli.py", "session-restart", "--reason", "x"],
    ):
        with pytest.raises(AssertionError, match="tried to start a real install"):
            ue.subprocess.run(argv)
        with pytest.raises(AssertionError, match="tried to start a real install"):
            ue.subprocess.Popen(argv)

    assert len(refuse_real_install_spawns) == 8
    refuse_real_install_spawns.clear()


# ---------------------------------------------------------------------------
# --status reads; it never runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "steps, expected",
    [
        ({"structural": "ready", "docs": "ready", "serving": "ready"}, 0),
        ({"structural": "ready", "docs": "ready", "serving": "ready", "restart": "failed"}, 0),
        ({"structural": "ready", "docs": "ready", "serving": "failed"}, 1),
        ({"structural": "failed", "docs": "ready", "serving": "ready"}, 1),
        (None, 1),
    ],
)
def test_status_exits_zero_only_when_ready(ue, steps, expected):
    if steps is not None:
        ue.write_status({"steps": {name: {"state": state} for name, state in steps.items()}})
    assert ue.main(["--status"]) == expected


def test_status_reports_a_killed_run_as_interrupted_and_starts_nothing(ue, monkeypatch, capsys):
    ue.write_status({
        "pid": 16840,
        "steps": {"structural": {"state": "failed", "rc": 1}, "docs": {"state": "running"}, "restart": {"state": "queued"}},
    })
    before = ue.STATUS_PATH.read_bytes()
    for name in ("run", "_run_step", "acquire_lock", "write_status"):
        monkeypatch.setattr(ue, name, lambda *a, **k: pytest.fail("--status did more than read"))

    assert ue.main(["--status"]) == 1

    printed = json.loads(capsys.readouterr().out)
    assert printed["verdict"] == "interrupted"
    assert "pid 16840" in printed["reason"]
    assert printed["steps"]["docs"]["state"] == "interrupted"
    assert printed["steps"]["restart"]["state"] == "interrupted"
    assert printed["steps"]["structural"]["state"] == "failed"
    assert ue.STATUS_PATH.read_bytes() == before
    assert not ue.LOG_PATH.exists()


def test_status_reports_a_queued_run_that_never_started_as_interrupted(ue, monkeypatch, capsys):
    ue.write_status({"steps": {"docs": {"state": "queued"}}})
    assert ue.reported_status()["verdict"] == "installing"

    monkeypatch.setattr(ue, "QUEUED_GRACE_S", 0.0)

    assert ue.main(["--status"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["verdict"] == "interrupted"
    assert "never started" in printed["reason"]


def test_status_reports_a_live_run_as_installing(ue, capsys):
    held = ue.acquire_lock()
    ue.write_status({"pid": 4242, "steps": {"docs": {"state": "running"}}})

    assert ue.main(["--status"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "installing"
    ue.cloud_setup.release_file_lock(held)


def test_status_keeps_the_last_finished_run_while_the_next_is_in_flight(ue, addon, tmp_path, monkeypatch):
    _stub_steps(ue, monkeypatch)
    finished = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)
    assert finished["finished_at"]

    restarted = ue.initial_status(str(addon), None, ue.plan(str(addon), None, "9.9"), ue.read_status())
    ue.write_status(restarted)
    carried = ue.initial_status(str(addon), None, ue.plan(str(addon), None, "9.9"), ue.read_status())

    for status in (restarted, carried):
        assert status["last_finished"]["verdict"] == "ready"
        assert status["last_finished"]["finished_at"] == finished["finished_at"]
    assert restarted["verdict"] == "installing"


@pytest.mark.parametrize("argv", [[], ["--bogus"], ["--run", "extra"], ["--status", "x"], ["repos.alpha"]])
def test_unknown_arguments_are_refused_without_touching_state(ue, argv, monkeypatch):
    monkeypatch.setattr(ue, "run", lambda *a, **k: pytest.fail("ran"))

    assert ue.main(argv) == 2
    assert not ue.STATUS_PATH.exists()
    assert not ue.LOG_PATH.exists()
    assert not ue.LOCK_PATH.exists()


def test_plan_mode_prints_the_commands_and_changes_nothing(ue, on_cloud, monkeypatch, capsys):
    monkeypatch.setattr(ue, "_run_step", lambda *a, **k: pytest.fail("ran a step"))

    assert ue.main(["--plan"]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["cwd"] == str(on_cloud)
    assert _names(printed["steps"]) == ["reach", "structural", "docs", "restart", "serving"]
    assert not ue.STATUS_PATH.exists()
    assert not ue.LOG_PATH.exists()
    assert not ue.LOCK_PATH.exists()


# ---------------------------------------------------------------------------
# cloud_setup wiring
# ---------------------------------------------------------------------------


class _Spawned:
    pid = 4242


@pytest.fixture()
def cloud(ue, addon, tmp_path, monkeypatch):
    """`ue.cloud_setup` with the addon mounted, the worker importable and its spawn recorded."""
    cs = ue.cloud_setup
    addon_key = cs.MACHINE_LOCAL_REPO_KEYS[cs.RETRIEVAL_UE_ADDON_SLUG]
    monkeypatch.setattr(cs, "mounted", {addon_key: addon}, raising=False)
    monkeypatch.setattr(cs, "spawned", [], raising=False)
    monkeypatch.setattr(cs, "mounted_sibling_checkouts", lambda: dict(cs.mounted))
    monkeypatch.setattr(cs, "locate_existing_checkout", lambda _name: None)
    monkeypatch.setattr(cs.subprocess, "Popen", lambda argv, **kw: cs.spawned.append(list(argv)) or _Spawned())
    monkeypatch.setitem(cs.sys.modules, "rag_ue_retrieval_install", ue)
    return cs


def test_the_worker_starts_when_the_addon_is_mounted(cloud, ue, addon):
    report = cloud.Report()

    cloud.start_ue_retrieval_install(report)

    assert cloud.spawned == [[cloud.sys.executable, str(Path(ue.__file__).resolve()), "--run"]]
    assert report.ue_retrieval["pid"] == 4242
    written = ue.read_status()
    assert written["verdict"] == "installing"
    assert written["addon_root"] == str(addon)
    assert "after_pid" not in written


def test_a_failed_host_install_does_not_skip_the_addon(cloud):
    report = cloud.Report()
    report.rag_install = {"exit_code": 1}

    cloud.start_ue_retrieval_install(report)

    assert len(cloud.spawned) == 1
    assert report.ue_retrieval["pid"] == 4242


def test_a_host_install_left_in_the_background_is_named_to_the_worker(cloud, ue):
    report = cloud.Report()
    report.rag_install = {"exit_code": None, "deferred": {"pid": 777, "log": "x"}}

    cloud.start_ue_retrieval_install(report)

    assert len(cloud.spawned) == 1
    assert ue.read_status()["after_pid"] == 777


def test_a_run_in_flight_is_left_alone(cloud, ue, monkeypatch):
    held = ue.acquire_lock()
    ue.write_status({"pid": 31337, "steps": {"structural": {"state": "running"}}})
    before = ue.STATUS_PATH.read_bytes()
    report = cloud.Report()

    cloud.start_ue_retrieval_install(report)

    assert cloud.spawned == []
    assert report.ue_retrieval["in_flight"] == 31337
    assert ue.STATUS_PATH.read_bytes() == before
    ue.cloud_setup.release_file_lock(held)


def test_a_worker_that_cannot_start_is_not_left_reading_installing(cloud, ue, monkeypatch):
    def _refuse(argv, **kwargs):
        raise OSError("no such interpreter")

    monkeypatch.setattr(cloud.subprocess, "Popen", _refuse)

    with pytest.raises(OSError):
        cloud.start_ue_retrieval_install(cloud.Report())

    written = ue.read_status()
    assert written["verdict"] == "not_ready"
    assert "could not start" in written["steps"]["structural"]["reason"]


def test_nothing_starts_when_no_repo_needs_unreal(cloud, tmp_path):
    plain = tmp_path / "mounts" / "plain"
    (plain / "src").mkdir(parents=True)
    cloud.mounted = {"repos.plain": plain}
    report = cloud.Report()

    cloud.start_ue_retrieval_install(report)

    assert cloud.spawned == []
    assert report.ue_retrieval == {"skipped": "no mounted repo needs Unreal retrieval"}
    assert cloud._ue_readiness_section(report) == ""


def test_an_unreal_repo_without_the_addon_is_reported_blocked(cloud, ue, tmp_path):
    game = tmp_path / "mounts" / "game"
    (game / "control" / "plugin" / "Tool").mkdir(parents=True)
    (game / "control" / "plugin" / "Tool" / "Tool.uplugin").write_text("{}", encoding="utf-8")
    cloud.mounted = {"repos.game": game}
    report = cloud.Report()

    cloud.start_ue_retrieval_install(report)

    assert cloud.spawned == []
    assert report.ue_retrieval["needed_because"] == ["repos.game carries an Unreal project or plugin"]
    assert ue.read_status()["verdict"] == "blocked"
    assert ue.main(["--status"]) == 1


def test_the_descriptor_scan_is_bounded(cloud, tmp_path):
    deep = tmp_path / "deep"
    nested = deep / "a" / "b" / "c" / "d" / "e"
    nested.mkdir(parents=True)
    (nested / "TooDeep.uproject").write_text("{}", encoding="utf-8")
    hidden = deep / ".cache"
    hidden.mkdir()
    (hidden / "Hidden.uproject").write_text("{}", encoding="utf-8")

    assert cloud._holds_unreal_descriptor(deep) is False
    (deep / "Game.uproject").write_text("{}", encoding="utf-8")
    assert cloud._holds_unreal_descriptor(deep) is True


def test_the_orientation_states_ue_readiness_like_index_readiness(cloud, ue):
    report = cloud.Report()
    cloud.start_ue_retrieval_install(report)
    report.rag_project_root_ambiguity = {"a": "x", "b": "y"}

    body = cloud._orientation_body(report)

    assert "## Retrieval readiness" in body
    assert "## UE retrieval readiness" in body
    script = cloud.ue_retrieval_script(report)
    assert f"`python3 {script.as_posix()} --status` (exit 0 = ready" in body
    assert body.index("## Retrieval readiness") < body.index("## UE retrieval readiness")


def test_the_pipeline_starts_the_ue_install(cloud):
    source = Path(cloud.__file__).read_text(encoding="utf-8")
    assert 'run_step("start UE retrieval install", lambda: start_ue_retrieval_install(report), report)' in source


# ---------------------------------------------------------------------------
# The addon's exit 20: a working, degraded install
# ---------------------------------------------------------------------------

_NOT_SERVED = [
    "engine-code semantic bands: the release ships no Lance vector tables",
    "MetaHuman overlay stores: the release carries none",
]


@pytest.fixture()
def partial(ue, addon, tmp_path, monkeypatch):
    """The addon installer ends PARTIAL: exit 20 and a receipt naming what is not served."""
    home = tmp_path / "claude-home" / ".claude"
    monkeypatch.setattr(ue.cloud_setup, "_claude_home", lambda: home)
    ran: list[str] = []

    def _run_step(step, addon_root, log):
        ran.append(step["name"])
        if step["name"] == "serving":
            return 0, _engine_status(ue)
        if step["name"] != "structural":
            return 0, ""
        (Path(addon_root) / ue.ADDON_RECEIPT).write_text(
            json.dumps({"overall": "partial", "not_served": _NOT_SERVED}), encoding="utf-8"
        )
        return ue.PARTIAL_INSTALL_EXIT, "[setup] VERDICT: PARTIAL\n"

    monkeypatch.setattr(ue, "_run_step", _run_step)
    return ran, home


def test_exit_20_is_a_working_degraded_install(ue, addon, partial, tmp_path):
    ran, _home = partial

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert ran.count("structural") == 1
    assert status["steps"]["structural"]["state"] == "ready"
    assert status["steps"]["structural"]["degraded"] is True
    assert "reason" not in status["steps"]["structural"]
    assert status["verdict"] == "ready"
    assert status["degraded"] is True
    assert status["failed_steps"] == []
    assert status["not_served"] == _NOT_SERVED
    assert ue.main(["--status"]) == 0


def test_exit_20_writes_the_not_served_list_into_the_orientation(ue, addon, partial, tmp_path):
    _ran, home = partial
    cs = ue.cloud_setup
    script = Path(ue.__file__).resolve()
    before = (
        "# Cloud session orientation\n\n## Retrieval readiness\n\nindex text\n\n"
        + cs.ue_readiness_text(["the addon is on this box"], script)
        + "## Working in the shared tree\n\n- rules\n"
    )
    (home / "rules").mkdir(parents=True)
    (home / "rules" / cs.SESSION_ORIENTATION_RULE).write_text(before, encoding="utf-8")

    ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    after = (home / "rules" / cs.SESSION_ORIENTATION_RULE).read_text(encoding="utf-8")
    for entry in _NOT_SERVED:
        assert f"- {entry}\n" in after
    assert "working and degraded" in after
    assert after.count(cs.UE_READINESS_HEADING) == 1
    assert after.startswith("# Cloud session orientation\n\n## Retrieval readiness\n\nindex text\n\n")
    assert after.endswith("## Working in the shared tree\n\n- rules\n")


def test_any_other_non_zero_exit_stays_a_failure(ue, addon, tmp_path, monkeypatch):
    for code in (1, 14, 19, 21, 64, 90):
        _stub_steps(ue, monkeypatch, {"structural": code})

        status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

        assert status["steps"]["structural"]["state"] == "failed", code
        assert status["verdict"] == "not_ready", code
        assert "not_served" not in status, code


def test_a_whole_install_lists_nothing_as_not_served(ue, addon, tmp_path, monkeypatch):
    (addon / ue.ADDON_RECEIPT).write_text(json.dumps({"overall": "ok"}), encoding="utf-8")
    _stub_steps(ue, monkeypatch)

    status = ue.run(str(addon), str(tmp_path / "host"), sleep=lambda _s: None)

    assert status["verdict"] == "ready"
    assert status["degraded"] is False
    assert "not_served" not in status
    assert "working and degraded" not in ue.cloud_setup.ue_readiness_text(["x"], Path(ue.__file__))


def test_refresh_without_an_orientation_rule_writes_nothing(ue, tmp_path, monkeypatch):
    home = tmp_path / "no-rules" / ".claude"
    monkeypatch.setattr(ue.cloud_setup, "_claude_home", lambda: home)

    assert ue.cloud_setup.refresh_ue_orientation(["x"], Path(ue.__file__), _NOT_SERVED) is False
    assert not home.exists()
