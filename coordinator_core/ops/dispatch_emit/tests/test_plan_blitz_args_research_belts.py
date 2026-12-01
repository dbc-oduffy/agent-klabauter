"""plan_blitz_args.pre_planning and emit-wave-fire's per-baton `prePlanning` arg, driven with fixture plugins."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import plan_blitz_args as pba
from coordinator_core.ops.dispatch_emit.research_belt_gate_op import OP_NAME

_BIN = Path(__file__).resolve().parents[4] / "coordinator" / "bin"
_spec = importlib.util.spec_from_file_location("emit_wave_fire_belts", _BIN / "emit-wave-fire.py")
ewf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ewf)



@pytest.fixture(autouse=True)
def _bin_on_path(monkeypatch):
    # external-constraint: emit-wave-fire.py lazily `import lib`, which resolves only with coordinator/bin on sys.path.
    monkeypatch.syspath_prepend(str(_BIN))


SIZING_REL = "state/sizings/s1.yaml"
BATON_REL = "state/handoffs/b1.md"
TRIGGER = {"kind": "path-segment", "value": "Source"}


def _belt_plugin(base: Path, name: str, min_sizing: str = "M") -> Path:
    root = base / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    (root / "agents").mkdir()
    (root / "agents" / "belt.md").write_text("---\nname: belt\nmodel: opus\n---\n", encoding="utf-8")
    (root / "pre-planning-stage.json").write_text(
        json.dumps({
            "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:belt",
            "min_sizing": min_sizing, "write_triggers": [TRIGGER],
        }),
        encoding="utf-8",
    )
    return root


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "no-install"))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "no-claude-home"))
    monkeypatch.delenv("COORDINATOR_PLUGIN_ROOTS", raising=False)
    monkeypatch.setattr(
        ewf, "_bind",
        lambda script_path, args, live=False: "const args = " + json.dumps(args) + ";\n",
    )


def _declare(monkeypatch, *roots: Path) -> None:
    monkeypatch.setenv("COORDINATOR_PLUGIN_ROOTS", os.pathsep.join(str(r) for r in roots))


def _sizing(tshirt="M", **over) -> dict:
    body = {
        "schema": "sizing-object", "status": "sized", "premise": {"provenance": "unrecorded"},
        "detents": [], "fork": None, "xl_exit": None, "appetite": "medium",
        "estimate": {"tshirt": tshirt, "provisional": True}, "route": "plan",
        "interaction_mode": "hands-on", "intent": "do the thing",
        "exit_criterion": {
            "statement": "it works",
            "accepted": {"pm_quote": "ok", "on": "2026-10-01", "mode": "hands-on"},
        },
    }
    body.update(over)
    return body


def _fire_from_sizing(tmp_path, monkeypatch, sizing) -> dict:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(sizing), encoding="utf-8")
    (tmp_path / "state" / "handoffs").mkdir(parents=True)
    (tmp_path / BATON_REL).write_text("---\nhandoff_id: hnd-1\ntitle: t\nstatus: open\n---\n", encoding="utf-8")
    (tmp_path / "trail").mkdir()
    (tmp_path / ".git").mkdir()
    plugin = tmp_path / "doctrine" / "coordinator"
    (plugin / "workflows").mkdir(parents=True)
    (plugin / "workflows" / "plan-blitz.mjs").write_text("// stub\n", encoding="utf-8")
    (plugin / "agents").mkdir()
    (plugin / "contract").mkdir()
    roster = {"tiers": {"M": {"reviewers": [{"agentType": "coordinator:staff-eng", "model": "opus"}]}}}
    (plugin / "contract" / "review-roster-fragment.json").write_text(
        json.dumps({"plan_review": roster}), encoding="utf-8"
    )
    monkeypatch.setattr(
        ewf, "_load_mint",
        lambda: lambda *a, **k: {"id": "hnd-1", "path": BATON_REL, "title": "t", "created": True},
    )
    rc = ewf.main([
        "--repo-root", str(tmp_path), "--trail-dir", str(tmp_path / "trail"),
        "--plugin-root", str(plugin), "--from-sizing", SIZING_REL, "--live-engine-tree", "--plan-only",
    ])
    assert rc == ewf.EXIT_OK
    text = (tmp_path / "trail" / "fire-0-1.mjs").read_text(encoding="utf-8")
    return json.loads(text[len("const args = "):].rstrip().rstrip(";"))["batons"][0]


def test_from_sizing_baton_carries_every_matching_provider(tmp_path, monkeypatch):
    _declare(monkeypatch, _belt_plugin(tmp_path / "plugins", "zeta-addon"), _belt_plugin(tmp_path / "plugins", "alpha-example-game-repo"))
    baton = _fire_from_sizing(tmp_path, monkeypatch, _sizing("M", writes=["Source/Game/A.cpp"]))
    pre = baton["prePlanning"]
    assert [p["plugin"] for p in pre["providers"]] == ["alpha-example-game-repo", "zeta-addon"]
    assert [p["agent_type"] for p in pre["providers"]] == ["alpha-example-game-repo:belt", "zeta-addon:belt"]
    assert pre["gate"] == OP_NAME
    assert pre["issues"] == []


def test_from_sizing_without_a_match_binds_no_key(tmp_path, monkeypatch):
    _declare(monkeypatch, _belt_plugin(tmp_path / "plugins", "alpha-example-game-repo"))
    baton = _fire_from_sizing(tmp_path, monkeypatch, _sizing("M", writes=["docs/readme.md"]))
    assert "prePlanning" not in baton


def test_from_sizing_with_no_plugin_is_unchanged(tmp_path, monkeypatch):
    _declare(monkeypatch)
    with_none = _fire_from_sizing(tmp_path, monkeypatch, _sizing("M", writes=["Source/A.cpp"]))
    assert "prePlanning" not in with_none


def test_size_below_the_floor_is_not_admitted(tmp_path, monkeypatch):
    _declare(monkeypatch, _belt_plugin(tmp_path / "plugins", "alpha-example-game-repo", min_sizing="L"))
    sizing = _sizing("M", writes=["Source/A.cpp"])
    assert pba.pre_planning(tmp_path, sizing) is None
    assert pba.pre_planning(tmp_path, _sizing("L", writes=["Source/A.cpp"]))["providers"][0]["plugin"] == "alpha-example-game-repo"


def test_wave_baton_binds_from_its_sizing_object(tmp_path, monkeypatch):
    _declare(monkeypatch, _belt_plugin(tmp_path / "plugins", "alpha-example-game-repo"))
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text(yaml.safe_dump(_sizing("M", writes=["Source/A.cpp"])), encoding="utf-8")
    record = {
        "id": "b1", "path": BATON_REL, "title": "t", "sized": True, "sizing_objects": [SIZING_REL],
        "execution_gate": {"open": True, "blocking": []},
    }
    entry = ewf._baton_arg(record, tmp_path)
    assert "prePlanning" not in entry
    ewf._bind_pre_planning(entry, ewf._first_sizing(record, tmp_path), tmp_path)
    assert entry["prePlanning"]["providers"][0]["plugin"] == "alpha-example-game-repo"
    bare = ewf._baton_arg({**record, "sizing_objects": []}, tmp_path)
    ewf._bind_pre_planning(bare, ewf._first_sizing({**record, "sizing_objects": []}, tmp_path), tmp_path)
    assert "prePlanning" not in bare


def test_repair_emit_never_binds_pre_planning():
    source = Path(ewf.__file__).read_text(encoding="utf-8")
    repair = source[source.index("def _emit_repair"):source.index("def _refuse_from_sizing")]
    assert "prePlanning" not in repair and "_bind_pre_planning" not in repair
