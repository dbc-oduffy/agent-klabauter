"""Only the serving engine in its standard service folder writes `<settings home>/state/warm-stall-dir.txt`: a context a test,
a falsifier or a benchmark builds, or a server with a redirected service folder, leaves the box's pointer alone."""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from coordinator_core import win_portability
from coordinator_core.warm import breadcrumb, server

_LIVE = "C:/live/stall-dumps"


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "settings"
    (home / "state").mkdir(parents=True)
    pointer = home / "state" / server.STALL_DIR_POINTER_NAME
    pointer.write_text(_LIVE, encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda _root=None: tmp_path / "svc")
    monkeypatch.setattr(server, "_offload_fs", lambda fn, *args: fn(*args))
    ctx = server._ServerContext(name="p", sid="s", version_state=None, engine_root=tmp_path)
    yield ctx, pointer
    if ctx._dispatch_pool is not None:
        ctx._dispatch_pool.shutdown(wait=False, cancel_futures=True)


def test_a_context_built_outside_the_serving_process_keeps_the_live_pointer(rig) -> None:
    ctx, pointer = rig
    ctx._ensure_dispatch_pool()
    assert pointer.read_text(encoding="utf-8") == _LIVE


def test_the_serving_engine_still_names_its_own_dir(rig, tmp_path: Path) -> None:
    ctx, pointer = rig
    ctx.publishes_stall_dir = True
    ctx._ensure_dispatch_pool()
    assert pointer.read_text(encoding="utf-8") == str(tmp_path / "svc" / server._STALL_DUMPS_DIRNAME)


def test_a_redirected_service_folder_does_not_own_the_pointer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path))
    assert not server._owns_stall_dir_pointer()
    monkeypatch.delenv(breadcrumb.RUNTIME_BASE_ENV)
    assert server._owns_stall_dir_pointer()


@pytest.mark.parametrize("redirected", [False, True])
def test_the_boot_decides_it_before_the_first_pool_is_built(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, redirected) -> None:
    class Prewarm(Exception):
        pass

    class Context(types.SimpleNamespace):
        replace_held_workers = None

        def start_boot_prewarm(self) -> None:
            raise Prewarm(self.publishes_stall_dir)

    if redirected:
        monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path))
    else:
        monkeypatch.delenv(breadcrumb.RUNTIME_BASE_ENV, raising=False)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: tmp_path)
    elected = types.SimpleNamespace(endpoint="e", identity="i", listen_socket=None, endpoint_path=None)
    monkeypatch.setattr(server, "_BootVersionState", lambda _root: types.SimpleNamespace(server_sha="x"))
    monkeypatch.setattr(server, "_ServerContext", Context)
    for name in ("_elect_windows_pipe", "_elect_unix_socket_endpoint"):
        monkeypatch.setattr(server, name, lambda *_a: elected)
    for owner, names in (
        (server, "_log_priority_boost _raise_engine_priority _spawn_epoch_from_env _warn_box_sidecar_drift "
                 "_declare_execution_route _scrub_test_harness_env _pin_cwd _register_stack_dump_signal "
                 "_start_dump_request_poll _suppress_pool_worker_consoles _select_darwin_worker_executable "
                 "_seed_worker_environment _record_own_boot _after_first_pool_answer _boot_legacy_token "
                 "_bind_token_skew_alias _enable_headroom_pool_sizing"),
        (server.hang_restart, "apply_service_affinity set_worker_replacer"),
        (server.idle, "ladder_gone_tombstoned"),
        (breadcrumb, "publish_marker_blocks_boot write_breadcrumb svc_dir"),
        (server.skew, "compute_client_token"),
        (win_portability, "install_console_less_spawn_default"),
    ):
        for name in names.split():
            monkeypatch.setattr(owner, name, lambda *_a, **_k: None)
    with pytest.raises(Prewarm) as decided:
        server._run_guarded()
    assert decided.value.args == (not redirected,)
