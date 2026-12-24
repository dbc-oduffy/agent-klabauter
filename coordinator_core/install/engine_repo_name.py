"""The one place the published engine repo's name lives.

Stdlib only: loaded by file path before the engine is importable, like host_registry.py.
"""
from __future__ import annotations

ENGINE_REPO_NAME = "agent-klabauter"

# invariant: the handle appears only inside this owner/repo slug; the publish scrub keeps a slug and rewrites a bare handle.
_UPSTREAM_SLUG = "dbc-oduffy/agent-klabauter"


def pointer_file_name() -> str:
    """Checkout-pointer dotfile name."""
    return f".{ENGINE_REPO_NAME}-root"


def registry_key() -> str:
    """machine-local registry key."""
    return f"repos.{ENGINE_REPO_NAME.replace('-', '_')}"


def upstream_url() -> str:
    """HTTPS clone URL of the engine repo."""
    return f"https://github.com/{_UPSTREAM_SLUG.partition('/')[0]}/{ENGINE_REPO_NAME}"
