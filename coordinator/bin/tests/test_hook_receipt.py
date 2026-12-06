"""Receipt module and in-process runner: exit codes pass through, nonzero exits leave one redacted receipt."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))

from _unimatrix import hook_receipt  # noqa: E402

RUNNER = BIN / "unimatrix-hook-run.py"
FAKE_TOKEN = "ghp_" + "a" * 36


def _run(tmp_path, body_src, event="SessionStart", extra_args=()):
    body = tmp_path / "body.py"
    body.write_text(body_src, encoding="utf-8")
    home = tmp_path / "home"
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--event", event, "--source", "user", "--", str(body), *extra_args],
        capture_output=True, text=True, env=env, timeout=60,
    )
    return proc, hook_receipt.receipt_dir(home)


def _receipts(directory):
    return sorted(directory.glob("*.json")) if directory.is_dir() else []


def test_constants_pinned():
    assert hook_receipt.RECEIPT_SUBDIR == "hook-receipts/codex"
    assert hook_receipt.RECEIPT_CAP == 50
    assert hook_receipt.STDERR_TAIL_BYTES == 4096


def test_failing_body_exits_same_code_and_writes_one_redacted_receipt(tmp_path):
    proc, directory = _run(tmp_path, f"import sys\nsys.stderr.write('boom {FAKE_TOKEN}\\n')\nsys.exit(1)\n")
    assert proc.returncode == 1
    files = _receipts(directory)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["event"] == "SessionStart"
    assert data["exit_code"] == 1
    assert data["hook_source"] == "user"
    assert data["cli"] == "codex"
    assert "boom" in data["stderr_tail"]
    assert FAKE_TOKEN not in json.dumps(data)
    assert "[REDACTED]" in data["stderr_tail"]
    assert files[0].name.endswith(f"-SessionStart-{files[0].name.split('-')[-1]}")
    for key in ("host", "cli_version", "engine_revision", "executable", "ts"):
        assert key in data


def test_exit_code_is_the_bodys_own(tmp_path):
    proc, directory = _run(tmp_path, "raise SystemExit(3)\n")
    assert proc.returncode == 3
    assert json.loads(_receipts(directory)[0].read_text(encoding="utf-8"))["exit_code"] == 3


@pytest.mark.parametrize("src", ["pass\n", "import sys\nsys.exit(0)\n", "raise SystemExit(None)\n"])
def test_success_writes_no_receipt(tmp_path, src):
    proc, directory = _run(tmp_path, src)
    assert proc.returncode == 0
    assert _receipts(directory) == []


def test_uncaught_exception_reraises_exit_1_with_traceback_and_receipt(tmp_path):
    proc, directory = _run(tmp_path, "raise ValueError('kaput')\n")
    assert proc.returncode == 1
    assert "ValueError: kaput" in proc.stderr
    data = json.loads(_receipts(directory)[0].read_text(encoding="utf-8"))
    assert data["exit_code"] == 1
    assert "ValueError: kaput" in data["stderr_tail"]


def test_stderr_tail_is_bounded(tmp_path):
    proc, directory = _run(tmp_path, "import sys\nsys.stderr.write('x' * 20000 + 'END')\nsys.exit(2)\n")
    data = json.loads(_receipts(directory)[0].read_text(encoding="utf-8"))
    assert len(data["stderr_tail"].encode("utf-8")) <= hook_receipt.STDERR_TAIL_BYTES
    assert data["stderr_tail"].endswith("END")


def test_body_receives_its_args(tmp_path):
    body_src = "import sys\nsys.exit(0 if sys.argv[1:] == ['--host', 'codex'] else 9)\n"
    proc, directory = _run(tmp_path, body_src, extra_args=("--host", "codex"))
    assert proc.returncode == 0
    assert _receipts(directory) == []


def test_receipt_write_failure_never_changes_exit_code(tmp_path):
    blocker = tmp_path / "home"
    blocker.write_text("a file where the settings home should be", encoding="utf-8")
    body = tmp_path / "body.py"
    body.write_text("raise SystemExit(4)\n", encoding="utf-8")
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(blocker)}
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--event", "Stop", "--source", "user", "--", str(body)],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 4
    assert "receipt not written" in proc.stderr


def test_executable_is_identity_only_never_argv(tmp_path):
    proc, directory = _run(tmp_path, "raise SystemExit(1)\n", extra_args=("--api-key", "hunter2hunter2"))
    data = json.loads(_receipts(directory)[0].read_text(encoding="utf-8"))
    assert data["executable"] == str(tmp_path / "body.py")
    assert "hunter2hunter2" not in json.dumps(data)
    assert "--api-key" not in json.dumps(data)


SECRET_CASES = [
    ("error while loading MY_API_KEY=s3cr3tvalue1", "s3cr3tvalue1"),
    ("run hook.py --api-key s3cr3tvalue2 now", "s3cr3tvalue2"),
    ("hook.py --token s3cr3tvalue3", "s3cr3tvalue3"),
    ("failed word DB_PASSWORD=s3cr3tvalue4", "s3cr3tvalue4"),
    ("--token=s3cr3tvalue5", "s3cr3tvalue5"),
]


@pytest.mark.parametrize("text,secret", SECRET_CASES)
def test_redact_anywhere_in_text(text, secret):
    assert secret not in hook_receipt.redact(text)


@pytest.mark.parametrize("text,secret", SECRET_CASES)
def test_no_secret_survives_in_any_receipt_field(tmp_path, text, secret):
    directory = tmp_path / "home" / "hook-receipts" / "codex"
    path = hook_receipt.write_receipt(
        directory, event="Stop", executable=text, hook_source=text, host=text, cli_version=text,
        engine_revision=text, stderr_tail=text, exit_code=1, extra=[text],
    )
    assert secret not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("text,secret", SECRET_CASES)
def test_no_secret_survives_through_the_runner(tmp_path, text, secret):
    body_src = f"import sys\nsys.stderr.write({text!r} + '\\n')\nsys.exit(1)\n"
    proc, directory = _run(tmp_path, body_src, extra_args=("--token", secret))
    assert secret not in _receipts(directory)[0].read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_receipt_and_directories_are_private_even_when_preexisting(tmp_path):
    old = os.umask(0o022)
    try:
        directory = tmp_path / "home" / "hook-receipts" / "codex"
        directory.mkdir(parents=True)
        os.chmod(directory, 0o755)
        os.chmod(directory.parent, 0o755)
        path = hook_receipt.write_receipt(directory, event="Stop", exit_code=1)
        assert (path.stat().st_mode & 0o777) == 0o600
        assert (directory.stat().st_mode & 0o777) == 0o700
        assert (directory.parent.stat().st_mode & 0o777) == 0o700
        fresh = tmp_path / "fresh" / "hook-receipts" / "codex"
        path2 = hook_receipt.write_receipt(fresh, event="Stop", exit_code=1)
        assert (path2.stat().st_mode & 0o777) == 0o600
        assert (fresh.stat().st_mode & 0o777) == 0o700
    finally:
        os.umask(old)


@pytest.mark.parametrize(
    "raw",
    [FAKE_TOKEN, f"Authorization: Bearer {'z' * 24}", "GITHUB_TOKEN=abc123xyz", "sk-" + "q" * 30, "DB_PASSWORD: s3cretvalue"],
)
def test_redact_masks_secrets(raw):
    out = hook_receipt.redact(raw)
    assert "[REDACTED]" in out
    for secret in (FAKE_TOKEN, "z" * 24, "abc123xyz", "q" * 30, "s3cretvalue"):
        assert secret not in out


def test_secret_name_mirror_agrees_with_env_redact():
    env_redact = pytest.importorskip("coordinator_core.env_redact")
    names = ["api_key", "Gh_Token", "clientsecret", "DB_PASSWORD", "AWS_CREDENTIALS_FILE", "MY_API_KEY", "GITHUB_TOKEN"]
    from coordinator_core.tests import test_env_redact as upstream

    for value in vars(upstream).values():
        if isinstance(value, str) and value.isupper():
            names.append(value)
    names = [n for n in names if env_redact.is_secret_name(n)]
    assert names
    for name in names:
        assert hook_receipt._is_secret_name(name), name


def test_redact_leaves_plain_text():
    text = "hook exited: ImportError: no module named foo (line 3)"
    assert hook_receipt.redact(text) == text


def test_write_receipt_prunes_oldest_past_cap(tmp_path):
    directory = tmp_path / "r"
    directory.mkdir()
    for i in range(hook_receipt.RECEIPT_CAP):
        (directory / f"2020010{1 if i < 9 else 2}T0000{i:02d}Z-Old-{i}.json").write_text("{}", encoding="utf-8")
    oldest = sorted(directory.iterdir())[0].name
    new = hook_receipt.write_receipt(directory, event="Stop", exit_code=1)
    names = [p.name for p in directory.glob("*.json")]
    assert len(names) == hook_receipt.RECEIPT_CAP
    assert oldest not in names
    assert new.name in names
    assert not list(directory.glob(".*.tmp"))
