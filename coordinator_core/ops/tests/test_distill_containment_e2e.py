"""
End-to-end proof that the distill ops stay inside their repo and the log keeps every row.

Every op is entered through ``ipc.dispatch_message``; a refusal must be a DistillPathError
naming the parameter and path, with a directory beside the made-up repo left unchanged. The
log tests run ``coordinator/bin/distill-log-append.py`` (which appends through ``append_batch``)
as real processes against a made-up repo.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from coordinator_core import ipc, ops
from coordinator_core.distill import log_append, manifest_schema
from coordinator_core.ops import distill_scope
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.win_portability import no_console_creationflags

_CLI = Path(__file__).resolve().parents[3] / "coordinator" / "bin" / "distill-log-append.py"

RUN_ID = "2026-11-16-10h00"
ART = "state/scratch/artifact-distillation"
BACKLOG = "state/scratch/backlog-pass"
SHAPES = ("absolute", "dotdot", "git", "symlink")

# Ops that join no run id or caller path to the repo root.
_NO_PATH_OPS = {"distill.curate_clusters", "distill.curation_status"}


def _write(root: Path, rel: str, text: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"host cannot create a symlink: {exc}")


def _git_repo(path: Path) -> Path:
    _write(path, ".git/HEAD", "ref: refs/heads/main\n")
    (path / ".git" / "objects").mkdir()
    (path / ".git" / "refs").mkdir()
    return path


def _snapshot(root: Path) -> dict:
    out = {}
    for path in [root, *sorted(root.rglob("*"))]:
        data = path.read_bytes() if path.is_file() else None
        out[path.relative_to(root).as_posix()] = (data, path.stat().st_mtime_ns)
    return out


class _World:
    """A made-up repo and the directory beside it that no op may touch."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = _git_repo(tmp_path / "repo")
        self.outside = tmp_path / "outside"
        _write(self.outside, "f.md", "---\nstatus: consumed\n---\noutside\n")
        _write(self.outside, "input.json", "{}")
        _write(self.outside, "digests.json", '{"topics": []}')
        _write(self.outside, "disposal-manifest.json", "{}")
        _write(self.repo, "a.md", "a\n")
        _write(self.repo, "docs/wiki/foo.md", "foo\n")
        _write(self.repo, "harvest.workflow.js", "// harvest")

    def run_id(self, shape: str, base: str = ART) -> tuple[str, str]:
        """The hostile run id and the text the refusal quotes for it."""
        if shape == "symlink":
            _symlink(self.repo / base / "evil", self.outside)
            return "evil", f"{base}/evil"
        value = {"absolute": str(self.outside), "dotdot": "../../../../outside", "git": ".git"}[shape]
        return value, value

    def path(self, shape: str, leaf: str = "f.md") -> tuple[str, str]:
        """A hostile path to `leaf` (empty: the directory) and the text the refusal quotes."""
        if shape == "symlink" and not (self.repo / "link").is_symlink():
            _symlink(self.repo / "link", self.outside)
        base = {"absolute": str(self.outside), "dotdot": "../outside", "git": ".git", "symlink": "link"}[shape]
        value = f"{base}/{leaf}" if leaf else base
        return value, value

    def glob(self, shape: str) -> tuple[str, str]:
        value, _ = self.path(shape, "*.md")
        # A symlinked glob is refused on its literal leading directory.
        return value, "link" if shape == "symlink" else value

    def manifest(self, **overrides) -> dict:
        fields = {
            "run_id": RUN_ID,
            "batches": [["a.md"]],
            "wiki_dirs": ["docs/wiki"],
            "wiki_slugs": [{"slug": "foo", "path": "docs/wiki/foo.md"}],
            "cohorts": {"harvest": ["a.md"]},
        }
        return manifest_schema.make_scope_manifest(**{**fields, **overrides})

    def root_params(self, **params) -> dict:
        return {"repo_root": str(self.repo), **params}

    def launch_params(self, **params) -> dict:
        return self.root_params(
            **{"workflow_script": str(self.repo / "harvest.workflow.js"), "manifest": self.manifest(), **params}
        )

    def leg2_params(self, **params) -> dict:
        _write(self.repo, f"{ART}/{RUN_ID}/launch-args.json", "{}")
        _write(self.repo, "state/scratch/promoted.json", "[]")
        _write(self.repo, "state/scratch/splice.json", "{}")
        return self.root_params(
            **{
                "leg": 2,
                "run_id": RUN_ID,
                "workflow_script": str(self.repo / "harvest.workflow.js"),
                "promoted_path": "state/scratch/promoted.json",
                "splice_report_path": "state/scratch/splice.json",
                **params,
            }
        )


def _call(world: _World, method: str, params: dict) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params, "_origin_worktree": str(world.repo)}
    return asyncio.run(ipc.dispatch_message(msg))


def _scope(param: str, key: str, make):
    def build(world: _World, shape: str):
        value, shown = make(world, shape)
        return {"run_id": RUN_ID, key: value}, param, shown

    return build


def _scope_run_id(world: _World, shape: str):
    value, shown = world.run_id(shape)
    return {"run_id": value}, "run_id", shown


def _run_id_only(base: str = ART, **extra):
    def build(world: _World, shape: str):
        value, shown = world.run_id(shape, base)
        return {"run_id": value, **extra}, "run_id", shown

    return build


def _wf(param: str, field: str, wrap, leaf: str = "f.md"):
    def build(world: _World, shape: str):
        value, shown = world.path(shape, leaf)
        return world.root_params(manifest=world.manifest(**{field: wrap(value)})), param, shown

    return build


def _wf_run_id(world: _World, shape: str):
    value, shown = world.run_id(shape)
    return world.root_params(manifest=world.manifest(run_id=value)), "run_id", shown


def _wf_backlog(world: _World, shape: str):
    value, shown = world.run_id(shape, BACKLOG)
    return world.root_params(manifest=world.manifest(), backlog_run_id=value), "backlog_run_id", shown


def _launch_run_id(world: _World, shape: str):
    value, shown = world.run_id(shape)
    params = world.launch_params(run_id=value)
    del params["manifest"]
    return params, "run_id", shown


def _launch_path(key: str):
    def build(world: _World, shape: str):
        value, shown = world.path(shape)
        return world.launch_params(**{key: value}), key, shown

    return build


def _launch_input_json(world: _World, shape: str):
    value, shown = world.path(shape, "input.json")
    return world.launch_params(manifest={"input_json_path": value}), "manifest.input_json_path", shown


def _leg2_run_id(world: _World, shape: str):
    value, shown = world.run_id(shape)
    return world.leg2_params(run_id=value), "run_id", shown


def _leg2_path(key: str):
    def build(world: _World, shape: str):
        value, shown = world.path(shape)
        return world.leg2_params(**{key: value}), key, shown

    return build


def _curated_output(world: _World, shape: str):
    value, shown = world.path(shape, "curated.json")
    return {"output_path": value, "tag_counts": {"a": 3}}, "output_path", shown


def _curated_invocation(world: _World, shape: str):
    value, shown = world.path(shape, "invocation-a.json")
    return {"output_path": "state/scratch/curated.json", "invocation_a_file": value}, "invocation_a_file", shown


def _candidates(world: _World, shape: str):
    value, shown = world.path(shape)
    return {"run_id": RUN_ID, "candidates": ["a.md", value]}, "candidates[1]", shown


def _apply_row(world: _World, shape: str):
    value, shown = world.path(shape)
    rows = [
        manifest_schema.make_disposal_row(
            rel, "handoff", [manifest_schema.make_guard_receipt("g", "pass")], True
        )
        for rel in ("a.md", value)
    ]
    manifest = manifest_schema.make_disposal_manifest(RUN_ID, rows, {"total_scanned": 2, "eligible_count": 2, "retained_count": 0})
    _write(world.repo, f"{ART}/{RUN_ID}/disposal-manifest.json", json.dumps(manifest))
    return {"run_id": RUN_ID, "harvest_committed_sha": "0" * 40}, "rows[1].path", shown


def _archive_dir(world: _World, shape: str):
    value, shown = world.path(shape, "")
    return {"run_id": RUN_ID, "archive_dir": value}, "archive_dir", shown


_STAMP = {"by": "pm", "at": "2026-11-16T10:00:00Z", "note": "n"}

CASES = [
    ("distill.scope", "run_id", _scope_run_id),
    *(
        ("distill.scope", key, _scope(key, key, lambda w, s: w.path(s, "")))
        for key in ("specs_dir", "plans_dir", "handoffs_dir", "memos_dir")
    ),
    ("distill.scope", "log_path", _scope("log_path", "log_path", lambda w, s: w.path(s))),
    (
        "distill.scope",
        "wiki_dirs",
        _scope("wiki_dirs[0]", "wiki_dirs", lambda w, s: (lambda v, q: ([v], q))(*w.path(s, ""))),
    ),
    (
        "distill.scope",
        "cohort_specs",
        _scope(
            "cohort_specs[0].glob",
            "cohort_specs",
            lambda w, s: (lambda v, q: ([{"name": "x", "glob": v}], q))(*w.glob(s)),
        ),
    ),
    ("distill.workflow_input", "run_id", _wf_run_id),
    ("distill.workflow_input", "backlog_run_id", _wf_backlog),
    ("distill.workflow_input", "batches", _wf("batches[0][0]", "batches", lambda v: [[v]])),
    ("distill.workflow_input", "wiki_dirs", _wf("wiki_dirs[0]", "wiki_dirs", lambda v: [v], leaf="")),
    (
        "distill.workflow_input",
        "wiki_slugs",
        _wf("wiki_slugs[0].path", "wiki_slugs", lambda v: [{"slug": "foo", "path": v}]),
    ),
    ("distill.launch_args", "run_id", _launch_run_id),
    ("distill.launch_args", "curated_file", _launch_path("curated_file")),
    ("distill.launch_args", "prepared_path", _launch_path("prepared_path")),
    ("distill.launch_args", "manifest.input_json_path", _launch_input_json),
    ("distill.launch_args", "leg2.run_id", _leg2_run_id),
    ("distill.launch_args", "promoted_path", _leg2_path("promoted_path")),
    ("distill.launch_args", "splice_report_path", _leg2_path("splice_report_path")),
    ("distill.write_curated_clusters", "run_id", _run_id_only(tag_counts={"a": 3})),
    ("distill.write_curated_clusters", "output_path", _curated_output),
    ("distill.write_curated_clusters", "invocation_a_file", _curated_invocation),
    ("distill.assemble_disposal_manifest", "run_id", _run_id_only(candidates=["a.md"])),
    ("distill.assemble_disposal_manifest", "candidates", _candidates),
    ("distill.stamp_disposal", "run_id", _run_id_only(**_STAMP)),
    ("distill.apply_disposal", "run_id", _run_id_only(harvest_committed_sha="0" * 40)),
    ("distill.apply_disposal", "rows", _apply_row),
    ("distill.bookkeeping", "run_id", _run_id_only()),
    ("memo.fate_partition", "run_id", _run_id_only()),
    ("memo.fate_partition", "archive_dir", _archive_dir),
    ("backlog.triage_pass", "run_id", _run_id_only(BACKLOG)),
]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("method, name, build", CASES, ids=[f"{m}-{n}" for m, n, _ in CASES])
def test_op_refuses_hostile_input_and_leaves_outside_alone(tmp_path: Path, method: str, name: str, build, shape: str) -> None:
    world = _World(tmp_path)
    params, param, shown = build(world, shape)
    before = _snapshot(world.outside)

    reply = _call(world, method, params)

    assert "error" in reply, f"{method} accepted a hostile {name}: {reply}"
    message = reply["error"]["message"]
    assert "DistillPathError" in message, message
    assert f"{param}: refused path '{shown}'" in message, message
    assert _snapshot(world.outside) == before
    assert (world.repo / "a.md").read_text(encoding="utf-8") == "a\n"


def test_every_distill_op_is_in_the_hostile_table_or_the_no_path_list() -> None:
    ops._eager_import_all()
    registered = {n for n in [*ipc._REGISTRY, *OP_MODULE_MAP] if n.startswith("distill.")}
    covered = {method for method, _, _ in CASES}

    assert registered, "the registry reported no distill ops"
    assert registered - covered - _NO_PATH_OPS == set()


def _cli(repo: Path, path: str) -> subprocess.CompletedProcess:
    argv = [
        sys.executable, str(_CLI), "--log-path", "state/distillation-log.md",
        "--path", path, "--disposition", "SKIP", "--fate", "x", "--run-id", "r1",
    ]
    return subprocess.run(argv, cwd=repo, capture_output=True, text=True, timeout=60, **no_console_creationflags())


def _log_text(repo: Path) -> str:
    files = [repo / "state/distillation-log.md", *sorted((repo / "state/distillation-log").glob("*.md"))]
    return "".join(f.read_text(encoding="utf-8") for f in files if f.is_file())


def _row(path: str) -> dict:
    return {"path": path, "disposition": "SKIP", "fate": "x", "run_id": "r1"}


def test_two_concurrent_writer_processes_keep_every_row(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    (repo / "state").mkdir()

    def writer(tag: str) -> list:
        return [_cli(repo, f"{tag}-{i}.md") for i in range(12)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [r for batch in pool.map(writer, ("a", "b")) for r in batch]

    assert [r.stdout for r in results if r.returncode != 0] == []
    text = _log_text(repo)
    missing = [f"{tag}-{i}.md" for tag in "ab" for i in range(12) if f"{tag}-{i}.md" not in text]
    assert missing == []


def test_undo_after_another_writer_appended_keeps_that_writers_rows(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    log = repo / "state/distillation-log.md"
    log.parent.mkdir()
    plan = log_append.append_batch(log, [_row("first.md")])
    other = _cli(repo, "second.md")
    assert other.returncode == 0, other.stdout + other.stderr

    with pytest.raises(log_append.PartialLogWriteError) as raised:
        log_append.undo_append(plan)

    text = _log_text(repo)
    assert "first.md" in text and "second.md" in text
    assert raised.value.conflicts
    for path in raised.value.partial_files:
        assert str(path) in str(raised.value)


def test_failed_undo_names_the_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "repo")
    log = repo / "state/distillation-log.md"
    log.parent.mkdir()
    assert _cli(repo, "first.md").returncode == 0
    plan = log_append.append_batch(log, [_row("second.md")])

    def refuse(*_args, **_kwargs):
        raise OSError("disk refused")

    monkeypatch.setattr(log_append, "atomic_write_bytes", refuse)
    with pytest.raises(log_append.PartialLogWriteError) as raised:
        log_append.undo_append(plan)

    written = [path for path, _prior, _new in plan.writes]
    assert raised.value.partial_files == list(reversed(written))
    for path in written:
        assert str(path) in str(raised.value)


def _emit(world: _World) -> dict:
    return _call(world, "distill.curation_status", {"emit": True})


@pytest.mark.parametrize(
    "link, target",
    [("state/ceremony", ""), ("state/ceremony/curation-status.json", "input.json")],
    ids=["directory", "file"],
)
def test_curation_status_emit_refuses_a_symlinked_target(tmp_path: Path, link: str, target: str) -> None:
    world = _World(tmp_path)
    _symlink(world.repo / link, world.outside / target)
    before = _snapshot(world.outside)

    reply = _emit(world)

    assert "error" in reply, f"emit followed a symlink out of the repo: {reply}"
    message = reply["error"]["message"]
    assert "DistillPathError" in message, message
    assert "out: refused path 'state/ceremony/curation-status.json'" in message, message
    assert _snapshot(world.outside) == before


def test_curation_status_emit_writes_inside_the_repo(tmp_path: Path) -> None:
    world = _World(tmp_path)

    reply = _emit(world)

    assert "error" not in reply, reply
    assert (world.repo / "state/ceremony/curation-status.json").is_file()


@pytest.mark.parametrize("link", [".coordinator-local/cache", ".coordinator-local/cache/distill-scope"])
def test_scope_stores_no_cache_through_a_symlink_leading_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    monkeypatch.setattr(distill_scope, "registry_get", lambda key: None)
    world = _World(tmp_path)
    _write(world.repo, "state/handoffs/2026-01-01-x.md", "---\nstatus: consumed\n---\nx\n")
    _symlink(world.repo / link, world.outside)
    before = _snapshot(world.outside)

    reply = _call(world, "distill.scope", {"run_id": RUN_ID})

    assert "error" not in reply, reply
    assert _snapshot(world.outside) == before
