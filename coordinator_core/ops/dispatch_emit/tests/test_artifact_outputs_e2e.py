"""Plan-to-brief-to-landing regression for typed artifact outputs: read_spine -> build_waves -> brief -> dispatch.land_run, with a fake Desktop."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
import yaml

from coordinator_core import machine_resolver
from coordinator_core.ops.dispatch_emit import emit, land_run
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, RECORD_DIR_ROOT, RUN_DIR_ROOT, StageManifest
from coordinator_core.ops.dispatch_emit.spine_read import InvalidFieldTypeError, read_spine
from coordinator_core.ops.dispatch_emit.tests import test_land_run_product as prod
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.wave_map import build_waves

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

FIXTURE = Path(__file__).parent / "fixtures" / "artifact_outputs_replay.md"
PLAN = "docs/plans/2026-12/artifact-replay.md"
SIZING = "state/sizings/s.yaml"
SOURCE = "Please put the HTML report on my Desktop under reports/."
PAYLOAD = "<html>report</html>\n"
RUN = prod.RUN


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "FakeDesktop"
    root.mkdir()
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(root) if key == "paths.desktop_root" else None
    )
    return root


def _rows(path: Path = FIXTURE) -> dict:
    return {r.id: r for w in build_waves(read_spine(path)) for r in w}


def _scope(row) -> str:
    return emit._declared_scope_block(row, plan_path=PLAN)


def _produce_path(row) -> Path:
    listed = re.findall(r"- `([^`]*report\.html)`", _scope(row))
    assert len(listed) == 1, _scope(row)
    return Path(listed[0])


def _commit_plan(root: Path, plan_text: str, source: str = SOURCE) -> None:
    prod._write(root, PLAN, plan_text)
    prod._write(root, SIZING, json.dumps({"requirement_register": {"rows": [{"id": "R1", "source_text": source}]}}))
    prod._git(["add", "."], root)
    prod._git(["commit", "-q", "-m", "plan"], root)


def _land(root: Path, row_id: str, monkeypatch: pytest.MonkeyPatch, source: str = SOURCE) -> dict:
    marker = f"{RUN_DIR_ROOT}/{RUN}/commit-request.txt"
    # The ask's own bookkeeping chunk (the sizing record) is the one path a real marker carries beside a pathless row.
    sizing = json.dumps({"status": "routed", "requirement_register": {"rows": [{"id": "R1", "source_text": source}]}})
    journaled_write(root, RUN, SIZING, sizing)
    prod._author(root, SIZING, sizing)
    request = CommitRequest(
        chunks=(ChunkCommit(id=row_id, title="t", paths=()), ChunkCommit(id="SZ", title="sizing record", paths=(SIZING,))),
        plan_path=PLAN,
        deliverable_id="dlv-artifact-replay",
    )
    prod._write(root, marker, render_marker(request) + "\n")
    manifest = StageManifest(run_dir=f"{RUN_DIR_ROOT}/{RUN}", rows=(), review_declared_paths=(), marker_path=marker)
    prod._write(root, f"{RECORD_DIR_ROOT}/{RUN}/manifest.json", json.dumps(manifest.to_json()))
    prod._write(root, prod.SCRIPT, f"{ASK_MANIFEST_MARKER}{RECORD_DIR_ROOT}/{RUN}/manifest.json\n")
    monkeypatch.setattr(land_run, "_ledger_gate", lambda *a, **k: (None, None, []))
    return land_run._handler(
        {
            "script_path": prod.SCRIPT, "incomplete_chunks": [row_id], "inline_review": dict(prod.REVIEWED),
            "session_id": prod.SELF, "run_id": RUN,
        },
        repo_root=root / ".git",
    )


def _produce(row, root: Path) -> None:
    """The executor's act: write the artifact at the path its brief names."""
    src = _produce_path(row)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(PAYLOAD, encoding="utf-8")


def _dirty(root: Path) -> set:
    return {ln[3:] for ln in prod._git(["status", "--porcelain", "-uall"], root).splitlines()}


def test_artifact_only_row_brief_lists_the_produce_path_and_no_blanket_no_files_claim() -> None:
    rows = _rows()
    block = _scope(rows["A1"]).split("## Files you may write")[1]
    assert "creates or modifies NO files" not in block
    assert str(_produce_path(rows["A1"])).endswith("report.html")
    assert list(rows["A1"].writes) == []
    assert emit._declared_paths(rows["A1"]) == []


def test_empty_row_with_no_outputs_stays_blocked() -> None:
    block = _scope(_rows()["E1"])
    assert "creates or modifies NO files" in block


def test_artifact_only_row_lands_complete_with_the_file_on_the_fake_desktop(repo, desktop, monkeypatch) -> None:  # noqa: F811
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce(_rows()["A1"], repo)

    out = _land(repo, "A1", monkeypatch)

    delivered = desktop / "reports" / "report.html"
    assert delivered.read_text(encoding="utf-8") == PAYLOAD, out
    sha = hashlib.sha256(delivered.read_bytes()).hexdigest()
    record = json.loads((repo / RECORD_DIR_ROOT / RUN / "artifact-delivery.json").read_text(encoding="utf-8"))
    assert record[0]["sha256"] == sha and record[0]["destination"] == str(delivered.resolve())
    assert "A1" not in json.dumps(out.get("stranded") or {}), out
    product_dirty = {p for p in _dirty(repo) if not p.startswith(("state/", "scratch/", ".coordinator-local/"))}
    assert product_dirty <= {prod.SCRIPT}
    committed = prod._git(["show", "--name-only", "--format=", out["sha"]], repo).split()
    in_head = prod._git(["ls-tree", "-r", "--name-only", "HEAD"], repo).split()
    assert not [p for p in in_head if p.startswith("reports/") or p.endswith(".html")]
    assert SIZING in committed


def test_sibling_destination_is_refused_and_nothing_lands_on_the_desktop(repo, desktop, monkeypatch) -> None:  # noqa: F811
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce(_rows()["S1"], repo)

    out = _land(repo, "S1", monkeypatch)

    assert not any(desktop.rglob("*.html"))
    assert "destination-mismatch" in json.dumps(out), out


def test_quote_the_pm_row_does_not_carry_is_refused(repo, desktop, monkeypatch) -> None:  # noqa: F811
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce(_rows()["M1"], repo)

    out = _land(repo, "M1", monkeypatch)

    assert not any(desktop.rglob("*.html"))
    assert "authority-quote-not-in-row" in json.dumps(out), out


def test_row_with_no_authority_is_refused_at_plan_read(tmp_path: Path) -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    start = text.index("      authority:")
    end = text.index("  agent_type", start)
    stripped = tmp_path / "no-authority.md"
    stripped.write_text(text[:start] + text[end:], encoding="utf-8")
    with pytest.raises(InvalidFieldTypeError, match="authority-missing"):
        read_spine(stripped)


def test_row_with_tracked_writes_and_artifact_outputs_is_delivered_and_never_completed_by_it(repo, desktop) -> None:  # noqa: F811
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce(_rows()["T1"], repo)
    request = CommitRequest(
        chunks=(ChunkCommit(id="T1", title="t", paths=("docs/t1.md",)),), plan_path=PLAN, deliverable_id="d",
    )
    plan_text = FIXTURE.read_text(encoding="utf-8")

    pending: dict = {}
    delivered, refused = land_run._artifact_delivered(
        repo, request, {"T1"}, set(), plan_text, repo / RECORD_DIR_ROOT / RUN, pending
    )
    assert not (desktop / "reports" / "report.html").exists()
    land_run._deliver_pending(repo, pending, {"committed": True})

    assert (desktop / "reports" / "report.html").read_text(encoding="utf-8") == PAYLOAD
    assert "T1" in delivered and not refused
    assert land_run._chunk_writes(request, "T1")


def _pending_for(row_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit import artifact_outputs as ao

    raw = next(r for r in read_spine_raw() if r["id"] == row_id)
    entries = ao.parse(row_id, raw["artifact_outputs"])
    produce_dir = emit._sidecar_dir_memo(emit._SIDECAR_WORKFLOW, emit._sidecar_run_key(PLAN), row_id)
    return {row_id: (entries, Path("."), produce_dir)}


def read_spine_raw() -> list:
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    return list(load_rows_memo(FIXTURE.read_text(encoding="utf-8")).rows)


def test_a_reply_that_committed_nothing_delivers_nothing(repo, desktop, tmp_path) -> None:  # noqa: F811
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce(_rows()["A1"], repo)
    pending = _pending_for("A1")
    pending["A1"] = (pending["A1"][0], tmp_path / "rec", pending["A1"][2])

    for reply in ({"committed": False}, {}, {"committed": None}):
        out = land_run._deliver_pending(repo, pending, reply)
        assert out == reply and "artifact_delivery" not in out
    assert not any(desktop.rglob("*.html"))

    out = land_run._deliver_pending(repo, pending, {"committed": True})
    assert (desktop / "reports" / "report.html").read_text(encoding="utf-8") == PAYLOAD
    assert out["artifact_delivery"]["A1"][0]["row"] == "A1"


def test_tracked_writes_row_with_missing_artifact_is_refused(repo, desktop) -> None:  # noqa: F811
    request = CommitRequest(
        chunks=(ChunkCommit(id="T1", title="t", paths=("docs/t1.md",)),), plan_path=PLAN, deliverable_id="d",
    )
    _commit_plan(repo, FIXTURE.read_text(encoding="utf-8"))
    _produce_path(_rows()["T1"]).unlink(missing_ok=True)
    delivered, refused = land_run._artifact_delivered(
        repo, request, {"T1"}, set(), FIXTURE.read_text(encoding="utf-8"), repo / RECORD_DIR_ROOT / RUN
    )
    assert not delivered and "produce-missing" in refused["T1"]
    assert not any(desktop.rglob("*.html"))


def test_landing_replaces_both_reviewed_build_outputs(repo, tmp_path, monkeypatch) -> None:  # noqa: F811
    build = tmp_path / "build"
    build.mkdir()
    monkeypatch.setattr(
        machine_resolver, "registry_get", lambda key: str(build) if key == "paths.build_root" else None
    )
    row = dict(next(raw for raw in read_spine_raw() if raw["id"] == "A1"))
    row["artifact_outputs"] = []
    launchers = {"baseline.py": b"print('baseline')\n", "side.py": b"print('side')\n"}
    produce_dir = Path(emit._sidecar_dir_memo(emit._SIDECAR_WORKFLOW, emit._sidecar_run_key(PLAN), "A1"))
    (produce_dir / "out").mkdir(parents=True, exist_ok=True)
    for name, payload in launchers.items():
        destination = f"build:repair/{name}"
        prior = f"# prior {name}\n".encode()
        target = build / "repair" / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(prior)
        (produce_dir / "out" / name).write_bytes(payload)
        row["artifact_outputs"].append({
            "produce": f"run_dir:out/{name}", "deliver_to": destination,
            "authority": {"sizing": SIZING, "row": "R1", "quote": "replace both launchers", "destination": destination},
            "preimage_sha256": hashlib.sha256(prior).hexdigest(),
            "reviewed_sha256": hashlib.sha256(payload).hexdigest(),
        })
    plan_text = f"---\ndeliverable_id: dlv-artifact-replay\n---\n\n## Tasks\n\n```yaml plan-tasks\n{yaml.safe_dump([row])}```\n"
    source = "Please replace both launchers under the repair build directory."
    _commit_plan(repo, plan_text, source)

    out = _land(repo, "A1", monkeypatch, source)

    assert out.get("committed") is True, out
    records = out["artifact_delivery"]["A1"]
    assert len(records) == len(launchers)
    for record, (name, payload) in zip(records, launchers.items(), strict=True):
        target = build / "repair" / name
        assert target.read_bytes() == payload
        compile(target.read_bytes(), str(target), "exec")
        assert record["destination"] == str(target.resolve())
        assert record["sha256"] == hashlib.sha256(payload).hexdigest()
    assert json.loads((repo / RECORD_DIR_ROOT / RUN / "artifact-delivery.json").read_text()) == records
    assert not any(name in prod._git(["show", "--name-only", "--format=", "HEAD"], repo) for name in launchers)
