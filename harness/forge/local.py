"""A home per product: a git repository with issues, made by the harness under its own identity.

LocalForge keeps repositories and issues on disk. A GitHub forge (GitHub App) will implement the same
methods once the organisation and App exist; nothing else in the harness changes.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from harness.core import config

BOT_NAME = "delivery-harness[bot]"
BOT_EMAIL = "delivery-harness-bot@users.noreply.local"


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "product"


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}",
                          "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


class LocalForge:
    def __init__(self, root: Path | None = None):
        self.root = root or (config.DATA / "repos")
        self.root.mkdir(parents=True, exist_ok=True)

    def repo_path(self, repo: str) -> Path:
        return self.root / repo

    def ensure_repo(self, repo: str, description: str = "") -> tuple[Path, str]:
        path = self.repo_path(repo)
        if not (path / ".git").exists():
            path.mkdir(parents=True, exist_ok=True)
            _git(path, "init", "-q", "-b", "main")
            (path / "README.md").write_text(f"# {repo}\n\n{description}\n\nMade by the delivery harness.\n")
            _git(path, "add", "-A")
            _git(path, "commit", "-q", "-m", "Create product repository\n\nMade by the delivery harness.")
        return path, self.repo_url(repo)

    def repo_url(self, repo: str) -> str:
        return f"file://{self.repo_path(repo)}"

    def create_issue(self, repo: str, title: str, body: str) -> int:
        f = self.root / f"{repo}.issues.json"
        issues = json.loads(f.read_text()) if f.exists() else []
        number = len(issues) + 1
        issues.append({"number": number, "title": title, "body": body, "state": "open"})
        f.write_text(json.dumps(issues, indent=2))
        return number

    def close_issue(self, repo: str, number: int, comment: str = "") -> None:
        f = self.root / f"{repo}.issues.json"
        issues = json.loads(f.read_text())
        for i in issues:
            if i["number"] == number:
                i["state"], i["closing_comment"] = "closed", comment
        f.write_text(json.dumps(issues, indent=2))

    def commit(self, repo: str, message: str) -> str:
        path = self.repo_path(repo)
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "--allow-empty", "-m", message)
        return _git(path, "rev-parse", "HEAD")

    def export_tree(self, repo: str, sha: str, dest: Path) -> Path:
        """Copy the files of one commit into dest (the version's own directory)."""
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        archive = subprocess.run(["git", "archive", sha], cwd=self.repo_path(repo), check=True,
                                 capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
        return dest
