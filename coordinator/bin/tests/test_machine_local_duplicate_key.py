"""Tests for machine-local set/unset on a key defined twice (quoted flat root key plus a [repos] leaf)
and on a key whose dotted prefix holds a plain string.

Loads `_machine_local.py` from its file path and drives `main()` in-process against
a tmp_path registry.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_IMPL = Path(__file__).resolve().parents[2] / "templates" / "bin" / "_machine_local.py"
_spec = importlib.util.spec_from_file_location("_machine_local_dupkey_under_test", _IMPL)
_ml = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _ml
_spec.loader.exec_module(_ml)

_KEYS = ("repos.agent_klabauter", "repos.content_root")

_LF = (
    "schema = 1\n"
    "\"repos.agent_klabauter\" = '/old/flat/klabauter'  # set 2026-12-06\n"
    "\"repos.content_root\" = '/old/flat/content'  # set 2026-12-06\n"
    "\n"
    "[repos]\n"
    "agent_klabauter = '/old/leaf/klabauter'\n"
    "content_root = '/old/leaf/content'\n"
    "other = '/keep/me'\n"
)

_CRLF_BS = (
    "schema = 1\r\n"
    "\"repos.agent_klabauter\" = 'C:\\old\\flat\\klabauter'  # set 2026-12-06\r\n"
    "\"repos.content_root\" = 'C:\\old\\flat\\content'  # set 2026-12-06\r\n"
    "\r\n"
    "[repos]\r\n"
    "agent_klabauter = 'C:\\old\\leaf\\klabauter'\r\n"
    "content_root = 'C:\\old\\leaf\\content'\r\n"
    "other = 'C:\\keep\\me'\r\n"
)


class _R:
    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _run(sandbox: Path, argv: list[str]) -> _R:
    env = {k: v for k, v in os.environ.items() if not k.startswith("REPO_")}
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(sandbox)
    old_env, old_argv = dict(os.environ), sys.argv
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        os.environ.clear()
        os.environ.update(env)
        sys.argv = ["machine-local"] + argv
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = _ml.main()
                if isinstance(result, int):
                    code = result
            except SystemExit as exc:
                c = exc.code
                code = 0 if c is None else (c if isinstance(c, int) else 1)
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        sys.argv = old_argv
    return _R(code, out.getvalue(), err.getvalue())


def _sandbox(tmp_path: Path, raw: str) -> Path:
    (tmp_path / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    (tmp_path / "registry.local.toml").write_bytes(raw.encode("utf-8"))
    return tmp_path


def _local(sandbox: Path) -> bytes:
    return (sandbox / "registry.local.toml").read_bytes()


@pytest.mark.parametrize("raw,new", [
    (_LF, "/new/path/{k}"),
    (_CRLF_BS, "C:\\new\\path\\{k}"),
], ids=["lf", "crlf-backslash"])
def test_set_rewrites_every_site_of_both_keys(tmp_path, raw, new):
    sb = _sandbox(tmp_path, raw)
    for key in _KEYS:
        value = new.format(k=key.split(".")[1])
        real_dir = raw is _LF
        if real_dir:
            value = str(tmp_path / "new" / key.split(".")[1])
            os.makedirs(value)
        r = _run(sb, ["set", key, value])
        assert r.returncode == 0, r.stderr
        if real_dir:
            got = _run(sb, ["get", key])
            assert got.returncode == 0 and Path(got.stdout.strip()) == Path(value)
        text = _local(sb).decode("utf-8")
        assert text.count(f"'{value}'") == 2
    text = _local(sb).decode("utf-8")
    assert "/old/" not in text and "\\old\\" not in text
    assert "keep" in text
    tomllib.loads(_local(sb).decode("utf-8"))


@pytest.mark.parametrize("raw", [_LF, _CRLF_BS], ids=["lf", "crlf-backslash"])
def test_set_to_empty_clears_every_site(tmp_path, raw):
    sb = _sandbox(tmp_path, raw)
    for key in _KEYS:
        r = _run(sb, ["set", key, ""])
        assert r.returncode == 0, r.stderr
    parsed = tomllib.loads(_local(sb).decode("utf-8"))
    assert parsed["repos.agent_klabauter"] == "" and parsed["repos"]["agent_klabauter"] == ""
    assert parsed["repos.content_root"] == "" and parsed["repos"]["content_root"] == ""


@pytest.mark.parametrize("raw", [_LF, _CRLF_BS], ids=["lf", "crlf-backslash"])
def test_unset_removes_every_site(tmp_path, raw):
    sb = _sandbox(tmp_path, raw)
    for key in _KEYS:
        r = _run(sb, ["unset", key])
        assert r.returncode == 0, r.stderr
        assert _run(sb, ["get", key]).returncode != 0
    parsed = tomllib.loads(_local(sb).decode("utf-8"))
    assert "repos.agent_klabauter" not in parsed and "repos.content_root" not in parsed
    assert set(parsed["repos"]) == {"other"}


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_key_under_string_parent_sets_overwrites_and_unsets(tmp_path, eol):
    repo = tmp_path / "example-game-repo"
    repo.mkdir()
    raw = eol.join(["schema = 1", "", "# repo paths", "[repos]", f"example_game_workbench_repo = '{repo}'", ""])
    sb = _sandbox(tmp_path, raw)
    parent, key = "repos.claude_unreal_holodeck", "repos.claude_unreal_holodeck.refresh_hold_until"
    for value in ("2026-12-23T10:00:00Z", "2026-12-24T10:00:00Z"):
        r = _run(sb, ["set", key, value])
        assert r.returncode == 0, r.stderr
        assert _run(sb, ["get", key]).stdout.strip() == value
        got = _run(sb, ["get", parent])
        assert got.returncode == 0 and Path(got.stdout.strip()) == repo
    assert _local(sb).decode("utf-8").count("refresh_hold_until") == 1
    assert f"# repo paths{eol}[repos]" in _local(sb).decode("utf-8")
    assert _local(sb).count(b"\r\n") == (_local(sb).count(b"\n") if eol == "\r\n" else 0)
    r = _run(sb, ["unset", key])
    assert r.returncode == 0, r.stderr
    assert _run(sb, ["get", key]).returncode != 0
    assert "# repo paths" in _local(sb).decode("utf-8")
    assert tomllib.loads(_local(sb).decode("utf-8"))["repos"] == {"claude_unreal_holodeck": str(repo)}


def test_key_under_table_parent_stays_a_table_leaf(tmp_path):
    sb = _sandbox(tmp_path, "schema = 1\n\n[repos]\nother = '/keep/me'\n")
    r = _run(sb, ["set", "repos.some_repo.hold", "x"])
    assert r.returncode == 0, r.stderr
    assert tomllib.loads(_local(sb).decode("utf-8"))["repos"]["some_repo"] == {"hold": "x"}


def test_site_listing_names_line_and_shape():
    sites = _ml._all_definition_sites(_LF, "repos.agent_klabauter")
    assert [(s["line"], s["shape"]) for s in sites] == [
        (2, "flat quoted root key"),
        (6, "table leaf under [repos]"),
    ]
    text = _ml._describe_definition_sites(_LF, "repos.agent_klabauter")
    assert "line 2 (flat quoted root key)" in text and "line 6 (table leaf under [repos])" in text


def test_round_trip_refusal_still_fires_and_names_every_site(tmp_path, monkeypatch):
    sb = _sandbox(tmp_path, _LF)
    before = _local(sb)
    monkeypatch.setattr(_ml, "_rewrite_all_definitions", lambda content, key, lit: content)
    r = _run(sb, ["set", "repos.agent_klabauter", "/new/x"])
    assert r.returncode == 1
    assert "post-build round-trip read" in r.stderr
    assert "line 2 (flat quoted root key)" in r.stderr
    assert "line 6 (table leaf under [repos])" in r.stderr
    assert _local(sb) == before


def test_refused_set_leaves_file_byte_identical(tmp_path):
    sb = _sandbox(tmp_path, _CRLF_BS)
    before = _local(sb)
    r = _run(sb, ["set", "repos.agent_klabauter", "it's-quoted"])
    assert r.returncode == 1
    assert _local(sb) == before
