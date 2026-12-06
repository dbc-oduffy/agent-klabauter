"""statusline-copy prints each live registered session's full line and, on a tty, the same text as OSC 52."""
import base64
import importlib.util
import io
import json
import sys
from pathlib import Path
from uuid import UUID

import psutil
import pytest

from coordinator_core.agent_pipe.contract import peers_path
from coordinator_core.ops.workflow_fire.session_runs import SessionRun
from coordinator_core.session import external_registry
from coordinator_core.tui_status import fields
from coordinator_core.tui_status.session_status import SessionStatusStore, registered_session_owner

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import status_bar_line as sbl  # noqa: E402

_spec = importlib.util.spec_from_file_location("statusline_copy", BIN_DIR / "statusline-copy.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

FIRST_RUN = "warp-2026-12-02-first-workflow-20261202T123955-1ddeba"
SECOND_RUN = "warp-2026-12-02-second-workflow-20261202T123955-42d1de"
LIVE_LINES = [
    f"codex-first · wf {FIRST_RUN} running",
    f"codex-second · wf {SECOND_RUN} failed exit 2",
    "legacy-grok-idle",
]


@pytest.fixture
def live_pid(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    process = psutil.Process()
    started = process.create_time()
    store = SessionStatusStore()
    routes = {}
    rows = [
        ("codex", "codex-first", SessionRun(FIRST_RUN, "running"), False),
        ("codex", "codex-second", SessionRun(SECOND_RUN, "closed", "failed", exit_code=2), False),
        ("codex", "codex-ended", SessionRun("should-never-appear", "running"), True),
        ("grok", "grok-idle", None, False),
    ]
    for index, (provider, name, run, ended) in enumerate(rows, start=1):
        sid = str(UUID(int=index))
        folder = external_registry.registry_dir(provider=provider)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{sid}.json"
        row = {
            "schema_version": 1, "session_id": sid, "provider": provider, "pid": process.pid,
            "start_epoch": started, "observed_at": started + index, "cwd": str(tmp_path),
            "name": f"legacy-{name}", "registration_generation": f"generation-{index}",
        }
        path.write_text(json.dumps(row), encoding="utf-8")
        owner = registered_session_owner(sid)
        assert owner is not None
        store.publish(owner, run=run)
        if ended:
            row["ended_at"] = started + index
            path.write_text(json.dumps(row), encoding="utf-8")
        if provider == "codex":
            routes.setdefault(provider, {})[sid] = name
    route_path = peers_path().parent / "router" / "footer-routes.json"
    route_path.parent.mkdir(parents=True)
    route_path.write_text(json.dumps(routes), encoding="utf-8")
    return process.pid


def test_pid_filter_keeps_separate_live_sessions_and_omits_ended(live_pid, capsys):
    assert sc.main(["--pid", str(live_pid)]) == 0
    assert capsys.readouterr().out.splitlines() == LIVE_LINES
    assert sc.main(["--pid", str(live_pid + 1)]) == 1
    assert capsys.readouterr().out == ""


def test_session_id_selects_one_thread_under_a_shared_pid(live_pid, capsys):
    first, second, ended, grok = (str(UUID(int=i)) for i in (1, 2, 3, 4))
    assert sc.main(["--session-id", first]) == 0
    assert capsys.readouterr().out.splitlines() == [LIVE_LINES[0]]
    assert sc.main(["--session-id", second]) == 0
    assert capsys.readouterr().out.splitlines() == [LIVE_LINES[1]]
    assert sc.main(["--session-id", grok]) == 0
    assert capsys.readouterr().out.splitlines() == [LIVE_LINES[2]]
    for unknown in (ended, str(UUID(int=99)), "not-a-uuid"):
        assert sc.main(["--session-id", unknown]) == 1
        assert capsys.readouterr().out == ""
    assert sc.main(["--pid", str(live_pid)]) == 0
    assert capsys.readouterr().out.splitlines() == LIVE_LINES


def test_unreadable_registry_yields_nothing(monkeypatch):
    def boom():
        raise RuntimeError("x")

    monkeypatch.setattr(sbl, "_registry", boom)
    assert sc.session_lines() == []


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_non_tty_prints_plain_text_only(live_pid, capsys):
    assert sc.main([]) == 0
    out = capsys.readouterr().out
    assert out == "\n".join(LIVE_LINES) + "\n"


def test_copy_keeps_full_workflow_ids_during_route_resolver_upgrade(live_pid, monkeypatch, capsys):
    monkeypatch.delattr(fields, "resolve_name")
    assert sc.main([]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"legacy-{LIVE_LINES[0]}",
        f"legacy-{LIVE_LINES[1]}",
        LIVE_LINES[2],
    ]


def test_tty_also_emits_osc52_of_the_same_text(live_pid, monkeypatch):
    buf = _Tty()
    monkeypatch.setattr(sys, "stdout", buf)
    assert sc.main([]) == 0
    text = buf.getvalue()
    plain, _, tail = text.partition("\x1b]52;c;")
    assert tail.endswith("\x07")
    assert plain == "\n".join(LIVE_LINES) + "\n"
    assert base64.b64decode(tail[:-1], validate=True) == plain.removesuffix("\n").encode("utf-8")


def test_no_sessions_exits_nonzero_and_prints_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert sc.main([]) == 1
    assert capsys.readouterr().out == ""
