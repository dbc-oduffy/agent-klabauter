"""Pins agent_sidecar: dir derivation, clause content, and Python/JS slug parity."""

from __future__ import annotations

import pytest

from coordinator_core._settings_home import settings_home_basename
from coordinator_core.ops.dispatch_emit import agent_sidecar as a


def test_sidecar_dir_is_repo_relative_under_root():
    d = a.sidecar_dir("emit", "2026-10-17-plan", "C1")
    assert d == ".coordinator-local/workflow-sidecars/emit/2026-10-17-plan/C1/"
    assert "\\" not in d and not d.startswith("/")


def test_slug_replaces_unsafe_chars():
    assert a.sidecar_dir("ask", "run key", "work:C1") == (
        ".coordinator-local/workflow-sidecars/ask/run-key/work-C1/"
    )


@pytest.mark.parametrize(
    "args",
    [
        ("emit", "run", ""),
        ("emit", "", "C1"),
        ("", "run", "C1"),
        ("emit", "run", "C1."),
        ("emit", "run", "."),
        ("emit", "run", ".."),
        ("emit", "run", "CON"),
        ("emit", "run", "nul.md"),
        ("emit", "com1", "C1"),
    ],
)
def test_sidecar_dir_refuses_unsafe_segments(args):
    with pytest.raises(ValueError):
        a.sidecar_dir(*args)


def test_clause_content_and_marker_is_last_line():
    d = a.sidecar_dir("emit", "p", "C1")
    c = a.sidecar_clause(d)
    assert c.startswith("\n\n")
    assert c.splitlines()[-1] == f"sidecar_dir: {d}"
    assert c.count(a.SIDECAR_DIR_MARKER_PREFIX) == 1
    for needle in ("Subagents should return findings as text", "Bash heredoc", "never skip it",
                   "guard's denial stays a stop", "mkdir -p", "sidecar_path:",
                   "only for a path the Write tool refused", "never overwrite it by heredoc",
                   "background-isolation refusal is not that denial", "REPORT-INBAND:"):
        assert needle in c


def test_clause_names_sidecar_write_op_ahead_of_heredoc():
    c = a.sidecar_clause(a.sidecar_dir("emit", "p", "C1"))
    assert f"{a._INVOKE_CLI} sidecar.write --params-file - <<'JSON'" in c
    assert "'{" not in c
    assert f"${{COORDINATOR_SETTINGS_HOME:-$HOME/{settings_home_basename()}}}/bin/coordinator-invoke" in c
    assert " coordinator-invoke sidecar.write" not in c
    assert c.index("sidecar.write") < c.index("cat > <path>")
    assert c.index("sidecar.write") < c.index("Bash heredoc")


def test_clause_stays_under_byte_budget():
    assert len(a.sidecar_clause(a.sidecar_dir("emit", "p", "C1")).encode()) < 1600


def test_js_slug_uses_same_charset_literal():
    js = a.sidecar_clause_js("ask", "run1", "id")
    assert f"[^{a._SLUG_CHARSET}]" in js
    assert a._SLUG_BAD_RE.pattern == f"[^{a._SLUG_CHARSET}]"


def test_js_clause_shares_head_and_dir_prefix():
    js = a.sidecar_clause_js("ask", "run 1", "id")
    static = a.sidecar_clause(a.sidecar_dir("ask", "run 1", "zz"))
    head = static[: static.index("zz/")]
    import json

    assert json.dumps(head) in js
    assert js.endswith("+ '/')")


def test_js_clause_validates_static_segments():
    with pytest.raises(ValueError):
        a.sidecar_clause_js("CON", "run", "id")


def test_windows_clause_has_no_heredoc_and_names_write_tool_and_report_inband(monkeypatch):
    monkeypatch.setattr(a, "_host_is_windows", lambda: True)
    d = a.sidecar_dir("emit", "p", "C1")
    c = a.sidecar_clause(d)
    assert "<<" not in c
    assert "mkdir -p" not in c and "${" not in c and "coordinator-invoke" not in c
    assert "Write tool" in c and "REPORT-INBAND:" in c and "sidecar_path:" in c
    assert c.startswith("\n\n") and c.splitlines()[-1] == f"sidecar_dir: {d}"
    assert "<<" not in a.sidecar_clause_js("ask", "run1", "id")


def test_posix_clause_is_unchanged_by_the_windows_seam(monkeypatch):
    monkeypatch.setattr(a, "_host_is_windows", lambda: False)
    c = a.sidecar_clause(a.sidecar_dir("emit", "p", "C1"))
    assert "sidecar.write --params-file - <<'JSON'" in c and "cat > <path> <<'EOF'" in c


def test_host_probe_follows_the_engine_host_shell(monkeypatch):
    monkeypatch.setattr(a.invoke_form, "host_shell", lambda: a.invoke_form.POWERSHELL)
    assert a._host_is_windows() is True
    monkeypatch.setattr(a.invoke_form, "host_shell", lambda: a.invoke_form.POSIX)
    assert a._host_is_windows() is False
