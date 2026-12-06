"""`abs_path_citation_gate` admits a blob's declared local_source_identity root and still refuses undeclared absolute paths.

Path literals are built from parts so this file carries none.
"""

from __future__ import annotations

import pytest

from coordinator_core.ops.ceremony import commit_gates

_BS = "\\"
_DRV = "E" + ":"
_SEGS = ["UE_5.6", "Engine"]
_ROOT_BS = _DRV + _BS + _BS.join(_SEGS)
_ROOT_FWD = _DRV + "/" + "/".join(_SEGS)
_OUTSIDE = "D" + ":" + _BS + "other" + _BS + "thing"

PLAN = "docs/plans/2026-12/p.md"
SIZING = "state/sizings/2026-12/s.yaml"


def _plan(root: str, body: str) -> str:
    return f"---\nlocal_source_identity:\n  root: '{root}'\n  files: []\n---\n# plan\n{body}\n"


def _sizing(root: str, body: str) -> str:
    return f"a: 1\nlocal_source_identity:\n  root: '{root}'\n  files: []\nnotes: '{body}'\n"


def _run(rel: str, text: str):
    return commit_gates.abs_path_citation_gate(
        "/nonexistent-root", [rel], lambda p: text.encode("utf-8") if p == rel else None
    )


@pytest.fixture(autouse=True)
def _no_head(monkeypatch):
    monkeypatch.setattr(commit_gates, "read_tree_spine", lambda *a, **k: None)
    monkeypatch.setattr(commit_gates, "resolve_git_common_dir", lambda *a, **k: None)
    monkeypatch.setattr(commit_gates, "_head_text", lambda *a, **k: "")


def _cites(root: str, spelling_bs: bool) -> str:
    sep = _BS if spelling_bs else "/"
    return f"root {root} and file {root}{sep}Source{sep}a.cpp"


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
@pytest.mark.parametrize("root", [_ROOT_BS, _ROOT_FWD])
@pytest.mark.parametrize("cite_bs", [True, False])
def test_declared_root_and_paths_under_it_pass(make, rel, root, cite_bs) -> None:
    out = _run(rel, make(root, _cites(root, cite_bs)))
    assert out.passed, out.diagnostics


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_other_spelling_of_the_declared_root_passes(make, rel) -> None:
    out = _run(rel, make(_ROOT_FWD, _cites(_ROOT_BS, True)))
    assert out.passed, out.diagnostics
    out = _run(rel, make(_ROOT_BS, _cites(_ROOT_FWD, False)))
    assert out.passed, out.diagnostics


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_drive_letter_case_is_ignored(make, rel) -> None:
    lower = _DRV.lower() + _ROOT_BS[len(_DRV):]
    assert _run(rel, make(_ROOT_BS, f"see {lower}")).passed


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_undeclared_absolute_path_beside_the_root_still_refuses(make, rel) -> None:
    out = _run(rel, make(_ROOT_BS, _cites(_ROOT_BS, True) + f" and {_OUTSIDE}"))
    assert not out.passed
    assert any("other" in d for d in out.diagnostics)


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_sibling_prefix_of_the_root_still_refuses(make, rel) -> None:
    out = _run(rel, make(_ROOT_BS, f"see {_ROOT_BS}Other{_BS}x"))
    assert not out.passed


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_dotdot_tail_is_not_masked(make, rel) -> None:
    out = _run(rel, make(_ROOT_BS, f"see {_ROOT_BS}{_BS}..{_BS}secret"))
    assert not out.passed


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_bare_drive_root_is_not_honoured(make, rel) -> None:
    drive_root = _DRV + _BS
    out = _run(rel, make(drive_root, f"see {_OUTSIDE} and {_ROOT_BS}"))
    assert not out.passed


@pytest.mark.parametrize("text, rel", [(f"# plan\nsee {_ROOT_BS}\n", PLAN), (f"a: 1\nnotes: 'see {_ROOT_BS}'\n", SIZING)])
def test_blob_without_a_declaration_refuses(text, rel) -> None:
    assert not _run(rel, text).passed


def test_declaration_in_one_blob_never_exempts_another() -> None:
    declared = _plan(_ROOT_BS, "ok")
    other = f"# plan\nsee {_ROOT_BS}\n"
    files = {PLAN: declared, "docs/plans/2026-12/q.md": other}
    out = commit_gates.abs_path_citation_gate(
        "/nonexistent-root", list(files), lambda p: files[p].encode("utf-8")
    )
    assert not out.passed
    assert all(d.startswith("docs/plans/2026-12/q.md:") for d in out.diagnostics)


@pytest.mark.parametrize("text", ["---\nlocal_source_identity: [unclosed\n---\n", "local_source_identity: x: y: z\n", "---\nlocal_source_identity\n"])
def test_unparseable_declaration_gives_no_roots(text) -> None:
    assert commit_gates._declared_source_roots(text) == []


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
@pytest.mark.parametrize("home", ["/" + "Users" + "/zed", "/" + "home" + "/zed", _DRV + _BS + "Users" + _BS + "alice"])
def test_a_home_directory_root_is_not_honoured(make, rel, home) -> None:
    out = _run(rel, make(home, f"see {home}/Documents/x"))
    assert not out.passed


@pytest.mark.parametrize("make, rel", [(_plan, PLAN), (_sizing, SIZING)])
def test_a_home_directory_checkout_root_is_honoured(make, rel) -> None:
    root = "/" + "Users" + "/zed/repo"
    assert _run(rel, make(root, f"see {root}/src/a.py")).passed
