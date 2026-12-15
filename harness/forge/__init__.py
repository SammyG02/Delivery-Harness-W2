"""Product homes: repositories and issues. GitHubForge (the harness's GitHub App) when it is configured,
else LocalForge (git on disk). Same methods either way."""
from __future__ import annotations

from pathlib import Path

from harness.forge.local import LocalForge, slug


def make_forge(root: Path | None = None, private: bool | None = None) -> LocalForge:
    from harness.forge.github import from_env
    return from_env(root, private) or LocalForge(root)


__all__ = ["LocalForge", "make_forge", "slug"]
