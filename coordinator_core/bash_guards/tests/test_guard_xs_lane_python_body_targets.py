"""A string literal in a Python body is a write target only when it reaches a file-mutating call."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.bash_guards import guard_xs_lane_shell_write as guard

PRODUCT = "tools/likeness-prototype/tests/test_hair_service_overlay.py"


def _names(cmd: str, root: Path) -> list:
    extras = guard._unprojectable_extras(cmd, str(root), str(root), [])
    return [Path(e.abs_path).relative_to(root).as_posix() for e in extras]


def test_json_params_rewrite_with_product_path_in_data_is_admitted(tmp_path: Path) -> None:
    body = (
        "import json; p='scratch/params.json'; d=json.load(open(p)); "
        f"d['files']=['{PRODUCT}']; json.dump(d, open(p,'w')); print('{PRODUCT}')"
    )
    names = _names(f'python -c "{body}"', tmp_path)
    assert PRODUCT not in names
    assert "scratch/params.json" in names


def test_heredoc_data_only_product_path_is_admitted(tmp_path: Path) -> None:
    cmd = f"python - <<'EOF'\nimport json\nopen('scratch/p.json','w').write(json.dumps({{'f': '{PRODUCT}'}}))\nEOF"
    names = _names(cmd, tmp_path)
    assert PRODUCT not in names
    assert "scratch/p.json" in names


def test_open_write_of_product_path_is_still_a_write(tmp_path: Path) -> None:
    assert PRODUCT in _names(f"python -c \"open('{PRODUCT}','w').write('x')\"", tmp_path)
    assert PRODUCT in _names(f"python -c \"open('{PRODUCT}', mode='a')\"", tmp_path)


def test_open_read_of_product_path_is_not_a_write(tmp_path: Path) -> None:
    body = f"import json; open('{PRODUCT}').read(); open('scratch/o.json','w')"
    assert PRODUCT not in _names(f'python -c "{body}"', tmp_path)


def test_bound_variable_is_still_a_write(tmp_path: Path) -> None:
    assert PRODUCT in _names(f"python -c \"p='{PRODUCT}'; open(p,'w').write('x')\"", tmp_path)


def test_path_write_text_and_join_are_still_writes(tmp_path: Path) -> None:
    assert PRODUCT in _names(f"python -c \"from pathlib import Path; Path('{PRODUCT}').write_text('x')\"", tmp_path)
    assert PRODUCT in _names(f"python -c \"from pathlib import Path; p=Path('{PRODUCT}'); p.write_text('x')\"", tmp_path)
    joined = "from pathlib import Path; (Path('tools')/'likeness-prototype'/'tests'/'t.py').write_text('x')"
    assert "tools/likeness-prototype/tests/t.py" in _names(f'python -c "{joined}"', tmp_path)


def test_shutil_and_os_destinations_are_writes(tmp_path: Path) -> None:
    assert PRODUCT in _names(f"python -c \"import shutil; shutil.copy('scratch/a', '{PRODUCT}')\"", tmp_path)
    assert PRODUCT in _names(f"python -c \"import os; os.unlink('{PRODUCT}')\"", tmp_path)


def test_non_parsable_python_body_keeps_every_literal(tmp_path: Path) -> None:
    body = f"import json; d = ['{PRODUCT}'] ; open('scratch/p.json','w') ((("
    assert PRODUCT in _names(f'python -c "{body}"', tmp_path)


def test_non_python_interpreter_keeps_every_literal(tmp_path: Path) -> None:
    cmd = f"node -e \"require('fs').writeFileSync('scratch/p.json', JSON.stringify(['{PRODUCT}']))\""
    assert PRODUCT in _names(cmd, tmp_path)
