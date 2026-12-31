"""A publish round mirror clone carries its blobs in one pack and runs under a stall-based runner."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_FILE_COUNT = 3000


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_round_clone_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git_out(*args: str, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW
    ).stdout.strip()


def _many_file_origin(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git_out("init", "-b", "candidate", cwd=seed)
    _git_out("config", "user.email", "t@agent-klabauter.test", cwd=seed)
    _git_out("config", "user.name", "T", cwd=seed)
    _git_out("config", "commit.gpgsign", "false", cwd=seed)
    for i in range(_FILE_COUNT):
        directory = seed / f"d{i // 100:02d}"
        directory.mkdir(exist_ok=True)
        (directory / f"f{i:04d}.txt").write_text(f"file {i}\n", encoding="utf-8")
    _git_out("add", "-A", cwd=seed)
    _git_out("commit", "-m", "many files", cwd=seed)
    bare = tmp_path / "origin.git"
    _git_out("clone", "--bare", "--no-local", str(seed), str(bare), cwd=tmp_path)
    _git_out("config", "uploadpack.allowFilter", "true", cwd=bare)
    _git_out("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    return bare


def _stub_round_registry(monkeypatch, tmp_path: Path, remote: str) -> Path:
    from coordinator_core import machine_resolver, publish_round

    values = {
        publish_round.SCRATCH_ROOT_KEY: str(tmp_path / "scratch"),
        "publish.mirrors.klab.remote": remote,
        "publish.mirrors.klab.track_ref": "origin/candidate",
    }
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *a, **k: values.get(key))
    monkeypatch.delenv(publish_round.ROUND_ENV, raising=False)
    return publish_round.round_root()


def _fake_git(tmp_path: Path, body: str) -> Path:
    fake = tmp_path / "fake_git.py"
    fake.write_text("import sys, time\n" + body, encoding="utf-8")
    return fake


def _use_fake_git(monkeypatch, fake: Path, stall_s: int) -> None:
    monkeypatch.setattr(publish, "_GIT_ARGV0", (sys.executable, str(fake)))
    monkeypatch.setattr(publish, "_ROUND_CLONE_STALL_S", stall_s)


_PROGRESS_FAKE = (
    "for i in range(8):\n"
    "    sys.stderr.write('Receiving objects: %d%%\\r' % (i * 12))\n"
    "    sys.stderr.flush()\n"
    "    time.sleep(0.2)\n"
)
_SILENT_FAKE = "time.sleep(3)\n"


def _transfer_count(trace: Path) -> int:
    transfers = 0
    for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event") != "child_start":
            continue
        argv = event.get("argv") or []
        head = str(argv[0]).split() if argv else []
        if head and Path(head[0]).name in ("git-upload-pack", "git-upload-pack.exe", "upload-pack"):
            transfers += 1
    return transfers


def test_many_file_mirror_clone_is_one_transfer_with_every_file_present(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    origin = _many_file_origin(tmp_path)
    _stub_round_registry(monkeypatch, tmp_path, origin.as_uri())
    trace = tmp_path / "trace.json"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)
        dest = publish_round.mirror_dest("klab")
        present = [p for p in dest.rglob("*") if p.is_file() and ".git" not in p.relative_to(dest).parts]
        assert len(present) == _FILE_COUNT
        assert _transfer_count(trace) == 1


def test_progressing_clone_is_not_killed_and_its_progress_reaches_stderr(monkeypatch, tmp_path, capsys):
    from coordinator_core import publish_round

    _stub_round_registry(monkeypatch, tmp_path, "https://example.invalid/klab.git")
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _PROGRESS_FAKE), stall_s=1)

    with publish_round.round_dir():
        publish._clone_round_mirrors(["klab"], None)

    assert "Receiving objects" in capsys.readouterr().err


@pytest.mark.deliberate_wall_clock(reason="the clone is silent; the stall window must end it")
def test_silent_clone_is_killed_after_the_stall_window_with_a_refusal_naming_the_stall(monkeypatch, tmp_path):
    from coordinator_core import publish_round

    _stub_round_registry(monkeypatch, tmp_path, "https://example.invalid/klab.git")
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _SILENT_FAKE), stall_s=1)

    started = time.monotonic()
    with publish_round.round_dir():
        with pytest.raises(publish._PublishRoundRefused, match=r"stalled"):
            publish._clone_round_mirrors(["klab"], None)
    assert time.monotonic() - started < 1 + 2


_LEAVES_READONLY_DEST = (
    "import os\n"
    "git_dir = os.path.join(sys.argv[-1], '.git')\n"
    "os.makedirs(git_dir)\n"
    "marker = os.path.join(git_dir, 'pack-partial')\n"
    "open(marker, 'w').write('x')\n"
    "os.chmod(marker, 0o444)\n"
)


@pytest.mark.parametrize("tail", ["time.sleep(3)\n", "sys.exit(1)\n"], ids=["stall", "non-zero-exit"])
def test_failed_clone_leaves_no_dest_behind(monkeypatch, tmp_path, tail):
    from coordinator_core import publish_round

    _stub_round_registry(monkeypatch, tmp_path, "https://example.invalid/klab.git")
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _LEAVES_READONLY_DEST + tail), stall_s=1)

    with publish_round.round_dir():
        with pytest.raises(publish._PublishRoundRefused):
            publish._clone_round_mirrors(["klab"], None)
        assert not publish_round.mirror_dest("klab").exists()


def test_streaming_runner_raises_timeout_expired_only_after_stall_s_without_output(monkeypatch, tmp_path):
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _SILENT_FAKE), stall_s=1)

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        publish._run_git_streaming("clone", "x", stall_s=1, label="clone klab")
    elapsed = time.monotonic() - started
    assert 1 <= elapsed < 1 + 2


def test_streaming_runner_returns_a_completed_process_for_a_progressing_run(monkeypatch, tmp_path):
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _PROGRESS_FAKE), stall_s=1)

    proc = publish._run_git_streaming("clone", "x", stall_s=1, label="clone klab")

    assert proc.returncode == 0
    assert "Receiving objects" in proc.stderr


_SILENT_WRITER_FAKE = (
    "import os\n"
    "root = sys.argv[-1]\n"
    "os.makedirs(root, exist_ok=True)\n"
    "for i in range(10):\n"
    "    with open(os.path.join(root, 'f%d' % i), 'w') as f:\n"
    "        f.write('x' * (i + 1))\n"
    "    time.sleep(0.4)\n"
)


def test_a_silent_run_that_keeps_writing_under_growth_root_is_not_killed(monkeypatch, tmp_path):
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _SILENT_WRITER_FAKE), stall_s=1)
    dest = tmp_path / "dest"

    started = time.monotonic()
    proc = publish._run_git_streaming("clone", "x", str(dest), stall_s=1, label="clone klab", growth_root=dest)

    assert proc.returncode == 0
    assert time.monotonic() - started > 1 * 2
    assert len(list(dest.iterdir())) == 10


def test_a_silent_run_that_writes_nothing_is_killed_within_one_window_with_growth_root(monkeypatch, tmp_path):
    _use_fake_git(monkeypatch, _fake_git(tmp_path, _SILENT_FAKE), stall_s=1)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "old").write_text("unchanged", encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        publish._run_git_streaming("clone", "x", stall_s=1, label="clone klab", growth_root=dest)
    assert 1 <= time.monotonic() - started < 1 + 2


def test_growth_total_counts_files_and_sizes_and_ignores_a_missing_root(tmp_path):
    assert publish._tree_growth_total(tmp_path / "absent") == (0, 0)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a").write_bytes(b"123")
    (tmp_path / "b").write_bytes(b"45")
    assert publish._tree_growth_total(tmp_path) == (2, 5)
