"""Budget of one default `ceremony.commit_v2` commit, atlas recount included, on a agent-klabauter-sized repo.

Fixture: 120,000 tracked files, 16,000 of them `.py` under mapped system directories, one atlas
page per system. Each measured invocation is a fresh interpreter making one commit; process time
and spawn count come from `batched_process_time_ms`, never wall clock, and the same driver without
the commit is subtracted.

The "without atlas" arm points `commit_v2` at an absent file-index, so no recount hook is built.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.benchmarks.process_time import (
    IS_DARWIN,
    IS_WINDOWS,
    batched_process_time_ms,
)
from coordinator_core.testing import git_setup
from coordinator_core.cartography.atlas_freshness import recorded_files_count
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

K_INVOCATIONS = 8
N_SYSTEMS = 20
FILES_PER_SYSTEM = 800
N_SOURCE = N_SYSTEMS * FILES_PER_SYSTEM
N_TRACKED = 120_000
BAR_MS = 500.0
"""DR-344 brightline, on the whole commit."""
PASS_BAND_MS = 350.0
"""DR-368 pass band for the warm whole commit (target 290ms), at one process."""
PROC_TOLERANCE = 0.25

_ENGINE_ROOT = str(Path(__file__).resolve().parents[3])
_BRANCH = "work/atlas/recount-budget"
_PAGE = "docs/architecture/systems/sys00.md"

_DRIVER = '''\
import json
import sys
from pathlib import Path

sys.path.insert(0, {engine!r})
from coordinator_core.ops.ceremony import commit_v2

repo, state, arm, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
counter = state / (arm + ".count")
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
if mode.startswith("add"):
    rel = "coordinator_core/pkg00/%s_%04d.py" % (arm, n)
else:
    rel = "coordinator_core/pkg01/m%04d.py" % n
# `x` stays defined: removing a name starts the importer gate's `git grep`.
(repo / rel).write_text("x = 0\\n# %s %d\\n" % (arm, n), encoding="utf-8")
if mode.endswith("without"):
    commit_v2._ATLAS_FILE_INDEX = "docs/architecture/absent.md"
if mode != "residue":
    reply = commit_v2._handler(
        {{"paths": [rel], "message": arm + "\\n"}}, repo_root=repo / ".git"
    )
    assert reply.get("committed") is True, reply
    with (state / (arm + ".jsonl")).open("a", encoding="utf-8") as log:
        log.write(json.dumps({{"sha": reply["sha"], "rel": rel}}) + "\\n")
'''


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), input=stdin, capture_output=True, check=True,
        **no_console_creationflags(),
    ).stdout.decode("utf-8")


def _page(system: str, files: int) -> str:
    return f"---\nsystem: {system}\nfiles: {files}\nlines: 1\n---\n\n# {system}\n"


def _fixture_files() -> dict[str, str]:
    rows = "".join(
        f"| sys{s:02d} | `coordinator_core/pkg{s:02d}/` | {FILES_PER_SYSTEM} | 1 |\n"
        for s in range(N_SYSTEMS)
    )
    files = {
        "docs/architecture/file-index.md": (
            "---\nlast_mapped: 2026-08-06\n---\n\n# File index\n\n## Directory → system\n\n"
            "### The remaining systems\n\n| System | Directories | Files | Lines |\n"
            f"|---|---|---|---|\n{rows}"
        ),
    }
    for s in range(N_SYSTEMS):
        files[f"docs/architecture/systems/sys{s:02d}.md"] = _page(f"sys{s:02d}", FILES_PER_SYSTEM)
        for i in range(FILES_PER_SYSTEM):
            files[f"coordinator_core/pkg{s:02d}/m{i:04d}.py"] = "x = 0\n"
    for i in range(N_TRACKED - len(files)):
        files[f"state/records/d{i // 500:04d}/r{i:06d}.json"] = "{}\n"
    return files


def _build_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-q")
    for key, value in (
        ("user.email", "atlas-budget@example.invalid"),
        ("user.name", "atlas-budget"),
        ("core.autocrlf", "false"),
        ("gc.auto", "0"),
    ):
        _git(repo, "config", key, value)
    blobs: dict[str, int] = {}
    stream: list[str] = []
    entries: list[str] = []
    for path, text in _fixture_files().items():
        mark = blobs.get(text)
        if mark is None:
            mark = blobs[text] = len(blobs) + 1
            stream.append(f"blob\nmark :{mark}\ndata {len(text.encode('utf-8'))}\n{text}\n")
        entries.append(f"M 100644 :{mark} {path}\n")
    stream.append(
        f"commit refs/heads/{_BRANCH}\ncommitter a <a@example.invalid> 1700000000 +0000\n"
        "data 5\nseed\n\n"
    )
    _git(repo, "fast-import", "--quiet", stdin="".join(stream + entries).encode("utf-8"))
    _git(repo, "symbolic-ref", "HEAD", f"refs/heads/{_BRANCH}")
    _git(repo, "reset", "-q", "--hard")


def _measure(driver: Path, repo: Path, state: Path, arm: str, mode: str) -> dict:
    env = dict(os.environ)
    env["COORDINATOR_SESSION_ID"] = "atlas-recount-budget"
    env.setdefault("COORDINATOR_ENGINE_ROOT", _ENGINE_ROOT)
    result = batched_process_time_ms(
        [sys.executable, str(driver), str(repo), str(state), arm, mode],
        k=K_INVOCATIONS, cwd=str(repo), env=env,
    )
    assert result["rc"] == 0, f"{arm}: {result!r}"
    return result


def _landed(repo: Path, state: Path, arm: str) -> list[tuple[str, str, list[str]]]:
    """`(sha, path written, paths the commit changed)` for every commit of `arm`."""
    rows = [json.loads(x) for x in (state / f"{arm}.jsonl").read_text("utf-8").splitlines()]
    assert len(rows) == K_INVOCATIONS, f"{arm}: {len(rows)} commits landed of {K_INVOCATIONS}"
    return [
        (
            r["sha"],
            r["rel"],
            _git(repo, "show", "--name-only", "--pretty=format:", r["sha"]).split(),
        )
        for r in rows
    ]


@pytest.fixture(scope="module")
def measured():
    if not (IS_WINDOWS or IS_DARWIN):
        pytest.skip("process-time accounting primitive exists on Windows and Darwin only")
    base = Path(tempfile.mkdtemp(prefix="atlas-recount-budget-"))
    try:
        repo, state, driver = base / "repo", base / "state", base / "driver.py"
        state.mkdir()
        driver.write_text(_DRIVER.format(engine=_ENGINE_ROOT), encoding="utf-8")
        _build_repo(repo)
        tracked = _git(repo, "ls-files").splitlines()
        assert len(tracked) >= 120_000
        assert sum(p.endswith((".py", ".js")) for p in tracked) >= 16_000

        residue = _measure(driver, repo, state, "residue", "residue")
        arms = {}
        for arm, mode in (
            ("modwithout", "modify-without"),
            ("modwith", "modify-with"),
            ("addwithout", "add-without"),
            ("addwith", "add-with"),
        ):
            raw = _measure(driver, repo, state, arm, mode)
            arms[arm] = {
                "ms": raw["process_time_ms"] - residue["process_time_ms"],
                "procs": raw["procs_per_call"] - residue["procs_per_call"],
                "cold_ms": raw["process_time_ms"],
                "cold_procs": raw["procs_per_call"],
                "commits": _landed(repo, state, arm),
            }
        pages = {
            sha: recorded_files_count(_git(repo, "show", f"{sha}:{_PAGE}").encode("utf-8"))
            for sha, _, _ in arms["addwith"]["commits"]
        }
        detail = f"residue {residue['process_time_ms']:.1f}ms/{residue['procs_per_call']}; " + "; ".join(
            f"{name} {a['ms']:.1f}ms/{a['procs']} (cold {a['cold_ms']:.1f}ms/{a['cold_procs']})"
            for name, a in arms.items()
        )
        print(detail)
        yield {"arms": arms, "pages": pages, "detail": detail}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_each_added_file_commit_corrects_its_page(measured):
    commits = measured["arms"]["addwith"]["commits"]
    # Both add arms add to sys00; the recount states the tree, including the uncorrected ones.
    for n, (sha, rel, changed) in enumerate(commits, start=1):
        assert sorted(changed) == sorted([rel, _PAGE]), (sha, changed)
        assert measured["pages"][sha] == FILES_PER_SYSTEM + K_INVOCATIONS + n


def test_modify_commits_touch_no_page(measured):
    for arm in ("modwithout", "modwith"):
        for sha, rel, changed in measured["arms"][arm]["commits"]:
            assert changed == [rel], (arm, sha, changed)


def test_add_commit_with_recount_is_inside_the_brightline(measured):
    assert measured["arms"]["addwith"]["ms"] <= BAR_MS, measured["detail"]


def test_warm_add_commit_is_inside_the_commit_pass_band(measured):
    assert measured["arms"]["addwith"]["ms"] <= PASS_BAND_MS, measured["detail"]


def test_add_commit_recount_costs_one_process(measured):
    arms = measured["arms"]
    extra = arms["addwith"]["procs"] - arms["addwithout"]["procs"]
    assert abs(extra - 1.0) <= PROC_TOLERANCE, measured["detail"]
    # One process in all, not only one more than without the atlas.
    assert abs(arms["addwith"]["procs"] - 1.0) <= PROC_TOLERANCE, measured["detail"]


def test_modify_commit_with_empty_queue_adds_no_process(measured):
    arms = measured["arms"]
    extra = arms["modwith"]["procs"] - arms["modwithout"]["procs"]
    assert abs(extra) <= PROC_TOLERANCE, measured["detail"]
