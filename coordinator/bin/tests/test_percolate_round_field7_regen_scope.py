"""The field-7 regen enumerates the committed tree, never the shared index, and a red re-check
leaves no regen commit behind."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

_BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_BIN))
sys.path.insert(0, str(_BIN.parent.parent))
from coordinator_core.testing import git_setup
_spec = importlib.util.spec_from_file_location("percolate_round_f7scope", _BIN / "percolate-round.py")
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

_GEN = _BIN / "publish-allowlist-generate.py"
_PORTABLE = "setup/publish-targets.portable"
_ENGINE_DIRS = ("hooks", "ops", "write_guards", "bash_guards", "frontmatter", "session", "contract", "extra")
_PORTABLE_TEXT = (
    "agent-klabauter|m|d|coordinator_core|x|n|\n"
    "agent-klabauter-coordinator-bin|m|d|coordinator/bin|x|n|\n"
)
_DECLARATIONS = "rows:\n  agent-klabauter:\n    deny: []\n  agent-klabauter-coordinator-bin:\n    deny: []\n"


def _git(root: Path, *args: str) -> str:
    return git_setup.run(["git", *args], cwd=str(root), capture_output=True, text=True, check=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    files = {f"coordinator_core/{d}/__init__.py": "" for d in _ENGINE_DIRS}
    files["coordinator_core/frontmatter/schema_validate.py"] = ""
    files["coordinator_core/contract/cockpit_schema/emit_schema.py"] = ""
    files["coordinator_core/fs_live_use.py"] = ""
    files["coordinator/bin/tool.py"] = ""
    files[_PORTABLE] = _PORTABLE_TEXT
    files["setup/publish-allowlist-declarations.yaml"] = _DECLARATIONS
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


class _Publish:
    """The slice of publish.py the field-7 preflight reaches, with the real generator."""

    def __init__(self, root: Path, red: bool = False) -> None:
        self.root = root
        self.red = red
        self._source_ref_override = ""
        self._FIELD7_DECLARATION_CHECK = None

    def _load_allowlist_generator(self) -> Any:
        spec = importlib.util.spec_from_file_location("_f7_regen_gen", _GEN)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _resolve_round_commit(self, root: Any, ref: str) -> str:
        return _git(self.root, "rev-parse", ref)

    def _round_pin_source_sha(self, root: Any, pinned: Any) -> str:
        return _git(self.root, "rev-parse", "HEAD")

    def _field7_declaration_check(self, pinned_sha: Optional[str] = None) -> Any:
        if self.red:
            return (False, "+1 added: coordinator_core/fs_live_use.py", frozenset({"agent-klabauter"}))
        return (True, "", frozenset({"agent-klabauter"}))


def _real_sha(monkeypatch: Any, root: Path) -> None:
    # The bin conftest stubs every `rev-parse --verify` to a fixed sha; this file needs the real HEAD.
    monkeypatch.setattr(_mod, "_live_repo_root", lambda: root)
    monkeypatch.setattr(
        _mod,
        "_resolve_shipped_sha",
        lambda r, ref: subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=str(r), capture_output=True, text=True,
        ).stdout.strip() or None,
    )


def test_staged_deletion_does_not_change_regenerated_field7(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _git(root, "rm", "-q", "--cached", "coordinator_core/fs_live_use.py")  # a peer's staged deletion
    _real_sha(monkeypatch, root)
    assert _mod._regenerate_field7(_Publish(root), "") is None
    shipped = _git(root, "show", f"HEAD:{_PORTABLE}")
    assert "fs_live_use.py" in shipped
    assert _git(root, "diff", "--cached", "--name-status", "--", "coordinator_core/fs_live_use.py").startswith("D")


def test_red_recheck_restores_head(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    pre = _git(root, "rev-parse", "HEAD")
    _real_sha(monkeypatch, root)
    monkeypatch.setattr(_mod, "_sibling_cli", lambda script: _Publish(root, red=True))
    refusal = _mod._field7_preflight("agent-klabauter")
    assert refusal and "RED" in refusal
    assert _git(root, "rev-parse", "HEAD") == pre
    assert _git(root, "show", f"HEAD:{_PORTABLE}") + "\n" == (root / _PORTABLE).read_text()
    assert _git(root, "status", "--porcelain", "--", _PORTABLE) == ""
