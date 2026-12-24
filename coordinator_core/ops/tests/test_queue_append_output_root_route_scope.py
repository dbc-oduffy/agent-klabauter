"""
coordinator_core.ops.tests.test_queue_append_output_root_route_scope — the
``QUEUE_APPEND_OUTPUT_ROOT`` redirect is honoured on the in-process route only.

Purpose: ``QUEUE_APPEND_OUTPUT_ROOT`` is a property of a CALLING process (a
test redirecting its own writes into a tmpdir). Under the warm engine the op
executes inside a long-lived server whose environment was inherited from
whichever session spawned it, so one session's exported redirect becomes a
standing redirect for every OTHER session's writes that server handles, for
as long as it lives. Observed live: bug-backlog rows landing in
``pytest-of-<user>/pytest-*/…/state/bug-backlog/`` twice, from two different
shells, while the CLI printed a normal repo path and exited 0 — a silently
lost write.

``queue_append._output_root_override`` closes it by refusing the env read on
any route other than ``IN_PROCESS``. These tests pin both directions: the
genuine in-process test caller keeps working, and a served handler ignores
the server's inherited copy.

Bug: state/bug-backlog/2026-08-19-published-caller-imports-a-mirror-only-name-from-the-live-tree.yaml
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

from coordinator_core.ops import queue_append
from coordinator_core.telemetry import op_latency
from pathlib import Path


@pytest.fixture
def _redirect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(tmp_path))
    return str(tmp_path)


def test_in_process_route_honours_the_redirect(_redirect, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    assert op_latency.execution_route() == op_latency.IN_PROCESS
    assert queue_append._output_root_override() == _redirect


_PYTEST_STARTUP_PROBE = '''import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

route_env = "COORDINATOR_EXECUTION_ROUTE"
assert os.environ[route_env] == "warm_server"
routes_at_import = {}

class RouteImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            "coordinator_core.machine_local_spawn",
            "coordinator_core.telemetry.op_latency",
            "coordinator_core.ops.queue_append",
        }:
            routes_at_import.setdefault(fullname, os.environ.get(route_env))

class Probe:
    def pytest_collection_finish(self, session):
        actual_config = session.config.inipath
        assert actual_config == Path(sys.argv[1])
        assert session.items
        override = Path(os.environ["QUEUE_APPEND_OUTPUT_ROOT"])
        from coordinator_core.ops import queue_append

        # A resolved session would create an ownership marker under the override.
        with patch.object(queue_append, "resolve_current_session_id", return_value=None):
            destination = Path(queue_append._output_path(
                "lessons", "Pytest route isolation", Path.cwd(), None, "0" * 12,
            ))
        expected_parent = override / "state" / "lessons"
        print(
            f"{actual_config.name}: imports={routes_at_import}, "
            f"redirect_selected={destination.parent == expected_parent}"
        )
        assert "coordinator_core.telemetry.op_latency" in routes_at_import
        assert set(routes_at_import.values()) == {None}
        assert destination.parent == expected_parent
        assert not list(override.iterdir())

sys.meta_path.insert(0, RouteImports())
raise SystemExit(pytest.main(sys.argv[2:], plugins=[Probe()]))
'''


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    ("config", "node"),
    [
        (
            "pyproject.toml",
            "coordinator/tests/test_agent_sessions_schema.py::"
            "test_negative_path_rejects_non_string_agent_sessions_item",
        ),
        (
            "coordinator_core/pytest.ini",
            "coordinator_core/ops/tests/test_queue_append_output_root_route_scope.py::"
            "test_in_process_route_honours_the_redirect",
        ),
    ],
    ids=["root", "nested"],
)
def test_pytest_startup_clears_inherited_server_route(
    tmp_path: Path, config: str, node: str,
) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    override = tmp_path / "override"
    override.mkdir()
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env[op_latency.ROUTE_ENV] = op_latency.WARM_SERVER
    env[queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV] = str(override)
    result = subprocess.run(
        [
            sys.executable, "-c", _PYTEST_STARTUP_PROBE, str(repo_root / config),
            "-q", "-s", "--collect-only", "-p", "no:cacheprovider",
            "--basetemp", str(tmp_path / "child-temp"), str(repo_root / node),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "redirect_selected=True" in result.stdout


@pytest.mark.parametrize("route", [op_latency.WARM_SERVER, op_latency.HTTP_SERVER])
def test_served_routes_ignore_the_servers_inherited_redirect(_redirect, monkeypatch: pytest.MonkeyPatch, route) -> None:
    monkeypatch.setenv(op_latency.ROUTE_ENV, route)
    assert op_latency.execution_route() == route
    assert os.environ[queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV] == _redirect
    assert queue_append._output_root_override() is None


def test_absent_env_is_none_on_every_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, raising=False)
    for route in (op_latency.IN_PROCESS, op_latency.WARM_SERVER):
        monkeypatch.setenv(op_latency.ROUTE_ENV, route)
        assert queue_append._output_root_override() is None


def test_empty_env_value_is_not_treated_as_a_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, "")
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    assert queue_append._output_root_override() is None


# --- Swept-tmp-root refusal (2026-09-18) ------------------------------------
#
# Sibling hazard to the warm-server leak above: even on the genuine
# IN_PROCESS route, `QUEUE_APPEND_OUTPUT_ROOT` can name a temp-dir path a
# completed pytest run already tore down (a warm engine daemon started
# mid test-run bakes its spawner's env in forever). Honouring a swept root
# used to "succeed" anyway, because `os.makedirs(..., exist_ok=True)`
# silently recreated it — the entry landed in a directory nothing durable
# ever named, and was reported as written. `_output_root_override` must
# refuse this shape outright, not fall through to routing it as a real
# override.
#
# Bug: state/bug-backlog/2026-09-18-coordinator-queue-append-writes-into-a-swept-tmp-root.yaml


def _pin_temp_root(monkeypatch, root) -> None:
    """Make `root` the process temp root, so a path under it is a temp path wherever pytest put `tmp_path`."""
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.setenv("TMPDIR", str(root))


def test_swept_temp_root_refuses_even_in_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _pin_temp_root(monkeypatch, tmp_path)
    swept = tmp_path / "already-gone"
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(swept))
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    assert op_latency.execution_route() == op_latency.IN_PROCESS
    assert not swept.exists()
    with pytest.raises(queue_append._StaleIsolationRoot):
        queue_append._output_root_override()


def test_live_temp_root_is_still_honoured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    assert queue_append._output_root_override() == str(tmp_path)


# the memo's failure mode: an in-process caller inherits `QUEUE_APPEND_OUTPUT_ROOT`
# from a DIFFERENT, concurrent session's shell environment while that other
# session's temp root is still live (not swept). `_output_root_override` must
# now refuse the latch instead of honouring it unconditionally.


def test_foreign_session_live_root_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)

    monkeypatch.setattr(queue_append, "resolve_current_session_id", lambda *a, **k: "session-A")
    assert queue_append._output_root_override() == str(tmp_path)

    monkeypatch.setattr(queue_append, "resolve_current_session_id", lambda *a, **k: "session-B")
    with pytest.raises(queue_append._ForeignIsolationRoot):
        queue_append._output_root_override()


def test_same_session_reclaiming_its_own_root_is_still_honoured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    monkeypatch.setattr(queue_append, "resolve_current_session_id", lambda *a, **k: "session-A")

    assert queue_append._output_root_override() == str(tmp_path)
    # a second, later CLI invocation (fresh process, same session) reuses the
    # same override root without tripping the foreign-session refusal.
    assert queue_append._output_root_override() == str(tmp_path)


def test_unresolvable_session_id_leaves_ownership_unverified(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(queue_append._QUEUE_APPEND_OUTPUT_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(op_latency.ROUTE_ENV, raising=False)
    monkeypatch.setattr(queue_append, "resolve_current_session_id", lambda *a, **k: None)

    # no marker is written and no refusal happens -- unverifiable, not foreign.
    assert queue_append._output_root_override() == str(tmp_path)
    assert not os.path.exists(
        os.path.join(str(tmp_path), queue_append._SESSION_OWNER_MARKER_NAME)
    )


def test_is_swept_tmp_root_predicate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _pin_temp_root(monkeypatch, tmp_path)
    live = tmp_path / "still-here"
    live.mkdir()
    swept = tmp_path / "already-gone"
    assert queue_append._is_swept_tmp_root(str(swept)) is True
    assert queue_append._is_swept_tmp_root(str(live)) is False
    assert queue_append._is_swept_tmp_root("/no/such/repo/state/debt-backlog") is False


# --- Published-mirror refusal (2026-08-21) ---------------------------------
#
# Sibling hazard to this module's subject. `QUEUE_APPEND_OUTPUT_ROOT` sends a
# write somewhere the caller cannot see; the publish identifier transform does
# the same thing without anyone setting a variable, by rewriting the registry
# key this op reads so the PUBLISHED engine resolves "the central repo" to
# itself. Confirmed lost: two working files, gitignored in the mirror, exit 0.
#
# Backlink: state/bug-backlog/2026-08-20-central-scope-queue-entries-land-in-the-6a0c80dedc44.yaml


def test_agent_klabauter_root_refuses_a_root_that_is_the_published_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa

    monkeypatch.setattr(qa, "_engine_source_root", lambda: None)
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/publish-mirror")
    monkeypatch.setattr(qa, "_is_published_engine_mirror", lambda root: True)
    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "")

    with pytest.raises(qa._AgentKlabauterUnresolvable) as exc:
        qa._agent_klabauter_root()
    assert "PUBLISHED engine mirror" in str(exc.value)


def test_agent_klabauter_root_returns_a_live_working_tree_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa

    monkeypatch.setattr(qa, "_engine_source_root", lambda: None)
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/agent-klabauter")
    monkeypatch.setattr(qa, "_is_published_engine_mirror", lambda root: False)
    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "")

    assert qa._agent_klabauter_root() == "/repos/agent-klabauter"


def test_mirror_valued_env_override_falls_through_to_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa
    from coordinator_core.telemetry import op_latency

    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "/repos/publish-mirror")
    monkeypatch.setattr(op_latency, "execution_route", lambda: op_latency.IN_PROCESS)
    monkeypatch.setattr(qa, "_engine_source_root", lambda: None)
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/agent-klabauter")
    monkeypatch.setattr(qa, "_is_published_engine_mirror", lambda root: root == "/repos/publish-mirror")

    assert qa._agent_klabauter_root() == "/repos/agent-klabauter"


def test_mirror_valued_env_and_registry_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa
    from coordinator_core.telemetry import op_latency

    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "/repos/publish-mirror")
    monkeypatch.setattr(op_latency, "execution_route", lambda: op_latency.IN_PROCESS)
    monkeypatch.setattr(qa, "_engine_source_root", lambda: None)
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/publish-mirror")
    monkeypatch.setattr(qa, "_is_published_engine_mirror", lambda root: True)

    with pytest.raises(qa._AgentKlabauterUnresolvable):
        qa._agent_klabauter_root()


def test_transform_proof_key_wins_over_a_mirror_naming_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa

    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "")
    monkeypatch.setattr(qa, "_engine_source_root", lambda: "/repos/agent-klabauter")
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/publish-mirror")

    assert qa._agent_klabauter_root() == "/repos/agent-klabauter"


def test_absent_transform_proof_key_falls_through_to_the_repo_named_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import queue_append as qa

    monkeypatch.setattr(qa, "coordinator_engine_root_env", lambda _name: "")
    monkeypatch.setattr(qa, "_engine_source_root", lambda: None)
    monkeypatch.setattr(qa, "registry_get", lambda key: "/repos/agent-klabauter")
    monkeypatch.setattr(qa, "_is_published_engine_mirror", lambda root: False)

    assert qa._agent_klabauter_root() == "/repos/agent-klabauter"
