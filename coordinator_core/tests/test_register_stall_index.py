"""The stall index: what `stall_report` reads again, and the line scanner against the YAML readers."""
from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from coordinator_core import register_stall_index as rsi
from coordinator_core.ops import requirement_register as rr

TODAY = date(2026, 10, 9)
FLAT = "state/sizings/2026-09-01-s.yaml"
SHARD = "state/sizings/2026-09/2026-09-01-s.yaml"
PLAN = "docs/plans/p.md"


def _row(rid, status="open", **kw):
    row = {
        "id": rid, "source_text": f"text {rid}", "anchor": "s1", "surface": "ui",
        "status": status, "claimed_by": [], "wired": False, "met_by": [],
        "last_progress_at": None, "ruling": None,
    }
    row.update(kw)
    return row


def _sizing(rows):
    block = {"requirement_register": {"sources": [{"kind": "pm"}], "rows": rows}}
    return "status: routed\n" + yaml.safe_dump(block, sort_keys=False)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _plan(root: Path, rel: str, cite: str, extra: str = "", status: str = "executing") -> None:
    path = _write(root, rel, f"---\ncreated: 2026-09-01\nstatus: {status}\n"
                             f"sizing_object: {cite}\n{extra}---\nbody\n")
    old = (datetime(2026, 10, 9) - timedelta(days=10)).timestamp()
    os.utime(path, (old, old))


def _tree(root: Path) -> Path:
    _write(root, FLAT, _sizing([_row("loose")]))
    _write(root, "state/sizings/2026-09-02-t.yaml", _sizing([_row("other")]))
    _plan(root, PLAN, FLAT)
    return root


@pytest.fixture
def opened(monkeypatch):
    seen: list[str] = []
    real = builtins.open

    def spy(file, mode="r", *args, **kwargs):
        name = str(file).replace(os.sep, "/")
        if "r" in mode and name.endswith((".yaml", ".md")):
            seen.append(name.rsplit("/", 1)[1])
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    return seen


def test_only_changed_records_are_read_again(tmp_path, opened):
    root = _tree(tmp_path)
    first = rr.stall_report(root, TODAY)
    opened.clear()
    assert rr.stall_report(root, TODAY) == first and opened == []

    _write(root, FLAT, _sizing([_row("renamed-row")]))
    opened.clear()
    changed = rr.stall_report(root, TODAY)
    assert opened == ["2026-09-01-s.yaml"]
    assert any("row renamed-row" in line for line in changed.unclaimed_rows)

    (root / FLAT).unlink()
    assert not any("renamed-row" in line for line in rr.stall_report(root, TODAY).unclaimed_rows)


def test_a_fresh_interpreter_reads_no_record_again(tmp_path):
    root = _tree(tmp_path)
    rr.stall_report(root, TODAY)
    script = (
        "import builtins, datetime, sys\n"
        "from coordinator_core.ops import requirement_register as rr\n"
        "real = builtins.open\n"
        "def spy(f, *a, **k):\n"
        "    assert not str(f).endswith(('.yaml', '.md')), f\n"
        "    return real(f, *a, **k)\n"
        "builtins.open = spy\n"
        "print(len(rr.stall_report(sys.argv[1], datetime.date(2026, 10, 9)).unclaimed_rows))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script, str(root)],
        capture_output=True, text=True, check=True,
        cwd=str(Path(rr.__file__).resolve().parents[2]),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.stdout.strip() == "2"


def test_a_write_between_stat_and_read_is_read_on_the_next_call(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    real = builtins.open
    done: list[bool] = []

    def racing(file, mode="r", *args, **kwargs):
        if not done and str(file).endswith("2026-09-01-s.yaml") and mode == "rb":
            handle = real(file, mode, *args, **kwargs)
            data = handle.read()
            handle.close()
            done.append(True)
            _write(root, FLAT, _sizing([_row("late-row")]))
            import io

            return io.BytesIO(data)
        return real(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", racing)
    rr.stall_report(root, TODAY)
    assert any("late-row" in line for line in rr.stall_report(root, TODAY).unclaimed_rows)


def test_a_flat_cite_of_a_moved_sizing_claims_and_is_stuck(tmp_path):
    _write(tmp_path, SHARD, _sizing([_row("mine"), _row("loose")]))
    _plan(tmp_path, PLAN, FLAT, f"register_claims:\n  sizing: {FLAT}\n  rows: [mine]\n")
    report = rr.stall_report(tmp_path, TODAY)
    assert report.unclaimed_rows == [f"{SHARD} row loose (ui)"]
    assert report.stuck_plans == [f"{PLAN} (executing, untouched 10d, sizing {SHARD})"]


def test_lists_are_sorted_when_enumeration_is_reversed(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    _plan(root, "docs/plans/a.md", FLAT)
    real = rsi.iter_entries
    monkeypatch.setattr(rsi, "iter_entries", lambda *a: sorted(real(*a), reverse=True))
    report = rr.stall_report(root, TODAY)
    assert report.unclaimed_rows == sorted(report.unclaimed_rows) and len(report.unclaimed_rows) == 2
    assert report.stuck_plans == sorted(report.stuck_plans) and len(report.stuck_plans) == 2


@pytest.mark.parametrize("damage", ["corrupt", "version", "shape", "unwritable"])
def test_a_bad_index_gives_the_clean_report(tmp_path, damage):
    root = _tree(tmp_path)
    clean = rr.stall_report(root, TODAY)
    index = root / rsi.INDEX_REL
    if damage == "corrupt":
        index.write_text("{not json", encoding="utf-8")
    elif damage == "version":
        index.write_text(json.dumps({"v": 0, "sizings": {}, "plans": {}}), encoding="utf-8")
    elif damage == "shape":
        index.write_text(json.dumps({"v": rsi._VERSION, "sizings": {FLAT: [1]}, "plans": {}}), encoding="utf-8")
    else:
        index.unlink()
        index.mkdir()
    assert rr.stall_report(root, TODAY) == clean


def test_a_row_turns_stale_as_today_moves_with_no_file_change(tmp_path):
    _write(tmp_path, FLAT, _sizing([_row("r", "partial", claimed_by=[PLAN],
                                         last_progress_at="2026-10-08")]))
    assert rr.stall_report(tmp_path, TODAY).stale_rows == []
    assert len(rr.stall_report(tmp_path, TODAY + timedelta(days=30)).stale_rows) == 1


@pytest.mark.parametrize("exists", [True, False])
def test_no_sizings_means_an_empty_report_and_no_new_path(tmp_path, exists):
    root = tmp_path / "repo"
    if exists:
        root.mkdir()
    assert not rr.stall_report(root, TODAY)
    assert list(tmp_path.rglob("*")) == ([root] if exists else [])


def test_stall_report_reads_register_stall_index_json(tmp_path):
    root = _tree(tmp_path)
    rr.stall_report(root, TODAY)
    index = root / ".coordinator-local" / "register-stall-index.json"
    data = json.loads(index.read_text(encoding="utf-8"))
    data["sizings"][FLAT][4][0][0] = "from-the-index"
    index.write_text(json.dumps(data), encoding="utf-8")
    assert f"{FLAT} row from-the-index (ui)" in rr.stall_report(root, TODAY).unclaimed_rows


def _expected(register):
    return [
        [str(r["id"]), r["status"], str(r.get("surface")), rr.claimants(r), r.get("last_progress_at")]
        for r in register.rows if r.get("status") in ("open", "partial")
    ]


@pytest.mark.parametrize("text,scans", [
    (_sizing([_row("a"), _row("b", "met")]), True),
    (_sizing([_row("a", source_text="line one\n    status: met\nline: three " * 4)]), True),
    (_sizing([_row("a", "partial", claimed_by=[PLAN, "docs/plans/q.md"],
                   last_progress_at="2026-09-20T00:00:00Z")]), True),
    (_sizing([_row("a", ruling={"source": "pm", "quote": "no: really\nno " * 20})]), True),
    (_sizing([_row("1"), _row("yes")]), True),
    (_sizing([_row("a")]).replace("\n", "\r\n"), True),
    ("requirement_register:\n  rows: []\n", True),
    ("requirement_register:\n  rows: [{id: a, status: open}]\n", False),
    ("requirement_register:\n  rows:\n  - id: a\n    status: 'open\n", False),
    ("requirement_register:\n  rows:\n  - id: a\n    status: open\n   bad: x\n", False),
    ("requirement_register:\n  rows:\n  - status: open\n", False),
    ("requirement_register:\n  rows:\n  - id: &x a\n    status: open\n", False),
    ("requirement_register:\n  sources: []\n  rows:\n", False),
    ("requirement_register:\n  rows:\n  - id: a\n    status: open\n      (blocked)\n", False),
    ("requirement_register:\n  rows:\n  - id: a\n    status: open\n    claimed_by:\n"
     "    - docs/plans/p\n      q.md\n", False),
    ("requirement_register:\n  rows:\n  - id: a\n    status: open\n    anchor: x\ry\n", False),
])
def test_the_sizing_scanner_equals_read_register_or_declines(text, scans):
    rows = rsi.scan_sizing(text)
    assert (rows is not None) == scans
    if scans:
        assert rows == _expected(rr.read_register(text))


@pytest.mark.parametrize("fm,scans", [
    ("register_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b, c]\n", True),
    ('register_claims:\n  sizing: "state/sizings/a.yaml"\n  rows: ["b"]\n  pins: {"b": "sha256:x"}\n', True),
    ("register_claims:\n  sizing: state/sizings/a.yaml\n  rows:\n  - b\n  - c\nstatus: x\n", True),
    ("register_claims: {sizing: state/sizings/a.yaml, rows: [b]}\n", False),
    ("register_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\ncheck: \"x\"  <!-- y -->\n", False),
    ("prose: met: yes\nregister_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\n", False),
    ("title: [a] and [b]\nregister_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\n", False),
    ("m:\n    a: 1\n  b: 2\nregister_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\n", False),
    ('c: "a\\x4"\nregister_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\n', False),
    ("tags: ['x, y', \"z\"]\nm:\n  - a: 1\n    b:\n    - c\nregister_claims:\n"
     "  sizing: state/sizings/a.yaml\n  rows: [b]\n", True),
    ('c: "a\\|b"\nregister_claims:\n  sizing: state/sizings/a.yaml\n  rows: [b]\n', False),
])
def test_the_claims_scanner_equals_plan_claims_or_declines(fm, scans):
    claims = rsi.scan_claims(fm)
    assert (claims is not None) == scans
    if scans:
        assert claims == rr.plan_claims(fm)


def test_a_plan_whose_first_open_fails_is_not_stored(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    real, failed = builtins.open, []

    def flaky(file, *args, **kwargs):
        if not failed and str(file).endswith("p.md"):
            failed.append(True)
            raise PermissionError(file)
        return real(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky)
    assert rr.stall_report(root, TODAY).stuck_plans == []
    assert len(rr.stall_report(root, TODAY).stuck_plans) == 1
