"""Every `EXIT_BUSINESS_FAIL` exit of `sizing_assemble.main` writes its reason to stderr.

Run (from repo root):
    python -m pytest coordinator_core/sizing_assemble/test_exit_reason_on_stderr.py -q
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import coordinator_core.sizing_assemble as sa
from coordinator_core.session import record_homes

_NAME = "2026-10-08-reason.yaml"
_DOC = """schema: sizing-object
intent: "Run a benchmark"
estimate:
  tshirt: S
  provisional: true
route: dispatch
detents: []
fork: null
xl_exit: null
status: routed
premise:
  provenance: unrecorded
  evidence: PLACEHOLDER - cite the evidence
deliverable_id: null
interaction_mode: ceo
"""


def _is_stderr_print(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    call = stmt.value
    if not (isinstance(call.func, ast.Name) and call.func.id == "print"):
        return False
    return any(
        kw.arg == "file" and isinstance(kw.value, ast.Attribute) and kw.value.attr == "stderr"
        for kw in call.keywords
    )


def _is_print(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name)
        and stmt.value.func.id == "print"
    )


def _bodies(tree: ast.AST):
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                yield block


def _is_fail_name(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Name) and node.id == "EXIT_BUSINESS_FAIL"


def test_every_business_fail_return_is_preceded_by_a_stderr_write() -> None:
    tree = ast.parse(Path(sa.__file__).read_text(encoding="utf-8"))
    unguarded: list[int] = []
    seen = 0
    for block in _bodies(tree):
        for idx, stmt in enumerate(block):
            if not (isinstance(stmt, ast.Return) and _is_fail_name(stmt.value)):
                continue
            seen += 1
            j = idx - 1
            while j >= 0 and _is_print(block[j]) and not _is_stderr_print(block[j]):
                j -= 1
            if j < 0 or not _is_stderr_print(block[j]):
                unguarded.append(stmt.lineno)
    assert seen >= 6, "the ratchet found too few EXIT_BUSINESS_FAIL returns; the walker is broken"
    assert unguarded == [], f"EXIT_BUSINESS_FAIL returned with no preceding stderr write at lines {unguarded}"


def test_no_conditional_business_fail_bypasses_the_op_exit_helper() -> None:
    tree = ast.parse(Path(sa.__file__).read_text(encoding="utf-8"))
    bare = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Return)
        and isinstance(n.value, ast.IfExp)
        and (_is_fail_name(n.value.body) or _is_fail_name(n.value.orelse))
    ]
    assert bare == [], f"conditional EXIT_BUSINESS_FAIL return with no stderr write at lines {bare}"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    path = Path(record_homes.record_path(str(tmp_path), "sizings", _NAME))
    path.parent.mkdir(parents=True)
    path.write_text(_DOC, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _rel(repo: Path) -> str:
    return Path(record_homes.record_path(str(repo), "sizings", _NAME)).relative_to(repo).as_posix()


def test_amend_route_refusal_names_its_reason(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert sa.main(["--amend-route", _rel(repo), "--route", "bogus"]) == sa.EXIT_BUSINESS_FAIL
    assert "--amend-route refused" in capsys.readouterr().err


def test_amend_route_success_writes_nothing_to_stderr(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert sa.main(["--amend-route", _rel(repo), "--route", "spec-dispatch"]) == sa.EXIT_OK
    assert capsys.readouterr().err == ""


def test_xl_exit_op_failure_writes_the_op_reason_to_stderr(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = sa.main(["--write", _rel(repo), "--xl-exit", "no-such-pick"])
    captured = capsys.readouterr()
    assert code == sa.EXIT_BUSINESS_FAIL
    assert captured.err.startswith("sizing-assemble: ") and len(captured.err.strip()) > len("sizing-assemble:")


def test_pm_resolution_op_failure_writes_the_op_reason_to_stderr(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = sa.main(["--write", _rel(repo), "--pm-resolution", "bad key"])
    captured = capsys.readouterr()
    assert code == sa.EXIT_BUSINESS_FAIL
    assert captured.err.startswith("sizing-assemble: ") and len(captured.err.strip()) > len("sizing-assemble:")


def test_register_op_failure_writes_the_op_reason_to_stderr(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reg = tmp_path / "reg.yaml"
    reg.write_text("- not: a valid register row\n", encoding="utf-8")
    code = sa.main(["--write", _rel(repo), "--register", str(reg)])
    captured = capsys.readouterr()
    assert code == sa.EXIT_BUSINESS_FAIL
    assert captured.err.startswith("sizing-assemble: ") and len(captured.err.strip()) > len("sizing-assemble:")


def test_op_exit_code_helper_pins_both_sides(capsys: pytest.CaptureFixture[str]) -> None:
    assert sa._op_exit_code("p", {"exit_code": 0}) == sa.EXIT_OK
    assert capsys.readouterr().err == ""
    assert sa._op_exit_code("p", {"exit_code": 1, "error": "boom"}) == sa.EXIT_BUSINESS_FAIL
    assert capsys.readouterr().err == "p: boom\n"
    assert sa._op_exit_code("p", {"exit_code": 1}) == sa.EXIT_BUSINESS_FAIL
    assert "exit_code 1" in capsys.readouterr().err
