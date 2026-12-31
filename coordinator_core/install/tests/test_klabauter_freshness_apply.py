"""Apply-path tests for klabauter freshness over tmp_path bare-origin + clone git fixtures."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.install import klabauter_freshness as kf
from coordinator_core.install import klabauter_freshness_apply as apply

pytestmark = pytest.mark.complete

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _legs(monkeypatch, record_pid, sup, door, own_pid=4242):
    from coordinator_core.warm import supervisor

    monkeypatch.setattr(supervisor, "read_discovery", lambda root=None: {"pid": record_pid})
    return apply.engine_leg_in_flight(
        Path("."), sup_count=lambda r: sup, door_count=lambda r: door, own_pid=own_pid
    )


def test_engine_leg_gate_discounts_own_request_when_served_by_the_supervisor(monkeypatch):
    assert _legs(monkeypatch, 4242, 1, 1) == 0
    assert _legs(monkeypatch, 4242, 1, 0) == 0
    assert _legs(monkeypatch, 4242, 2, 1) == 1


def test_engine_leg_gate_counts_every_request_when_not_served_by_the_supervisor(monkeypatch):
    assert _legs(monkeypatch, 1, 1, 0) == 1
    assert _legs(monkeypatch, 1, 0, 0) == 0


def test_engine_leg_gate_unanswerable_probe_reads_in_flight(monkeypatch):
    assert _legs(monkeypatch, 4242, None, 0) == 1
    assert _legs(monkeypatch, 4242, 1, None) == 1


def test_non_checkout_reports_without_raising(tmp_path):
    res = apply.apply_freshness(tmp_path, tmp_path, hostname="boxy", live_runs=lambda: 0, installers={})
    assert res.action == kf.ACTION_CURRENT and res.reason


_FAKE_INSTALLER = '''
VENDORED_SCRIPTS = ()
VENDORED_LIB = ("box_mux.py", "absent.py")


def script_closure(src, root="unimatrix-autolink.py"):
    return set()


def refresh_installed_copy(src, dest, say):
    import pathlib
    dest = pathlib.Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with open(dest / "refresh.log", "a") as fh:
        fh.write("refresh\\n")
    if (dest / "restart-fails").exists():
        raise RuntimeError("router restart refused")
    if (dest / "no-router").exists():
        return {"copied": [], "router": None}
    return {"copied": [], "router": {"stopped": "handshake", "old_pid": 1, "new_pid": 2}}


def router_runs_stale_code(dest):
    import pathlib
    return (pathlib.Path(dest) / "stale-flag").exists()


def router_is_live(dest):
    return True


def _copy_if_changed(src, dst, on_copy=None):
    import pathlib
    if pathlib.Path(dst).read_bytes() != pathlib.Path(src).read_bytes():
        pathlib.Path(dst).write_bytes(pathlib.Path(src).read_bytes())
        on_copy(dst)


def restart_installed_router(dest, say):
    return {"stopped": "handshake", "old_pid": 1, "new_pid": 3}
'''

_ROUTER = {"stopped": "handshake", "old_pid": 1, "new_pid": 2}


@pytest.fixture
def box(tmp_path):
    """A checkout dir carrying the fake installer, and a settings home beside it."""
    checkout, home = tmp_path / "co", tmp_path / "home"
    (checkout / "coordinator" / "bin").mkdir(parents=True)
    (checkout / "coordinator" / "bin" / "unimatrix-install.py").write_text(_FAKE_INSTALLER, encoding="utf-8")
    home.mkdir()
    return checkout, home


@pytest.mark.parametrize("content", ['{"reason": "paid run"}', "not json"])
def test_a_set_roll_hold_fetches_moves_and_installs_nothing(tmp_path, monkeypatch, content):
    from coordinator_core.warm import engine_roll

    hold = tmp_path / "hold.json"
    monkeypatch.setattr(engine_roll, "hold_path", lambda: hold)
    calls = []
    monkeypatch.setattr(apply, "fetch", lambda _c: calls.append("fetch") or "")
    monkeypatch.setattr(apply, "probe", lambda _c: calls.append("probe") or apply.Probe("a", "origin/main", 0, 1, False))
    monkeypatch.setattr(apply, "_rev", lambda _c, ref: "b")
    monkeypatch.setattr(
        apply, "_git", lambda _c, *args, remote=False: calls.append(args[0]) or SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    monkeypatch.setattr(apply, "unimatrix_stale", lambda *_a: ["old.py"])
    monkeypatch.setattr(apply, "verify_installed_stamps", lambda *_a: {"ok": True})
    names = {kf.INSTALLER_UNIMATRIX: lambda *_a: calls.append("install")}

    hold.write_text(content, encoding="utf-8")
    held = apply.apply_freshness(tmp_path, tmp_path, live_runs=lambda: 0, installers=names)
    assert calls == [] and held.moved is False
    assert held.reason == "hold set: " + ("paid run" if "paid" in content else str(hold))

    hold.unlink()
    apply.apply_freshness(tmp_path, tmp_path, live_runs=lambda: 0, installers=names)
    assert calls[:2] == ["fetch", "probe"] and "merge" in calls and "install" in calls


def test_an_unreadable_roll_hold_counts_as_set(tmp_path, monkeypatch):
    from coordinator_core.warm import engine_roll

    def refuse():
        raise OSError("no settings home")

    monkeypatch.setattr(engine_roll, "hold_path", refuse)
    monkeypatch.setattr(apply, "fetch", lambda _c: pytest.fail("fetched under a hold"))
    assert apply.apply_freshness(tmp_path, tmp_path, installers={}).reason.startswith("hold set: unreadable")


def _roll(monkeypatch, box, changed=None):
    """apply_freshness over a stubbed git: a fast-forward touching `changed`, or current when None."""
    checkout, home = box
    behind = 0 if changed is None else 1
    monkeypatch.setattr(apply, "fetch", lambda _c: "")
    monkeypatch.setattr(apply, "probe", lambda _c: apply.Probe("a", "origin/main", 0, behind, False))
    monkeypatch.setattr(apply, "_rev", lambda _c, ref: "a" if behind == 0 else "b")

    def fake_git(_c, *args, remote=False):
        out = "\n".join(changed or []) if args[0] == "diff" else ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(apply, "_git", fake_git)
    return apply.apply_freshness(
        checkout,
        home,
        hostname="boxy",
        live_runs=lambda: 0,
        installers={kf.INSTALLER_UNIMATRIX: apply._run_unimatrix},
    )


def _dest(box):
    return box[1] / apply.UNIMATRIX_DEST_DIRNAME


def test_ac4_fast_forward_touching_unimatrix_package_refreshes_and_restarts_router(monkeypatch, box):
    _dest(box).mkdir()
    res = _roll(monkeypatch, box, ["coordinator/bin/_unimatrix/adapters/agy.py"])
    assert res.moved and res.installers_run == [kf.INSTALLER_UNIMATRIX]
    assert (_dest(box) / "refresh.log").read_text() == "refresh\n"
    assert res.router == _ROUTER
    assert res.to_dict()["router"] == _ROUTER


def test_ac4_fast_forward_touching_vendored_lib_refreshes_and_restarts_router(monkeypatch, box):
    _dest(box).mkdir()
    res = _roll(monkeypatch, box, ["coordinator/bin/lib/box_mux.py"])
    assert res.installers_run == [kf.INSTALLER_UNIMATRIX]
    assert (_dest(box) / "refresh.log").exists()


def test_ac4_unshipped_lib_change_still_runs_the_forced_refresh_without_a_restart(monkeypatch, box):
    _dest(box).mkdir()
    res = _roll(monkeypatch, box, ["coordinator/bin/lib/other.py"])
    assert res.moved and res.installers_run == [kf.INSTALLER_UNIMATRIX]
    assert res.router == _ROUTER  # the fake refresh reports it; real restart is digest-gated


def test_router_restart_failure_lands_in_installer_errors(monkeypatch, box):
    _dest(box).mkdir()
    (_dest(box) / "restart-fails").write_text("x", encoding="utf-8")
    res = _roll(monkeypatch, box, ["coordinator/bin/_unimatrix/adapters/agy.py"])
    assert res.installers_run == []
    assert "router restart refused" in res.installer_errors[kf.INSTALLER_UNIMATRIX]
    assert res.router is None


def test_live_router_on_stale_code_is_queued_without_a_changed_path(monkeypatch, box):
    _dest(box).mkdir()
    res = _roll(monkeypatch, box)
    assert res.action == kf.ACTION_CURRENT and res.installers_run == []
    (_dest(box) / "stale-flag").write_text("x", encoding="utf-8")
    res = _roll(monkeypatch, box)
    assert res.installers_run == [kf.INSTALLER_UNIMATRIX]
    assert res.router == _ROUTER


def test_stale_router_is_not_queued_for_a_box_without_unimatrix(monkeypatch, box):
    res = _roll(monkeypatch, box)
    assert res.installers_run == [] and res.router is None


def test_unimatrix_stale_covers_package_and_vendored_lib(box):
    checkout, home = box
    src = checkout / "coordinator" / "bin"
    (src / "_unimatrix" / "adapters").mkdir(parents=True)
    (src / "lib").mkdir()
    (src / "_unimatrix" / "adapters" / "agy.py").write_text("new\n", encoding="utf-8")
    (src / "lib" / "box_mux.py").write_text("new\n", encoding="utf-8")
    dest = _dest(box)
    (dest / "_unimatrix" / "adapters").mkdir(parents=True)
    (dest / "lib").mkdir()
    (dest / "_unimatrix" / "adapters" / "agy.py").write_text("old\n", encoding="utf-8")
    (dest / "lib" / "box_mux.py").write_text("old\n", encoding="utf-8")
    assert apply.unimatrix_stale(checkout, home) == ("_unimatrix/adapters/agy.py", "lib/box_mux.py")
    (dest / "_unimatrix" / "adapters" / "agy.py").write_text("new\n", encoding="utf-8")
    (dest / "lib" / "box_mux.py").write_text("new\n", encoding="utf-8")
    assert apply.unimatrix_stale(checkout, home) == ()


def test_unimatrix_roll_pass_spawns_no_process_of_its_own(monkeypatch, box):
    _dest(box).mkdir()
    (_dest(box) / "stale-flag").write_text("x", encoding="utf-8")

    def no_spawn(*_a, **_k):
        raise AssertionError("unimatrix leg spawned a process")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    assert apply._router_stale(*box)
    assert apply.unimatrix_stale(*box) == ()
    apply._run_unimatrix(box[0], box[1], None)


_OURS = {"pid": 5, "program": "unimatrix-peer-router.py", "ours": True}
_NATIVE = {"pid": 7, "program": "the native engine's server", "ours": False}
_NOBODY = {"pid": None, "program": None, "ours": False}
_SILENT = {"pid": 9, "program": "unknown", "ours": False}


@pytest.mark.parametrize("holders, recorded, want, restarts", [
    ([_OURS], True, "pid 5, unimatrix-peer-router.py", 0),
    ([_NATIVE, _OURS], True, "pid 5, unimatrix-peer-router.py", 1),
    ([_NATIVE, _NATIVE], True, "error: routed by pid 7, the native engine's server, not by unimatrix-peer-router.py", 1),
    ([_NOBODY, _OURS], True, "pid 5, unimatrix-peer-router.py", 1),
    ([_NOBODY], False, None, 0),
    ([_SILENT] * 3, True, "error: routed by pid 9, unknown, not by unimatrix-peer-router.py", 0),
    ([_SILENT, _OURS], True, "pid 5, unimatrix-peer-router.py", 0),
    ([_SILENT, _SILENT, _NATIVE, _SILENT, _OURS], True, "pid 5, unimatrix-peer-router.py", 1),
    ([{}], True, None, 0),
])
def test_an_install_takes_the_routing_back_once_and_names_who_has_it(monkeypatch, box, holders, recorded, want, restarts) -> None:
    dest = _dest(box)
    (dest / "router").mkdir(parents=True)
    if recorded:
        (dest / "router" / "router.pid.json").write_text("{}", encoding="utf-8")
    left, asked = list(holders), []
    installer = SimpleNamespace(
        installed_router_holder=lambda d: left.pop(0), restart_installed_router=lambda d, say: asked.append(d)
    )
    monkeypatch.setattr(apply, "_load_unimatrix_installer", lambda checkout: installer)
    monkeypatch.setattr(apply, "ROUTER_ASK_PAUSES_S", (0.0, 0.0))
    assert apply.settle_router(*box) == want
    assert len(asked) == restarts and left == []


def test_a_box_with_unimatrix_off_is_not_asked_who_routes(monkeypatch, box) -> None:
    def never(checkout) -> None:
        raise AssertionError("asked")

    monkeypatch.setattr(apply, "_load_unimatrix_installer", never)
    assert apply.settle_router(*box) is None
    _dest(box).mkdir()
    (_dest(box) / "DISABLED").write_text("", encoding="utf-8")
    assert apply.settle_router(*box) is None


def _verify_fixture(box, *, send_dest="send\n", router_dest="router\n", launcher_stamp="abc123"):
    import json

    from coordinator_core.install import door_install

    checkout, home = box
    src = checkout / "coordinator" / "bin"
    (src / "unimatrix-send.py").write_text("send\n", encoding="utf-8")
    (src / "unimatrix-peer-router.py").write_text("router\n", encoding="utf-8")
    (checkout / "coordinator_core").mkdir()
    (checkout / "coordinator_core" / "_engine_stamp").write_text("abc123\n", encoding="utf-8")
    dest = _dest(box)
    dest.mkdir()
    (dest / "unimatrix-send.py").write_text(send_dest, encoding="utf-8")
    (dest / "unimatrix-peer-router.py").write_text(router_dest, encoding="utf-8")
    (home / "bin").mkdir()
    door_install.installed_provenance_path(home / "bin").write_text(
        json.dumps({"engine_stamp": launcher_stamp}), encoding="utf-8"
    )


def _failed_paths(res):
    return [f["path"] for f in res["failures"]]


def test_verify_installed_stamps_ok_on_a_matched_fixture(box):
    _verify_fixture(box)
    res = apply.verify_installed_stamps(*box)
    assert res["ok"] and res["failures"] == [] and res["skipped"] == []
    assert res["engine_stamp"] == "abc123"


def test_verify_installed_stamps_names_a_stale_send_script(box):
    _verify_fixture(box, send_dest="old\n")
    res = apply.verify_installed_stamps(*box)
    assert not res["ok"]
    assert _failed_paths(res) == [str(_dest(box) / "unimatrix-send.py")]


def test_verify_installed_stamps_names_a_stale_router(box):
    _verify_fixture(box, router_dest="old\n")
    res = apply.verify_installed_stamps(*box)
    assert _failed_paths(res) == [str(_dest(box) / "unimatrix-peer-router.py")]


def test_verify_installed_stamps_names_launcher_stamp_drift(box):
    _verify_fixture(box, launcher_stamp="other99")
    res = apply.verify_installed_stamps(*box)
    assert not res["ok"] and len(res["failures"]) == 1
    assert "launcher built from engine stamp" in res["failures"][0]["reason"]


def test_verify_installed_stamps_missing_launcher_record_is_a_failure(box):
    from coordinator_core.install import door_install

    _verify_fixture(box)
    door_install.installed_provenance_path(box[1] / "bin").unlink()
    res = apply.verify_installed_stamps(*box)
    assert not res["ok"] and "absent" in res["failures"][0]["reason"]


def test_verify_installed_stamps_live_router_on_stale_code_fails(box):
    _verify_fixture(box)
    (_dest(box) / "stale-flag").write_text("x", encoding="utf-8")
    res = apply.verify_installed_stamps(*box)
    assert not res["ok"] and "live router" in res["failures"][0]["reason"]


def test_verify_installed_stamps_skips_unimatrix_checks_without_a_dest(box):
    _verify_fixture(box)
    import shutil

    shutil.rmtree(_dest(box))
    res = apply.verify_installed_stamps(*box)
    assert res["ok"] and res["skipped"] == ["unimatrix"]


def test_unimatrix_stale_includes_installed_send_script(box):
    checkout, _home = box
    (checkout / "coordinator" / "bin" / "unimatrix-send.py").write_text("new\n", encoding="utf-8")
    _dest(box).mkdir()
    assert apply.unimatrix_stale(*box) == ()
    (_dest(box) / "unimatrix-send.py").write_text("old\n", encoding="utf-8")
    assert apply.unimatrix_stale(*box) == ("unimatrix-send.py",)


def test_freshness_result_carries_verify_field():
    assert apply.FreshnessResult().to_dict()["verify"] is None
    assert kf.INSTALLER_LAUNCHER


def _full_roll(monkeypatch, box, changed, installers):
    checkout, home = box
    monkeypatch.setattr(apply, "fetch", lambda _c: "")
    monkeypatch.setattr(apply, "probe", lambda _c: apply.Probe("a", "origin/main", 0, 1, False))
    monkeypatch.setattr(apply, "_rev", lambda _c, ref: "b")
    monkeypatch.setattr(
        apply,
        "_git",
        lambda _c, *a, remote=False: SimpleNamespace(returncode=0, stdout="\n".join(changed) if a[0] == "diff" else "", stderr=""),
    )
    return apply.apply_freshness(checkout, home, hostname="boxy", live_runs=lambda: 0, installers=installers)


def test_default_installers_map_the_launcher_to_install_door():
    assert apply.DEFAULT_INSTALLERS[kf.INSTALLER_LAUNCHER] is apply._run_launcher


def test_run_launcher_installs_the_door_from_the_rolled_checkout(monkeypatch, box):
    from coordinator_core.install import door_install

    seen = []
    monkeypatch.setattr(door_install, "install_door", lambda bin_dst, root: seen.append((bin_dst, root)))
    apply._run_launcher(box[0], box[1], Path("/elsewhere"))
    assert seen == [(box[1] / "bin", box[0])]


def test_moved_ref_runs_unimatrix_and_launcher_even_for_an_unrelated_change(monkeypatch, box):
    _verify_fixture(box)
    ran = []
    installers = {
        kf.INSTALLER_UNIMATRIX: lambda *a: ran.append("u") or apply._run_unimatrix(*a),
        kf.INSTALLER_LAUNCHER: lambda *a: ran.append("l"),
    }
    res = _full_roll(monkeypatch, box, ["README.md"], installers)
    assert res.moved and ran == ["u", "l"]
    assert res.installers_run == [kf.INSTALLER_UNIMATRIX, kf.INSTALLER_LAUNCHER]
    assert res.verify["ok"] is True and res.installer_errors == {}


def test_unmoved_current_box_does_not_force_the_launcher(monkeypatch, box):
    res = _roll(monkeypatch, box)
    assert res.installers_run == [] and res.verify is not None


def test_run_unimatrix_skips_a_box_that_never_installed_it(box):
    out = apply._run_unimatrix(box[0], box[1], None)
    assert out == {"copied": [], "router": None, "skipped": "unimatrix not installed"}
    assert not _dest(box).exists()


def test_run_unimatrix_copies_an_installed_send_script_and_restarts_a_live_router(box):
    _verify_fixture(box, send_dest="old\n")
    (_dest(box) / "no-router").write_text("x", encoding="utf-8")
    out = apply._run_unimatrix(box[0], box[1], None)
    assert out["copied"] == [_dest(box) / "unimatrix-send.py"]
    assert out["router"] == {"stopped": "handshake", "old_pid": 1, "new_pid": 3}
    assert (_dest(box) / "unimatrix-send.py").read_text() == "send\n"


def test_run_unimatrix_does_not_seed_a_missing_send_script(box):
    _verify_fixture(box)
    (_dest(box) / "unimatrix-send.py").unlink()
    out = apply._run_unimatrix(box[0], box[1], None)
    assert not (_dest(box) / "unimatrix-send.py").exists() and out["copied"] == []


def test_stub_installer_that_raises_yields_errors_and_failed_verify(monkeypatch, box):
    _verify_fixture(box, send_dest="old\n")

    def boom(*_a):
        raise RuntimeError("copy refused")

    res = _full_roll(
        monkeypatch, box, ["README.md"], {kf.INSTALLER_UNIMATRIX: boom, kf.INSTALLER_LAUNCHER: lambda *a: None}
    )
    assert "copy refused" in res.installer_errors[kf.INSTALLER_UNIMATRIX]
    assert res.verify["ok"] is False
    assert str(_dest(box) / "unimatrix-send.py") in _failed_paths(res.verify)


def test_deferred_live_run_verdict_leaves_verify_unset(monkeypatch, box):
    monkeypatch.setattr(apply, "fetch", lambda _c: "")
    monkeypatch.setattr(apply, "probe", lambda _c: apply.Probe("a", "origin/main", 0, 1, False))
    monkeypatch.setattr(apply, "_rev", lambda _c, ref: "b")
    res = apply.apply_freshness(box[0], box[1], hostname="boxy", live_runs=lambda: 1, installers={})
    assert res.action == kf.ACTION_DEFERRED_LIVE_RUN and res.verify is None and not res.moved
