"""The installed router copy verifies a roll-call send through the engine-root ladder, not its own parents[N]."""
import importlib.util
import json
import re
import shutil
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
RID = "rc-installed-layout-1"

STUB_ROLL_CALL = '''
import json
from pathlib import Path

def load_record(roll_call_id):
    path = Path(__file__).resolve().parents[2] / "records" / (roll_call_id + ".json")
    return json.loads(path.read_text()) if path.is_file() else None
'''


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """Router copied beside a vendored lib/ under a settings home outside any checkout; the engine is only registered in machine-local."""
    settings = tmp_path / "settings"
    unimatrix = settings / "unimatrix"
    unimatrix.mkdir(parents=True)
    shutil.copy2(BIN / "unimatrix-peer-router.py", unimatrix / "unimatrix-peer-router.py")
    shutil.copytree(BIN / "lib", unimatrix / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    engine = tmp_path / "engine"
    (engine / "coordinator_core" / "group_em").mkdir(parents=True)
    (engine / "coordinator_core" / "_engine_stamp").write_text("stamp\n")
    (engine / "coordinator_core" / "__init__.py").write_text("")
    (engine / "coordinator_core" / "group_em" / "__init__.py").write_text("")
    (engine / "coordinator_core" / "group_em" / "roll_call.py").write_text(STUB_ROLL_CALL)
    (engine / "records").mkdir()
    (settings / "machine-local").mkdir()
    (settings / "machine-local" / ".agent-klabauter-root").write_text(str(engine) + "\n")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    for name in [n for n in sys.modules if n == "coordinator_core" or n.startswith("coordinator_core.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(engine)])
    spec = importlib.util.spec_from_file_location("installed_router_under_test", unimatrix / "unimatrix-peer-router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod, engine
    for name in [n for n in sys.modules if n == "coordinator_core" or n.startswith("coordinator_core.")]:
        sys.modules.pop(name, None)


def write_record(engine, rid, deadline):
    (engine / "records" / (rid + ".json")).write_text(json.dumps({"deadline": deadline, "deadlines": {"checkin": deadline}}))


def refusal(mod, rid=RID):
    req = {"roll_call_id": rid, "as": mod.ROLL_CALL_PARTY_PREFIX + rid}
    return mod.Router._roll_call_party_refusal(None, req)


def test_open_roll_call_is_admitted_from_the_installed_layout(installed):
    mod, engine = installed
    write_record(engine, RID, time.time() + 600)
    assert refusal(mod) == ""


def test_closed_missing_and_unreadable_records_are_refused(installed):
    mod, engine = installed
    write_record(engine, RID, time.time() - 5)
    assert "is closed" in refusal(mod)
    assert "is not open on this box" in refusal(mod, "rc-installed-layout-absent")
    (engine / "records" / (RID + ".json")).write_text("{not json")
    assert "cannot be verified" in refusal(mod)


def test_no_resolvable_engine_is_refused_fail_closed(installed, monkeypatch):
    mod, engine = installed

    def boom(_script_file):
        raise RuntimeError("no engine")

    monkeypatch.setattr(mod._sibling("lib/cc_invoke.py", "unimatrix_cc_invoke"), "resolve_engine_root", boom)
    out = refusal(mod)
    assert "cannot be verified" in out and "no engine root" in out


def test_resolved_root_without_coordinator_core_is_refused(installed, monkeypatch, tmp_path):
    mod, engine = installed
    monkeypatch.setattr(mod._sibling("lib/cc_invoke.py", "unimatrix_cc_invoke"), "resolve_engine_root",
                        lambda _f: str(tmp_path))
    assert "cannot be verified" in refusal(mod)


def test_router_has_no_parents_index_assumption_beside_its_coordinator_core_import():
    lines = (BIN / "unimatrix-peer-router.py").read_text().splitlines()
    assert any(re.search(r"\bfrom coordinator_core\b|\bimport coordinator_core\b", line) for line in lines)
    offenders = [n + 1 for n, line in enumerate(lines) if re.search(r"\.parents\[\d+\]", line)]
    assert offenders == [], f"parents[N] path assumptions in the router at lines {offenders}"
