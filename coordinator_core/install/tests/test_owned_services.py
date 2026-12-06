"""Tests for coordinator_core.install.owned_services.recognise_owned."""

from __future__ import annotations

import io
import plistlib

import pytest

from coordinator_core.install.owned_services import OwnedService, recognise_owned
from coordinator_core.install.settings_home_cutover import SOURCE_DIR_NAME, Ctx, Holder


def _ctx(tmp_path, platform="darwin"):
    return Ctx(base=tmp_path, env={}, platform=platform, out=io.StringIO())


def _proc(ctx, pid, head, ppid=None, pinned=True):
    data = {"pid": pid, "pinned": pinned, "head": head, "exact": True}
    if ppid is not None:
        data["ppid"] = ppid
    return Holder("process", f"pid {pid}", "legacy path in argv (must restart)", False, data)


def _plist(ctx, label, shell):
    agents = ctx.base / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / f"{label}.plist"
    path.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/bin/sh", "-c", shell]}))
    return Holder("file", str(path), "legacy path in plist", True, {"path": str(path), "fkind": "plist"})


def _kinds(services):
    return [(s.kind, s.label) for s in services]


def test_example_retrieval_repo_plist_and_its_process_tree_are_owned(tmp_path):
    ctx = _ctx(tmp_path)
    old = ctx.old
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={old}/example-retrieval-repo/serve; exec python $S/run_daemon_supervisor.py")
    root = _proc(ctx, 859, f"python {old}/example-retrieval-repo/serve/x/project_rag_scripts/run_daemon_supervisor.py")
    child = _proc(ctx, 860, f"python {old}/example-retrieval-repo/serve/x/worker.py", ppid=859)
    grandchild = _proc(ctx, 861, f"python {old}/other/helper.py", ppid=860)
    owned, foreign = recognise_owned(ctx, [h_plist, root, child, grandchild])
    assert foreign == []
    defs = [s for s in owned if s.kind == "launchd"]
    assert len(defs) == 1
    assert defs[0].label == "com.project-rag.daemon"
    assert defs[0].launch_definition == h_plist.data["path"]
    assert defs[0].argv[:2] == ("/bin/sh", "-c")
    assert defs[0].pids == (859, 860, 861)
    procs = [s for s in owned if s.kind == "process"]
    assert [s.pids for s in procs] == [(859,), (860,), (861,)]
    assert all(s.launch_definition == h_plist.data["path"] for s in procs)


def test_unimatrix_processes_under_a_unimatrix_definition_are_owned(tmp_path):
    ctx = _ctx(tmp_path)
    old = ctx.old
    h_plist = _plist(ctx, "com.unimatrix.autolink", f"python {old}/unimatrix/unimatrix-autolink.py")
    roster = _proc(ctx, 10, f"python {old}/bin/unimatrix-roster.py --serve")
    ssh = _proc(ctx, 11, f"ssh -o X={old}/unimatrix/key host", ppid=10)
    owned, foreign = recognise_owned(ctx, [h_plist, roster, ssh])
    assert foreign == []
    assert ("launchd", "com.unimatrix.autolink") in _kinds(owned)
    assert sorted(p for s in owned if s.kind == "process" for p in s.pids) == [10, 11]


def test_ssh_mux_master_owned_foreign_mux_not(tmp_path):
    ctx = _ctx(tmp_path)
    old = ctx.old
    h_plist = _plist(ctx, "com.unimatrix.autolink", f"python {old}/unimatrix/unimatrix-autolink.py")
    mux = _proc(ctx, 21, f"ssh: {old}/unimatrix/ctl/r-c22cd0c78b [mux]", ppid=1)
    other = _proc(ctx, 22, f"ssh: {old}/other/ctl/r-1 [mux]", ppid=1)
    owned, foreign = recognise_owned(ctx, [h_plist, mux, other])
    assert [p for s in owned if s.kind == "process" for p in s.pids] == [21]
    assert foreign == [other]


def test_systemd_unit_is_owned_and_argv_parsed(tmp_path):
    ctx = _ctx(tmp_path, "linux")
    units = ctx.base / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    unit = units / "unimatrix-mirror.service"
    unit.write_text(f"[Service]\nExecStart=/usr/bin/python3 {ctx.old}/bin/unimatrix-mirror.py --all\n")
    h = Holder("file", str(unit), "legacy path", True, {"path": str(unit), "fkind": "text"})
    proc = _proc(ctx, 5, f"/usr/bin/python3 {ctx.old}/bin/unimatrix-mirror.py --all")
    owned, foreign = recognise_owned(ctx, [h, proc])
    assert foreign == []
    unit_svc = next(s for s in owned if s.kind == "systemd")
    assert unit_svc.label == "unimatrix-mirror.service"
    assert unit_svc.argv[0] == "/usr/bin/python3"
    assert unit_svc.pids == (5,)


def test_scheduled_task_is_owned(tmp_path):
    ctx = _ctx(tmp_path, "win32")
    h = Holder("task", "UnimatrixAutolink", "legacy path in task action", True, {"task": "UnimatrixAutolink"})
    proc = _proc(ctx, 7, f"python {ctx.old}\\bin\\unimatrix-autolink.py")
    owned, foreign = recognise_owned(ctx, [h, proc])
    assert foreign == []
    task = next(s for s in owned if s.kind == "schtask")
    assert task.label == task.launch_definition == "UnimatrixAutolink"
    assert task.pids == (7,)


def test_foreign_process_naming_the_old_home_stays_foreign(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={ctx.old}/example-retrieval-repo exec run_daemon_supervisor.py")
    stranger = _proc(ctx, 900, f"python /srv/job.py --home {ctx.old}")
    owned, foreign = recognise_owned(ctx, [h_plist, stranger])
    assert foreign == [stranger]
    assert all(900 not in s.pids for s in owned)


def test_pid_without_ppid_and_without_definition_match_is_foreign(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={ctx.old}/example-retrieval-repo exec run_daemon_supervisor.py")
    root = _proc(ctx, 1, f"python {ctx.old}/example-retrieval-repo/run_daemon_supervisor.py")
    orphan = _proc(ctx, 2, f"python {ctx.old}/misc/thing.py")
    child_of_unknown = _proc(ctx, 3, f"python {ctx.old}/misc/other.py", ppid=999)
    owned, foreign = recognise_owned(ctx, [h_plist, root, orphan, child_of_unknown])
    assert foreign == [orphan, child_of_unknown]
    assert next(s for s in owned if s.kind == "launchd").pids == (1,)


def test_child_of_a_foreign_pid_is_foreign(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={ctx.old}/example-retrieval-repo exec run_daemon_supervisor.py")
    stranger = _proc(ctx, 50, f"python /srv/job.py {ctx.old}")
    kid = _proc(ctx, 51, f"python {ctx.old}/x.py", ppid=50)
    _owned, foreign = recognise_owned(ctx, [h_plist, stranger, kid])
    assert foreign == [stranger, kid]


def test_matching_process_without_a_recognised_definition_is_foreign(tmp_path):
    ctx = _ctx(tmp_path)
    roster = _proc(ctx, 10, f"python {ctx.old}/bin/unimatrix-roster.py")
    owned, foreign = recognise_owned(ctx, [roster])
    assert owned == []
    assert foreign == [roster]


def test_unrecognised_plist_is_foreign_and_owns_nothing(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.example.custom", f"python {ctx.old}/custom/run.py")
    proc = _proc(ctx, 4, f"python {ctx.old}/custom/run.py")
    owned, foreign = recognise_owned(ctx, [h_plist, proc])
    assert owned == []
    assert foreign == [h_plist, proc]


def test_ppid_cycle_terminates_and_stays_foreign(tmp_path):
    ctx = _ctx(tmp_path)
    a = _proc(ctx, 20, f"python {ctx.old}/a.py", ppid=21)
    b = _proc(ctx, 21, f"python {ctx.old}/b.py", ppid=20)
    owned, foreign = recognise_owned(ctx, [a, b])
    assert owned == []
    assert foreign == [a, b]


def test_unpinned_process_and_other_holders_pass_through(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={ctx.old}/example-retrieval-repo exec run_daemon_supervisor.py")
    tolerated = _proc(ctx, 70, f"python {ctx.old}/example-retrieval-repo/run_daemon_supervisor.py", pinned=False)
    env_holder = Holder("launchctl-env", "launchctl getenv PATH", "legacy", True, {"name": "PATH", "value": SOURCE_DIR_NAME})
    owned, foreign = recognise_owned(ctx, [h_plist, tolerated, env_holder])
    assert foreign == [tolerated, env_holder]
    assert next(s for s in owned if s.kind == "launchd").pids == ()


def _lproc(ctx, pid, head, ppid=1, tty=""):
    h = _proc(ctx, pid, head, ppid=ppid)
    if tty is not None:
        h.data["tty"] = tty
    return h


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_on_demand_and_transient_processes_are_owned_as_process_kind(tmp_path, platform):
    ctx = _ctx(tmp_path, platform)
    old = ctx.old
    lsp = _lproc(ctx, 31583, f"python {old}/coordinator/scripts/lsp_front.py --serve --runtime {old}/runtime/lsp-front")
    grok = _lproc(ctx, 40, f"{old}/bin/grok-coordinator")
    grok_py = _lproc(ctx, 41, f"python {old}/coordinator/bin/grok-coordinator.py daemon")
    reg = _lproc(ctx, 50, f"python {old}/scripts/rag_fleet_register.py", ppid=777, tty=None)
    owned, foreign = recognise_owned(ctx, [lsp, grok, grok_py, reg])
    assert foreign == []
    assert {s.pids: s.lifecycle for s in owned} == {
        (31583,): "on-demand", (40,): "on-demand", (41,): "on-demand", (50,): "transient",
    }
    assert all(s.kind == "process" and s.launch_definition == "" for s in owned)


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_interactive_headless_and_unregistered_processes_stay_foreign(tmp_path, platform):
    ctx = _ctx(tmp_path, platform)
    old = ctx.old
    cases = [
        _lproc(ctx, 1, f"{old}/bin/grok-coordinator", tty="ttys003"),
        _lproc(ctx, 2, f"{old}/bin/grok-coordinator -p hello"),
        _lproc(ctx, 3, f"{old}/bin/grok-coordinator --single x"),
        _lproc(ctx, 4, f"{old}/bin/grok-coordinator --prompt-file f"),
        _lproc(ctx, 5, f"{old}/bin/grok-coordinator --prompt-json f"),
        _lproc(ctx, 6, f"{old}/bin/grok-coordinator", ppid=900),
        _lproc(ctx, 7, f"{old}/bin/grok-coordinator", tty=None),
        _lproc(ctx, 8, f"python {old}/scripts/lsp_front.py"),
        _lproc(ctx, 9, f"sleep 1000 {old}/x"),
        _lproc(ctx, 10, f"vim {old}/notes/rag_fleet_register.py.bak"),
        _lproc(ctx, 11, f"tail -f {old}/bin/grok-coordinator"),
        _lproc(ctx, 12, f"less {old}/scripts/lsp_front.py --serve"),
        _lproc(ctx, 13, f"tail -f {old}/scripts/rag_fleet_register.py"),
    ]
    owned, foreign = recognise_owned(ctx, cases)
    assert owned == [] and foreign == cases


def test_unpinned_on_demand_process_is_not_owned(tmp_path):
    ctx = _ctx(tmp_path)
    h = _lproc(ctx, 3, f"python {ctx.old}/scripts/lsp_front.py --serve")
    h.data["pinned"] = False
    owned, foreign = recognise_owned(ctx, [h])
    assert owned == [] and foreign == [h]


def test_ppid_chain_child_of_an_on_demand_process_is_unchanged(tmp_path):
    ctx = _ctx(tmp_path)
    lsp = _lproc(ctx, 3, f"python {ctx.old}/scripts/lsp_front.py --serve")
    child = _proc(ctx, 4, f"python {ctx.old}/x/worker.py", ppid=3)
    owned, foreign = recognise_owned(ctx, [lsp, child])
    assert foreign == [child] and [s.pids for s in owned] == [(3,)]


def test_definition_descended_process_keeps_an_empty_lifecycle(tmp_path):
    ctx = _ctx(tmp_path)
    h_plist = _plist(ctx, "com.project-rag.daemon", f"S={ctx.old}/example-retrieval-repo exec run_daemon_supervisor.py")
    root = _proc(ctx, 859, f"python {ctx.old}/example-retrieval-repo/run_daemon_supervisor.py")
    owned, _ = recognise_owned(ctx, [h_plist, root])
    assert {s.lifecycle for s in owned} == {""}


def test_owned_service_is_a_value_object():
    a = OwnedService("process", "pid 1", ("x",), "/d", (1,))
    assert a == OwnedService("process", "pid 1", ("x",), "/d", (1,))
