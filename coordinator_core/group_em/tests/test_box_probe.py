"""box_probe: capability record shape, zero spawns, and the box.json merge."""

from __future__ import annotations

import json
import platform
import subprocess

import pytest

from coordinator_core.group_em import box_probe, box_registry
from pathlib import Path


@pytest.fixture
def no_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*a, **k):
        raise AssertionError("probe must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)


def test_probe_shape_and_zero_spawn(no_spawn) -> None:
    cap = box_probe.probe()
    assert set(cap) == {"os", "arch", "cpu_count", "ram_mb", "python", "gpu", "has_p4", "has_ue"}
    assert set(cap["gpu"]) in ({"devices"}, {"unavailable"})
    assert cap["os"] and cap["python"]
    assert isinstance(cap["cpu_count"], int) and cap["cpu_count"] > 0
    assert isinstance(cap["ram_mb"], int) and cap["ram_mb"] > 0


def test_probe_os_and_arch_equal_the_platform_values() -> None:
    cap = box_probe.probe()
    assert (cap["os"], cap["arch"]) == (platform.system(), platform.machine())


def test_probe_reports_tool_presence(no_spawn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.group_em import placement

    cap = box_probe.probe()
    assert isinstance(cap["has_p4"], bool) and isinstance(cap["has_ue"], bool)

    monkeypatch.setattr(box_probe.shutil, "which", lambda name: None)
    monkeypatch.delenv("UE_ROOT", raising=False)
    monkeypatch.delenv("UNREAL_ENGINE_ROOT", raising=False)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "empty-registry"))
    absent = box_probe.probe()
    assert absent["has_p4"] is False and absent["has_ue"] is False
    assert placement.satisfies(absent, {"has_ue": True}) is False

    monkeypatch.setenv("UE_ROOT", str(tmp_path))
    monkeypatch.setattr(box_probe.shutil, "which", lambda name: "/bin/p4" if name == "p4" else None)
    present = box_probe.probe()
    assert present["has_ue"] is True and present["has_p4"] is True
    assert placement.satisfies(present, {"has_ue": True}) is True

    monkeypatch.setenv("UE_ROOT", str(tmp_path / "missing"))
    assert box_probe.probe()["has_ue"] is False

    monkeypatch.delenv("UE_ROOT")
    monkeypatch.setattr(box_probe.shutil, "which", lambda name: "/x" if name == "UnrealEditor-Cmd" else None)
    assert box_probe.probe()["has_ue"] is True


@pytest.fixture
def ue_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty registry dir as the only UE source: env vars and PATH are cleared."""
    reg = tmp_path / "registry"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.delenv("UE_ROOT", raising=False)
    monkeypatch.delenv("UNREAL_ENGINE_ROOT", raising=False)
    monkeypatch.setattr(box_probe.shutil, "which", lambda name: None)
    return reg


@pytest.mark.parametrize("filename", ["unreal.toml", "unreal.local.toml"])
@pytest.mark.parametrize("table", ["unreal.engines", "engines"])
@pytest.mark.parametrize("field", ["root", "editor_exe"])
def test_registry_engine_path_counts(
    ue_registry: Path, tmp_path: Path, no_spawn: None, filename: str, table: str, field: str
) -> None:
    target = tmp_path / "ue"
    if field == "root":
        target.mkdir()
    else:
        target.write_text("", encoding="utf-8")
    (ue_registry / filename).write_text(f"[{table}.5_8]\n{field} = '{target}'\n", encoding="utf-8")
    assert box_probe._has_ue() is True


def test_registry_engine_id_with_dot(ue_registry: Path, tmp_path: Path) -> None:
    (ue_registry / "unreal.toml").write_text(f"[unreal.engines.\"5.8\"]\nroot = '{tmp_path}'\n", encoding="utf-8")
    assert box_probe._has_ue() is True


def test_registry_any_engine_and_any_file_counts(ue_registry: Path, tmp_path: Path) -> None:
    (ue_registry / "unreal.local.toml").write_text("not = [toml", encoding="utf-8")
    (ue_registry / "unreal.toml").write_text(
        f"[engines.5_6]\nroot = '{tmp_path / 'gone'}'\n[engines.5_8]\nroot = '{tmp_path}'\n", encoding="utf-8"
    )
    assert box_probe._has_ue() is True


@pytest.mark.parametrize(
    "body",
    [
        "[unreal.engines.5_8]\nroot = '{missing}'\neditor_exe = '{missing}'\n",
        "[unreal.engines.5_8]\nroot = '{file}'\neditor_exe = '{dir}'\n",
        "[unreal.engines.5_8]\nroot = ''\neditor_exe = 0\n",
        "[unreal.engines.5_8]\nsource_root = '{dir}'\n",
        "[unreal]\ninstall_root = '{dir}'\nengine_root = '{dir}'\n",
        "[unreal.engines.5_8]\nroot = '{dir}'\nbroken = [",
    ],
)
def test_registry_without_an_engine_is_false(ue_registry: Path, tmp_path: Path, body: str) -> None:
    file = tmp_path / "file"
    file.write_text("", encoding="utf-8")
    text = body.format(missing=tmp_path / "gone", file=file, dir=tmp_path)
    (ue_registry / "unreal.local.toml").write_text(text, encoding="utf-8")
    assert box_probe._has_ue() is False


def test_ram_unknown_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(box_probe.host_sampler, "avail_mb", lambda: (None, None))
    assert box_probe._ram_mb() is None


def test_write_capability_mints_identity_and_records(tmp_path: Path, no_spawn) -> None:
    rec = box_probe.write_capability(tmp_path)
    box_id = box_registry.local_box_id(tmp_path)
    assert box_id != box_registry.LOCAL_BOX_ID
    on_disk = json.loads((tmp_path / "state" / "group-em" / "box.json").read_text(encoding="utf-8"))
    assert on_disk["box_id"] == box_id
    assert on_disk["capability"] == rec["capability"]
    assert set(on_disk["capability"]["gpu"]) in ({"devices"}, {"unavailable"})


def test_probe_gpu_is_static_rows_from_the_sampler(monkeypatch: pytest.MonkeyPatch, no_spawn) -> None:
    reading = {
        "gpus": [{"index": 0, "name": "G", "vram_total_mib": 32768, "vram_used_mib": 6144, "util_pct": 1}],
        "vram_by_pid": {},
    }
    monkeypatch.setattr(box_probe.gpu_sample, "sample", lambda: reading)
    assert box_probe.probe()["gpu"] == {"devices": [{"name": "G", "vram_total_mib": 32768, "unified": False}]}
    monkeypatch.setattr(box_probe.gpu_sample, "sample", lambda: {"gpu_unavailable": "nvml-absent"})
    assert box_probe.probe()["gpu"] == {"unavailable": "nvml-absent"}


def test_write_capability_keeps_existing_id_and_refreshes(tmp_path: Path) -> None:
    box_id = box_registry.ensure_identity(tmp_path)
    box_probe.write_capability(tmp_path)
    path = tmp_path / "state" / "group-em" / "box.json"
    stale = json.loads(path.read_text(encoding="utf-8"))
    stale["capability"] = {"os": "stale"}
    path.write_text(json.dumps(stale), encoding="utf-8")
    box_probe.write_capability(tmp_path)
    fresh = json.loads(path.read_text(encoding="utf-8"))
    assert fresh["box_id"] == box_id
    assert fresh["capability"]["os"] != "stale"
    assert "minted_at" in fresh


def test_stored_capability_reads_without_minting(tmp_path: Path) -> None:
    assert box_probe.stored_capability(tmp_path) is None
    assert not (tmp_path / "state").exists()
    box_registry.ensure_identity(tmp_path)
    assert box_probe.stored_capability(tmp_path) is None
    rec = box_probe.write_capability(tmp_path)
    assert box_probe.stored_capability(tmp_path) == rec["capability"]


@pytest.mark.parametrize("body", ["[1, 2]", "not json", '{"capability": "x"}'])
def test_stored_capability_refuses_malformed(tmp_path: Path, body) -> None:
    path = tmp_path / "state" / "group-em" / "box.json"
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")
    assert box_probe.stored_capability(tmp_path) is None


def test_write_capability_survives_non_dict_box_json(tmp_path: Path) -> None:
    path = tmp_path / "state" / "group-em" / "box.json"
    path.parent.mkdir(parents=True)
    path.write_text("[1, 2]", encoding="utf-8")
    box_probe.write_capability(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["box_id"].startswith("box-")
    assert "capability" in data


def test_stored_capability_reads_recorded_and_refuses_absent_or_empty(tmp_path: Path) -> None:
    assert box_probe.stored_capability(tmp_path) is None
    path = tmp_path / "state" / "group-em" / "box.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"capability": {}}), encoding="utf-8")
    assert box_probe.stored_capability(tmp_path) is None
    box_probe.write_capability(tmp_path)
    assert box_probe.stored_capability(tmp_path)["os"]


def test_an_unopenable_box_json_is_never_replaced_by_a_record_without_an_id(tmp_path, monkeypatch) -> None:
    import builtins

    import pytest

    box_id = box_registry.ensure_identity(tmp_path)
    path = box_registry._identity_path(tmp_path)
    before, real = path.read_bytes(), builtins.open

    def refuse(file, *args, **kwargs):
        if str(file) == str(path):
            raise PermissionError(13, "in use", str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", refuse)
    with pytest.raises(PermissionError):
        box_probe.write_capability(tmp_path)
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert box_probe.write_capability(tmp_path)["box_id"] == box_id
